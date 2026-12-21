//! Operation-local OCCT identifiers, not persistent references.
use super::{Bytes, Error, Shape, bytes, status};
use std::ffi::c_void;
use std::mem::size_of;

unsafe extern "C" {
    fn opus_topology(body: *const c_void, out: *mut Bytes) -> i32;
    fn opus_edge_vertices(
        body: *const c_void,
        edges: *const Member,
        count: usize,
        out: *mut [usize; 2],
    ) -> i32;
    fn opus_witness(body: *const c_void, index: usize, orientation: usize, out: *mut f64) -> i32;
}

/// One-based TopExp index and TopAbs orientation.
pub type Member = [usize; 2];

#[derive(Default, Debug, Clone, PartialEq, Eq)]
pub struct Change {
    pub deleted: bool,
    pub retained: Option<Member>,
    pub modified: Vec<Member>,
    pub generated: Vec<Member>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Topology {
    /// TopAbs shape types by result index. Entry zero is a sentinel.
    pub kinds: Vec<usize>,
    /// Sweep start/end of the profile at zero, then each input segment in order.
    /// No entry for non-sweep operations. No image when a cap disappeared.
    pub ends: Vec<[Option<Member>; 2]>,
    /// Generated images per sweep segment, in profile order starting at zero.
    pub walls: Vec<Vec<Member>>,
    /// Changes per source TopExp index. Entry zero is a sentinel.
    pub history: Vec<Change>,
}

impl Shape {
    pub fn topology(&self) -> Result<Topology, Error> {
        decode(&self.topology_bytes()?)
    }
    pub fn topology_bytes(&self) -> Result<Vec<u8>, Error> {
        // SAFETY: the live body is borrowed and the output allocation has a Rust RAII guard.
        let owned = bytes(|out| unsafe { opus_topology(self.0.as_ptr(), out) })?;
        Ok(owned)
    }
    /// Ordered first and last vertex indices for each directed edge of this body.
    /// A closed edge can have the same vertex at both ends.
    pub fn edge_vertices(&self, edges: &[Member]) -> Result<Vec<[usize; 2]>, Error> {
        if edges.is_empty() {
            return Ok(Vec::new());
        }
        let mut out = vec![[0; 2]; edges.len()];
        // SAFETY: the live body and both disjoint slices of edges.len() size_t
        // pairs are borrowed for this synchronous call. The shim retains no pointers.
        status(unsafe {
            opus_edge_vertices(
                self.0.as_ptr(),
                edges.as_ptr(),
                edges.len(),
                out.as_mut_ptr(),
            )
        })?;
        if out.iter().flatten().any(|&v| v == 0) {
            return Err(Error::KernelFailure);
        }
        Ok(out)
    }
    /// OCCT shape type, length or area, and centre of mass of one edge or face.
    /// A vertex has zero measure and reports its own position.
    pub fn witness(&self, [index, orientation]: Member) -> Result<[f64; 5], Error> {
        let mut out = [0.0; 5];
        // SAFETY: this synchronous call validates both scalar arguments against
        // the live body and fills exactly five doubles in caller-owned storage.
        status(unsafe { opus_witness(self.0.as_ptr(), index, orientation, out.as_mut_ptr()) })?;
        if !out.iter().all(|value| value.is_finite()) {
            return Err(Error::KernelFailure);
        }
        Ok(out)
    }
}

// Read native words from bytes without assuming alignment of the C allocation.
// Fail closed on truncated lists, inconsistent counts or invalid result indices.
struct Reader<'a> {
    buf: &'a [u8],
    bound: usize,
}
impl Reader<'_> {
    fn word(&mut self) -> Result<usize, Error> {
        let (word, rest) = self
            .buf
            .split_first_chunk::<{ size_of::<usize>() }>()
            .ok_or(Error::KernelFailure)?;
        self.buf = rest;
        Ok(usize::from_ne_bytes(*word))
    }
    fn count(&mut self, min_words: usize) -> Result<usize, Error> {
        let n = self.word()?;
        if n > self.buf.len() / size_of::<usize>() / min_words {
            return Err(Error::KernelFailure);
        }
        Ok(n)
    }
    fn member(&mut self) -> Result<Option<Member>, Error> {
        let i = self.word()?;
        let orientation = self.word()?;
        match (i, orientation) {
            (0, 0) => Ok(None),
            (1.., 0..=3) if i <= self.bound => Ok(Some([i, orientation])),
            _ => Err(Error::KernelFailure),
        }
    }
    fn members(&mut self) -> Result<Vec<Member>, Error> {
        let n = self.count(2)?;
        (0..n)
            .map(|_| self.member()?.ok_or(Error::KernelFailure))
            .collect()
    }
}

pub fn decode(data: &[u8]) -> Result<Topology, Error> {
    let mut r = Reader {
        buf: data,
        bound: 0,
    };
    r.bound = r.count(1)?;
    if r.bound == 0 {
        return Err(Error::KernelFailure);
    }
    let mut kinds = Vec::with_capacity(r.bound + 1);
    kinds.push(usize::MAX);
    for _ in 0..r.bound {
        let kind = r.word()?;
        if kind > 7 {
            return Err(Error::KernelFailure);
        }
        kinds.push(kind);
    }
    let n = r.count(4)?;
    let mut ends = Vec::with_capacity(n);
    for _ in 0..n {
        ends.push([r.member()?, r.member()?]);
    }
    let walls = (1..n).map(|_| r.members()).collect::<Result<_, _>>()?;
    let n = r.count(5)?;
    let mut history = Vec::with_capacity(n + 1);
    history.push(Change::default());
    for _ in 0..n {
        history.push(Change {
            deleted: match r.word()? {
                0 => false,
                1 => true,
                _ => return Err(Error::KernelFailure),
            },
            retained: r.member()?,
            modified: r.members()?,
            generated: r.members()?,
        });
    }
    if !r.buf.is_empty() {
        return Err(Error::KernelFailure);
    }
    Ok(Topology {
        kinds,
        ends,
        walls,
        history,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_damaged_maps_and_dangling_indices() {
        let words: [usize; 10] = [1, 6, 0, 1, 0, 1, 0, 0, 0, 0];
        let wire = |w: &[usize]| w.iter().flat_map(|x| x.to_ne_bytes()).collect::<Vec<_>>();
        let mut valid = wire(&words[..9]);
        assert_eq!(decode(&valid).unwrap().history[1].retained, Some([1, 0]));
        valid.pop();
        assert!(decode(&valid).is_err());
        assert!(decode(&wire(&words)).is_err());
        for (i, bad) in [
            (0, usize::MAX),
            (1, 8),
            (3, usize::MAX),
            (4, 2),
            (5, 2),
            (6, 4),
            (7, 1),
        ] {
            let mut corrupted = words;
            corrupted[i] = bad;
            assert!(decode(&wire(&corrupted[..9])).is_err());
        }
    }

    #[test]
    fn coincident_edges_keep_their_own_vertices_through_transfer() {
        let plate =
            Shape::sweep(&[[0., 0.], [30., 0.], [30., 20.], [0., 20.]], 10., false).unwrap();
        let edge = plate.topology().unwrap().ends[1][0].unwrap();
        let source = plate.edge_vertices(&[edge]).unwrap()[0];
        // The entire selected edge is on the mirror plane. The second solid
        // has identical endpoint positions but no shared topological vertices.
        let pair = plate.mirror([0.; 3], [0., 1., 0.], true).unwrap();
        let t = pair.topology().unwrap();
        let change = &t.history[edge[0]];
        let [id, dir] = change.retained.unwrap();
        let edges = [[id, dir], change.generated[0], [id, dir ^ 1]];
        let before = pair.brep().unwrap();
        let rows = pair.edge_vertices(&edges).unwrap();
        assert_ne!(rows[0][0], rows[0][1]);
        assert_eq!(rows[2], [rows[0][1], rows[0][0]]);
        for vertex in source {
            let change = &t.history[vertex];
            assert!(rows[0].contains(&change.retained.unwrap()[0]));
            assert!(rows[1].contains(&change.generated[0][0]));
        }
        assert!(rows[1].iter().all(|v| !rows[0].contains(v)));
        for bad in [[0, 0], [usize::MAX, 0], [id, 2], [rows[0][0], 0]] {
            assert_eq!(
                pair.edge_vertices(&[edges[0], bad]),
                Err(Error::InvalidArgument)
            );
        }
        assert_eq!(pair.brep().unwrap(), before);
        let copy = Shape::thaw(&pair.freeze().unwrap()).unwrap();
        assert_eq!(copy.edge_vertices(&edges).unwrap(), rows);
    }

    #[test]
    fn sweep_images_are_physical_and_preserved_by_transfer() {
        let input = [[7., 0.], [12., 0.], [12., 8.], [7., 8.]];
        for angle in [81., 180., 360.] {
            let s = Shape::sweep(&input, angle, true).unwrap();
            let topology = s.topology().unwrap();
            assert_eq!(topology.ends.len(), input.len() + 1);
            assert_eq!(topology.walls.len(), input.len());
            assert_eq!(topology.walls[1].len(), 1);
            let wall = topology.walls[1][0];
            assert_eq!(topology.kinds[wall[0]], 4);
            let actual = s.witness(wall).unwrap();
            assert!((actual[1] - 12. * 8. * angle.to_radians()).abs() < 1e-8);
            for end in topology.ends[0] {
                if angle == 360. {
                    assert!(end.is_none());
                } else {
                    assert!((s.witness(end.unwrap()).unwrap()[1] - 40.).abs() < 1e-8);
                }
            }
            let copy = Shape::thaw(&s.freeze().unwrap()).unwrap();
            assert_eq!(copy.topology().unwrap(), topology);
            assert_eq!(copy.witness(wall).unwrap(), actual);
        }
    }
    #[test]
    fn local_and_full_history_agree_for_every_subshape_after_reordering_holes() {
        let plate =
            Shape::sweep(&[[0., 0.], [48., 0.], [48., 24.], [0., 24.]], 10., false).unwrap();
        let mut local = plate.holes(&[[10., 8.]], 4., None).unwrap();
        let mut full = plate.cut(&[[10., 8.]], 4., None, false).unwrap();
        for center in [
            [28., 8.],
            [20., 16.],
            [38., 16.],
            [10., 16.],
            [38., 8.],
            [20., 8.],
            [28., 16.],
        ] {
            let prev = local.brep().unwrap();
            let next = local.cut(&[center], 4., None, true).unwrap();
            assert!(next.localized_cut());
            assert_eq!(local.brep().unwrap(), prev);
            local = next;
            full = full.cut(&[center], 4., None, false).unwrap();
            assert_eq!(local.brep().unwrap(), full.brep().unwrap());
            assert_eq!(local.topology().unwrap(), full.topology().unwrap());
        }
    }

    #[test]
    fn history_covers_every_input_and_tracks_split_edges() {
        let s = Shape::sweep(&[[0., 0.], [30., 0.], [30., 20.], [0., 20.]], 10., false).unwrap();
        let topology = s.topology().unwrap();
        let edge = topology.ends[1][0].unwrap();
        let split = s.holes(&[[15., 0.]], 6., None).unwrap();
        let changes = split.topology().unwrap().history;
        assert_eq!(changes.len(), topology.kinds.len());
        let segments = &changes[edge[0]].modified;
        assert_eq!(segments.len(), 2);
        for &idx in segments {
            assert!((split.witness(idx).unwrap()[1] - 12.).abs() < 1e-8);
        }
        let other = topology.ends[2][1].unwrap();
        let finish = s.finish(1., false, other).unwrap();
        let result = finish.topology().unwrap();
        assert_eq!(result.history.len(), topology.kinds.len());
        assert!(result.history[other[0]].deleted);
        assert!(
            result.history[other[0]]
                .generated
                .iter()
                .any(|m| result.kinds[m[0]] == 4)
        );
        for idx in [[0, 0], [usize::MAX, 0], [other[0], 4]] {
            assert_eq!(s.witness(idx), Err(Error::InvalidArgument));
            assert!(matches!(
                s.finish(1., true, idx),
                Err(Error::InvalidArgument)
            ));
        }
        assert!(matches!(
            s.finish(1., true, topology.ends[0][1].unwrap()),
            Err(Error::InvalidArgument)
        ));
    }
}
