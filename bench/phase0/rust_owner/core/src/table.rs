use crate::{Handle, Status};

const MAX_SLOTS: usize = 256;

struct Entry<T> {
    generation: u32,
    value: Option<T>,
}

pub struct Table<T> {
    owner: u32,
    tag: u32,
    slots: Vec<Entry<T>>,
    idle: Vec<u32>,
}

impl<T> Table<T> {
    pub fn new(owner: u32, tag: u32) -> Self {
        Self { owner, tag, slots: Vec::new(), idle: Vec::new() }
    }

    pub fn insert(&mut self, value: T) -> Result<Handle, Status> {
        let slot = if let Some(index) = self.idle.pop() {
            index
        } else {
            if self.slots.len() == MAX_SLOTS {
                return Err(Status::Capacity);
            }
            let index = u32::try_from(self.slots.len()).map_err(|_| Status::Capacity)?;
            self.slots.push(Entry { generation: 1, value: None });
            index
        };
        let entry = self.slots.get_mut(slot as usize).ok_or(Status::KernelFault)?;
        entry.value = Some(value);
        Ok(Handle { owner: self.owner, slot: slot | self.tag, generation: entry.generation })
    }

    fn index(&self, handle: Handle) -> Result<usize, Status> {
        if handle.owner != self.owner || handle.slot & (1 << 31) != self.tag {
            return Err(Status::StaleHandle);
        }
        let index = (handle.slot & !(1 << 31)) as usize;
        let entry = self.slots.get(index).ok_or(Status::StaleHandle)?;
        if entry.generation != handle.generation || entry.value.is_none() {
            return Err(Status::StaleHandle);
        }
        Ok(index)
    }

    pub fn get(&self, handle: Handle) -> Result<&T, Status> {
        let index = self.index(handle)?;
        self.slots[index].value.as_ref().ok_or(Status::StaleHandle)
    }

    pub fn get_mut(&mut self, handle: Handle) -> Result<&mut T, Status> {
        let index = self.index(handle)?;
        self.slots[index].value.as_mut().ok_or(Status::StaleHandle)
    }

    pub fn remove(&mut self, handle: Handle) -> Result<T, Status> {
        let index = self.index(handle)?;
        let value = self.slots[index].value.take().ok_or(Status::StaleHandle)?;
        self.retire(index);
        Ok(value)
    }

    fn retire(&mut self, index: usize) {
        let entry = &mut self.slots[index];
        if let Some(next) = entry.generation.checked_add(1) {
            entry.generation = next;
            self.idle.push(index as u32);
        }
    }

    pub fn clear(&mut self) {
        for index in 0..self.slots.len() {
            if self.slots[index].value.take().is_some() {
                self.retire(index);
            }
        }
    }

    pub fn values(&self) -> impl Iterator<Item = &T> {
        self.slots.iter().filter_map(|entry| entry.value.as_ref())
    }

    pub fn count(&self) -> usize {
        self.values().count()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saturated_generation_retires_slot() {
        let mut table = Table::new(1, 0);
        let original = table.insert(10).unwrap();
        table.slots[0].generation = u32::MAX;
        let last = Handle { generation: u32::MAX, ..original };
        assert_eq!(table.remove(last), Ok(10));
        let next = table.insert(20).unwrap();
        assert_ne!(last.slot, next.slot);
        assert_eq!(table.get(last), Err(Status::StaleHandle));
    }
}
