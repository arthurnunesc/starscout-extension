use std::time::Duration;

use reqwest::{Client, StatusCode, Url, header};
use serde::Deserialize;

use crate::repository::Metadata;

const MAX_REDIRECTS: usize = 5;
const MAX_BODY: usize = 1024 * 1024;

#[derive(Clone)]
pub struct GitHub {
    client: Client,
    base: Url,
    token: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LookupFailure {
    NotFound,
    RateLimited,
    Failed,
}

#[derive(Deserialize)]
struct Payload {
    full_name: String,
    id: i64,
    node_id: String,
    stargazers_count: i32,
}

impl GitHub {
    pub fn new(
        base: Url,
        token: Option<&str>,
        connect: Duration,
        ca: Option<&str>,
    ) -> Result<Self, Box<dyn std::error::Error>> {
        let mut builder = Client::builder()
            .user_agent("StarScout-API")
            .no_proxy()
            .retry(reqwest::retry::never())
            .connect_timeout(connect)
            .redirect(reqwest::redirect::Policy::none());
        if let Some(ca) = ca {
            builder =
                builder.add_root_certificate(reqwest::Certificate::from_pem(&std::fs::read(ca)?)?);
        }
        let client = builder.build()?;
        Ok(Self {
            client,
            base,
            token: token.filter(|s| !s.is_empty()).map(str::to_owned),
        })
    }

    pub async fn fetch(&self, key: &str, timeout: Duration) -> Result<Metadata, LookupFailure> {
        tokio::time::timeout(timeout, self.fetch_inner(key))
            .await
            .map_err(|_| LookupFailure::Failed)?
    }

    async fn fetch_inner(&self, key: &str) -> Result<Metadata, LookupFailure> {
        let (owner, repo) = key.split_once('/').ok_or(LookupFailure::Failed)?;
        if owner.is_empty()
            || repo.is_empty()
            || repo.contains('/')
            || matches!(owner, "." | "..")
            || matches!(repo, "." | "..")
        {
            return Err(LookupFailure::Failed);
        }
        let mut url = self.base.clone();
        url.set_query(None);
        url.set_fragment(None);
        url.path_segments_mut()
            .map_err(|_| LookupFailure::Failed)?
            .pop_if_empty()
            .push("repos")
            .push(owner)
            .push(repo);
        let origin = self.base.origin();
        for redirects in 0..=MAX_REDIRECTS {
            if url.origin() != origin
                || !matches!(url.scheme(), "http" | "https")
                || !url.username().is_empty()
                || url.password().is_some()
            {
                return Err(LookupFailure::Failed);
            }
            let mut request = self
                .client
                .get(url.clone())
                .header(header::ACCEPT, "application/vnd.github+json")
                .header("X-GitHub-Api-Version", "2022-11-28");
            if let Some(token) = &self.token {
                request = request.bearer_auth(token);
            }
            let mut response = request.send().await.map_err(|_| LookupFailure::Failed)?;
            let status = response.status();
            if status.is_redirection() {
                if redirects == MAX_REDIRECTS {
                    return Err(LookupFailure::Failed);
                }
                let location = response
                    .headers()
                    .get(header::LOCATION)
                    .and_then(|v| v.to_str().ok())
                    .ok_or(LookupFailure::Failed)?;
                url = url.join(location).map_err(|_| LookupFailure::Failed)?;
                continue;
            }
            match status {
                StatusCode::NOT_FOUND => return Err(LookupFailure::NotFound),
                StatusCode::FORBIDDEN | StatusCode::TOO_MANY_REQUESTS => {
                    return Err(LookupFailure::RateLimited);
                }
                _ if !status.is_success() => return Err(LookupFailure::Failed),
                _ => {}
            }
            if response
                .content_length()
                .is_some_and(|length| length > MAX_BODY as u64)
            {
                return Err(LookupFailure::Failed);
            }
            let mut body = Vec::new();
            while let Some(chunk) = response.chunk().await.map_err(|_| LookupFailure::Failed)? {
                if chunk.len() > MAX_BODY - body.len() {
                    return Err(LookupFailure::Failed);
                }
                body.extend_from_slice(&chunk);
            }
            let payload: Payload =
                serde_json::from_slice(&body).map_err(|_| LookupFailure::Failed)?;
            if payload.full_name.is_empty()
                || payload.node_id.is_empty()
                || payload.id <= 0
                || payload.stargazers_count < 0
            {
                return Err(LookupFailure::Failed);
            }
            return Ok(Metadata {
                canonical_full_name: payload.full_name,
                github_repo_id: payload.id,
                github_node_id: payload.node_id,
                stargazers_count: payload.stargazers_count,
            });
        }
        Err(LookupFailure::Failed)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{Read, Write},
        net::TcpListener,
        thread,
    };

    fn server(responses: Vec<String>) -> (Url, thread::JoinHandle<Vec<String>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let base = Url::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let handle = thread::spawn(move || {
            responses
                .into_iter()
                .map(|response| {
                    let (mut socket, _) = listener.accept().unwrap();
                    socket
                        .set_read_timeout(Some(Duration::from_secs(2)))
                        .unwrap();
                    let mut data = [0; 8192];
                    let n = socket.read(&mut data).unwrap();
                    socket.write_all(response.as_bytes()).unwrap();
                    String::from_utf8_lossy(&data[..n]).into_owned()
                })
                .collect()
        });
        (base, handle)
    }

    fn response(status: &str, headers: &str, body: &str) -> String {
        format!(
            "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n{headers}\r\n{body}",
            body.len()
        )
    }

    #[tokio::test]
    async fn follows_same_origin_and_preserves_headers() {
        let (base, server) = server(vec![
            response("301 Moved Permanently", "Location: /repos/new/name\r\n", ""),
            response(
                "200 OK",
                "",
                r#"{"full_name":"new/name","id":12345678901,"node_id":"n","stargazers_count":5}"#,
            ),
        ]);
        let client = GitHub::new(base, Some("secret"), Duration::from_secs(1), None).unwrap();
        let data = client
            .fetch("old/name", Duration::from_secs(2))
            .await
            .unwrap();
        assert_eq!(data.github_repo_id, 12345678901);
        assert_eq!(data.canonical_full_name, "new/name");
        let requests = server.join().unwrap();
        assert!(requests[0].starts_with("GET /repos/old/name "));
        for request in requests {
            assert!(
                request
                    .to_ascii_lowercase()
                    .contains("authorization: bearer secret")
            );
        }
    }

    #[tokio::test]
    async fn refuses_cross_origin_redirect() {
        let (base, server) = server(vec![response(
            "302 Found",
            "Location: http://127.0.0.1:1/leak\r\n",
            "",
        )]);
        let client = GitHub::new(base, Some("secret"), Duration::from_secs(1), None).unwrap();
        assert_eq!(
            client.fetch("o/r", Duration::from_secs(2)).await,
            Err(LookupFailure::Failed)
        );
        server.join().unwrap();
    }

    #[tokio::test]
    async fn stops_redirect_loops() {
        let redirects = (0..=MAX_REDIRECTS)
            .map(|_| response("302 Found", "Location: /again\r\n", ""))
            .collect();
        let (base, server) = server(redirects);
        let client = GitHub::new(base, None, Duration::from_secs(1), None).unwrap();
        assert_eq!(
            client.fetch("o/r", Duration::from_secs(2)).await,
            Err(LookupFailure::Failed)
        );
        assert_eq!(server.join().unwrap().len(), MAX_REDIRECTS + 1);
    }

    #[tokio::test]
    async fn classifies_status_and_invalid_payload() {
        for (status, body, expected) in [
            ("404 Not Found", "", LookupFailure::NotFound),
            ("403 Forbidden", "", LookupFailure::RateLimited),
            ("429 Too Many Requests", "", LookupFailure::RateLimited),
            ("500 Internal Server Error", "", LookupFailure::Failed),
            ("200 OK", "not json", LookupFailure::Failed),
        ] {
            let (base, server) = server(vec![response(status, "", body)]);
            let client = GitHub::new(base, None, Duration::from_secs(1), None).unwrap();
            assert_eq!(
                client.fetch("o/r", Duration::from_secs(2)).await,
                Err(expected)
            );
            server.join().unwrap();
        }
    }

    #[tokio::test]
    async fn rejects_oversized_body() {
        let (base, server) = server(vec![response("200 OK", "", &"x".repeat(MAX_BODY + 1))]);
        let client = GitHub::new(base, None, Duration::from_secs(1), None).unwrap();
        assert_eq!(
            client.fetch("o/r", Duration::from_secs(2)).await,
            Err(LookupFailure::Failed)
        );
        // The client may close the socket after reading only the headers.
        let _ = server.join();
    }
}
