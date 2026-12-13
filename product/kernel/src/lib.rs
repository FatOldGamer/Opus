#![forbid(unsafe_code)]
//! Kernel-neutral operations. Shapes cross this first boundary as serialized B-reps.
pub mod budget;
mod transport;
pub use transport::FrozenBody;

#[derive(Debug)]
pub enum KernelError {
    InvalidDimensions,
    OperationFailed,
    AllocationFailed,
    BudgetBusy,
}

/// Exact evidence namespace: version, B-rep writer and tolerance in mm (IEEE bits).
/// The tuple is also the on-wire representation used by the M4.6 witnesses.
#[derive(Clone, Copy, Debug, Eq, PartialEq, serde::Serialize)]
pub struct KernelIdentity(pub &'static str, pub &'static str, pub u64);

pub trait Kernel {
    fn identity(&self) -> KernelIdentity;
    /// Only a proof of inequality. The default always requires exact evidence.
    fn distinct(&self, _a: &Body, _b: &Body) -> bool {
        false
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError>;
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError>;
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError>;
    fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError>;
}

pub struct Body(opus_occt_sys::part::Shape);
/// One lease per OS worker. Drop lane-local state before dropping this guard.
pub struct WorkerContext {
    _lease: opus_occt_sys::worker::Worker,
}

pub use opus_occt_sys::worker::WorkerStats;

impl WorkerContext {
    pub fn enter() -> Result<Self, KernelError> {
        Ok(Self {
            _lease: opus_occt_sys::worker::Worker::enter()?,
        })
    }

    /// None means that the loaded kernel only supports its shared allocator.
    pub fn stats() -> Option<WorkerStats> {
        opus_occt_sys::worker::Worker::stats()
    }
}
pub fn with_cancel<T>(flag: &std::sync::atomic::AtomicBool, run: impl FnOnce() -> T) -> T {
    opus_occt_sys::part::with_cancel(flag, run)
}
#[derive(Clone, Debug, serde::Deserialize, serde::Serialize, PartialEq)]
pub struct NamedPort {
    pub indices: Vec<[usize; 2]>,
    pub witness: Vec<[f64; 5]>,
    pub history: Vec<HistoryRecord>,
}
#[derive(Clone, Debug, serde::Deserialize, serde::Serialize, PartialEq, Eq)]
pub struct HistoryRecord {
    pub deleted: bool,
    pub retained: bool,
    pub modified: Vec<[usize; 2]>,
    pub generated: Vec<[usize; 2]>,
}
pub type NamedPorts = std::collections::BTreeMap<String, NamedPort>;
impl Body {
    /// Mass and topology on this owner lane, without running a validity check.
    pub fn properties(&self) -> Result<Properties, KernelError> {
        let _slot = budget::caller()?;
        let p = self.0.properties()?;
        Ok(Properties {
            volume: p.volume,
            faces: p.faces,
            edges: p.edges,
            solids: p.solids,
            holes: p.holes,
        })
    }

    /// Borrow helpers only while running the native validity check.
    pub fn validate(&self) -> Result<bool, KernelError> {
        let _slot = budget::caller()?;
        Ok(self.0.validate_budgeted(budget::validation)?)
    }

    pub fn localized_cut(&self) -> bool {
        self.0.localized_cut()
    }
    pub fn ports(&self) -> Result<NamedPorts, KernelError> {
        let _slot = budget::caller()?;
        serde_json::from_slice(&self.0.ports()?).map_err(|_| KernelError::OperationFailed)
    }
}
#[derive(Clone, Debug, PartialEq)]
pub enum Operation {
    Bisect {
        x: f64,
    },
    Extrude {
        entities: Vec<String>,
        profile: Vec<[f64; 2]>,
        height: f64,
    },
    Revolve {
        entities: Vec<String>,
        profile: Vec<[f64; 2]>,
        degrees: f64,
    },
    Holes {
        centers: Vec<[f64; 2]>,
        diameter: f64,
        depth: Option<f64>,
    },
    Finish {
        edge: Edge,
        kind: Finish,
        size: f64,
    },
}
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Edge {
    FrontBottom,
    RearTop,
}
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Finish {
    Fillet,
    Chamfer,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Properties {
    pub volume: f64,
    pub faces: usize,
    pub edges: usize,
    pub solids: usize,
    pub holes: Vec<[f64; 3]>,
}

impl Properties {
    /// Join the validation result from the same immutable graph revision.
    pub fn validated(self, valid: bool) -> Measurement {
        Measurement {
            volume: self.volume,
            faces: self.faces,
            edges: self.edges,
            solids: self.solids,
            valid,
            holes: self.holes,
        }
    }
}

#[derive(serde::Serialize, PartialEq, Debug, Clone)]
pub struct Measurement {
    pub volume: f64,
    pub faces: usize,
    pub edges: usize,
    pub solids: usize,
    pub valid: bool,
    pub holes: Vec<[f64; 3]>,
}

impl From<opus_occt_sys::Error> for KernelError {
    fn from(e: opus_occt_sys::Error) -> Self {
        match e {
            opus_occt_sys::Error::InvalidArgument => Self::InvalidDimensions,
            opus_occt_sys::Error::KernelFailure => Self::OperationFailed,
            opus_occt_sys::Error::AllocationFailure => Self::AllocationFailed,
        }
    }
}
impl std::fmt::Display for KernelError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "kernel.{self:?}")
    }
}
impl std::error::Error for KernelError {}

pub struct Occt;

impl Occt {
    /// Process-wide switch. Unset or 1 enables the guarded single-hole path.
    /// Unknown settings fall back to the full Boolean, as does 0.
    pub fn local_cut_enabled() -> bool {
        static ENABLED: std::sync::LazyLock<bool> = std::sync::LazyLock::new(|| {
            std::env::var_os("OPUS_LOCAL_CUT").is_none_or(|value| value == "1")
        });
        *ENABLED
    }
}

/// Reference path for differential tests: untrimmed workload, exact port comparison.
pub struct FullOcct;
impl Kernel for FullOcct {
    fn identity(&self) -> KernelIdentity {
        Occt.identity()
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        Occt.box_brep(dimensions_mm)
    }
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError> {
        if let Operation::Holes {
            centers,
            diameter,
            depth,
        } = operation
        {
            let body = parent.ok_or(KernelError::InvalidDimensions)?;
            let _slot = budget::caller()?;
            Ok(Body(body.0.cut(centers, *diameter, *depth, false)?))
        } else {
            Occt.apply(parent, operation)
        }
    }
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError> {
        Occt.measure(body)
    }
    fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError> {
        Occt.serialize(body)
    }
}

impl Kernel for Occt {
    fn identity(&self) -> KernelIdentity {
        KernelIdentity(
            opus_occt_sys::part::kernel_version(),
            "BRepTools.Write/default",
            opus_occt_sys::part::kernel_tolerance().to_bits(),
        )
    }
    fn distinct(&self, a: &Body, b: &Body) -> bool {
        let Ok(_slot) = budget::caller() else {
            // A rejected probe cannot prove inequality. Exact verification
            // below the gate is fallible and propagates BudgetBusy.
            return false;
        };
        a.0.distinct(&b.0)
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        let _slot = budget::caller()?;
        Ok(opus_occt_sys::box_brep(dimensions_mm)?)
    }
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError> {
        use opus_occt_sys::part::Shape;
        let _slot = budget::caller()?;
        let body = || parent.map(|b| &b.0).ok_or(KernelError::InvalidDimensions);
        Ok(Body(match operation {
            Operation::Bisect { x } => body()?.bisect(*x)?,
            Operation::Extrude {
                profile, height, ..
            } if parent.is_none() => Shape::sweep(profile, *height, false)?,
            Operation::Revolve {
                profile, degrees, ..
            } if parent.is_none() => Shape::sweep(profile, *degrees, true)?,
            Operation::Holes {
                centers,
                diameter,
                depth,
            } => body()?.cut(centers, *diameter, *depth, Self::local_cut_enabled())?,
            Operation::Finish { edge, kind, size } => {
                body()?.finish(*size, *kind == Finish::Chamfer, *edge == Edge::RearTop)?
            }
            _ => return Err(KernelError::InvalidDimensions),
        }))
    }
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError> {
        let _slot = budget::caller()?;
        let m = body.0.measure_budgeted(budget::validation)?;
        Ok(Measurement {
            volume: m.volume,
            faces: m.faces,
            edges: m.edges,
            solids: m.solids,
            valid: m.valid,
            holes: m.holes,
        })
    }
    fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError> {
        let _slot = budget::caller()?;
        Ok(body.0.brep()?)
    }
}
