//! Private transport for the isolated child. Never a storage or import format.
use super::{Bytes, Error, Shape, bytes, shape};
use std::ffi::c_void;
use std::sync::Arc;

unsafe extern "C" {
    fn opus_freeze(body: *const c_void, out: *mut Bytes) -> i32;
    fn opus_thaw(data: *const u8, size: usize, out: *mut *mut c_void) -> i32;
}

/// This snapshot never owns or borrows a native handle.
#[derive(Clone)]
pub struct FrozenShape(Arc<[u8]>);

impl std::fmt::Debug for FrozenShape {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("FrozenShape")
            .field("bytes", &self.0.len())
            .finish()
    }
}

impl Shape {
    /// Only called by the isolated kernel worker with a private IPC payload.
    pub fn thaw_transport(data: &[u8]) -> Result<Self, Error> {
        // SAFETY: the slice remains live for the complete synchronous read.
        shape(|out| unsafe { opus_thaw(data.as_ptr(), data.len(), out) })
    }
    pub fn freeze_transport(&self) -> Result<Vec<u8>, Error> {
        // SAFETY: borrowed live body, owned native allocation released by bytes.
        bytes(|out| unsafe { opus_freeze(self.0.as_ptr(), out) })
    }
    pub fn freeze(&self) -> Result<FrozenShape, Error> {
        // SAFETY: the owner keeps the body alive and bytes adopts the returned allocation.
        let capsule = bytes(|out| unsafe { opus_freeze(self.0.as_ptr(), out) })?;
        Ok(FrozenShape(capsule.into()))
    }

    pub fn thaw(frozen: &FrozenShape) -> Result<Self, Error> {
        // SAFETY: private, immutable, same-process capsule retained through this call.
        // Each read constructs a fresh native hierarchy for the calling thread.
        shape(|out| unsafe { opus_thaw(frozen.0.as_ptr(), frozen.0.len(), out) })
    }
}
