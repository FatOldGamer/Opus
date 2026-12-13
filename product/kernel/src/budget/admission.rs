//! Single-class FIFO admission. Production and Loom supply different lock
//! primitives to this exact implementation. All local locks follow the gate.
use super::sync::{Arc, Condvar, Mutex, MutexGuard};

pub(super) fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    // As in Workspace, recover after poisoning. No user code runs under
    // these locks and an unwinding Slot must still return its reservation.
    m.lock().unwrap_or_else(std::sync::PoisonError::into_inner)
}

#[derive(Default)]
struct State {
    busy: usize,
    scheduled: usize,
    next: usize,
    serving: usize,
}

impl State {
    fn queued(&self) -> usize {
        self.next.wrapping_sub(self.serving)
    }
}

/// A process shares a gate across pools and direct kernel calls.
pub(super) struct Gate {
    limit: usize,
    state: Mutex<State>,
    wake: Condvar,
}

impl Gate {
    pub(super) fn new(limit: usize) -> Self {
        Self {
            limit,
            state: Mutex::new(State::default()),
            wake: Condvar::new(),
        }
    }

    #[cfg(test)]
    pub(super) fn counts(&self) -> (usize, usize, usize) {
        let s = lock(&self.state);
        (s.busy, s.scheduled, s.queued())
    }
}

#[derive(Clone)]
pub struct Budget {
    gate: Arc<Gate>,
    limit: usize,
    busy: Arc<Mutex<usize>>,
}

/// Moving this to a lane transfers the reservation. Dropping queued, failed
/// or cancelled tasks releases the capacity even before they begin executing.
pub struct Slot {
    pub(super) owner: Budget,
    pub(super) count: usize,
    scheduled: bool,
}

impl Drop for Slot {
    fn drop(&mut self) {
        if self.count == 0 {
            return;
        }
        let gate = &self.owner.gate;
        let mut state = lock(&gate.state);
        *lock(&self.owner.busy) -= self.count;
        state.busy -= self.count;
        if self.scheduled {
            state.scheduled -= self.count;
        }
        if state.queued() != 0 {
            gate.wake.notify_all();
        }
    }
}

#[derive(PartialEq)]
enum Request {
    Wave,
    Direct,
}

impl Budget {
    pub(super) fn on(gate: &Arc<Gate>, limit: usize) -> Self {
        Self {
            gate: gate.clone(),
            limit: limit.min(gate.limit),
            busy: Arc::new(Mutex::new(0)),
        }
    }

    pub fn limit(&self) -> usize {
        self.limit
    }

    #[cfg(test)]
    pub(super) fn local(&self) -> &Mutex<usize> {
        &self.busy
    }

    pub(super) fn wave(&self, n: usize) -> std::io::Result<Vec<Slot>> {
        self.acquire(n, Request::Wave)
    }

    pub(super) fn direct(&self) -> std::io::Result<Slot> {
        self.acquire(1, Request::Direct)?
            .pop()
            .ok_or_else(|| std::io::Error::other("scheduler.invalid_admission"))
    }

    fn acquire(&self, n: usize, request: Request) -> std::io::Result<Vec<Slot>> {
        if n == 0 || n > self.limit {
            return Err(std::io::Error::other("scheduler.invalid_admission"));
        }
        let gate = &self.gate;
        let mut state = lock(&gate.state);
        // Any unbound caller during a scheduled wave could be a joined child.
        // std::thread::spawn does not propagate the parent lane's TLS. A spare
        // process slot does not imply a spare slot in that parent's budget.
        // Check before taking a ticket so refusal can never leave a queue hole.
        if request == Request::Direct && state.scheduled != 0 {
            return Err(std::io::Error::from(std::io::ErrorKind::WouldBlock));
        }
        let ticket = state.next;
        state.next = state.next.wrapping_add(1);
        while ticket != state.serving
            || gate.limit - state.busy < n
            || self.limit - *lock(&self.busy) < n
        {
            state = gate
                .wake
                .wait(state)
                .unwrap_or_else(std::sync::PoisonError::into_inner);
        }
        state.serving = state.serving.wrapping_add(1);
        state.busy += n;
        if request == Request::Wave {
            state.scheduled += n;
        }
        *lock(&self.busy) += n;
        // The next ticket may fit already, including when its thread woke
        // before this ticket and therefore went back to sleep.
        if state.queued() != 0 {
            gate.wake.notify_all();
        }
        drop(state);
        Ok((0..n)
            .map(|_| Slot {
                owner: self.clone(),
                count: 1,
                scheduled: request == Request::Wave,
            })
            .collect())
    }

    pub(super) fn helpers(&self, maximum: usize) -> Slot {
        let mut state = lock(&self.gate.state);
        let mut local = lock(&self.busy);
        let count = if state.queued() == 0 {
            maximum
                .min(self.gate.limit - state.busy)
                .min(self.limit - *local)
        } else {
            0
        };
        *local += count;
        state.busy += count;
        Slot {
            owner: self.clone(),
            count,
            scheduled: false,
        }
    }
}
