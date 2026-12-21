use std::{
    collections::HashMap,
    sync::{Arc, Mutex},
    time::Duration,
};

use tokio::{
    sync::{OwnedSemaphorePermit, Semaphore, watch},
    time::{Instant, timeout_at},
};
use tokio_util::{sync::CancellationToken, task::TaskTracker};

use crate::{
    config::Config,
    github::{GitHub, LookupFailure},
    repository::{Metadata, Repository},
};

type Lookup = Result<Metadata, LookupFailure>;
type Outcome = Result<Lookup, ()>;
pub const MARGIN: Duration = Duration::from_millis(250);

pub struct Refresh {
    upstream: Arc<Upstream>,
    registry: Arc<Registry>,
}

struct Upstream {
    config: Arc<Config>,
    db: Repository,
    github: GitHub,
    slots: Semaphore,
}

#[derive(Default)]
struct Registry {
    groups: Mutex<HashMap<String, Group>>,
    tasks: TaskTracker,
}

struct Group {
    callers: usize,
    cancel: CancellationToken,
    result: watch::Receiver<Option<Outcome>>,
}

struct Waiter<'a> {
    registry: &'a Registry,
    key: &'a str,
    identity: watch::Receiver<Option<Outcome>>,
}

impl Drop for Waiter<'_> {
    fn drop(&mut self) {
        let mut groups = self.registry.groups.lock().unwrap();
        if let Some(group) = groups.get_mut(self.key)
            && group.result.same_channel(&self.identity)
        {
            group.callers -= 1;
            if group.callers == 0 {
                group.cancel.cancel();
            }
        }
    }
}

struct Remove<'a>(&'a Registry, &'a str);

impl Drop for Remove<'_> {
    fn drop(&mut self) {
        self.0.groups.lock().unwrap().remove(self.1);
    }
}

impl Refresh {
    pub fn new(config: Arc<Config>, db: Repository, github: GitHub) -> Self {
        Self {
            upstream: Arc::new(Upstream {
                slots: Semaphore::new(config.github_inflight),
                config,
                db,
                github,
            }),
            registry: Arc::default(),
        }
    }

    pub async fn get(
        &self,
        key: &str,
        deadline: Instant,
        permit: &Arc<OwnedSemaphorePermit>,
    ) -> Outcome {
        let upstream = self.upstream.clone();
        self.registry
            .get(key, deadline, permit, move |key, end| async move {
                upstream.fetch(&key, end).await
            })
            .await
    }

    pub async fn drain(&self) {
        self.registry.tasks.close();
        self.registry.tasks.wait().await;
    }
}

impl Registry {
    async fn get<F>(
        self: &Arc<Self>,
        key: &str,
        deadline: Instant,
        permit: &Arc<OwnedSemaphorePermit>,
        fetch: impl FnOnce(String, Instant) -> F + Send + 'static,
    ) -> Outcome
    where
        F: Future<Output = Outcome> + Send + 'static,
    {
        let mut rx = {
            if Instant::now() >= deadline {
                return Err(());
            }
            let mut groups = self.groups.lock().unwrap();
            if let Some(group) = groups.get_mut(key) {
                if group.callers == 0 {
                    return Err(());
                }
                group.callers += 1;
                group.result.clone()
            } else {
                let owned_key = key.to_owned();
                let registry = self.clone();
                let shared_permit = permit.clone();
                let cancel = CancellationToken::new();
                let stop = cancel.clone();
                let (tx, rx) = watch::channel(None);
                groups.insert(
                    owned_key.clone(),
                    Group {
                        callers: 1,
                        cancel,
                        result: rx.clone(),
                    },
                );
                self.tasks.spawn(async move {
                    let _permit = shared_permit;
                    let _remove = Remove(&registry, &owned_key);
                    let end = deadline - MARGIN;
                    tokio::select! {
                        biased;
                        _ = stop.cancelled() => {}
                        outcome = timeout_at(end, fetch(owned_key.clone(), end)) => {
                            let outcome = if Instant::now() < end { outcome.unwrap_or(Err(())) } else { Err(()) };
                            tx.send_replace(Some(outcome));
                        }
                    }
                });
                rx
            }
        };
        let _waiter = Waiter {
            registry: self,
            key,
            identity: rx.clone(),
        };
        let outcome = timeout_at(deadline, rx.wait_for(Option::is_some))
            .await
            .map_err(|_| ())?
            .map_err(|_| ())?
            .clone()
            .ok_or(())?;
        if Instant::now() < deadline {
            outcome
        } else {
            Err(())
        }
    }
}

impl Upstream {
    async fn fetch(&self, key: &str, deadline: Instant) -> Outcome {
        if let Some(metadata) = self
            .db
            .cached(key, self.config.cache_ttl)
            .await
            .map_err(|_| ())?
        {
            tracing::debug!(cache = "refresh_hit", "metadata cache");
            return Ok(Ok(metadata));
        }
        let wait_until = (Instant::now() + self.config.github_wait).min(deadline);
        let permit = timeout_at(wait_until, self.slots.acquire())
            .await
            .map_err(|_| ())?
            .map_err(|_| ())?;
        let now = Instant::now();
        if now >= deadline {
            return Err(());
        }
        let usable = deadline
            .saturating_duration_since(now)
            .saturating_sub(self.config.acquire + self.config.statement)
            .min(self.config.github_timeout);
        if usable.is_zero() {
            return Ok(Err(LookupFailure::Failed));
        }
        let lookup_end = now + usable;
        let mut lookup = timeout_at(lookup_end, self.github.fetch(key, usable))
            .await
            .unwrap_or(Err(LookupFailure::Failed));
        if Instant::now() >= lookup_end {
            lookup = Err(LookupFailure::Failed);
        }
        tracing::debug!(
            elapsed_ms = now.elapsed().as_millis() as u64,
            success = lookup.is_ok(),
            active = self.config.github_inflight - self.slots.available_permits(),
            "upstream lookup"
        );
        drop(permit);
        if let Ok(metadata) = &lookup {
            self.db.save(key, metadata).await.map_err(|_| ())?;
        }
        Ok(lookup)
    }
}

#[cfg(test)]
mod tests {
    use std::{
        future::{pending, poll_fn},
        pin::Pin,
        task::Poll,
    };

    use super::*;
    use tokio::sync::oneshot;

    const KEY: &str = "Owner/cold";

    async fn register<F: Future>(mut future: Pin<&mut F>) {
        poll_fn(|cx| {
            assert!(future.as_mut().poll(cx).is_pending());
            Poll::Ready(())
        })
        .await;
    }

    fn permit(slots: &Arc<Semaphore>) -> Arc<OwnedSemaphorePermit> {
        Arc::new(slots.clone().try_acquire_owned().unwrap())
    }

    #[tokio::test(start_paused = true)]
    async fn cancelled_initiator_keeps_its_slot_and_shared_work_for_waiters() {
        let registry = Arc::new(Registry::default());
        let slots = Arc::new(Semaphore::new(2));
        let (finish, running) = oneshot::channel();
        let a = permit(&slots);
        let b = permit(&slots);
        let deadline = Instant::now() + Duration::from_secs(10);
        let mut first =
            Box::pin(registry.get(KEY, deadline, &a, |_, _| async { running.await.unwrap() }));
        register(first.as_mut()).await;
        let mut second = Box::pin(registry.get(KEY, deadline, &b, |_, _| async {
            panic!("duplicate fetch")
        }));
        register(second.as_mut()).await;
        drop(first);
        drop(a);
        assert_eq!(slots.available_permits(), 0);
        finish.send(Ok(Err(LookupFailure::Failed))).unwrap();
        assert_eq!(second.await, Ok(Err(LookupFailure::Failed)));
        registry.tasks.close();
        registry.tasks.wait().await;
        assert_eq!(slots.available_permits(), 1);
        drop(b);
        assert_eq!(slots.available_permits(), 2);
    }

    #[tokio::test(start_paused = true)]
    async fn early_admitted_waiter_can_expire_before_later_initiator() {
        let registry = Arc::new(Registry::default());
        let slots = Arc::new(Semaphore::new(2));
        let a = permit(&slots);
        let early = Instant::now() + Duration::from_secs(2);
        tokio::time::advance(Duration::from_secs(1)).await;
        let b = permit(&slots);
        let later = Instant::now() + Duration::from_secs(2);
        let (finish, running) = oneshot::channel();
        let mut initiator =
            Box::pin(registry.get(KEY, later, &b, |_, _| async { running.await.unwrap() }));
        register(initiator.as_mut()).await;
        assert_eq!(
            registry
                .get(KEY, early, &a, |_, _| async { panic!("duplicate fetch") })
                .await,
            Err(())
        );
        assert!(Instant::now() >= early && Instant::now() < later - MARGIN);
        finish.send(Ok(Err(LookupFailure::NotFound))).unwrap();
        assert_eq!(initiator.await, Ok(Err(LookupFailure::NotFound)));
        registry.tasks.close();
        registry.tasks.wait().await;
        // Task finished first; the initiating handler still owns its permit.
        drop(a);
        assert_eq!(slots.available_permits(), 1);
        drop(b);
        assert_eq!(slots.available_permits(), 2);
    }

    #[tokio::test(start_paused = true)]
    async fn cancelling_last_waiter_keeps_key_until_task_cleanup() {
        let registry = Arc::new(Registry::default());
        let slots = Arc::new(Semaphore::new(2));
        let a = permit(&slots);
        let b = permit(&slots);
        let deadline = Instant::now() + Duration::from_secs(10);
        let mut first = Box::pin(registry.get(KEY, deadline, &a, |_, _| pending()));
        register(first.as_mut()).await;
        drop(first);
        drop(a);
        assert_eq!(
            registry
                .get(KEY, deadline, &b, |_, _| async { panic!("overlap") })
                .await,
            Err(())
        );
        assert_eq!(slots.available_permits(), 0);
        registry.tasks.close();
        registry.tasks.wait().await;
        assert_eq!(slots.available_permits(), 1);
        assert_eq!(
            registry
                .get(KEY, deadline, &b, |_, _| async {
                    Ok(Err(LookupFailure::NotFound))
                })
                .await,
            Ok(Err(LookupFailure::NotFound))
        );
    }

    #[tokio::test(start_paused = true)]
    async fn refresh_deadline_is_not_extended_by_a_later_waiter() {
        let registry = Arc::new(Registry::default());
        let slots = Arc::new(Semaphore::new(2));
        let a = permit(&slots);
        let b = permit(&slots);
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut first = Box::pin(registry.get(KEY, deadline, &a, |_, _| pending()));
        register(first.as_mut()).await;
        let later = deadline + Duration::from_secs(10);
        let mut second = Box::pin(registry.get(KEY, later, &b, |_, _| async { panic!("overlap") }));
        register(second.as_mut()).await;
        assert_eq!(tokio::join!(first, second), (Err(()), Err(())));
        assert_eq!(Instant::now(), deadline - MARGIN);
    }
}
