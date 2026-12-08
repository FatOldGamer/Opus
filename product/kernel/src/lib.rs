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
}

pub struct Occt;

impl Kernel for Occt {
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        opus_occt_sys::box_brep(dimensions_mm).map_err(|error| match error {
            opus_occt_sys::Error::InvalidArgument => KernelError::InvalidDimensions,
            opus_occt_sys::Error::KernelFailure => KernelError::OperationFailed,
            opus_occt_sys::Error::AllocationFailure => KernelError::AllocationFailed,
        })
    }
}
