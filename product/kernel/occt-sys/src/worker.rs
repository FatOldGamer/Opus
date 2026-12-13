//! Thread-bound lease on a single native allocator handle.
use crate::Error;
use std::marker::PhantomData;
use std::rc::Rc;

#[repr(C)]
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct WorkerStats {
    pub created: u64,
    pub released: u64,
    pub destroyed: u64,
    pub current_id: u64,
}

unsafe extern "C" {
    fn opus_worker_enter() -> i32;
    fn opus_worker_leave();
    fn opus_worker_stats(out: *mut WorkerStats) -> i32;
}

pub struct Worker {
    active: bool,
    _thread: PhantomData<Rc<()>>,
}

impl Worker {
    pub fn enter() -> Result<Self, Error> {
        // SAFETY: the C function rejects a second lease on the same thread.
        let active = match unsafe { opus_worker_enter() } {
            0 => true,
            1 => false, // Stock TKernel uses its original singleton.
            3 => return Err(Error::AllocationFailure),
            _ => return Err(Error::KernelFailure),
        };
        Ok(Self {
            active,
            _thread: PhantomData,
        })
    }

    pub fn stats() -> Option<WorkerStats> {
        let mut stats = WorkerStats::default();
        // SAFETY: native code writes a single repr(C) value synchronously.
        (unsafe { opus_worker_stats(&mut stats) } == 0).then_some(stats)
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        if self.active {
            // SAFETY: the lease cannot be cloned, sent or shared across threads.
            unsafe { opus_worker_leave() }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stock_or_exclusive_lease_and_unwind() {
        let before = Worker::stats();
        let lease = Worker::enter().unwrap();
        if let Some(stats) = before {
            assert_eq!(stats.current_id, 0);
            let id = Worker::stats().unwrap().current_id;
            assert_ne!(id, 0);
            assert!(Worker::enter().is_err());
            assert_eq!(Worker::stats().unwrap().current_id, id);
            drop(lease);
            assert_eq!(Worker::stats().unwrap().current_id, 0);
            let unwind = std::panic::catch_unwind(|| {
                let _guard = Worker::enter().unwrap();
                assert_ne!(Worker::stats().unwrap().current_id, id);
                panic!("worker interruption")
            });
            assert!(unwind.is_err());
            assert_eq!(Worker::stats().unwrap().current_id, 0);
        } else {
            assert!(!lease.active);
            assert!(Worker::stats().is_none());
        }
    }
}
