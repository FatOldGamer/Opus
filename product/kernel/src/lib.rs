#![forbid(unsafe_code)]
//! Kernel-neutral operations. Shapes cross this first boundary as serialized B-reps.

#[derive(Debug)]
pub enum KernelError {
    InvalidDimensions,
    OperationFailed,
    AllocationFailed,
}

pub trait Kernel {
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError>;
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError>;
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError>;
    fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError>;
}

pub struct Body(opus_occt_sys::part::Shape);
#[derive(Clone, Debug, PartialEq)]
pub enum Operation {
    Extrude {
        profile: Vec<[f64; 2]>,
        height: f64,
    },
    Revolve {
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

#[derive(serde::Serialize, PartialEq, Debug)]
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

impl Kernel for Occt {
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        Ok(opus_occt_sys::box_brep(dimensions_mm)?)
    }
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError> {
        use opus_occt_sys::part::Shape;
        let body = || parent.map(|b| &b.0).ok_or(KernelError::InvalidDimensions);
        Ok(Body(match operation {
            Operation::Extrude { profile, height } if parent.is_none() => {
                Shape::sweep(profile, *height, false)?
            }
            Operation::Revolve { profile, degrees } if parent.is_none() => {
                Shape::sweep(profile, *degrees, true)?
            }
            Operation::Holes {
                centers,
                diameter,
                depth,
            } => body()?.holes(centers, *diameter, *depth)?,
            Operation::Finish { edge, kind, size } => {
                body()?.finish(*size, *kind == Finish::Chamfer, *edge == Edge::RearTop)?
            }
            _ => return Err(KernelError::InvalidDimensions),
        }))
    }
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError> {
        let m = body.0.measure()?;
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
        Ok(body.0.brep()?)
    }
}
