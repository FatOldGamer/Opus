use super::{Bytes, Error, NativeBytes};
use std::ffi::c_void;
use std::ptr::{self, NonNull};

#[repr(C)]
#[derive(Default)]
struct Metrics {
    volume: f64,
    faces: usize,
    edges: usize,
    solids: usize,
    valid: i32,
}

unsafe extern "C" {
    fn opus_sweep(
        points: *const [f64; 2],
        n: usize,
        amount: f64,
        revolve: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_holes(
        body: *const c_void,
        centers: *const [f64; 2],
        n: usize,
        diameter: f64,
        depth: f64,
        through: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_edge_finish(
        body: *const c_void,
        size: f64,
        chamfer: i32,
        rear: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_serialize(body: *const c_void, out: *mut Bytes) -> i32;
    fn opus_measure(body: *const c_void, out: *mut Metrics, cylinders: *mut Bytes) -> i32;
    fn opus_shape_free(body: *mut c_void);
}

fn status(code: i32) -> Result<(), Error> {
    match code {
        0 => Ok(()),
        1 => Err(Error::InvalidArgument),
        3 => Err(Error::AllocationFailure),
        _ => Err(Error::KernelFailure),
    }
}
pub struct Shape(NonNull<c_void>);
impl Drop for Shape {
    fn drop(&mut self) {
        // SAFETY: this unique owner releases its allocation in the originating C++ library.
        unsafe { opus_shape_free(self.0.as_ptr()) }
    }
}

fn shape(create: impl FnOnce(*mut *mut c_void) -> i32) -> Result<Shape, Error> {
    let mut out = ptr::null_mut();
    status(create(&mut out))?;
    NonNull::new(out).map(Shape).ok_or(Error::KernelFailure)
}
fn bytes(fill: impl FnOnce(*mut Bytes) -> i32) -> Result<Vec<u8>, Error> {
    let mut out = NativeBytes(Bytes {
        data: ptr::null_mut(),
        size: 0,
    });
    status(fill(&mut out.0))?;
    if out.0.size == 0 {
        return Ok(Vec::new());
    }
    if out.0.data.is_null() || out.0.size > isize::MAX as usize {
        return Err(Error::KernelFailure);
    }
    // SAFETY: the successful call transfers an initialized byte array, retained through the copy.
    Ok(unsafe { std::slice::from_raw_parts(out.0.data, out.0.size) }.to_vec())
}

pub struct Measurement {
    pub volume: f64,
    pub faces: usize,
    pub edges: usize,
    pub solids: usize,
    pub valid: bool,
    pub holes: Vec<[f64; 3]>,
}

impl Shape {
    pub fn sweep(points: &[[f64; 2]], amount: f64, revolve: bool) -> Result<Self, Error> {
        // SAFETY: the point array and output slot remain valid throughout the call.
        shape(|out| unsafe {
            opus_sweep(points.as_ptr(), points.len(), amount, revolve.into(), out)
        })
    }
    pub fn holes(
        &self,
        centers: &[[f64; 2]],
        diameter: f64,
        depth: Option<f64>,
    ) -> Result<Self, Error> {
        // SAFETY: the borrowed input shape and point slice outlive this synchronous call.
        shape(|out| unsafe {
            opus_holes(
                self.0.as_ptr(),
                centers.as_ptr(),
                centers.len(),
                diameter,
                depth.unwrap_or_default(),
                depth.is_none().into(),
                out,
            )
        })
    }
    pub fn finish(&self, size: f64, chamfer: bool, rear: bool) -> Result<Self, Error> {
        // SAFETY: the native operation copies the input and transfers a fresh result.
        shape(|out| unsafe {
            opus_edge_finish(self.0.as_ptr(), size, chamfer.into(), rear.into(), out)
        })
    }
    pub fn brep(&self) -> Result<Vec<u8>, Error> {
        // SAFETY: the borrowed shape remains valid during serialization.
        bytes(|out| unsafe { opus_serialize(self.0.as_ptr(), out) })
    }
    pub fn measure(&self) -> Result<Measurement, Error> {
        let mut m = Metrics::default();
        // SAFETY: both result slots are writable and the shape is alive.
        let data = bytes(|out| unsafe { opus_measure(self.0.as_ptr(), &mut m, out) })?;
        if data.len() % 24 != 0 {
            return Err(Error::KernelFailure);
        }
        let holes = data
            .chunks_exact(24)
            .map(|p| {
                std::array::from_fn(|i| f64::from_ne_bytes(p[8 * i..8 * i + 8].try_into().unwrap()))
            })
            .collect();
        Ok(Measurement {
            volume: m.volume,
            faces: m.faces,
            edges: m.edges,
            solids: m.solids,
            valid: m.valid != 0,
            holes,
        })
    }
}
