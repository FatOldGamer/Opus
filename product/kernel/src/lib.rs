#![forbid(unsafe_code)]
//! A kernel owns live bodies in its native representation. Only evidence
//! and explicitly frozen snapshots cross owner boundaries.
pub mod budget;
mod transport;
pub use transport::FrozenBody;

#[derive(Debug)]
pub enum KernelError {
    InvalidDimensions,
    OperationFailed,
    AllocationFailed,
    BudgetBusy,
    Reference(Status),
}

/// Exact evidence namespace: version, B-rep writer and tolerance in mm (IEEE bits).
/// The tuple is also the on-wire representation used by the M4.6 witnesses.
#[derive(Clone, Copy, Debug, Eq, PartialEq, serde::Serialize)]
pub struct KernelIdentity(pub &'static str, pub &'static str, pub u64);

/// The feature graph owns the source ID. The kernel supplies topology and
/// provenance without exposing its internal handles to the graph.
pub trait ReferenceBody {
    fn identify_source(&mut self, id: &str);
    fn ports(&self) -> Result<NamedPorts, KernelError>;
    fn pin(&self, id: &RefId) -> Result<RefId, KernelError> {
        id.pin(&self.ports()?).map_err(KernelError::Reference)
    }
}

pub trait Kernel {
    /// Lane-local bodies need neither Send nor Clone.
    type Body: ReferenceBody;

    fn identity(&self) -> KernelIdentity;
    /// Only a proof of inequality. The default always requires exact evidence.
    fn distinct(&self, _a: &Self::Body, _b: &Self::Body) -> bool {
        false
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError>;
    fn apply(
        &self,
        parent: Option<&Self::Body>,
        operation: &Operation,
    ) -> Result<Self::Body, KernelError>;
    fn measure(&self, body: &Self::Body) -> Result<Measurement, KernelError>;
    fn serialize(&self, body: &Self::Body) -> Result<Vec<u8>, KernelError>;
}

pub use opus_references::{
    Binding, HistoryRecord, NamedPort, NamedPorts, Primitive, Provenance, RefId, Role, Status,
    finish_reference,
};
use opus_references::{Change, Member, Sweep, Table, Witness};

/// Opaque body used by the two OCCT routes.
pub struct Body(opus_occt_sys::part::Shape, Table);

impl ReferenceBody for Body {
    fn identify_source(&mut self, id: &str) {
        Body::identify_source(self, id);
    }
    fn ports(&self) -> Result<NamedPorts, KernelError> {
        Body::ports(self)
    }
    fn pin(&self, id: &RefId) -> Result<RefId, KernelError> {
        // Use the unmeasured reference table. A selection does not need a witness.
        Body::pin(self, id)
    }
}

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
        Ok(self.1.measure(|member| self.0.witness(member))?)
    }
    pub fn witness(&self, member: Member) -> Result<Witness, KernelError> {
        let _slot = budget::caller()?;
        Ok(self.0.witness(member)?)
    }
    pub fn identify_source(&mut self, id: &str) {
        self.1.set_source(id);
    }
    /// Resolve provenance and cardinality before asking the kernel for plane data.
    pub fn plane(&self, id: &RefId) -> Result<[[f64; 3]; 2], KernelError> {
        let member = self.1.face(id).map_err(KernelError::Reference)?;
        let _slot = budget::caller()?;
        Ok(self.0.plane(member)?)
    }
    pub fn pin(&self, id: &RefId) -> Result<RefId, KernelError> {
        self.1.pin(id).map_err(KernelError::Reference)
    }
    fn sweep(
        shape: opus_occt_sys::part::Shape,
        operation: Primitive,
        entities: &[String],
        profile: &[[f64; 2]],
    ) -> Result<Self, KernelError> {
        let raw = shape.topology()?;
        let table = Table::from_sweep(Sweep {
            operation,
            profile,
            entities,
            ends: &raw.ends,
            walls: &raw.walls,
            tolerance: opus_occt_sys::part::kernel_tolerance(),
        })
        .ok_or(KernelError::InvalidDimensions)?;
        Ok(Self(shape, table))
    }
    fn follow(&self, shape: opus_occt_sys::part::Shape) -> Result<Self, KernelError> {
        let raw = shape.topology()?;
        let table = self
            .1
            .advance(
                |i| {
                    let h = raw.history.get(i)?;
                    Some(Change {
                        deleted: h.deleted,
                        retained: h.retained,
                        modified: &h.modified,
                        generated: &h.generated,
                    })
                },
                |i, edge| raw.kinds.get(i) == Some(if edge { &6 } else { &4 }),
            )
            .ok_or(KernelError::OperationFailed)?;
        Ok(Self(shape, table))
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
        edge: RefId,
        kind: Finish,
        size: f64,
    },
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
    pub fn prism(
        profile: &[[f64; 2]],
        entities: &[String],
        height: f64,
        frame: &[f64; 9],
    ) -> Result<Body, KernelError> {
        if entities.is_empty() {
            return Err(KernelError::InvalidDimensions);
        }
        let _slot = budget::caller()?;
        Body::sweep(
            opus_occt_sys::part::Shape::prism(profile, height, frame)?,
            Primitive::Extrude,
            entities,
            profile,
        )
    }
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
    type Body = Body;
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
            body.follow(body.0.cut(centers, *diameter, *depth, false)?)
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
    type Body = Body;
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
        let body = || parent.ok_or(KernelError::InvalidDimensions);
        match operation {
            Operation::Extrude {
                profile,
                height,
                entities,
            } if parent.is_none() => Body::sweep(
                Shape::sweep(profile, *height, false)?,
                Primitive::Extrude,
                entities,
                profile,
            ),
            Operation::Revolve {
                profile,
                degrees,
                entities,
            } if parent.is_none() => Body::sweep(
                Shape::sweep(profile, *degrees, true)?,
                Primitive::Revolve,
                entities,
                profile,
            ),
            Operation::Bisect { x } => {
                let b = body()?;
                b.follow(b.0.bisect(*x)?)
            }
            Operation::Holes {
                centers,
                diameter,
                depth,
            } => {
                let b = body()?;
                b.follow(b.0.cut(centers, *diameter, *depth, Self::local_cut_enabled())?)
            }
            Operation::Finish { edge, kind, size } => {
                let b = body()?;
                let member = b.1.edge(edge).map_err(KernelError::Reference)?;
                b.follow(b.0.finish(*size, *kind == Finish::Chamfer, member)?)
            }
            _ => Err(KernelError::InvalidDimensions),
        }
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
