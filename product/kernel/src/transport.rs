//! Snapshots for lane boundaries. The native Body remains local to its owning thread.
use super::Shape;
use crate::{Body, Kernel, KernelError, KernelIdentity, Occt, budget};

/// A process-private, immutable snapshot. The port proof is still based on
/// the ordinary B-rep writer. These binary transport bytes are never a cache key.
#[derive(Clone, Debug)]
pub struct FrozenBody {
    identity: KernelIdentity,
    geometry: Shape,
    references: super::Table,
}

impl Body {
    pub fn freeze(&self) -> Result<FrozenBody, KernelError> {
        let _slot = budget::caller()?;
        if opus_occt_sys::part::cancel_requested() {
            return Err(KernelError::Cancelled);
        }
        self.0.checkpoint()?;
        Ok(FrozenBody {
            identity: Occt.identity(),
            geometry: self.0.clone(),
            references: self.1.clone(),
        })
    }

    pub fn thaw(frozen: &FrozenBody) -> Result<Body, KernelError> {
        let _slot = budget::caller()?;
        if opus_occt_sys::part::cancel_requested() {
            return Err(KernelError::Cancelled);
        }
        if frozen.identity != Occt.identity() {
            return Err(KernelError::OperationFailed);
        }
        Ok(Self(frozen.geometry.clone(), frozen.references.clone()))
    }
}
