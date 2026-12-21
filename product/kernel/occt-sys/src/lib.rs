//! Safe ownership boundary for the dynamically linked OCCT kernel.
use std::{ptr, slice};
pub mod part;
pub mod worker;

#[repr(C)]
struct Bytes {
    data: *mut u8,
    size: usize,
}

unsafe extern "C" {
    fn opus_box_brep(dx: f64, dy: f64, dz: f64, out: *mut Bytes) -> i32;
    fn opus_bytes_free(bytes: Bytes);
}

struct NativeBytes(Bytes);

impl Drop for NativeBytes {
    fn drop(&mut self) {
        let bytes = Bytes {
            data: self.0.data,
            size: self.0.size,
        };
        // SAFETY: this wrapper is the sole owner, released by its originating allocator.
        unsafe { opus_bytes_free(bytes) };
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum Error {
    InvalidArgument,
    CopyFailed(u32),
    EdgeFailed(u32),
    EdgeAmbiguous(u32),
    KernelFailure,
    AllocationFailure,
}

pub fn box_brep([dx, dy, dz]: [f64; 3]) -> Result<Vec<u8>, Error> {
    let mut bytes = Bytes {
        data: ptr::null_mut(),
        size: 0,
    };
    // SAFETY: out references writable storage for the duration of this synchronous call.
    match unsafe { opus_box_brep(dx, dy, dz, &mut bytes) } {
        0 => {
            let buffer = NativeBytes(bytes);
            if buffer.0.data.is_null() || buffer.0.size == 0 || buffer.0.size > isize::MAX as usize
            {
                return Err(Error::KernelFailure);
            }
            // SAFETY: successful calls provide an initialized array valid until buffer drops.
            Ok(unsafe { slice::from_raw_parts(buffer.0.data, buffer.0.size) }.to_vec())
        }
        1 => Err(Error::InvalidArgument),
        3 => Err(Error::AllocationFailure),
        _ => Err(Error::KernelFailure),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_invalid_dimensions_and_preserves_owned_results() {
        let original = box_brep([3.0, 4.0, 5.0]).unwrap();
        for bad in [0.0, -1.0, f64::NAN, f64::INFINITY] {
            assert_eq!(box_brep([bad, 4.0, 5.0]), Err(Error::InvalidArgument));
        }
        assert_ne!(box_brep([3.0, 4.0, 6.0]).unwrap(), original);
        assert_eq!(box_brep([3.0, 4.0, 5.0]).unwrap(), original);
    }
}
