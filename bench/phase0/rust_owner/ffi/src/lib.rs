#![deny(unsafe_op_in_unsafe_fn)]

use opus_owner_core::{Engine, Kernel, Status, Value, Witness, wire};
use std::{cell::RefCell, ffi::c_void, panic::{AssertUnwindSafe, catch_unwind}, ptr::{self, NonNull}, slice,
          sync::atomic::{AtomicU32, AtomicU64, Ordering}};

#[repr(C)]
struct NativeWitness {
    bounds: [f64; 6],
    volume: f64,
    topology: [u32; 3],
}

unsafe extern "C" {
    fn opus_shape_create(x: u32, y: u32, z: u32) -> *mut c_void;
    fn opus_shape_witness(body: *const c_void, output: *mut NativeWitness) -> u32;
    fn opus_shape_drop(body: *mut c_void);
    fn opus_shape_counts(output: *mut u64);
}

struct NativeBody(NonNull<c_void>);

impl Drop for NativeBody {
    fn drop(&mut self) {
        // SAFETY: this wrapper is non-clonable and owns its one native shape.
        unsafe { opus_shape_drop(self.0.as_ptr()) }
    }
}

struct NativeKernel;

impl Kernel for NativeKernel {
    type Body = NativeBody;

    fn create(&mut self, [x, y, z]: [u32; 3]) -> Result<Self::Body, Status> {
        // SAFETY: the C++ shim accepts positive box dimensions by value.
        NonNull::new(unsafe { opus_shape_create(x, y, z) }).map(NativeBody).ok_or(Status::KernelFault)
    }

    fn witness(&mut self, shape: &Self::Body) -> Result<Witness, Status> {
        let mut output = NativeWitness { bounds: [0.0; 6], volume: 0.0, topology: [0; 3] };
        // SAFETY: the table retains an owned live shape and output is initialized storage.
        if unsafe { opus_shape_witness(shape.0.as_ptr(), &mut output) } != 1 {
            return Err(Status::KernelFault);
        }
        Ok(Witness { bounds: output.bounds, volume: output.volume, topology: output.topology })
    }
}

static NEXT_OWNER: AtomicU32 = AtomicU32::new(1);
static PANICS: AtomicU64 = AtomicU64::new(0);

thread_local! {
    static ENGINE: RefCell<Option<Engine<NativeKernel>>> = const { RefCell::new(None) };
}

fn counts() -> [u64; 4] {
    let mut output = [0; 4];
    // SAFETY: the private C++ function writes the first three u64 values.
    unsafe { opus_shape_counts(output.as_mut_ptr()) };
    output[3] = PANICS.load(Ordering::Relaxed);
    output
}

fn route(input: &[u8]) -> Vec<u8> {
    let Some(command) = wire::decode(input) else { return vec![Status::InvalidWire as u8] };
    ENGINE.try_with(|cell| {
        let Ok(mut state) = cell.try_borrow_mut() else { return vec![Status::KernelFault as u8] };
        if state.is_none() {
            let Ok(owner) = NEXT_OWNER.fetch_update(Ordering::Relaxed, Ordering::Relaxed, |id| id.checked_add(1))
                else { return vec![Status::Capacity as u8] };
            *state = Some(Engine::new(owner, NativeKernel));
        }
        let Some(engine) = state.as_mut() else { return vec![Status::KernelFault as u8] };
        let result = engine.execute(command);
        let diagnostics = if matches!(result, Ok(Value::Counts { .. })) { counts() } else { [0; 4] };
        wire::encode(result, &diagnostics)
    }).unwrap_or_else(|_| vec![Status::KernelFault as u8])
}

/// Writes one reply to caller-owned storage. A zero return means no output
/// storage and guarantees the command did not run.
///
/// # Safety
/// Non-null pointers must name respectively readable request bytes and mutable
/// output storage as specified by `owner.h`. The target thread owns its table.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn opus_owner_call_v1(input: *const u8, size: usize, output: *mut u8, capacity: usize) -> usize {
    if output.is_null() || capacity < wire::MAX_REPLY {
        return 0;
    }
    let answer = catch_unwind(AssertUnwindSafe(|| {
        if input.is_null() || size == 0 || size > wire::MAX_REQUEST {
            return vec![Status::InvalidWire as u8];
        }
        // SAFETY: the caller provides a readable, bounded buffer until return.
        route(unsafe { slice::from_raw_parts(input, size) })
    })).unwrap_or_else(|_| {
        PANICS.fetch_add(1, Ordering::Relaxed);
        vec![Status::Panic as u8]
    });
    if answer.len() > capacity {
        return 0;
    }
    // SAFETY: valid mutable output with capacity >= answer.len(), and no overlap
    // with an allocation owned entirely by this local Rust call.
    unsafe { ptr::copy_nonoverlapping(answer.as_ptr(), output, answer.len()) };
    answer.len()
}
