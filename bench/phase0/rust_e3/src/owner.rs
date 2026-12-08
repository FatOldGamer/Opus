#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Ticket {
    pub slot: usize,
    pub generation: u64,
}

struct Slot<T> {
    next: u64,
    pending: Option<Ticket>,
    current: Option<(Ticket, T)>,
}

pub struct Owner<T> {
    slots: Vec<Slot<T>>,
}

impl<T> Owner<T> {
    pub fn new(count: usize) -> Self {
        Self { slots: (0..count).map(|_| Slot { next: 0, pending: None, current: None }).collect() }
    }

    pub fn begin(&mut self, slot: usize) -> Ticket {
        let state = &mut self.slots[slot];
        state.next = state.next.checked_add(1).expect("Owner generation overflow");
        let ticket = Ticket { slot, generation: state.next };
        state.pending = Some(ticket);
        ticket
    }

    pub fn cancel(&mut self, ticket: Ticket) -> bool {
        let Some(slot) = self.slots.get_mut(ticket.slot) else { return false };
        if slot.pending != Some(ticket) { return false; }
        slot.pending = None;
        true
    }

    pub fn publish(&mut self, ticket: Ticket, body: T) -> bool {
        if !self.cancel(ticket) { return false; }
        self.slots[ticket.slot].current = Some((ticket, body));
        true
    }

    pub fn current(&self, slot: usize) -> Option<(Ticket, &T)> {
        self.slots.get(slot)?.current.as_ref().map(|(ticket, result)| (*ticket, result))
    }

    pub fn live(&self) -> u64 {
        self.slots.iter().filter(|slot| slot.current.is_some()).count() as u64
    }
}
