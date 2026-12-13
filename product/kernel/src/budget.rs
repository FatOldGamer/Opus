//! Admission shared by Rust pools and direct kernel calls in this process.
//! The process ceiling is the allocation from the host, not a per-pool allowance.
use std::cell::RefCell;
use std::sync::{self, Arc, LazyLock};

mod admission;
use admission::Gate;
pub use admission::{Budget, Slot};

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

static HOST: LazyLock<Arc<Gate>> = LazyLock::new(|| Arc::new(Gate::new(*LIMIT)));
static DIRECT: LazyLock<Budget> = LazyLock::new(|| Budget::new(*LIMIT));
thread_local! {
    static LOCAL: RefCell<Option<Budget>> = const { RefCell::new(None) };
}

impl Budget {
    pub fn new(limit: usize) -> Self {
        Self::on(&HOST, limit)
    }

    /// The coordinator reserves a whole wave before dispatch. A lane must
    /// return work to that coordinator instead of waiting for another wave.
    pub fn admit(&self, n: usize) -> std::io::Result<Vec<Slot>> {
        if LOCAL.with_borrow(Option::is_some) {
            return Err(std::io::Error::other("scheduler.invalid_admission"));
        }
        self.wave(n)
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

/// An external thread does not inherit Rust TLS. Reject ambiguous entry
/// during a wave rather than waiting on a slot that its parent could hold.
pub(crate) fn caller() -> Result<Option<Slot>, crate::KernelError> {
    if LOCAL.with_borrow(Option::is_some) {
        return Ok(None);
    }
    DIRECT
        .direct()
        .map(Some)
        .map_err(|_| crate::KernelError::BudgetBusy)
}

pub(crate) fn validation() -> (usize, Slot) {
    let lease = LOCAL.with_borrow(|owner| {
        owner
            .as_ref()
            .unwrap_or(&DIRECT)
            .helpers(*MAX_VALIDATION_THREADS - 1)
    });
    (1 + lease.count, lease)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Kernel, Occt, Operation, with_cancel};
    use admission::lock;
    use std::sync::atomic::AtomicBool;

    #[test]
    fn shared_slots_are_conserved_even_on_unwind_and_cancellation() {
        let pool = Budget::new(8);
        let n = pool.limit();
        let poisoned = std::panic::catch_unwind(|| {
            let _guard = pool.local().lock().unwrap();
            panic!("injected panic while holding the pool mutex")
        });
        assert!(poisoned.is_err() && pool.local().is_poisoned());
        assert_eq!(
            *MAX_VALIDATION_THREADS,
            opus_occt_sys::part::max_validation_threads()
        );
        let mut batch = pool.admit(n).unwrap();
        batch.pop().unwrap().run(|| {
            let (total, _lease) = validation();
            assert_eq!(total, 1);
            assert_eq!(HOST.counts().0, n);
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
            assert_eq!(HOST.counts().0, *LIMIT);
        });
        drop(occupied);
        for width in 1..=n {
            let b = Budget::new(width);
            b.admit(1).unwrap().pop().unwrap().run(|| {
                let (slots, _guard) = validation();
                assert_eq!(slots, width.min(*MAX_VALIDATION_THREADS));
                assert_eq!(HOST.counts().0, slots);
            });
        }
        let result = std::panic::catch_unwind(|| {
            pool.admit(1).unwrap().pop().unwrap().run(|| {
                let _guard = validation();
                panic!("injected validation failure")
            })
        });
        assert!(result.is_err());
        assert_eq!(HOST.counts().0, 0);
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
            assert_eq!(HOST.counts().0, 1);
            assert_eq!(validation().0, n.min(*MAX_VALIDATION_THREADS));
        });
        assert!(Occt.measure(&body).unwrap().valid);
        assert_eq!(before, Occt.serialize(&body).unwrap());
        assert_eq!(HOST.counts().0, 0);
        assert_eq!(*lock(pool.local()), 0);
    }

    #[test]
    fn later_small_wave_and_helpers_do_not_overtake_a_wide_wave() {
        use std::{
            sync::mpsc,
            thread,
            time::{Duration, Instant},
        };

        // An isolated two-slot model also runs on a one-core CI host.
        let gate = Arc::new(Gate::new(2));
        let pool = Budget::on(&gate, 2);
        let held = pool.admit(1).unwrap();
        let (send, receive) = mpsc::channel();
        let start = |n| {
            let tx = send.clone();
            let other = Budget::on(&gate, 2);
            thread::spawn(move || tx.send((n, other.admit(n).unwrap())).unwrap())
        };
        let wait_queued = |n| {
            let deadline = Instant::now() + Duration::from_secs(10);
            while gate.counts().2 != n {
                assert!(
                    receive.try_recv().is_err(),
                    "a later request overtook the head"
                );
                assert!(Instant::now() < deadline, "admission watchdog");
                thread::yield_now();
            }
        };
        let wide = start(2);
        wait_queued(1);
        assert_eq!(pool.helpers(1).count, 0);
        let small = start(1);
        wait_queued(2);
        assert_eq!(gate.counts(), (1, 1, 2));
        drop(held);
        let (first, slots) = receive.recv_timeout(Duration::from_secs(10)).unwrap();
        assert_eq!(first, 2);
        assert_eq!(gate.counts(), (2, 2, 1));
        drop(slots);
        let (last, slots) = receive.recv_timeout(Duration::from_secs(10)).unwrap();
        assert_eq!(last, 1);
        drop(slots);
        wide.join().unwrap();
        small.join().unwrap();
        assert_eq!(gate.counts(), (0, 0, 0));
    }
}
