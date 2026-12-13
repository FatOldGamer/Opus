//! Snapshots for lane boundaries. The native Body remains local to its owning thread.
use crate::{Body, Kernel, KernelError, KernelIdentity, Occt, budget};
use opus_occt_sys::part::{FrozenShape, Shape};

/// A process-private, immutable snapshot. The port proof is still based on
/// the ordinary B-rep writer. These binary transport bytes are never a cache key.
#[derive(Clone, Debug)]
pub struct FrozenBody {
    identity: KernelIdentity,
    geometry: FrozenShape,
    references: super::Table,
}

impl Body {
    pub fn freeze(&self) -> Result<FrozenBody, KernelError> {
        let _slot = budget::caller()?;
        Ok(FrozenBody {
            identity: Occt.identity(),
            geometry: self.0.freeze()?,
            references: self.1.clone(),
        })
    }

    pub fn thaw(frozen: &FrozenBody) -> Result<Body, KernelError> {
        let _slot = budget::caller()?;
        if frozen.identity != Occt.identity() {
            return Err(KernelError::OperationFailed);
        }
        Ok(Self(
            Shape::thaw(&frozen.geometry)?,
            frozen.references.clone(),
        ))
    }
}
