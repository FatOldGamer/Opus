use super::{Bytes, Error, NativeBytes};
use std::ffi::{CStr, c_char, c_void};
use std::ptr::{self, NonNull};
use std::sync::atomic::{AtomicBool, Ordering};
mod topology;
pub use topology::decode as decode_topology;
pub use topology::{Change, Member, Topology};
mod transport;
pub use transport::FrozenShape;
#[repr(C)]
#[derive(Clone, Copy)]
struct Cancel {
    poll: Option<extern "C" fn(*const c_void) -> i32>,
    context: *const c_void,
}
extern "C" fn poll(p: *const c_void) -> i32 {
    // SAFETY: with_cancel retains the borrowed AtomicBool throughout the synchronous native call.
    i32::from(unsafe { &*p.cast::<AtomicBool>() }.load(Ordering::Acquire))
}
thread_local! {
    static POLLER:std::cell::Cell<Option<Cancel>>=const{std::cell::Cell::new(None)};
}
/// Used by the supervisor without sending the parent's address to a worker.
pub fn cancel_requested() -> bool {
    POLLER
        .get()
        .is_some_and(|c| c.poll.is_some_and(|f| f(c.context) != 0))
}
pub fn with_cancel<T>(flag: &AtomicBool, run: impl FnOnce() -> T) -> T {
    // SAFETY: the atomic flag is valid for this entire scope and can be polled from any OCCT worker.
    unsafe {
        scoped_cancel(
            Cancel {
                poll: Some(poll),
                context: std::ptr::from_ref(flag).cast(),
            },
            run,
        )
    }
}
unsafe fn scoped_cancel<T>(callback: Cancel, run: impl FnOnce() -> T) -> T {
    struct Reset(Cancel, Option<Cancel>);
    impl Drop for Reset {
        fn drop(&mut self) {
            // SAFETY: restore the previous thread-local callback before its enclosing guard expires.
            unsafe { opus_set_cancel(self.0) };
            POLLER.set(self.1);
        }
    }
    // SAFETY: callbacks cannot escape this thread-local scope; OCCT joins its work before returning.
    let _reset = Reset(
        unsafe { opus_set_cancel(callback) },
        POLLER.replace(Some(callback)),
    );
    run()
}

#[repr(C)]
#[derive(Default)]
struct Metrics {
    volume: f64,
    faces: usize,
    edges: usize,
    solids: usize,
    valid: i32,
}

#[repr(C)]
struct PathSpan {
    count: usize,
    xyz: [[f64; 3]; 3],
}

unsafe extern "C" {
    fn opus_face_hole(
        body: *const c_void,
        support: *const usize,
        centres: *const [f64; 3],
        count: usize,
        diameter: f64,
        depth: f64,
        through: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_bore_info(body: *const c_void, count: usize, out: *mut [f64; 10]) -> i32;
    fn opus_offset(body: *const c_void, distance: f64, rounded: i32, out: *mut *mut c_void) -> i32;
    fn opus_draft(
        body: *const c_void,
        faces: *const Member,
        count: usize,
        neutral: *const usize,
        pull: *const f64,
        degrees: f64,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_shell(
        body: *const c_void,
        openings: *const Member,
        count: usize,
        thickness: f64,
        outward: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_loft(xyz: *const [f64; 3], count: usize, n: usize, out: *mut *mut c_void) -> i32;
    fn opus_path_sweep(
        p: *const [f64; 2],
        n: usize,
        path: *const PathSpan,
        spans: usize,
        axis: *const f64,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_set_cancel(next: Cancel) -> Cancel;
    fn opus_distinct(a: *const c_void, b: *const c_void) -> i32;
    fn opus_localized_cut(body: *const c_void) -> i32;
    fn opus_bisect(body: *const c_void, x: f64, out: *mut *mut c_void) -> i32;
    fn opus_remove_strip_x(
        body: *const c_void,
        left: f64,
        right: f64,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_combine(
        target: *const c_void,
        tool: *const c_void,
        mode: usize,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_select_solid(
        body: *const c_void,
        index: usize,
        orientation: usize,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_mass_bounds(body: *const c_void, out: *mut f64) -> i32;
    fn opus_mirror(
        body: *const c_void,
        point: *const f64,
        normal: *const f64,
        keep: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_linear_pattern(
        body: *const c_void,
        direction: *const f64,
        step: f64,
        count: usize,
        failed: *mut u32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_circular_pattern(
        body: *const c_void,
        point: *const f64,
        direction: *const f64,
        angle: f64,
        count: usize,
        failed: *mut u32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_sweep(
        points: *const [f64; 2],
        n: usize,
        amount: f64,
        revolve: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_prism(
        points: *const [f64; 2],
        n: usize,
        height: f64,
        frame: *const f64,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_plane(body: *const c_void, index: usize, orientation: usize, out: *mut f64) -> i32;
    fn opus_curvature(body: *const c_void, index: usize, orientation: usize, out: *mut f64) -> i32;
    fn opus_cut(
        body: *const c_void,
        centers: *const [f64; 2],
        n: usize,
        diameter: f64,
        depth: f64,
        through: i32,
        localize: i32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_edge_finish(
        body: *const c_void,
        size: f64,
        chamfer: i32,
        index: usize,
        orientation: usize,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_finish_edges(
        body: *const c_void,
        edges: *const Member,
        count: usize,
        supports: *const Member,
        groups: *const usize,
        first: f64,
        second: f64,
        chamfer: i32,
        failed: *mut u32,
        out: *mut *mut c_void,
    ) -> i32;
    fn opus_serialize(body: *const c_void, out: *mut Bytes) -> i32;
    fn opus_properties(body: *const c_void, out: *mut Metrics, cylinders: *mut Bytes) -> i32;
    fn opus_max_validation_threads() -> i32;
    fn opus_kernel_version() -> *const c_char;
    fn opus_kernel_tolerance() -> f64;
    fn opus_validate(body: *const c_void, slots: i32, valid: *mut i32) -> i32;
    fn opus_shape_free(body: *mut c_void);
}

pub fn max_validation_threads() -> usize {
    // SAFETY: this returns a positive constant without accessing OCCT state.
    let limit = unsafe { opus_max_validation_threads() };
    assert!(limit > 0);
    limit as usize
}

pub fn kernel_version() -> &'static str {
    // SAFETY: the shim returns a NUL-terminated static string literal.
    unsafe { CStr::from_ptr(opus_kernel_version()) }
        .to_str()
        .expect("ASCII OCCT version")
}

pub fn kernel_tolerance() -> f64 {
    // SAFETY: Precision::Confusion is a scalar constant.
    unsafe { opus_kernel_tolerance() }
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

pub struct Properties {
    pub volume: f64,
    pub faces: usize,
    pub edges: usize,
    pub solids: usize,
    pub holes: Vec<[f64; 3]>,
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
    pub fn distinct(&self, other: &Self) -> bool {
        // SAFETY: both immutable bodies are alive for the synchronous comparison.
        unsafe { opus_distinct(self.0.as_ptr(), other.0.as_ptr()) == 1 }
    }
    pub fn localized_cut(&self) -> bool {
        // SAFETY: the owner holds the shape for the duration of this read.
        unsafe { opus_localized_cut(self.0.as_ptr()) == 1 }
    }
    pub fn bisect(&self, x: f64) -> Result<Self, Error> {
        // SAFETY: synchronous native call returning an independently owned shape.
        shape(|out| unsafe { opus_bisect(self.0.as_ptr(), x, out) })
    }
    pub fn remove_strip_x(&self, left: f64, right: f64) -> Result<Self, Error> {
        // SAFETY: the live body is borrowed for this call and the result
        // is independently owned. Only finite ordered bounds are accepted.
        shape(|out| unsafe { opus_remove_strip_x(self.0.as_ptr(), left, right, out) })
    }
    /// Union (0), difference (1) or intersection (2), with target-side history.
    pub fn combine(&self, tool: &Self, mode: usize) -> Result<Self, Error> {
        // SAFETY: both immutable inputs stay alive for this synchronous call.
        // The shim copies both, validates the mode and returns a fresh allocation.
        shape(|out| unsafe { opus_combine(self.0.as_ptr(), tool.0.as_ptr(), mode, out) })
    }
    /// Keep only the solid uniquely incident on the indicated local face.
    pub fn select_solid(&self, [index, orientation]: Member) -> Result<Self, Error> {
        // SAFETY: the live body is borrowed until the call returns. The shim
        // checks the face index and returns a separately owned solid.
        shape(|out| unsafe { opus_select_solid(self.0.as_ptr(), index, orientation, out) })
    }
    /// Axis-aligned minimum, maximum and uniform-density centre of mass.
    pub fn mass_bounds(&self) -> Result<[f64; 9], Error> {
        let mut out = [0.; 9];
        // SAFETY: the live body is borrowed throughout the call. The native
        // function writes exactly nine doubles on success and keeps no pointer.
        status(unsafe { opus_mass_bounds(self.0.as_ptr(), out.as_mut_ptr()) })?;
        if !out.iter().all(|v| v.is_finite()) || (0..3).any(|i| out[i] > out[i + 3]) {
            return Err(Error::KernelFailure);
        }
        Ok(out)
    }
    pub fn mirror(&self, point: [f64; 3], normal: [f64; 3], keep: bool) -> Result<Self, Error> {
        // SAFETY: the source and both three-double arrays stay alive for the call.
        // The output slot receives a separately owned shape on success.
        shape(|out| unsafe {
            opus_mirror(
                self.0.as_ptr(),
                point.as_ptr(),
                normal.as_ptr(),
                keep.into(),
                out,
            )
        })
    }
    pub fn linear_pattern(
        &self,
        direction: [f64; 3],
        step: f64,
        count: usize,
    ) -> Result<Self, Error> {
        // SAFETY: the source, three direction coordinates and both output slots
        // live through the synchronous call. Only success transfers ownership.
        Self::pattern(count, |failed, out| unsafe {
            opus_linear_pattern(
                self.0.as_ptr(),
                direction.as_ptr(),
                step,
                count,
                failed,
                out,
            )
        })
    }
    pub fn circular_pattern(
        &self,
        point: [f64; 3],
        direction: [f64; 3],
        angle: f64,
        count: usize,
    ) -> Result<Self, Error> {
        // SAFETY: both three-double arrays and the borrowed source live through
        // this call. The native side writes no partial shape on a failed copy.
        Self::pattern(count, |failed, out| unsafe {
            opus_circular_pattern(
                self.0.as_ptr(),
                point.as_ptr(),
                direction.as_ptr(),
                angle,
                count,
                failed,
                out,
            )
        })
    }
    fn pattern(
        count: usize,
        place: impl FnOnce(*mut u32, *mut *mut c_void) -> i32,
    ) -> Result<Self, Error> {
        let mut failed = 0;
        let mut out = ptr::null_mut();
        let code = place(&mut failed, &mut out);
        if code == 4 && (1..count).contains(&(failed as usize)) {
            return Err(Error::CopyFailed(failed));
        }
        status(code)?;
        NonNull::new(out).map(Shape).ok_or(Error::KernelFailure)
    }
    pub fn sweep(points: &[[f64; 2]], amount: f64, revolve: bool) -> Result<Self, Error> {
        // SAFETY: the point array and output slot remain valid throughout the call.
        shape(|out| unsafe {
            opus_sweep(points.as_ptr(), points.len(), amount, revolve.into(), out)
        })
    }
    /// Ordered sections. A column is one correspondence, never a nearest-point search.
    pub fn loft(sections: &[Vec<[f64; 3]>]) -> Result<Self, Error> {
        let count = sections.len();
        let n = sections.first().map_or(0, Vec::len);
        if !(2..=32).contains(&count)
            || !(3..=256).contains(&n)
            || sections.iter().any(|s| s.len() != n)
        {
            return Err(Error::InvalidArgument);
        }
        let points: Vec<_> = sections.iter().flatten().copied().collect();
        // SAFETY: the two bounded dimensions describe exactly count * n contiguous
        // XYZ triples. The call borrows them synchronously and returns an owned solid.
        shape(|out| unsafe { opus_loft(points.as_ptr(), count, n, out) })
    }
    pub fn path_sweep(
        profile: &[[f64; 2]],
        path: &[Vec<[f64; 3]>],
        x_axis: [f64; 3],
    ) -> Result<Self, Error> {
        if !(1..=32).contains(&path.len()) || !(3..=256).contains(&profile.len()) {
            return Err(Error::InvalidArgument);
        }
        let mut spans = Vec::with_capacity(path.len());
        for points in path {
            let count = points.len();
            if !(2..=3).contains(&count) {
                return Err(Error::InvalidArgument);
            }
            let mut xyz = [[0.; 3]; 3];
            xyz[..count].copy_from_slice(points);
            spans.push(PathSpan { count, xyz });
        }
        // SAFETY: profile, C-layout spans and three axis coordinates stay alive
        // during the synchronous call. Only a complete solid changes ownership.
        shape(|out| unsafe {
            opus_path_sweep(
                profile.as_ptr(),
                profile.len(),
                spans.as_ptr(),
                spans.len(),
                x_axis.as_ptr(),
                out,
            )
        })
    }
    pub fn prism(points: &[[f64; 2]], height: f64, frame: &[f64; 9]) -> Result<Self, Error> {
        // SAFETY: the point slice, nine frame values and out pointer outlive the synchronous call.
        shape(|out| unsafe {
            opus_prism(points.as_ptr(), points.len(), height, frame.as_ptr(), out)
        })
    }
    pub fn plane(&self, [i, o]: Member) -> Result<[[f64; 3]; 2], Error> {
        let mut a = [0.; 6];
        // SAFETY: the native call validates the member and writes six doubles into owned storage.
        status(unsafe { opus_plane(self.0.as_ptr(), i, o, a.as_mut_ptr()) })?;
        Ok([[a[0], a[1], a[2]], [a[3], a[4], a[5]]])
    }
    /// Radius (negative on the inside of a cavity) and cylinder axis, zero axis for a sphere.
    pub fn curvature(&self, [i, o]: Member) -> Result<[f64; 4], Error> {
        let mut a = [0.; 4];
        // SAFETY: the live body owns the face. The shim writes exactly four doubles on success.
        status(unsafe { opus_curvature(self.0.as_ptr(), i, o, a.as_mut_ptr()) })?;
        Ok(a)
    }
    pub fn holes(
        &self,
        centers: &[[f64; 2]],
        diameter: f64,
        depth: Option<f64>,
    ) -> Result<Self, Error> {
        self.cut(centers, diameter, depth, true)
    }
    pub fn cut(
        &self,
        centers: &[[f64; 2]],
        diameter: f64,
        depth: Option<f64>,
        localize: bool,
    ) -> Result<Self, Error> {
        // SAFETY: the borrowed input shape and point slice outlive this synchronous call.
        shape(|out| unsafe {
            opus_cut(
                self.0.as_ptr(),
                centers.as_ptr(),
                centers.len(),
                diameter,
                depth.unwrap_or_default(),
                depth.is_none().into(),
                localize.into(),
                out,
            )
        })
    }
    /// Simultaneous disjoint openings on one pinned surface. A through
    /// cut uses the actual stock thickness and never accepts a blind depth.
    pub fn face_hole(
        &self,
        support: Member,
        centres: &[[f64; 3]],
        diameter: f64,
        depth: f64,
        through: bool,
    ) -> Result<Self, Error> {
        if !(1..=256).contains(&centres.len())
            || !centres.iter().flatten().all(|n| n.is_finite())
            || !diameter.is_finite()
            || diameter <= 0.
            || !depth.is_finite()
            || (through && depth != 0.)
            || (!through && depth <= 0.)
        {
            return Err(Error::InvalidArgument);
        }
        // SAFETY: the live body, one member and count contiguous xyz
        // triples remain borrowed throughout the call. The result is owned.
        shape(|out| unsafe {
            opus_face_hole(
                self.0.as_ptr(),
                support.as_ptr(),
                centres.as_ptr(),
                centres.len(),
                diameter,
                depth,
                through.into(),
                out,
            )
        })
    }

    /// Native results in tool order: entry, inward axis, end and volume loss.
    pub fn bore_info(&self, count: usize) -> Result<Vec<[f64; 10]>, Error> {
        if !(1..=256).contains(&count) {
            return Err(Error::InvalidArgument);
        }
        let mut rows = vec![[0.0; 10]; count];
        // SAFETY: the synchronous accessor checks the requested count and
        // writes exactly count rows into an exclusively borrowed buffer.
        status(unsafe { opus_bore_info(self.0.as_ptr(), count, rows.as_mut_ptr()) })?;
        if !rows.iter().flatten().all(|v| v.is_finite()) {
            return Err(Error::KernelFailure);
        }
        Ok(rows)
    }

    /// Move every face by a signed distance along the outward normal.
    /// Where neighbouring faces separate, choose round or sharp joins explicitly.
    pub fn offset(&self, distance: f64, round: bool) -> Result<Self, Error> {
        if !distance.is_finite() || distance == 0. {
            return Err(Error::InvalidArgument);
        }
        // SAFETY: the shim works on a deep copy and transfers only a complete result.
        shape(|out| unsafe { opus_offset(self.0.as_ptr(), distance, round.into(), out) })
    }

    /// Tilt planar faces about a neutral face or edge. Positive angles remove
    /// material in the pull direction. All indices belong to this input shape.
    pub fn draft(
        &self,
        faces: &[Member],
        neutral: Member,
        pull: [f64; 3],
        angle_deg: f64,
    ) -> Result<Self, Error> {
        if !(1..=256).contains(&faces.len())
            || !angle_deg.is_finite()
            || angle_deg.abs() >= 90.
            || angle_deg == 0.
            || !pull.iter().all(|n| n.is_finite())
            || pull == [0.; 3]
        {
            return Err(Error::InvalidArgument);
        }
        // SAFETY: the live body, contiguous input pairs, neutral pair and
        // direction triple are borrowed only during this synchronous call.
        shape(|out| unsafe {
            opus_draft(
                self.0.as_ptr(),
                faces.as_ptr(),
                faces.len(),
                neutral.as_ptr(),
                pull.as_ptr(),
                angle_deg,
                out,
            )
        })
    }

    /// Remove selected faces and offset the other faces by the requested amount.
    pub fn shell(&self, openings: &[Member], thickness: f64, outward: bool) -> Result<Self, Error> {
        if !(1..=256).contains(&openings.len()) || !thickness.is_finite() || thickness <= 0. {
            return Err(Error::InvalidArgument);
        }
        // SAFETY: this synchronous call borrows a live shape and the exact
        // number of contiguous size_t pairs. The returned shape is owned.
        shape(|out| unsafe {
            opus_shell(
                self.0.as_ptr(),
                openings.as_ptr(),
                openings.len(),
                thickness,
                i32::from(outward),
                out,
            )
        })
    }
    /// One native builder for all fragments. A missing second size denotes
    /// a fillet. The support at each position belongs to the first distance.
    pub fn finish_edges(
        &self,
        edges: &[Member],
        supports: &[Member],
        groups: &[usize],
        first: f64,
        second: Option<f64>,
    ) -> Result<Self, Error> {
        let n = edges.len();
        if !(1..=256).contains(&n) || supports.len() != n || groups.len() != n {
            return Err(Error::InvalidArgument);
        }
        let mut failed = u32::MAX;
        let mut out = ptr::null_mut();
        // SAFETY: all three slices contain exactly n entries and the source
        // and output slots live through this synchronous call. Only a complete
        // result transfers ownership of a shape.
        let code = unsafe {
            opus_finish_edges(
                self.0.as_ptr(),
                edges.as_ptr(),
                n,
                supports.as_ptr(),
                groups.as_ptr(),
                first,
                second.unwrap_or(0.),
                second.is_some().into(),
                &mut failed,
                &mut out,
            )
        };
        if (failed as usize) < n {
            match code {
                4 => return Err(Error::EdgeFailed(failed)),
                5 => return Err(Error::EdgeAmbiguous(failed)),
                _ => {}
            }
        }
        status(code)?;
        NonNull::new(out).map(Shape).ok_or(Error::KernelFailure)
    }

    pub fn finish(&self, size: f64, chamfer: bool, member: Member) -> Result<Self, Error> {
        // SAFETY: the native operation copies the input and transfers a fresh result.
        shape(|out| unsafe {
            opus_edge_finish(
                self.0.as_ptr(),
                size,
                chamfer.into(),
                member[0],
                member[1],
                out,
            )
        })
    }
    pub fn brep(&self) -> Result<Vec<u8>, Error> {
        // SAFETY: the borrowed shape remains valid during serialization.
        bytes(|out| unsafe { opus_serialize(self.0.as_ptr(), out) })
    }
    pub fn measure(&self) -> Result<Measurement, Error> {
        self.measure_budgeted(|| (1, ()))
    }

    /// The caller holds its own slot. Borrow helpers only during the synchronous
    /// native check, never while computing mass or transferring the results.
    pub fn measure_budgeted<G>(
        &self,
        grant: impl FnOnce() -> (usize, G),
    ) -> Result<Measurement, Error> {
        let p = self.properties()?;
        let valid = self.validate_budgeted(grant)?;
        Ok(Measurement {
            volume: p.volume,
            faces: p.faces,
            edges: p.edges,
            solids: p.solids,
            valid,
            holes: p.holes,
        })
    }

    pub fn validate_budgeted<G>(&self, grant: impl FnOnce() -> (usize, G)) -> Result<bool, Error> {
        let (slots, _helpers) = grant();
        let count = i32::try_from(slots).map_err(|_| Error::InvalidArgument)?;
        let mut valid = 0;
        // SAFETY: no pointer is retained and OCCT joins helpers before returning.
        status(unsafe { opus_validate(self.0.as_ptr(), count, &mut valid) })?;
        Ok(valid != 0)
    }

    pub fn properties(&self) -> Result<Properties, Error> {
        let mut m = Metrics::default();
        // SAFETY: both result slots are writable and the shape is alive.
        let data = bytes(|out| unsafe { opus_properties(self.0.as_ptr(), &mut m, out) })?;
        if data.len() % 24 != 0 {
            return Err(Error::KernelFailure);
        }
        let holes = data
            .chunks_exact(24)
            .map(|p| {
                std::array::from_fn(|i| f64::from_ne_bytes(p[8 * i..8 * i + 8].try_into().unwrap()))
            })
            .collect();
        Ok(Properties {
            volume: m.volume,
            faces: m.faces,
            edges: m.edges,
            solids: m.solids,
            holes,
        })
    }
}

#[cfg(test)]
mod combine_tests {
    use super::*;

    fn block(a: f64, b: f64) -> Shape {
        Shape::sweep(&[[a, 0.], [b, 0.], [b, 10.], [a, 10.]], 10., false).unwrap()
    }

    fn check(s: &Shape, n: usize, volume: f64, left: f64, right: f64) {
        let m = s.measure().unwrap();
        assert!(m.valid && (m.volume - volume).abs() < 1e-7);
        assert_eq!(m.solids, n);
        let extents = [left, 0., 0., right, 10., 10., (left + right) / 2., 5., 5.];
        for (x, y) in s.mass_bounds().unwrap().into_iter().zip(extents) {
            assert!((x - y).abs() < 1e-7);
        }
    }

    #[test]
    fn booleans_preserve_both_operands_and_reject_empty_material() {
        let a = block(0., 10.);
        let b = block(5., 15.);
        let before = (a.brep().unwrap(), b.brep().unwrap());
        for (mode, left, right) in [(0, 0., 15.), (1, 0., 5.), (2, 5., 10.)] {
            let result = a.combine(&b, mode).unwrap();
            check(&result, 1, (right - left) * 100., left, right);
            assert_eq!(
                result.topology().unwrap().history.len(),
                a.topology().unwrap().kinds.len()
            );
        }
        assert!(matches!(a.combine(&b, 3), Err(Error::InvalidArgument)));
        assert!(matches!(a.combine(&a, 0), Err(Error::InvalidArgument)));
        assert!(a.combine(&block(10., 15.), 2).is_err());
        assert!(a.combine(&block(-5., 15.), 1).is_err());
        with_cancel(&AtomicBool::new(true), || {
            assert!(a.combine(&b, 1).is_err())
        });
        assert_eq!((a.brep().unwrap(), b.brep().unwrap()), before);
    }

    #[test]
    fn split_selection_keeps_only_the_incident_solid_and_its_members() {
        let a = block(0., 10.);
        let t = a.topology().unwrap();
        let pair = a.combine(&block(4., 6.), 1).unwrap();
        check(&pair, 2, 800., 0., 10.);
        let split = pair.topology().unwrap();
        let side = |i: usize| {
            let history = &split.history[t.walls[i][0][0]];
            history
                .retained
                .or_else(|| history.modified.first().copied())
                .unwrap()
        };
        let (left, right) = (side(3), side(1));
        for (keep, lose, x) in [(left, right, 0.), (right, left, 6.)] {
            let part = pair.select_solid(keep).unwrap();
            check(&part, 1, 400., x, x + 4.);
            let selected = part.topology().unwrap();
            assert_eq!(selected.history.len(), split.kinds.len());
            assert!(selected.history[lose[0]].deleted);
            assert!(selected.history[lose[0]].retained.is_none());
            let m = selected.history[keep[0]].retained.unwrap();
            assert_eq!(part.witness(m).unwrap(), pair.witness(keep).unwrap());
        }
        for bad in [[0, 0], [1, 0], [left[0], 2], [usize::MAX, 0]] {
            assert!(matches!(
                pair.select_solid(bad),
                Err(Error::InvalidArgument)
            ));
        }
        check(&pair.combine(&block(1., 9.), 2).unwrap(), 2, 600., 1., 9.);
        check(&block(1., 9.).combine(&pair, 2).unwrap(), 2, 600., 1., 9.);
    }
}

#[cfg(test)]
mod offset_tests {
    use super::*;
    use std::{collections::BTreeSet, f64::consts::PI};

    fn block() -> Shape {
        Shape::sweep(&[[0., 0.], [40., 0.], [40., 24.], [0., 24.]], 10., false).unwrap()
    }

    #[test]
    fn offset_sharp_intersections_follow_both_incident_faces() {
        let input = block();
        let original = input.brep().unwrap();
        let t = input.topology().unwrap();
        for (d, round) in [(1., false), (-1., false), (-1., true)] {
            let body = input.offset(d, round).unwrap();
            let result = body.topology().unwrap();
            let m = body.measure().unwrap();
            let volume = (40. + 2. * d) * (24. + 2. * d) * (10. + 2. * d);
            assert!(m.valid && (m.volume - volume).abs() < 1e-7);
            assert_eq!((m.faces, m.edges, m.solids), (6, 12, 1));
            let mut images = BTreeSet::new();
            for (i, &kind) in t.kinds.iter().enumerate() {
                if matches!(kind, 4 | 6) {
                    let change = &result.history[i];
                    assert!(!change.deleted && change.generated.is_empty());
                    assert!(change.retained.is_none());
                    assert_eq!(change.modified.len(), 1);
                    let j = change.modified[0][0];
                    assert!(images.insert(j));
                    assert_eq!(result.kinds[j], kind);
                }
            }
            assert_eq!(images.len(), 18);
            let edge = result.history[t.ends[1][0].unwrap()[0]].modified[0];
            let [_, len, _, y, z] = body.witness(edge).unwrap();
            assert!((len - 40. - 2. * d).abs() < 1e-7);
            assert!((y + d).abs() < 1e-7 && (z + d).abs() < 1e-7);
        }
        assert_eq!(input.brep().unwrap(), original);
    }

    #[test]
    fn offset_round_does_not_bind_source_edges_to_tangent_edges() {
        let input = block();
        let t = input.topology().unwrap();
        let body = input.offset(1., true).unwrap();
        let result = body.topology().unwrap();
        let m = body.measure().unwrap();
        let volume = 9600. + 3200. + PI * (74. + 4. / 3.);
        assert!(m.valid && (m.volume - volume).abs() < 1e-7);
        assert_eq!((m.faces, m.solids), (26, 1));
        let mut images = BTreeSet::new();
        for (i, &kind) in t.kinds.iter().enumerate() {
            if !matches!(kind, 6 | 7) {
                continue;
            }
            let change = &result.history[i];
            assert!(change.deleted && change.retained.is_none() && change.modified.is_empty());
            assert_eq!(change.generated.len(), 1);
            let j = change.generated[0][0];
            assert!(images.insert(j));
            assert_eq!(result.kinds[j], 4);
            let [r, x, y, z] = body.curvature([j, 0]).unwrap();
            assert!((r - 1.).abs() < 1e-7);
            assert_eq!(body.curvature([j, 1]).unwrap(), [r, x, y, z]);
            if kind == 6 {
                assert!((x * x + y * y + z * z - 1.).abs() < 1e-10);
            } else {
                assert_eq!([x, y, z], [0.; 3]);
                let [_, mass, x, y, z] = input.witness([i, 0]).unwrap();
                assert_eq!(mass, 0.);
                assert!([0., 40.].contains(&x) && [0., 24.].contains(&y) && [0., 10.].contains(&z));
            }
        }
        assert_eq!(images.len(), 20);
        let hole = input.holes(&[[20., 12.]], 6., None).unwrap();
        let radii: Vec<_> = (1..hole.topology().unwrap().kinds.len())
            .filter_map(|i| hole.curvature([i, 0]).ok())
            .collect();
        assert_eq!(radii.len(), 1);
        assert!((radii[0][0] + 3.).abs() < 1e-7);
    }

    #[test]
    fn offset_integrates_spherical_trims_in_3d_after_translation_and_transfer() {
        for (x, y, l, w, h, r) in [
            (-12., 20., 30., 10., 5., 2.),
            (0., 0., 40., 24., 1., 0.25),
            (0., 0., 41., 25., 11., 1.5),
        ] {
            let profile = [[x, y], [x + l, y], [x + l, y + w], [x, y + w]];
            let base = Shape::sweep(&profile, h, false).unwrap();
            let body = base.offset(r, true).unwrap();
            let volume = l * w * h
                + 2. * r * (l * w + w * h + l * h)
                + PI * r * r * (l + w + h + 4. * r / 3.);
            assert!((body.measure().unwrap().volume - volume).abs() < 1e-7);
            let copy = Shape::thaw(&body.freeze().unwrap()).unwrap();
            assert!((copy.measure().unwrap().volume - volume).abs() < 1e-7);
        }
    }

    #[test]
    fn offset_refuses_collapse_and_preserves_input_on_cancellation() {
        let input = block();
        let original = input.brep().unwrap();
        let cap = input.topology().unwrap().ends[0][0].unwrap();
        for member in [cap, [0, 0], [cap[0], 3], [usize::MAX, 0]] {
            assert_eq!(input.curvature(member), Err(Error::InvalidArgument));
        }
        for round in [true, false] {
            for d in [0., 1e-8, -5., -6., -15., f64::NAN, f64::INFINITY] {
                assert!(matches!(
                    input.offset(d, round),
                    Err(Error::InvalidArgument)
                ));
            }
            let stop = AtomicBool::new(true);
            let attempt = || input.offset(1., round);
            assert!(with_cancel(&stop, attempt).is_err());
            assert!(attempt().unwrap().measure().unwrap().valid);
            assert_eq!(input.brep().unwrap(), original);
        }
    }
}

#[cfg(test)]
#[test]
fn bore_capsule_preserves_tool_observations_and_identity() {
    let input = Shape::sweep(&[[0., 0.], [8., 0.], [8., 10.], [0., 10.]], 6., false).unwrap();
    let before = input.brep().unwrap();
    let front = input.topology().unwrap().walls[0][0];
    let centres = [[2., 0., 3.], [6., 0., 3.]];
    for (depth, through) in [(3., false), (0., true)] {
        let make = || input.face_hole(front, &centres, 2., depth, through);
        assert!(with_cancel(&AtomicBool::new(true), make).is_err());
        let body = make().unwrap();
        let t = body.topology().unwrap();
        let observations = body.bore_info(2).unwrap();
        assert_eq!(body.bore_info(1), Err(Error::InvalidArgument));
        for (i, p) in centres.iter().enumerate() {
            assert_eq!(t.ends[i + 1][0], Some(t.walls[i][0]));
            assert_eq!(t.ends[i + 1][1].is_none(), through);
            let row = observations[i];
            assert_eq!(&row[..3], p);
            assert_eq!(&row[3..6], &[0., 1., 0.]);
            let h = if through { 10. } else { depth };
            assert!((row[7] - h).abs() < 1e-7);
            assert!((row[9] - h * std::f64::consts::PI).abs() < 1e-7);
        }
        let copy = Shape::thaw_transport(&body.freeze_transport().unwrap()).unwrap();
        assert_eq!(copy.topology().unwrap(), t);
        assert_eq!(copy.bore_info(2).unwrap(), observations);
        assert_eq!(input.brep().unwrap(), before);
    }
}

#[cfg(test)]
mod draft_tests {
    use super::*;

    fn block() -> Shape {
        Shape::sweep(&[[0., 0.], [40., 0.], [40., 24.], [0., 24.]], 10., false).unwrap()
    }

    fn image(t: &Topology, member: Member) -> Member {
        let change = &t.history[member[0]];
        assert!(!change.deleted && change.generated.is_empty());
        match (change.retained.as_ref(), change.modified.as_slice()) {
            (Some(id), []) | (None, [id]) => *id,
            _ => panic!("missing or ambiguous image"),
        }
    }

    #[test]
    fn draft_follows_walls_and_preserves_a_fixed_edge_or_plane() {
        let input = block();
        let original = input.brep().unwrap();
        let t = input.topology().unwrap();
        let front = t.walls[0][0];
        let bottom = t.ends[0][0].unwrap();
        let [fixed, moving] = t.ends[1].map(Option::unwrap);
        for (reference, angle) in [(fixed, 2.), (bottom, 2.), (bottom, -2.)] {
            let body = input
                .draft(&[front], reference, [0., 0., 5.], angle)
                .unwrap();
            let result = body.topology().unwrap();
            let theta = angle.to_radians();
            let m = body.measure().unwrap();
            assert!(m.valid && (m.volume - (9600. - 2000. * theta.tan())).abs() < 1e-7);
            assert_eq!((m.faces, m.edges, m.solids), (6, 12, 1));
            let cap = body.witness(image(&result, fixed)).unwrap();
            let rim = body.witness(image(&result, moving)).unwrap();
            assert!(cap[3].abs() < 1e-7 && cap[4].abs() < 1e-7);
            assert!((rim[3] - 10. * theta.tan()).abs() < 1e-7);
            let n = body.plane(image(&result, front)).unwrap()[1];
            assert!((n[1] + theta.cos()).abs() < 1e-10 && (n[2] - theta.sin()).abs() < 1e-10);
        }
        let right = t.walls[1][0];
        let from_top = |walls: &[Member]| {
            input
                .draft(walls, t.ends[0][1].unwrap(), [0., 0., -1.], 2.)
                .unwrap()
        };
        let a = from_top(&[front, right]);
        let b = from_top(&[right, front]);
        assert_eq!(a.brep().unwrap(), b.brep().unwrap());
        assert_eq!(a.topology().unwrap(), b.topology().unwrap());
        assert_eq!(input.brep().unwrap(), original);
    }

    #[test]
    fn draft_refuses_collapses_silent_noops_and_unrelated_anchors() {
        let input = block();
        let snapshot = input.brep().unwrap();
        let t = input.topology().unwrap();
        let wall = t.walls[0][0];
        let fixed = t.ends[0][0].unwrap();
        let direction = [0., 0., 1.];
        for degrees in [0., 0.001, -90., 80., f64::NAN] {
            assert!(matches!(
                input.draft(&[wall], fixed, direction, degrees),
                Err(Error::InvalidArgument)
            ));
        }
        for bad in [
            vec![],
            vec![wall, wall],
            vec![[0, 0]],
            vec![[wall[0], 3]],
            vec![fixed],
        ] {
            assert!(matches!(
                input.draft(&bad, fixed, direction, 2.),
                Err(Error::InvalidArgument)
            ));
        }
        for anchor in [wall, t.ends[2][0].unwrap(), [fixed[0], 3], [usize::MAX, 0]] {
            assert!(matches!(
                input.draft(&[wall], anchor, direction, 2.),
                Err(Error::InvalidArgument)
            ));
        }
        for pull in [[0.; 3], [0., 1., 0.], [1., 0., 1.], [0., 0., f64::INFINITY]] {
            assert!(matches!(
                input.draft(&[wall], fixed, pull, 2.),
                Err(Error::InvalidArgument)
            ));
        }
        let stop = AtomicBool::new(true);
        let attempt = || input.draft(&[wall], fixed, direction, 2.);
        assert!(with_cancel(&stop, attempt).is_err());
        assert!(attempt().unwrap().measure().unwrap().valid);
        assert_eq!(input.brep().unwrap(), snapshot);
    }
}

#[cfg(test)]
mod shell_tests {
    use super::*;

    fn block() -> Shape {
        Shape::sweep(&[[0., 0.], [40., 0.], [40., 24.], [0., 24.]], 10., false).unwrap()
    }

    #[test]
    fn shell_both_directions_keep_skin_distinct_from_generated_faces() {
        let parent = block();
        let data = parent.brep().unwrap();
        let t = parent.topology().unwrap();
        let [bottom, top] = t.ends[0].map(Option::unwrap);
        for (outward, volume, z, sign) in [(false, 3840., 2., -1.), (true, 5184., -2., 1.)] {
            let body = parent.shell(&[top], 2., outward).unwrap();
            let m = body.measure().unwrap();
            assert!(m.valid && (m.volume - volume).abs() < 1e-7);
            assert_eq!((m.faces, m.edges, m.solids), (11, 24, 1));
            let result = body.topology().unwrap();
            assert_eq!(
                result.history[top[0]],
                Change {
                    deleted: true,
                    ..Default::default()
                }
            );
            let skin = &result.history[bottom[0]];
            assert!(!skin.deleted && skin.modified.is_empty());
            assert_eq!(skin.generated.len(), 1);
            let kept = skin.retained.unwrap();
            let image = skin.generated[0];
            assert_eq!(body.plane(kept).unwrap()[1][2], sign);
            assert_eq!(body.plane(image).unwrap()[1][2], -sign);
            assert!((body.witness(image).unwrap()[4] - z).abs() < 1e-7);
            assert_eq!(parent.brep().unwrap(), data);
        }
        let front = t.walls[0][0];
        let two = parent.shell(&[front, top], 2., false).unwrap();
        assert!((two.measure().unwrap().volume - 3264.).abs() < 1e-7);
        let reversed = parent.shell(&[top, front], 2., false).unwrap();
        assert_eq!(two.brep().unwrap(), reversed.brep().unwrap());
        assert_eq!(two.topology().unwrap(), reversed.topology().unwrap());
    }

    #[test]
    fn shell_rejects_bad_selection_collapse_and_cancellation_without_mutating_input() {
        let parent = block();
        let data = parent.brep().unwrap();
        let t = parent.topology().unwrap();
        let top = t.ends[0][1].unwrap();
        let all: Vec<_> = t
            .kinds
            .iter()
            .enumerate()
            .filter(|(_, kind)| **kind == 4)
            .map(|(i, _)| [i, 0])
            .collect();
        for bad in [
            vec![],
            vec![[0, 0]],
            vec![t.ends[1][1].unwrap()],
            vec![top, top],
            vec![[top[0], 3]],
            vec![top; 257],
            all,
        ] {
            assert!(matches!(
                parent.shell(&bad, 2., false),
                Err(Error::InvalidArgument)
            ));
        }
        for thickness in [0., -2., 10., 13., f64::NAN, f64::INFINITY] {
            assert!(matches!(
                parent.shell(&[top], thickness, false),
                Err(Error::InvalidArgument)
            ));
        }
        let stop = AtomicBool::new(true);
        assert!(with_cancel(&stop, || parent.shell(&[top], 2., false)).is_err());
        assert_eq!(data, parent.brep().unwrap());
        assert!(
            parent
                .shell(&[top], 2., false)
                .unwrap()
                .measure()
                .unwrap()
                .valid
        );
    }
}

#[cfg(test)]
mod loft_tests {
    use super::*;

    fn rectangle(scale: f64, z: f64) -> Vec<[f64; 3]> {
        vec![
            [0., 0., z],
            [4. * scale, 0., z],
            [4. * scale, 3. * scale, z],
            [0., 3. * scale, z],
        ]
    }

    #[test]
    fn loft_retains_explicit_correspondence_and_shared_edges() {
        let mut top = rectangle(2., 18.);
        top.rotate_left(1);
        let sections = [rectangle(1., 0.), rectangle(2., 9.), top];
        let body = Shape::loft(&sections).unwrap();
        let m = body.measure().unwrap();
        assert!(m.valid);
        assert_eq!((m.faces, m.edges, m.solids), (10, 20, 1));
        // 252 for the frustum, then 48 * 9 * integral((1-t)^2 + t^2, 0..1).
        assert!((m.volume - 540.).abs() < 1e-7, "{}", m.volume);
        let topology = body.topology().unwrap();
        assert_eq!(topology.walls.len(), 4);
        assert!(topology.walls.iter().all(|walls| walls.len() == 2));
        let rail_end = body.witness(topology.ends[1][1].unwrap()).unwrap();
        for (x, y) in rail_end.into_iter().zip([6., 6., 8., 3., 18.]) {
            assert!((x - y).abs() < 1e-7);
        }
    }

    #[test]
    fn loft_blocks_collapse_between_sections_and_releases_cancelled_input() {
        let mut high = rectangle(2., 9.);
        high.rotate_left(2); // At 1/3 height all four rails meet.
        let mut sections = [rectangle(1., 0.), high];
        assert!(matches!(
            Shape::loft(&sections),
            Err(Error::InvalidArgument)
        ));
        sections[1].rotate_right(2);
        let stop = AtomicBool::new(true);
        assert!(with_cancel(&stop, || Shape::loft(&sections)).is_err());
        let m = Shape::loft(&sections).unwrap().measure().unwrap();
        assert!(m.valid && (m.volume - 252.).abs() < 1e-7);
        sections[1].pop();
        assert!(matches!(
            Shape::loft(&sections),
            Err(Error::InvalidArgument)
        ));
    }
}

#[cfg(test)]
mod cancellation_tests {
    use super::*;
    use std::sync::atomic::AtomicUsize;
    #[test]
    fn occt_interrupts_running_cut_and_preserves_input() {
        let stock =
            Shape::sweep(&[[0., 0.], [40., 0.], [40., 24.], [0., 24.]], 10., false).unwrap();
        let original = stock.brep().unwrap();
        let count = AtomicUsize::new(0);
        extern "C" fn cancel_on_second_poll(context: *const c_void) -> i32 {
            // SAFETY: the test lends its counter until the synchronous boolean returns.
            let count = unsafe { &*context.cast::<AtomicUsize>() };
            i32::from(count.fetch_add(1, Ordering::Relaxed) >= 1)
        }
        let callback = Cancel {
            poll: Some(cancel_on_second_poll),
            context: std::ptr::from_ref(&count).cast(),
        };
        let cut = || stock.holes(&[[10., 10.], [20., 10.], [30., 10.]], 2., None);
        // SAFETY: the callback borrows only the live atomic counter and cannot unwind.
        let interrupted = unsafe { scoped_cancel(callback, cut) };
        assert!(count.load(Ordering::Relaxed) >= 2);
        assert!(interrupted.is_err());
        assert_eq!(stock.brep().unwrap(), original);
        assert!(cut().unwrap().measure().unwrap().valid);

        // The native analyzer itself cannot be interrupted. A cancellation at
        // the second boundary must discard the result and unwind the lease.
        count.store(0, Ordering::Relaxed);
        let token = std::rc::Rc::new(());
        // SAFETY: the same live counter and non-panicking callback as above.
        let after = unsafe {
            scoped_cancel(callback, || {
                stock.measure_budgeted(|| (1, std::rc::Rc::clone(&token)))
            })
        };
        assert!(after.is_err());
        assert_eq!(count.load(Ordering::Relaxed), 2);
        assert_eq!(std::rc::Rc::strong_count(&token), 1);
        assert_eq!(stock.brep().unwrap(), original);
        for invalid in [0, max_validation_threads() + 1] {
            assert!(stock.measure_budgeted(|| (invalid, ())).is_err());
        }
        assert!(stock.measure().unwrap().valid);
    }
}
