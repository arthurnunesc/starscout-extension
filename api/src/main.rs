use std::{
    io::{BufRead, BufReader, Write},
    net::{IpAddr, SocketAddr, TcpStream},
    process::ExitCode,
    time::Duration,
};

use starscout_api::{config::Config, http::App};
use tokio::{
    net::TcpListener,
    signal::unix::{SignalKind, signal},
    sync::oneshot,
    time::{Instant, timeout_at},
};
use tracing_subscriber::{Layer, layer::SubscriberExt, util::SubscriberInitExt};

fn main() -> ExitCode {
    let result = match std::env::args().nth(1).as_deref() {
        Some("healthcheck") => probe("/health"),
        Some("readiness") => probe("/ready"),
        Some(_) => Err("Usage: starscout-api [healthcheck|readiness]".into()),
        None => Config::from_env().and_then(|cfg| {
            // Dependency diagnostics can include SQL or HTTP URLs. Log only
            // application events, which use templates and omit repo and IP.
            let filter = tracing_subscriber::filter::Targets::new()
                .with_target("starscout_api", cfg.log_level);
            tracing_subscriber::registry()
                .with(tracing_subscriber::fmt::layer().with_filter(filter))
                .init();
            let runtime = tokio::runtime::Builder::new_multi_thread()
                .enable_all()
                .build()
                .map_err(|_| "Tokio initialization failed")?;
            let result = runtime.block_on(run(cfg));
            // The async drain has its own budget. Do not then wait indefinitely
            // for a blocking DNS task or another runtime worker at process exit.
            runtime.shutdown_background();
            result.map_err(str::to_owned)
        }),
    };
    if let Err(message) = result {
        eprintln!("{message}");
        ExitCode::FAILURE
    } else {
        ExitCode::SUCCESS
    }
}

fn probe(path: &str) -> Result<(), String> {
    let port = std::env::var("STARSCOUT_PORT")
        .unwrap_or_else(|_| "8000".into())
        .parse()
        .map_err(|_| "Invalid STARSCOUT_PORT")?;
    let mut addr = SocketAddr::from(([127, 0, 0, 1], port));
    if let Ok(host) = std::env::var("STARSCOUT_HOST")
        && let Ok(ip) = host.parse::<IpAddr>()
        && !ip.is_unspecified()
    {
        addr.set_ip(ip);
    }
    let wait = Duration::from_secs(2);
    let fail = |_| "Probe failed";
    let mut socket = TcpStream::connect_timeout(&addr, wait).map_err(fail)?;
    socket.set_read_timeout(Some(wait)).map_err(fail)?;
    socket.set_write_timeout(Some(wait)).map_err(fail)?;
    write!(
        socket,
        "GET {path} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\n\r\n"
    )
    .map_err(fail)?;
    let mut line = String::new();
    BufReader::new(socket).read_line(&mut line).map_err(fail)?;
    if line.starts_with("HTTP/1.1 200 ") {
        Ok(())
    } else {
        Err("Probe failed".into())
    }
}

async fn run(cfg: Config) -> Result<(), &'static str> {
    let mut term = signal(SignalKind::terminate()).map_err(|_| "Cannot receive SIGTERM")?;
    let mut int = signal(SignalKind::interrupt()).map_err(|_| "Cannot receive SIGINT")?;
    let bind = (cfg.host, cfg.port);
    let drain = cfg.drain;
    let app = App::open(cfg).await?;
    let listener = TcpListener::bind(bind)
        .await
        .map_err(|_| "Cannot bind API listener")?;
    let maintenance = tokio::spawn({
        let app = app.clone();
        async move { app.maintenance().await }
    });
    let (stop, stopping) = oneshot::channel::<()>();
    let server = axum::serve(
        listener,
        app.router()
            .into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(async {
        let _ = stopping.await;
    })
    .into_future();
    tokio::pin!(server);
    tracing::info!("API started");
    tokio::select! {
        _ = term.recv() => {},
        _ = int.recv() => {},
        _ = &mut server => return Err("API listener stopped unexpectedly"),
    }
    let deadline = Instant::now() + drain;
    app.stop();
    let _ = stop.send(());
    maintenance.abort();
    let _ = maintenance.await;
    timeout_at(deadline, async {
        let _ = server.await;
        app.drain().await;
    })
    .await
    .map_err(|_| "Shutdown drain deadline expired")?;
    Ok(())
}
