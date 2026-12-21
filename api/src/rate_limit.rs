use std::{
    collections::{HashMap, VecDeque},
    net::IpAddr,
    time::Duration,
};

use axum::http::HeaderMap;
use ipnet::IpNet;
use tokio::time::Instant;

const WINDOW: Duration = Duration::from_secs(60);

pub enum Decision {
    Allow,
    Limited(u64),
    Full,
}

#[derive(Default)]
pub struct Limiter {
    buckets: HashMap<IpAddr, (Instant, i64)>,
    expiry: VecDeque<(Instant, IpAddr)>,
}

impl Limiter {
    pub fn prune(&mut self, now: Instant) -> usize {
        while self.expiry.front().is_some_and(|(end, _)| *end <= now) {
            let (_, key) = self.expiry.pop_front().unwrap();
            self.buckets.remove(&key);
        }
        self.buckets.len()
    }

    pub fn check(&mut self, key: IpAddr, now: Instant, rate: i64, capacity: usize) -> Decision {
        if rate <= 0 {
            return Decision::Allow;
        }
        self.prune(now);
        if let Some((end, count)) = self.buckets.get_mut(&key) {
            if *count >= rate {
                return Decision::Limited((*end - now).as_secs().max(1));
            }
            *count += 1;
        } else if self.buckets.len() >= capacity {
            return Decision::Full;
        } else {
            let end = now + WINDOW;
            self.buckets.insert(key, (end, 1));
            self.expiry.push_back((end, key));
        }
        Decision::Allow
    }
}

fn trusted(ip: IpAddr, peers: &[IpNet]) -> bool {
    peers.iter().any(|net| net.contains(&ip))
}

pub fn client_ip(peer: IpAddr, headers: &HeaderMap, peers: &[IpNet]) -> IpAddr {
    let peer = peer.to_canonical();
    if !trusted(peer, peers) {
        return peer;
    }
    let chain = headers
        .get_all("x-forwarded-for")
        .iter()
        .map(|value| value.to_str().ok())
        .collect::<Option<Vec<_>>>();
    if let Some(chain) = chain {
        for ip in chain.iter().rev().flat_map(|value| value.rsplit(',')) {
            let Ok(ip) = ip.trim().parse::<IpAddr>() else {
                return peer;
            };
            let ip = ip.to_canonical();
            if !trusted(ip, peers) {
                return ip;
            }
        }
    }
    peer
}

pub fn https(peer: IpAddr, headers: &HeaderMap, peers: &[IpNet]) -> bool {
    trusted(peer.to_canonical(), peers)
        && headers
            .get("x-forwarded-proto")
            .is_some_and(|value| value == "https")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn expiry_saturation_and_retry() {
        let mut limiter = Limiter::default();
        let a = "192.0.2.1".parse().unwrap();
        let b = "192.0.2.2".parse().unwrap();
        let now = Instant::now();
        assert!(matches!(limiter.check(a, now, 2, 1), Decision::Allow));
        assert!(matches!(limiter.check(b, now, 2, 1), Decision::Full));
        assert!(matches!(limiter.check(a, now, 2, 1), Decision::Allow));
        assert!(matches!(limiter.check(a, now, 2, 1), Decision::Limited(60)));
        assert!(matches!(
            limiter.check(a, now + WINDOW - Duration::from_millis(1), 2, 1),
            Decision::Limited(1)
        ));
        assert!(matches!(
            limiter.check(b, now + WINDOW, 2, 1),
            Decision::Allow
        ));
        assert_eq!(limiter.prune(now + WINDOW * 2), 0);
        assert!(matches!(limiter.check(a, now, -1, 1), Decision::Allow));
    }

    #[test]
    fn untrusted_peer_and_rightmost_untrusted_hop() {
        let mut headers = HeaderMap::new();
        headers.append("x-forwarded-for", "192.0.2.99, 192.0.2.42".parse().unwrap());
        headers.append("x-forwarded-for", "10.0.0.2".parse().unwrap());
        let peers = ["10.0.0.0/24".parse().unwrap()];
        let peer = "10.0.0.1".parse().unwrap();
        assert_eq!(client_ip(peer, &headers, &[]), peer);
        assert_eq!(
            client_ip(peer, &headers, &peers),
            "192.0.2.42".parse::<IpAddr>().unwrap()
        );
        headers.append("x-forwarded-for", "garbage".parse().unwrap());
        assert_eq!(client_ip(peer, &headers, &peers), peer);
    }
}
