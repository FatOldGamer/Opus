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
}

impl<S: Default + 'static> Pool<S> {
    pub fn new(workers: usize) -> io::Result<Self> {
        if workers == 0 {
            return Err(io::Error::other("scheduler.empty_pool"));
        }
        let mut pool = Self { lanes: Vec::new() };
        for i in 0..workers {
            let (sender, receiver) = mpsc::channel::<Task<S>>();
            let thread = thread::Builder::new()
                .name(format!("opus-worker-{i}"))
                .spawn(move || {
                    let mut local = S::default();
                    for task in receiver {
                        task(&mut local)
                    }
                })?;
            pool.lanes.push(Lane { sender, thread });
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
        let lanes = self
            .lanes
            .get(..active)
            .ok_or_else(|| io::Error::other("scheduler.over_budget"))?;
        let work = Arc::new(work);
        let mut replies = Vec::with_capacity(active);
        for (i, lane) in lanes.iter().enumerate() {
            let (tx, rx) = mpsc::channel();
            let work = Arc::clone(&work);
            lane.sender
                .send(Box::new(move |state| {
                    let result = catch_unwind(AssertUnwindSafe(|| work(i, state)));
                    let _ = tx.send(result);
                }))
                .map_err(|_| io::Error::other("scheduler.stopped"))?;
            replies.push(rx)
        }
        replies
            .into_iter()
            .map(|r| {
                r.recv()
                    .map_err(|_| io::Error::other("scheduler.stopped"))?
                    .map_err(|_| io::Error::other("scheduler.worker_panic"))
            })
            .collect()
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
        assert!(pool.run(5, |_, _| ()).is_err());
    }
}
