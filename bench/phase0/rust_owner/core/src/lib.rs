#![forbid(unsafe_code)]

mod table;
pub mod wire;

use table::Table;

#[repr(u8)]
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Status {
    Ok = 0,
    InvalidWire = 1,
    StaleHandle = 2,
    ClosedJob = 3,
    StaleResult = 4,
    NotReady = 5,
    KernelFault = 6,
    Capacity = 7,
    Panic = 8,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub struct Handle {
    pub owner: u32,
    pub slot: u32,
    pub generation: u32,
}

pub struct Witness {
    pub bounds: [f64; 6],
    pub volume: f64,
    pub topology: [u32; 3],
}

pub trait Kernel {
    type Body;

    fn create(&mut self, dimensions: [u32; 3]) -> Result<Self::Body, Status>;
    fn witness(&mut self, shape: &Self::Body) -> Result<Witness, Status>;
}

pub enum Command<'a> {
    Create(&'a str, [u32; 3]),
    Read(Handle),
    Release(Handle),
    Begin(Handle, [u32; 3]),
    Build(Handle),
    Publish(Handle),
    Cancel(Handle),
    ReleaseJob(Handle),
    Stats,
    Clear,
    Ping,
}

pub enum Value<'a> {
    Unit,
    Handle(Handle),
    Read { label: &'a str, revision: u32, witness: Witness },
    Counts { models: usize, jobs: usize, ready: usize },
}

struct Model<B> {
    label: String,
    body: B,
    revision: u32,
    pending: Option<Handle>,
}

enum Phase<B> {
    Waiting,
    Ready(B),
    Closed,
}

struct Job<B> {
    model: Handle,
    revision: u32,
    dimensions: [u32; 3],
    phase: Phase<B>,
}

pub struct Engine<K: Kernel> {
    models: Table<Model<K::Body>>,
    jobs: Table<Job<K::Body>>,
    kernel: K,
}

impl<K: Kernel> Engine<K> {
    pub fn new(owner: u32, kernel: K) -> Self {
        Self { models: Table::new(owner, 0), jobs: Table::new(owner, 1 << 31), kernel }
    }

    pub fn execute(&mut self, command: Command<'_>) -> Result<Value<'_>, Status> {
        match command {
            Command::Create(label, dimensions) => {
                let body = self.kernel.create(dimensions)?;
                self.models.insert(Model { label: label.to_owned(), body, revision: 1, pending: None }).map(Value::Handle)
            }
            Command::Read(handle) => {
                let model = self.models.get(handle)?;
                let witness = self.kernel.witness(&model.body)?;
                Ok(Value::Read { label: &model.label, revision: model.revision, witness })
            }
            Command::Release(handle) => self.models.remove(handle).map(|_| Value::Unit),
            Command::Begin(handle, dimensions) => {
                let model = self.models.get_mut(handle)?;
                let job = self.jobs.insert(Job { model: handle, revision: model.revision, dimensions, phase: Phase::Waiting })?;
                model.pending = Some(job);
                Ok(Value::Handle(job))
            }
            Command::Build(handle) => {
                let job = self.jobs.get_mut(handle)?;
                if !matches!(job.phase, Phase::Waiting) {
                    return Err(Status::ClosedJob);
                }
                // Work can finish after the target has changed. Only publication
                // has authority to replace a model's committed body.
                job.phase = Phase::Ready(self.kernel.create(job.dimensions)?);
                Ok(Value::Unit)
            }
            Command::Publish(handle) => {
                self.publish(handle)?;
                Ok(Value::Unit)
            }
            Command::Cancel(handle) => {
                let job = self.jobs.get_mut(handle)?;
                if matches!(job.phase, Phase::Closed) {
                    return Err(Status::ClosedJob);
                }
                job.phase = Phase::Closed;
                if let Ok(model) = self.models.get_mut(job.model) {
                    if model.pending == Some(handle) {
                        model.pending = None;
                    }
                }
                Ok(Value::Unit)
            }
            Command::ReleaseJob(handle) => {
                let job = self.jobs.remove(handle)?;
                if let Ok(model) = self.models.get_mut(job.model) {
                    if model.pending == Some(handle) {
                        model.pending = None;
                    }
                }
                Ok(Value::Unit)
            }
            Command::Stats => Ok(Value::Counts { models: self.models.count(), jobs: self.jobs.count(),
                                               ready: self.jobs.values().filter(|j| matches!(j.phase, Phase::Ready(_))).count() }),
            Command::Clear => {
                self.jobs.clear();
                self.models.clear();
                Ok(Value::Unit)
            }
            Command::Ping => Ok(Value::Unit),
        }
    }

    fn publish(&mut self, handle: Handle) -> Result<(), Status> {
        let job = self.jobs.get_mut(handle)?;
        match job.phase {
            Phase::Waiting => return Err(Status::NotReady),
            Phase::Closed => return Err(Status::ClosedJob),
            Phase::Ready(_) => {}
        }
        let Phase::Ready(body) = std::mem::replace(&mut job.phase, Phase::Closed) else {
            return Err(Status::KernelFault);
        };
        let model = self.models.get_mut(job.model).map_err(|_| Status::StaleResult)?;
        if model.pending != Some(handle) || model.revision != job.revision {
            return Err(Status::StaleResult);
        }
        model.pending = None;
        let revision = model.revision.checked_add(1).ok_or(Status::Capacity)?;
        model.body = body;
        model.revision = revision;
        Ok(())
    }
}
