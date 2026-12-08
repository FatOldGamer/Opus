#![deny(unsafe_op_in_unsafe_fn)]

use opus_reference_core::{compare, follow, resolve};
use std::{panic::catch_unwind, slice};

const MAX_EVIDENCE: usize = 64 * 1024 * 1024;

// The C caller owns readable buffers until the call returns. No buffers,
// ownership or geometry handles are retained across this boundary.
unsafe fn evidence<'a>(pointer: *const u8, size: usize) -> Option<&'a [u8]> {
    if pointer.is_null() || size == 0 || size > MAX_EVIDENCE {
        return None;
    }
    // SAFETY: the public ABI requires a readable buffer of `size` bytes.
    Some(unsafe { slice::from_raw_parts(pointer, size) })
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn opus_spike_gate_v1(
    before: *const u8, before_size: usize, after: *const u8, after_size: usize,
) -> u32 {
    catch_unwind(|| {
        let (Some(left), Some(right)) = (unsafe { evidence(before, before_size) }, unsafe { evidence(after, after_size) })
            else { return 0 };
        compare(left, right) as u32
    }).unwrap_or(0)
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn opus_spike_reference_v1(data: *const u8, size: usize) -> u64 {
    catch_unwind(|| {
        let Some(input) = (unsafe { evidence(data, size) }) else { return 0 };
        let (status, member) = resolve(input);
        (status as u64) << 32 | u64::from(member)
    }).unwrap_or(0)
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn opus_spike_follow_v1(data: *const u8, size: usize) -> u64 {
    catch_unwind(|| {
        let Some(input) = (unsafe { evidence(data, size) }) else { return 0 };
        let (status, member) = follow(input);
        (status as u64) << 32 | u64::from(member)
    }).unwrap_or(0)
}
