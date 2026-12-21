//! An accepted edit publishes one immutable snapshot under the same lock as request admission.
use std::collections::VecDeque;
use std::sync::{
    Arc, Mutex, MutexGuard,
    atomic::{AtomicBool, Ordering},
};

pub struct Version<P, V> {
    pub revision: u64,
    snapshot: Arc<Snapshot<P, V>>,
}
/// An immutable document and its evaluated state stay on their owning lane.
/// Restoring a version never needs to clone a kernel body or rerun a feature.
pub struct Snapshot<P, V> {
    pub parameters: P,
    pub value: V,
}
impl<P, V> std::ops::Deref for Version<P, V> {
    type Target = Snapshot<P, V>;
    fn deref(&self) -> &Self::Target {
        &self.snapshot
    }
}
impl<P, V> Version<P, V> {
    pub fn same_snapshot(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.snapshot, &other.snapshot)
    }
}
struct State<P, V> {
    current: Arc<Version<P, V>>,
    pending: Option<Arc<AtomicBool>>,
    undo: VecDeque<Arc<Snapshot<P, V>>>,
    redo: Vec<Arc<Snapshot<P, V>>>,
    capacity: usize,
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
    fn lock(&self) -> MutexGuard<'_, State<P, V>> {
        // Same policy as budget. Evaluation runs outside the lock and the
        // current revision is replaced as one immutable Arc, never field by field.
        self.0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }
    pub fn new(parameters: P, value: V) -> Self {
        Self::with_history(parameters, value, 32)
    }
    /// A zero capacity opts out of retaining snapshots for batch-only jobs.
    pub fn with_history(parameters: P, value: V, capacity: usize) -> Self {
        Self(Mutex::new(State {
            current: Arc::new(Version {
                revision: 0,
                snapshot: Arc::new(Snapshot { parameters, value }),
            }),
            pending: None,
            undo: VecDeque::new(),
            redo: Vec::new(),
            capacity,
        }))
    }
    pub fn current(&self) -> Arc<Version<P, V>> {
        Arc::clone(&self.lock().current)
    }
    pub fn undo(&self) -> Option<Arc<Version<P, V>>> {
        self.restore(false)
    }
    pub fn redo(&self) -> Option<Arc<Version<P, V>>> {
        self.restore(true)
    }
    fn restore(&self, redo: bool) -> Option<Arc<Version<P, V>>> {
        let mut state = self.lock();
        let revision = state.current.revision.checked_add(1)?;
        let snapshot = if redo {
            state.redo.pop()?
        } else {
            state.undo.pop_back()?
        };
        let old = Arc::clone(&state.current.snapshot);
        if redo {
            state.undo.push_back(old)
        } else {
            state.redo.push(old)
        }
        if let Some(token) = state.pending.take() {
            token.store(true, Ordering::Release);
        }
        // Even when returning to the same snapshot an obsolete request must
        // never see the same version identity (or revision number) twice.
        state.current = Arc::new(Version { revision, snapshot });
        Some(Arc::clone(&state.current))
    }
    pub fn begin(&self, parameters: P) -> Request<P, V> {
        let mut state = self.lock();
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
        let mut state = self.lock();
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
                let revision = r.base.revision.checked_add(1).expect("revision exhausted");
                let retired = std::mem::take(&mut state.redo);
                let mut evicted = None;
                if state.capacity != 0 {
                    if state.undo.len() == state.capacity {
                        evicted = state.undo.pop_front();
                    }
                    state.undo.push_back(Arc::clone(&r.base.snapshot));
                }
                state.current = Arc::new(Version {
                    revision,
                    snapshot: Arc::new(Snapshot {
                        parameters: r.parameters,
                        value,
                    }),
                });
                drop(state);
                // Releasing evicted graphs or worker handles can be expensive.
                drop((retired, evicted));
                Outcome::Committed
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn undo_redo_restore_snapshots_and_supersede_late_publication() {
        let w = Workspace::new("plate", 0);
        let original = w.current();
        assert!(w.undo().is_none() && w.redo().is_none());
        let repair = w.begin("chosen").evaluate(|_, _, _| Ok::<_, ()>(1));
        assert!(matches!(w.finish(repair), Outcome::Committed));
        let chosen = w.current();
        let request = w.begin("stale");
        let token = request.cancellation();
        let late = request.evaluate(|_, _, _| Ok::<_, ()>(2));
        let undo = w.undo().unwrap();
        assert!(token.load(Ordering::Acquire) && undo.same_snapshot(&original));
        assert_eq!(undo.revision, 2);
        // Rejected and cancelled requests must leave the redo branch intact.
        let reject = w.begin("bad").evaluate(|_, _, _| Err(()));
        assert!(matches!(w.finish(reject), Outcome::Rejected(())));
        let abort = w.begin("abort");
        abort.cancellation().store(true, Ordering::Release);
        assert!(matches!(
            w.finish(abort.evaluate(|_, _, _| Ok::<_, ()>(3))),
            Outcome::Cancelled
        ));
        let redo = w.redo().unwrap();
        assert!(redo.same_snapshot(&chosen));
        assert_eq!(redo.revision, 3);
        assert!(matches!(w.finish(late), Outcome::Superseded));
        assert!(Arc::ptr_eq(&redo, &w.current()));
        assert!(w.undo().is_some());
        assert!(matches!(
            w.finish(w.begin("fork").evaluate(|_, _, _| Ok::<_, ()>(4))),
            Outcome::Committed
        ));
        assert!(w.redo().is_none());
    }
    #[test]
    fn history_is_bounded_and_can_be_disabled() {
        for capacity in [0, 1, 3] {
            let w = Workspace::with_history(0, 0, capacity);
            for step in 1..=7 {
                assert!(matches!(
                    w.finish(w.begin(step).evaluate(|x, _, _| Ok::<_, ()>(*x))),
                    Outcome::Committed
                ));
            }
            for step in (7 - capacity..7).rev() {
                assert_eq!(w.undo().unwrap().value, step);
            }
            assert!(w.undo().is_none());
            for step in 8 - capacity..=7 {
                assert_eq!(w.redo().unwrap().value, step);
            }
            assert!(w.redo().is_none());
        }
    }
    #[test]
    fn poisoned_mutex_preserves_snapshot_and_allows_next_publication() {
        let w = Workspace::new(0, 0);
        let prior = w.current();
        let late = w.begin(1).evaluate(|p, _, _| Ok::<_, ()>(*p));
        let poisoned = std::panic::catch_unwind(|| {
            let _guard = w.0.lock().unwrap();
            panic!("injected panic while holding the publication mutex")
        });
        assert!(poisoned.is_err() && w.0.is_poisoned());
        assert!(Arc::ptr_eq(&w.current(), &prior));
        let next = w.begin(2).evaluate(|p, _, _| Ok::<_, ()>(*p));
        assert!(matches!(w.finish(late), Outcome::Superseded));
        assert!(matches!(w.finish(next), Outcome::Committed));
        assert_eq!((w.current().revision, w.current().value), (1, 2));
    }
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
