#![forbid(unsafe_code)]
//! Persistent worker lanes for independent graph roots. Worker-local state can own
//! thread-affine geometry and need not implement Send. Only messages cross a lane.
use std::io;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::{Arc, mpsc};
use std::thread::{self, JoinHandle};

type Task<S> = Box<dyn FnOnce(&mut S) + Send>;
struct Lane<S> {
    sender: mpsc::Sender<Task<S>>,
    thread: JoinHandle<()>,
}
pub struct Pool<S> {
    lanes: Vec<Lane<S>>,
    budget: opus_kernel::budget::Budget,
}

impl<S: Default + 'static> Pool<S> {
    pub fn new(workers: usize) -> io::Result<Self> {
        if workers == 0 {
            return Err(io::Error::other("scheduler.empty_pool"));
        }
        let mut pool = Self {
            lanes: Vec::new(),
            budget: opus_kernel::budget::Budget::new(workers),
        };
        let mut startup = Vec::with_capacity(workers);
        for i in 0..workers {
            let (sender, receiver) = mpsc::channel::<Task<S>>();
            let (ready, status) = mpsc::channel();
            let thread = thread::Builder::new()
                .name(format!("opus-worker-{i}"))
                .spawn(move || {
                    // The lease outlives S, including unwinding and partial startup.
                    let _context = match opus_kernel::WorkerContext::enter() {
                        Ok(context) => context,
                        Err(error) => {
                            let _ = ready.send(Err(io::Error::other(error)));
                            return;
                        }
                    };
                    let mut local = S::default();
                    if ready.send(Ok(())).is_err() {
                        return;
                    }
                    for task in receiver {
                        task(&mut local)
                    }
                })?;
            pool.lanes.push(Lane { sender, thread });
            startup.push(status);
        }
        for status in startup {
            status
                .recv()
                .map_err(|_| io::Error::other("scheduler.worker_init"))??;
        }
        Ok(pool)
    }
    pub fn workers(&self) -> usize {
        self.lanes.len()
    }
    /// Run one task on each participating lane; return results in lane order.
    /// A failed lane signals its caller and does not strand a pending receiver.
    pub fn run<R: Send + 'static>(
        &self,
        active: usize,
        work: impl Fn(usize, &mut S) -> R + Send + Sync + 'static,
    ) -> io::Result<Vec<R>> {
        if active > self.workers() {
            return Err(io::Error::other("scheduler.over_budget"));
        }
        self.run_on(&(0..active).collect::<Vec<_>>(), work)
    }
    /// Sparse waves reserve only occupied lanes, even if state resides on
    /// a high-numbered worker. Sorted unique indices also fix result order.
    pub fn run_on<R: Send + 'static>(
        &self,
        lanes: &[usize],
        work: impl Fn(usize, &mut S) -> R + Send + Sync + 'static,
    ) -> io::Result<Vec<R>> {
        if lanes.last().is_some_and(|&i| i >= self.workers())
            || lanes.windows(2).any(|p| p[0] >= p[1])
        {
            return Err(io::Error::other("scheduler.invalid_lanes"));
        }
        let work = Arc::new(work);
        let mut results = Vec::with_capacity(lanes.len());
        for wave in lanes.chunks(self.budget.limit()) {
            let slots = self.budget.admit(wave.len())?;
            let mut replies = Vec::with_capacity(wave.len());
            for (&i, slot) in wave.iter().zip(slots) {
                let lane = &self.lanes[i];
                let (tx, rx) = mpsc::channel();
                let work = Arc::clone(&work);
                lane.sender
                    .send(Box::new(move |state| {
                        let result = catch_unwind(AssertUnwindSafe(|| slot.run(|| work(i, state))));
                        let _ = tx.send(result);
                    }))
                    .map_err(|_| io::Error::other("scheduler.stopped"))?;
                replies.push(rx)
            }
            // A panic on one lane must not leave the rest of the wave running
            // after the caller has been told that the batch is finished.
            let mut failure = None;
            for reply in replies {
                match reply.recv() {
                    Ok(Ok(value)) => results.push(value),
                    Ok(Err(_)) => failure = Some(io::Error::other("scheduler.worker_panic")),
                    Err(_) => failure = Some(io::Error::other("scheduler.stopped")),
                }
            }
            if let Some(err) = failure {
                return Err(err);
            }
        }
        Ok(results)
    }
}
impl<S> Drop for Pool<S> {
    fn drop(&mut self) {
        for lane in self.lanes.drain(..) {
            drop(lane.sender);
            let _ = lane.thread.join();
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn state_stays_on_its_worker_and_results_remain_ordered() {
        let pool = Pool::<std::rc::Rc<usize>>::new(4).unwrap();
        pool.run(4, |lane, v| *std::rc::Rc::make_mut(v) = lane + 1)
            .unwrap();
        assert_eq!(pool.run(4, |_, v| **v).unwrap(), [1, 2, 3, 4]);
        assert_eq!(pool.run_on(&[1, 3], |_, v| **v).unwrap(), [2, 4]);
        assert!(pool.run_on(&[3, 3], |_, _| ()).is_err());
        assert!(pool.run_on(&[4], |_, _| ()).is_err());
        assert!(pool.run(5, |_, _| ()).is_err());
    }
}
