//! Admission shared by Rust pools and direct kernel calls in this process.
//! The process ceiling is the allocation from the host, not a per-pool allowance.
use std::cell::RefCell;
use std::sync::{Arc, Condvar, LazyLock, Mutex, MutexGuard};

pub static MAX_VALIDATION_THREADS: LazyLock<usize> =
    LazyLock::new(opus_occt_sys::part::max_validation_threads);
static LIMIT: LazyLock<usize> = LazyLock::new(|| {
    let hardware = std::thread::available_parallelism().map_or(1, usize::from);
    match std::env::var("OPUS_COMPUTE_SLOTS") {
        Err(std::env::VarError::NotPresent) => hardware,
        Ok(n) => n.parse::<usize>().unwrap_or(1).clamp(1, hardware),
        Err(_) => 1,
    }
});

struct State {
    busy: usize,
    waiting: usize,
}
static STATE: Mutex<State> = Mutex::new(State {
    busy: 0,
    waiting: 0,
});
static WAKE: Condvar = Condvar::new();
fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // As in Workspace, recover after poisoning. No user code runs under
    // these locks and an unwinding Slot must still return its reservation.
    m.lock().unwrap_or_else(std::sync::PoisonError::into_inner)
}

#[derive(Clone)]
pub struct Budget {
    limit: usize,
    // Always locked after STATE. No locks are held while user code runs.
    busy: Arc<Mutex<usize>>,
}
static DIRECT: LazyLock<Budget> = LazyLock::new(|| Budget::new(*LIMIT));
thread_local! {
    static LOCAL: RefCell<Option<Budget>> = const { RefCell::new(None) };
}

/// Owns the caller or a group of additional threads. Moving the caller to its
/// lane transfers the reservation, including if the queue subsequently closes.
pub struct Slot {
    owner: Budget,
    count: usize,
}
impl Drop for Slot {
    fn drop(&mut self) {
        if self.count == 0 {
            return;
        }
        let mut state = lock(&STATE);
        *lock(&self.owner.busy) -= self.count;
        state.busy -= self.count;
        if state.waiting != 0 {
            WAKE.notify_all();
        }
    }
}

impl Budget {
    pub fn new(limit: usize) -> Self {
        Self {
            limit: limit.min(*LIMIT),
            busy: Arc::new(Mutex::new(0)),
        }
    }

    pub fn limit(&self) -> usize {
        self.limit
    }

    /// Atomically account for all lanes in a wave before any can borrow helpers.
    pub fn admit(&self, n: usize) -> std::io::Result<Vec<Slot>> {
        if n == 0 || n > self.limit || LOCAL.with_borrow(Option::is_some) {
            return Err(std::io::Error::other("scheduler.invalid_admission"));
        }
        let mut state = lock(&STATE);
        state.waiting += 1;
        while *LIMIT - state.busy < n || self.limit - *lock(&self.busy) < n {
            state = WAKE
                .wait(state)
                .unwrap_or_else(std::sync::PoisonError::into_inner);
        }
        state.waiting -= 1;
        state.busy += n;
        *lock(&self.busy) += n;
        drop(state);
        Ok((0..n)
            .map(|_| Slot {
                owner: self.clone(),
                count: 1,
            })
            .collect())
    }

    fn helpers(&self) -> Slot {
        let mut state = lock(&STATE);
        let mut local = lock(&self.busy);
        let count = if state.waiting == 0 {
            (*MAX_VALIDATION_THREADS - 1)
                .min(*LIMIT - state.busy)
                .min(self.limit - *local)
        } else {
            0
        };
        *local += count;
        state.busy += count;
        Slot {
            owner: self.clone(),
            count,
        }
    }
}
impl Slot {
    pub fn run<T>(self, work: impl FnOnce() -> T) -> T {
        struct Reset;
        impl Drop for Reset {
            fn drop(&mut self) {
                LOCAL.set(None);
            }
        }
        LOCAL.with_borrow_mut(|v| {
            assert!(v.is_none());
            *v = Some(self.owner.clone());
        });
        let _reset = Reset;
        work()
    }
}

/// Outside a scheduler lane the caller still occupies one process slot.
pub(crate) fn caller() -> Option<Slot> {
    if LOCAL.with_borrow(Option::is_some) {
        return None;
    }
    DIRECT.admit(1).expect("one direct kernel caller").pop()
}

pub(crate) fn validation() -> (usize, Slot) {
    let lease = LOCAL.with_borrow(|owner| owner.as_ref().unwrap_or(&DIRECT).helpers());
    (1 + lease.count, lease)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Kernel, Occt, Operation, with_cancel};
    use std::sync::atomic::AtomicBool;

    #[test]
    fn shared_slots_are_conserved_even_on_unwind_and_cancellation() {
        let pool = Budget::new(8);
        let n = pool.limit();
        let poisoned = std::panic::catch_unwind(|| {
            let _guard = pool.busy.lock().unwrap();
            panic!("injected panic while holding the pool mutex")
        });
        assert!(poisoned.is_err() && pool.busy.is_poisoned());
        assert_eq!(
            *MAX_VALIDATION_THREADS,
            opus_occt_sys::part::max_validation_threads()
        );
        let mut batch = pool.admit(n).unwrap();
        batch.pop().unwrap().run(|| {
            let (total, _lease) = validation();
            assert_eq!(total, 1);
            assert_eq!(lock(&STATE).busy, n);
            assert!(pool.admit(1).is_err());
        });
        drop(batch);
        let other = Budget::new(*LIMIT);
        let occupied = if *LIMIT > 1 {
            other.admit(*LIMIT - 1).unwrap()
        } else {
            Vec::new()
        };
        pool.admit(1).unwrap().pop().unwrap().run(|| {
            assert_eq!(validation().0, 1);
            assert_eq!(lock(&STATE).busy, *LIMIT);
        });
        drop(occupied);
        for width in 1..=n {
            let b = Budget::new(width);
            b.admit(1).unwrap().pop().unwrap().run(|| {
                let (slots, _guard) = validation();
                assert_eq!(slots, width.min(*MAX_VALIDATION_THREADS));
                assert_eq!(lock(&STATE).busy, slots);
            });
        }
        let result = std::panic::catch_unwind(|| {
            pool.admit(1).unwrap().pop().unwrap().run(|| {
                let _guard = validation();
                panic!("injected validation failure")
            })
        });
        assert!(result.is_err());
        assert_eq!(lock(&STATE).busy, 0);
        let body = Occt
            .apply(
                None,
                &Operation::Extrude {
                    entities: Vec::new(),
                    profile: vec![[0., 0.], [8., 0.], [8., 5.], [0., 5.]],
                    height: 2.,
                },
            )
            .unwrap();
        let before = Occt.serialize(&body).unwrap();
        let cancelled = AtomicBool::new(true);
        pool.admit(1).unwrap().pop().unwrap().run(|| {
            assert!(with_cancel(&cancelled, || Occt.measure(&body)).is_err());
            assert_eq!(lock(&STATE).busy, 1);
            assert_eq!(validation().0, n.min(*MAX_VALIDATION_THREADS));
        });
        assert!(Occt.measure(&body).unwrap().valid);
        assert_eq!(before, Occt.serialize(&body).unwrap());
        assert_eq!(lock(&STATE).busy, 0);
        assert_eq!(*lock(&pool.busy), 0);
    }
}
