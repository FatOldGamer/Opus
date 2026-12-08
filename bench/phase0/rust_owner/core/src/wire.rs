use crate::{Command, Handle, Status, Value};

pub const MAX_REQUEST: usize = 64;
pub const MAX_REPLY: usize = 128;

struct Reader<'a>(&'a [u8]);

impl<'a> Reader<'a> {
    fn read(&mut self, count: usize) -> Option<&'a [u8]> {
        let (field, rest) = self.0.split_at_checked(count)?;
        self.0 = rest;
        Some(field)
    }

    fn u32(&mut self) -> Option<u32> {
        Some(u32::from_le_bytes(self.read(4)?.try_into().ok()?))
    }

    fn handle(&mut self) -> Option<Handle> {
        Some(Handle { owner: self.u32()?, slot: self.u32()?, generation: self.u32()? })
    }

    fn dimensions(&mut self) -> Option<[u32; 3]> {
        let values = [self.u32()?, self.u32()?, self.u32()?];
        values.iter().all(|n| (1..=64).contains(n)).then_some(values)
    }

    fn label(&mut self) -> Option<&'a str> {
        let size = usize::try_from(self.u32()?).ok()?;
        if !(1..=32).contains(&size) {
            return None;
        }
        let label = std::str::from_utf8(self.read(size)?).ok()?;
        (!label.chars().any(char::is_control)).then_some(label)
    }
}

pub fn decode(bytes: &[u8]) -> Option<Command<'_>> {
    if bytes.len() > MAX_REQUEST {
        return None;
    }
    let mut input = Reader(bytes.strip_prefix(b"OPE2")?);
    let output = match *input.read(1)?.first()? {
        1 => Command::Create(input.label()?, input.dimensions()?),
        2 => Command::Read(input.handle()?),
        3 => Command::Release(input.handle()?),
        4 => Command::Begin(input.handle()?, input.dimensions()?),
        5 => Command::Build(input.handle()?),
        6 => Command::Publish(input.handle()?),
        7 => Command::Cancel(input.handle()?),
        8 => Command::ReleaseJob(input.handle()?),
        9 => Command::Stats,
        10 => Command::Clear,
        11 => Command::Ping,
        _ => return None,
    };
    input.0.is_empty().then_some(output)
}

pub fn encode(value: Result<Value<'_>, Status>, stats: &[u64; 4]) -> Vec<u8> {
    let result = match value {
        Ok(result) => result,
        Err(status) => return vec![status as u8],
    };
    let mut bytes = vec![Status::Ok as u8];
    match result {
        Value::Unit => {}
        Value::Handle(handle) => {
            for field in [handle.owner, handle.slot, handle.generation] {
                bytes.extend(field.to_le_bytes());
            }
        }
        Value::Read { label, revision, witness } => {
            bytes.extend(revision.to_le_bytes());
            bytes.extend((label.len() as u32).to_le_bytes());
            bytes.extend(label.as_bytes());
            for coordinate in witness.bounds {
                bytes.extend(coordinate.to_le_bytes());
            }
            bytes.extend(witness.volume.to_le_bytes());
            for count in witness.topology {
                bytes.extend(count.to_le_bytes());
            }
        }
        Value::Counts { models, jobs, ready } => {
            for count in [models, jobs, ready] {
                bytes.extend((count as u32).to_le_bytes());
            }
            for count in stats {
                bytes.extend(count.to_le_bytes());
            }
        }
    }
    bytes
}
