#![deny(unsafe_op_in_unsafe_fn)]

use std::{ffi::{CString, c_char, c_void}, path::Path, ptr::{self, NonNull},
          panic::catch_unwind, sync::atomic::{AtomicU64, Ordering}};

#[repr(C)]
pub struct Witness {
    pub bounds: [f64; 6],
    pub volume: f64,
    pub counts: [u32; 4],
    pub bores: [[f64; 5]; 150],
    pub cut: [[u32; 6]; 20],
    pub fillet: [[u32; 6]; 20],
    pub members: [[f64; 8]; 20],
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub struct Spec {
    pub width: f64,
    pub first: f64,
    pub last: f64,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Progress(pub [u64; 6]);

impl Progress {
    pub fn active(self) -> bool { self.0[0] != 0 && self.0[1] == 0 && self.0[2] != 0 }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
#[repr(u32)]
pub enum Fault { Cancelled = 1, Kernel = 2, Panic = 8 }

unsafe extern "C" {
    fn opus_e3_now() -> u64;
    fn opus_e3_control() -> *mut c_void;
    fn opus_e3_control_drop(pointer: *mut c_void);
    fn opus_e3_control_state(pointer: *const c_void, output: *mut u64);
    fn opus_e3_thread(pointer: *const c_void, output: *mut u64);
    fn opus_e3_cancel(pointer: *mut c_void) -> u64;
    fn opus_e3_build(width: f64, first: f64, last: f64, control: *mut c_void, output: *mut *mut c_void) -> u32;
    fn opus_e3_drop(pointer: *mut c_void);
    fn opus_e3_copy(pointer: *const c_void, deep: u32) -> *mut c_void;
    fn opus_e3_witness(pointer: *const c_void, output: *mut Witness);
    fn opus_e3_brep(pointer: *const c_void, path: *const c_char) -> u32;
    fn opus_e3_counts(output: *mut u64);
    fn opus_e3_private() -> u64;
}

pub struct Control(NonNull<c_void>);

// SAFETY: Control is an opaque group of native atomics. Access is only
// through the functions above, and all users retain a Rust Arc to it.
unsafe impl Send for Control {}
unsafe impl Sync for Control {}

impl Control {
    pub fn new() -> Result<Self, Fault> {
        // SAFETY: no inputs are required to create a fresh control object.
        NonNull::new(unsafe { opus_e3_control() }).map(Self).ok_or(Fault::Kernel)
    }

    pub fn state(&self) -> Progress {
        let mut output = Progress::default();
        // SAFETY: the live control handle and a writable six-u64 record.
        unsafe { opus_e3_control_state(self.0.as_ptr(), output.0.as_mut_ptr()) };
        output
    }

    pub fn thread_cycles(&self) -> [u64; 2] {
        let mut output = [0; 2];
        // SAFETY: the live control handle and a writable two-u64 record.
        unsafe { opus_e3_thread(self.0.as_ptr(), output.as_mut_ptr()) };
        output
    }

    pub fn cancel(&self) -> u64 {
        // SAFETY: cancellation only writes an atomic field in this live handle.
        unsafe { opus_e3_cancel(self.0.as_ptr()) }
    }
}

impl Drop for Control {
    fn drop(&mut self) {
        // SAFETY: uniquely owned even when the last Arc was on another thread.
        unsafe { opus_e3_control_drop(self.0.as_ptr()) };
    }
}

pub struct Body(NonNull<c_void>);

// SAFETY: each worker builds from private native inputs and exports a detached
// result after OCCT returns. This non-clonable owner alone moves through the
// channel. Body is not Sync, and the owner never sends its read-only lifecycle
// copies to another thread.
unsafe impl Send for Body {}

impl Body {
    pub fn build(spec: Spec, control: &Control) -> Result<Self, Fault> {
        let mut output = ptr::null_mut();
        // SAFETY: the control stays live through the synchronous kernel call.
        let result = unsafe { opus_e3_build(spec.width, spec.first, spec.last, control.0.as_ptr(), &mut output) };
        let owned = NonNull::new(output).map(Self);
        match result {
            0 => owned.ok_or(Fault::Kernel),
            1 => Err(Fault::Cancelled),
            _ => Err(Fault::Kernel),
        }
    }

    pub fn copy(&self, deep: bool) -> Result<Self, Fault> {
        // SAFETY: this live owner can provide a read-only native source.
        NonNull::new(unsafe { opus_e3_copy(self.0.as_ptr(), u32::from(deep)) }).map(Self).ok_or(Fault::Kernel)
    }

    pub fn witness(&self) -> Witness {
        let mut output = Witness { bounds: [0.; 6], volume: 0., counts: [0; 4], bores: [[0.; 5]; 150],
                                   cut: [[0; 6]; 20], fillet: [[0; 6]; 20], members: [[0.; 8]; 20] };
        // SAFETY: identical C layout; the kernel only copies its witness.
        unsafe { opus_e3_witness(self.0.as_ptr(), &mut output) };
        output
    }

    pub fn export(&self, path: &Path) -> Result<(), Fault> {
        let path = CString::new(path.to_str().ok_or(Fault::Kernel)?).map_err(|_| Fault::Kernel)?;
        // SAFETY: the path is terminated and the body stays live until return.
        if unsafe { opus_e3_brep(self.0.as_ptr(), path.as_ptr()) } == 1 { Ok(()) } else { Err(Fault::Kernel) }
    }
}

impl Drop for Body {
    fn drop(&mut self) {
        // SAFETY: a detached body always has a single Rust owner.
        unsafe { opus_e3_drop(self.0.as_ptr()) };
    }
}

pub fn tick() -> u64 {
    // SAFETY: no input; all native events share this host clock.
    unsafe { opus_e3_now() }
}

pub fn counts() -> [u64; 7] {
    let mut values = [0; 7];
    // SAFETY: native function writes this fixed seven-u64 record.
    unsafe { opus_e3_counts(values.as_mut_ptr()) };
    values
}

pub fn private_bytes() -> u64 {
    // SAFETY: native function samples its own Windows process.
    unsafe { opus_e3_private() }
}

static PANICS: AtomicU64 = AtomicU64::new(0);

#[unsafe(no_mangle)]
#[inline(never)]
pub extern "C" fn opus_e3_test_panic_feature() -> u32 {
    match catch_unwind(|| panic!("Opus E3 intentional test feature panic")) {
        Ok(_) => 0,
        Err(_) => {
            PANICS.fetch_add(1, Ordering::Relaxed);
            Fault::Panic as u32
        }
    }
}

pub fn panic_count() -> u64 { PANICS.load(Ordering::Relaxed) }
