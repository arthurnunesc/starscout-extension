use std::{
    net::IpAddr,
    sync::{Barrier, Mutex},
    thread,
};

use starscout_api::{
    config::Config,
    rate_limit::{Decision, Limiter},
};
use tokio::time::Instant;

#[test]
fn eight_concurrent_clients_can_share_one_bucket_without_resetting_it() {
    let limiter = Mutex::new(Limiter::default());
    let gate = Barrier::new(8);
    let now = Instant::now();
    let accepted = thread::scope(|s| {
        let workers = (0..8)
            .map(|_| {
                s.spawn(|| {
                    let ip = IpAddr::from([192, 0, 2, 1]);
                    gate.wait();
                    matches!(
                        limiter.lock().unwrap().check(ip, now, 3, 1),
                        Decision::Allow
                    )
                })
            })
            .collect::<Vec<_>>();
        workers
            .into_iter()
            .map(|w| usize::from(w.join().unwrap()))
            .sum::<usize>()
    });
    assert_eq!(accepted, 3);
}

#[test]
fn unsafe_proxy_resource_and_scrape_config_fail_closed() {
    for (setting, value) in [
        ("STARSCOUT_TRUSTED_PROXIES", "0.0.0.0/0"),
        ("STARSCOUT_TRUSTED_PROXIES", "*"),
        ("STARSCOUT_DB_POOL_MAX", "0"),
        ("STARSCOUT_INTEGRITY_DEADLINE_MS", "250"),
        ("STARSCOUT_RATE_LIMITER_CAPACITY", "0"),
        ("STARSCOUT_METRICS_SCRAPE_TOKEN", "change-me"),
        (
            "STARSCOUT_METRICS_SCRAPE_TOKEN",
            "synthetic scrape token with spaces 0123456789",
        ),
    ] {
        assert!(
            Config::load(|key| {
                if key == "STARSCOUT_DATABASE_URL" {
                    Some("fixture".into())
                } else {
                    (key == setting).then(|| value.into())
                }
            })
            .is_err(),
            "{setting}={value}"
        );
    }
}
