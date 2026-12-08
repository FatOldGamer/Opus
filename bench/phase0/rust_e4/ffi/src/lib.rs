#![deny(unsafe_op_in_unsafe_fn)]

use std::{
    ffi::{CString, c_char, c_void},
    mem::{ManuallyDrop, MaybeUninit},
    panic::catch_unwind,
    path::Path,
    ptr::{self, NonNull},
};

pub const PHASES: usize = 11;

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

#[derive(Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Fault {
    Cancelled = 1,
    Kernel = 2,
    Panic = 8,
}

unsafe extern "C" {
    fn opus_e3_now() -> u64;
    fn opus_e3_drop(pointer: *mut c_void);
    fn opus_e3_copy(pointer: *const c_void, deep: u32) -> *mut c_void;
    fn opus_e3_witness(pointer: *const c_void, output: *mut Witness);
    fn opus_e3_brep(pointer: *const c_void, path: *const c_char) -> u32;
    fn opus_e3_counts(output: *mut u64);
    fn opus_e3_private() -> u64;
    fn opus_e4_control(target: u32) -> *mut c_void;
    fn opus_e4_control_drop(pointer: *mut c_void);
    fn opus_e4_started(pointer: *mut c_void) -> u64;
    fn opus_e4_cancel(pointer: *mut c_void) -> u64;
    fn opus_e4_state(pointer: *mut c_void, output: *mut u64);
    fn opus_e4_build(width: f64, first: f64, last: f64, control: *mut c_void, output: *mut *mut c_void) -> u32;
    fn opus_e4_lifetimes(output: *mut u64);
}

pub struct Control(NonNull<c_void>);

// SAFETY: the live native control synchronizes all shared mutable state via
// a mutex or atomics. All callers retain an Arc while accessing it.
unsafe impl Send for Control {}
unsafe impl Sync for Control {}

impl Control {
    pub fn new(target: Option<usize>) -> Self {
        assert!(target.is_none_or(|phase| phase < PHASES));
        // SAFETY: a validated target or the phase count as a sentinel.
        Self(NonNull::new(unsafe { opus_e4_control(target.unwrap_or(PHASES) as u32) }).expect("E4 control"))
    }

    pub fn started(&self) -> u64 {
        // SAFETY: this live handle exposes an atomic timestamp.
        unsafe { opus_e4_started(self.0.as_ptr()) }
    }

    pub fn cancel(&self) -> u64 {
        // SAFETY: the kernel serializes the request with phase boundaries.
        unsafe { opus_e4_cancel(self.0.as_ptr()) }
    }

    pub fn state(&self) -> [u64; 7 + 2 * PHASES] {
        let mut output = [0; 7 + 2 * PHASES];
        // SAFETY: the writable record matches the fixed C++ schema.
        unsafe { opus_e4_state(self.0.as_ptr(), output.as_mut_ptr()) };
        output
    }
}

impl Drop for Control {
    fn drop(&mut self) {
        // SAFETY: uniquely owned and all calls returned.
        unsafe { opus_e4_control_drop(self.0.as_ptr()) }
    }
}

pub struct Body(NonNull<c_void>);

// SAFETY: only one owner moves a completed detached body between workers.
// Test shallow aliases remain on the same thread.
unsafe impl Send for Body {}

impl Body {
    pub fn build(spec: Spec, control: &Control) -> Result<Self, Fault> {
        let mut output = ptr::null_mut();
        // SAFETY: the handle and writable output live through the native call.
        let status = unsafe { opus_e4_build(spec.width, spec.first, spec.last, control.0.as_ptr(), &mut output) };
        match (status, NonNull::new(output).map(Self)) {
            (0, Some(body)) => Ok(body),
            (1, None) => Err(Fault::Cancelled),
            _ => Err(Fault::Kernel),
        }
    }

    pub fn copy(&self, deep: bool) -> Self {
        // SAFETY: the native operation accepts this live read-only source.
        Self(NonNull::new(unsafe { opus_e3_copy(self.0.as_ptr(), u32::from(deep)) }).expect("E4 native copy"))
    }

    pub fn witness(&self) -> Witness {
        let mut witness = MaybeUninit::uninit();
        // SAFETY: the kernel assigns the complete C-layout witness.
        unsafe {
            opus_e3_witness(self.0.as_ptr(), witness.as_mut_ptr());
            witness.assume_init()
        }
    }

    pub fn export(&self, path: &Path) {
        let path = CString::new(path.to_str().expect("UTF-8 path")).expect("no nul");
        // SAFETY: the live body and terminated path remain valid until return.
        assert_eq!(unsafe { opus_e3_brep(self.0.as_ptr(), path.as_ptr()) }, 1);
    }

    pub fn panic_at_boundary(self) -> Fault {
        let body = ManuallyDrop::new(self);
        // SAFETY: pass the unique native owner, transferring destruction to
        // the function even if its protected callback unwinds.
        let status = unsafe { opus_e4_panic_owned(body.0.as_ptr()) };
        assert_eq!(status, Fault::Panic as u32);
        Fault::Panic
    }
}

impl Drop for Body {
    fn drop(&mut self) {
        // SAFETY: each opaque body wrapper has one owner.
        unsafe { opus_e3_drop(self.0.as_ptr()) }
    }
}

#[unsafe(no_mangle)]
#[inline(never)]
unsafe extern "C" fn opus_e4_panic_owned(pointer: *mut c_void) -> u32 {
    let Some(pointer) = NonNull::new(pointer) else { return Fault::Kernel as u32 };
    match catch_unwind(|| {
        let owned = Body(pointer);
        assert_eq!(owned.witness().counts[2], 150);
        panic!("Opus E4 intentional worker panic with a native body");
    }) {
        Ok(_) => 0,
        Err(_) => Fault::Panic as u32,
    }
}

pub fn tick() -> u64 {
    // SAFETY: no inputs required.
    unsafe { opus_e3_now() }
}

pub fn private_bytes() -> u64 {
    // SAFETY: the native function inspects its own Windows process.
    unsafe { opus_e3_private() }
}

pub fn counts() -> [u64; 7] {
    let mut output = [0; 7];
    // SAFETY: the native function writes this fixed seven-element buffer.
    unsafe { opus_e3_counts(output.as_mut_ptr()) };
    output
}

pub fn lifetimes() -> [u64; 11] {
    let mut output = [0; 11];
    // SAFETY: the native function writes this fixed eleven-element buffer.
    unsafe { opus_e4_lifetimes(output.as_mut_ptr()) };
    output
}
