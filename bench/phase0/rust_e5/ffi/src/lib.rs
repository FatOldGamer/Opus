#![deny(unsafe_op_in_unsafe_fn)]

use std::{
    ffi::{CString, c_char, c_void},
    mem::MaybeUninit,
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
    pub small: bool,
}

#[derive(Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Fault {
    Cancelled = 1,
    Kernel = 2,
}

unsafe extern "C" {
    fn opus_e3_now() -> u64;
    fn opus_e3_drop(pointer: *mut c_void);
    fn opus_e3_witness(pointer: *const c_void, output: *mut Witness);
    fn opus_e3_brep(pointer: *const c_void, path: *const c_char) -> u32;
    fn opus_e3_counts(output: *mut u64);
    fn opus_e5_control(target: u32) -> *mut c_void;
    fn opus_e5_control_drop(pointer: *mut c_void);
    fn opus_e5_started(pointer: *mut c_void) -> u64;
    fn opus_e5_cancel(pointer: *mut c_void) -> u64;
    fn opus_e5_state(pointer: *mut c_void, output: *mut u64);
    fn opus_e5_build(width: f64, first: f64, last: f64, small: u32, control: *mut c_void, output: *mut *mut c_void) -> u32;
    fn opus_e5_lifetimes(output: *mut u64);
    fn opus_e5_trim(output: *mut u64);
    fn opus_e5_stock_verdict(pointer: *mut c_void) -> u32;
    fn opus_e5_validate_damage(pointer: *mut c_void, defect: u32) -> u32;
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
        Self(NonNull::new(unsafe { opus_e5_control(target.unwrap_or(PHASES) as u32) }).expect("E5 control"))
    }

    pub fn started(&self) -> u64 {
        // SAFETY: this live handle exposes an atomic timestamp.
        unsafe { opus_e5_started(self.0.as_ptr()) }
    }

    pub fn cancel(&self) -> u64 {
        // SAFETY: the kernel serializes the request with phase boundaries.
        unsafe { opus_e5_cancel(self.0.as_ptr()) }
    }

    pub fn state(&self) -> [u64; 9 + 2 * PHASES] {
        let mut output = [0; 9 + 2 * PHASES];
        // SAFETY: the writable record matches the fixed C++ schema.
        unsafe { opus_e5_state(self.0.as_ptr(), output.as_mut_ptr()) };
        output
    }
}

impl Drop for Control {
    fn drop(&mut self) {
        // SAFETY: uniquely owned and all calls returned.
        unsafe { opus_e5_control_drop(self.0.as_ptr()) }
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
        let status = unsafe { opus_e5_build(spec.width, spec.first, spec.last, u32::from(spec.small), control.0.as_ptr(), &mut output) };
        match (status, NonNull::new(output).map(Self)) {
            (0, Some(body)) => Ok(body),
            (1, None) => Err(Fault::Cancelled),
            _ => Err(Fault::Kernel),
        }
    }

    pub fn witness(&self) -> Witness {
        let mut witness = MaybeUninit::uninit();
        // SAFETY: the kernel assigns the complete C-layout witness.
        unsafe {
            opus_e3_witness(self.0.as_ptr(), witness.as_mut_ptr());
            witness.assume_init()
        }
    }

    pub fn stock_validates(&self) -> bool {
        // SAFETY: this live body stays exclusively owned for OCCT validation.
        unsafe { opus_e5_stock_verdict(self.0.as_ptr()) == 1 }
    }

    pub fn validation_verdicts(&self, defect: u32) -> (bool, bool) {
        assert!(defect <= 2);
        // SAFETY: native validation works on a private copy of the live body.
        let value = unsafe { opus_e5_validate_damage(self.0.as_ptr(), defect) };
        assert!(value < 4);
        (value & 1 != 0, value & 2 != 0)
    }

    pub fn export(&self, path: &Path) {
        let path = CString::new(path.to_str().expect("UTF-8 path")).expect("no nul");
        // SAFETY: the live body and terminated path remain valid until return.
        assert_eq!(unsafe { opus_e3_brep(self.0.as_ptr(), path.as_ptr()) }, 1);
    }

}

impl Drop for Body {
    fn drop(&mut self) {
        // SAFETY: each opaque body wrapper has one owner.
        unsafe { opus_e3_drop(self.0.as_ptr()) }
    }
}

pub fn tick() -> u64 {
    // SAFETY: no inputs required.
    unsafe { opus_e3_now() }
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
    unsafe { opus_e5_lifetimes(output.as_mut_ptr()) };
    output
}

pub fn trim() -> [u64; 4] {
    let mut output = [0; 4];
    // SAFETY: Windows heaps are compacted at drained worker boundaries.
    unsafe { opus_e5_trim(output.as_mut_ptr()) };
    output
}
