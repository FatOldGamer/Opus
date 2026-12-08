//! An accepted edit publishes one immutable snapshot under the same lock as request admission.
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};

pub struct Version<P, V> {
    pub revision: u64,
    pub parameters: P,
    pub value: V,
}
struct State<P, V> {
    current: Arc<Version<P, V>>,
    pending: Option<Arc<AtomicBool>>,
}
pub struct Workspace<P, V>(Mutex<State<P, V>>);
pub struct Request<P, V> {
    parameters: P,
    base: Arc<Version<P, V>>,
    token: Arc<AtomicBool>,
}
pub struct Completion<P, V, E> {
    request: Request<P, V>,
    value: Result<V, E>,
}
pub enum Outcome<E> {
    Committed,
    Cancelled,
    Superseded,
    Rejected(E),
}

impl<P, V> Request<P, V> {
    pub fn cancellation(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.token)
    }
    pub fn evaluate<E>(
        self,
        work: impl FnOnce(&P, &Version<P, V>, &AtomicBool) -> Result<V, E>,
    ) -> Completion<P, V, E> {
        let value = work(&self.parameters, &self.base, &self.token);
        Completion {
            request: self,
            value,
        }
    }
}
impl<P, V> Workspace<P, V> {
    pub fn new(parameters: P, value: V) -> Self {
        Self(Mutex::new(State {
            current: Arc::new(Version {
                revision: 0,
                parameters,
                value,
            }),
            pending: None,
        }))
    }
    pub fn current(&self) -> Arc<Version<P, V>> {
        Arc::clone(&self.0.lock().unwrap().current)
    }
    pub fn begin(&self, parameters: P) -> Request<P, V> {
        let mut state = self.0.lock().unwrap();
        let token = Arc::new(AtomicBool::new(false));
        if let Some(old) = state.pending.replace(Arc::clone(&token)) {
            old.store(true, Ordering::Release)
        }
        Request {
            parameters,
            base: Arc::clone(&state.current),
            token,
        }
    }
    pub fn finish<E>(&self, c: Completion<P, V, E>) -> Outcome<E> {
        let mut state = self.0.lock().unwrap();
        let r = c.request;
        if !state
            .pending
            .as_ref()
            .is_some_and(|p| Arc::ptr_eq(p, &r.token))
            || !Arc::ptr_eq(&state.current, &r.base)
        {
            return Outcome::Superseded;
        }
        state.pending = None;
        if r.token.load(Ordering::Acquire) {
            return Outcome::Cancelled;
        }
        match c.value {
            Err(e) => Outcome::Rejected(e),
            Ok(value) => {
                state.current = Arc::new(Version {
                    revision: r.base.revision.checked_add(1).expect("revision exhausted"),
                    parameters: r.parameters,
                    value,
                });
                Outcome::Committed
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn late_worker_cannot_replace_a_newer_publication() {
        let w = Workspace::new(0, 0);
        let old = w.begin(1);
        let ready = std::sync::Barrier::new(2);
        let release = std::sync::Barrier::new(2);
        std::thread::scope(|s| {
            let worker = s.spawn(|| {
                let c = old.evaluate(|p, _, _| Ok::<_, ()>(*p));
                ready.wait();
                release.wait();
                w.finish(c)
            });
            ready.wait();
            let c = w.begin(2).evaluate(|p, _, _| Ok::<_, ()>(*p));
            assert!(matches!(w.finish(c), Outcome::Committed));
            release.wait();
            assert!(matches!(worker.join().unwrap(), Outcome::Superseded));
        });
        assert_eq!((w.current().revision, w.current().value), (1, 2));
    }
}
