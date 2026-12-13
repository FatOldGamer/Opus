//! Only bytes produced by freeze in this process can reach the trusted native reader.
use super::{Bytes, Error, Shape, bytes, shape};
use std::ffi::c_void;
use std::sync::Arc;

unsafe extern "C" {
    fn opus_freeze(body: *const c_void, out: *mut Bytes) -> i32;
    fn opus_thaw(data: *const u8, size: usize, out: *mut *mut c_void) -> i32;
}

/// This never owns or borrows a native handle. There is intentionally no decoder
/// for user-provided bytes and no conversion from an arbitrary byte slice.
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
