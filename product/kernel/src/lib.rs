#![forbid(unsafe_code)]
//! A kernel owns live bodies in its native representation. Only evidence
//! and explicitly frozen snapshots cross owner boundaries.
pub mod budget;
mod delta;
mod edges;
pub use edges::{EdgePreview, EdgeTransition};
pub mod registry;
mod remote;
pub mod supervision;
mod transport;
use remote::Shape;
pub use remote::serve as worker_main;
pub use transport::FrozenBody;

#[derive(Debug)]
pub enum KernelError {
    InvalidDimensions,
    Refused(Box<registry::Refusal>),
    CopyFailed(u32),
    EdgeFailed(u32),
    OperationFailed,
    AllocationFailed,
    BudgetBusy,
    WorkerStart,
    UnsupportedOperation,
    WorkerProtocol,
    WorkerExited(Option<i32>),
    TimedOut,
    Cancelled,
    Reference(Status),
}

/// Exact evidence namespace: version, B-rep writer and tolerance in mm (IEEE bits).
/// The tuple is also the on-wire representation used by the M4.6 witnesses.
#[derive(Clone, Copy, Debug, Eq, PartialEq, serde::Serialize)]
pub struct KernelIdentity(pub &'static str, pub &'static str, pub u64);

/// The feature graph owns the source ID. The kernel supplies topology and
/// provenance without exposing its internal handles to the graph.
pub trait ReferenceBody {
    fn identify_source(&mut self, id: &str);
    fn ports(&self) -> Result<NamedPorts, KernelError>;
    fn pin(&self, id: &RefId) -> Result<RefId, KernelError> {
        id.pin(&self.ports()?).map_err(KernelError::Reference)
    }
}

pub trait Kernel {
    /// Lane-local bodies need neither Send nor Clone.
    type Body: ReferenceBody;

    fn identity(&self) -> KernelIdentity;
    /// Only a proof of inequality. The default always requires exact evidence.
    fn distinct(&self, _a: &Self::Body, _b: &Self::Body) -> bool {
        false
    }
    /// Evaluators must propagate worker loss even during an early-cutoff probe.
    fn try_distinct(&self, a: &Self::Body, b: &Self::Body) -> Result<bool, KernelError> {
        Ok(self.distinct(a, b))
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError>;
    fn apply(
        &self,
        parent: Option<&Self::Body>,
        operation: &Operation,
    ) -> Result<Self::Body, KernelError>;
    /// A nonempty ordered prefix, or None before any operation was dispatched.
    /// No step may follow an unresolved comparison with its old immutable body.
    /// Errors abort the entire attempt. The caller still owns every graph decision.
    fn apply_plan(
        &self,
        _parent: Option<&Self::Body>,
        _steps: &[(&str, &Operation, Option<&Self::Body>)],
    ) -> Result<Option<Vec<Self::Body>>, KernelError> {
        Ok(None)
    }
    fn measure(&self, body: &Self::Body) -> Result<Measurement, KernelError>;
    fn serialize(&self, body: &Self::Body) -> Result<Vec<u8>, KernelError>;
}

pub use opus_references::{
    Binding, Derivation, HistoryRecord, NamedPort, NamedPorts, Primitive, Provenance, RefId, Role,
    Status, finish_reference,
};
use opus_references::{Change, Member, Sweep, Table, Witness};

/// Validate the stronger open-profile contract before exposing any name.
/// A missing cap is meaningful on a full revolution, never on this route.
fn complete_profile(t: &opus_occt_sys::part::Topology, sides: usize, spans: usize) -> bool {
    let mut used = std::collections::BTreeSet::new();
    let mut unique = |[i, o]: Member, kind: usize| {
        i > 0 && o <= 1 && t.kinds.get(i) == Some(&kind) && used.insert(i)
    };
    t.ends.len() == sides + 1
        && t.walls.len() == sides
        && t.ends.iter().enumerate().all(|(i, pair)| {
            pair.iter()
                .all(|m| m.is_some_and(|m| unique(m, if i == 0 { 4 } else { 6 })))
        })
        && t.walls
            .iter()
            .all(|row| row.len() == spans && row.iter().all(|&m| unique(m, 4)))
        && t.kinds.iter().filter(|&&kind| kind == 4).count() == 2 + sides * spans
}

#[cfg(test)]
#[test]
fn rejects_broken_profile_mappings() {
    let mut t = opus_occt_sys::part::Topology {
        kinds: vec![0, 4, 4, 6, 6, 6, 6, 6, 6, 4, 4, 4],
        ends: (0..4)
            .map(|k| [Some([2 * k + 1, 0]), Some([2 * k + 2, 1])])
            .collect(),
        walls: (9..12).map(|i| vec![[i, 0]]).collect(),
        history: vec![],
    };
    assert!(complete_profile(&t, 3, 1));
    for element in [None, Some([1, 0]), Some([4, 1]), Some([2, 3])] {
        t.ends[0][1] = element;
        assert!(!complete_profile(&t, 3, 1));
    }
    t.ends[0][1] = Some([2, 1]);
    t.walls[0] = vec![[11, 0]];
    assert!(!complete_profile(&t, 3, 1));
    t.walls[0].clear();
    assert!(!complete_profile(&t, 3, 1));
}

/// Opaque body used by the two OCCT routes.
#[derive(Clone)]
pub struct Body(Shape, Table);

/// Indices are only valid on this body. Persist the pinned inputs, never the preview.
#[derive(Debug)]
pub struct OpeningPreview {
    pub removed: Vec<usize>,
    pub skin: Vec<usize>,
}

/// Validated proposal only. The caller still owns the publication decision.
/// Positive inward displacement is measured along the old wall's inward normal.
pub struct DraftPreview {
    pub body: Body,
    pub faces: Vec<usize>,
    pub neutral: usize,
    pub point_on_support: [f64; 3],
    pub removal_direction: [f64; 3],
    pub inward_per_mm: f64,
}

/// Observation of an actual cut in world coordinates (mm, unit, mm, mm³).
#[derive(Clone, Copy, Debug, PartialEq, serde::Serialize)]
pub struct Bore {
    pub entry: [f64; 3],
    pub axis: [f64; 3],
    pub end: [f64; 3],
    pub removed: f64,
}

/// The UI can display positions by centre ID without guessing a face
/// from an extremum or assigning identity by the order of the holes.
pub struct BorePreview {
    pub body: Body,
    pub centres: Vec<(String, Bore)>,
}

/// Body-local highlights. A transition belongs to the old edge or vertex,
/// but never replaces that entity in a saved reference.
pub struct OffsetTransition {
    pub source: usize,
    pub from_edge: bool,
    pub face: usize,
}

pub struct OffsetPreview {
    pub body: Body,
    pub signed_distance_mm: f64,
    pub round: bool,
    pub transitions: Vec<OffsetTransition>,
}

impl DraftPreview {
    pub fn inward_at(&self, point: [f64; 3]) -> f64 {
        (0..3)
            .map(|i| (point[i] - self.point_on_support[i]) * self.removal_direction[i])
            .sum::<f64>()
            * self.inward_per_mm
    }
}

impl ReferenceBody for Body {
    fn identify_source(&mut self, id: &str) {
        Body::identify_source(self, id);
    }
    fn ports(&self) -> Result<NamedPorts, KernelError> {
        Body::ports(self)
    }
    fn pin(&self, id: &RefId) -> Result<RefId, KernelError> {
        // Use the unmeasured reference table. A selection does not need a witness.
        Body::pin(self, id)
    }
}

/// One lease per OS worker. Drop lane-local state before dropping this guard.
pub struct WorkerContext {
    _lease: opus_occt_sys::worker::Worker,
}

/// Plain counters, independent of the worker's native C layout.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct WorkerStats {
    pub created: u64,
    pub released: u64,
    pub destroyed: u64,
    pub current_id: u64,
}

impl WorkerContext {
    pub fn enter() -> Result<Self, KernelError> {
        Ok(Self {
            _lease: opus_occt_sys::worker::Worker::enter().map_err(KernelError::native)?,
        })
    }

    /// None means that the loaded kernel only supports its shared allocator.
    pub fn stats() -> Option<WorkerStats> {
        opus_occt_sys::worker::Worker::stats().map(|s| WorkerStats {
            created: s.created,
            released: s.released,
            destroyed: s.destroyed,
            current_id: s.current_id,
        })
    }
}
pub fn with_cancel<T>(flag: &std::sync::atomic::AtomicBool, run: impl FnOnce() -> T) -> T {
    opus_occt_sys::part::with_cancel(flag, run)
}
impl Body {
    /// [min xyz, max xyz, centre of mass xyz], in millimetres.
    pub fn mass_bounds(&self) -> Result<[f64; 9], KernelError> {
        let _slot = budget::caller()?;
        self.0.mass_bounds()
    }
    /// The caller owns both logical body IDs. Only the target contributes
    /// persistent ports here. A tool is never rebound to a target face.
    pub fn apply_binary(&self, tool: &Body, op: &Operation) -> Result<Self, KernelError> {
        let Operation::Registered(call) = op else {
            return Err(KernelError::InvalidDimensions);
        };
        if call.descriptor().lineage != Some(registry::Lineage::Binary) {
            return Err(KernelError::InvalidDimensions);
        }
        let _slot = budget::caller()?;
        self.follow(self.0.binary(&tool.0, call)?)
    }
    /// A persistent face of the original target identifies one result solid.
    pub fn select_solid(&self, face: &RefId, op: &Operation) -> Result<Self, KernelError> {
        let Operation::Registered(call) = op else {
            return Err(KernelError::InvalidDimensions);
        };
        if call.descriptor().lineage != Some(registry::Lineage::Piece) {
            return Err(KernelError::InvalidDimensions);
        }
        let selected = self.1.face(face).map_err(KernelError::Reference)?;
        let _slot = budget::caller()?;
        self.follow(Shape::registered(
            Some(&self.0),
            call,
            serde_json::json!({"face":selected}),
        )?)
    }
    /// Mass and topology on this owner lane, without running a validity check.
    pub fn properties(&self) -> Result<Properties, KernelError> {
        let _slot = budget::caller()?;
        let p = self.0.properties()?;
        Ok(Properties {
            volume: p.volume,
            faces: p.faces,
            edges: p.edges,
            solids: p.solids,
            holes: p.holes,
        })
    }

    /// Borrow helpers only while running the native validity check.
    pub fn validate(&self) -> Result<bool, KernelError> {
        let _slot = budget::caller()?;
        self.0.validate()
    }

    pub fn localized_cut(&self) -> bool {
        self.0.localized_cut()
    }
    pub fn ports(&self) -> Result<NamedPorts, KernelError> {
        let _slot = budget::caller()?;
        let members = self.1.members();
        let data = self.0.witnesses(members.clone())?;
        let mut results = members.into_iter().zip(data);
        self.1.measure(|member| {
            results
                .next()
                .filter(|(m, _)| *m == member)
                .map(|(_, v)| v)
                .ok_or(KernelError::WorkerProtocol)
        })
    }
    pub fn witness(&self, member: Member) -> Result<Witness, KernelError> {
        let _slot = budget::caller()?;
        Ok(self.0.witnesses(vec![member])?[0])
    }
    pub fn identify_source(&mut self, id: &str) {
        self.1.set_source(id);
    }
    /// Resolve provenance and cardinality before asking the kernel for plane data.
    pub fn plane(&self, id: &RefId) -> Result<[[f64; 3]; 2], KernelError> {
        let member = self.1.face(id).map_err(KernelError::Reference)?;
        let _slot = budget::caller()?;
        self.0.plane(member)
    }
    pub fn pin(&self, id: &RefId) -> Result<RefId, KernelError> {
        self.1.pin(id).map_err(KernelError::Reference)
    }
    /// Each axis belongs to the centre that created its wall. The editor's
    /// order can differ from the stored order after an equal-output cutoff.
    pub fn bores(&self) -> Result<Vec<(String, Bore)>, KernelError> {
        let _slot = budget::caller()?;
        let data = self.0.bore_info()?;
        let keys = self
            .1
            .bore_keys(&self.0.topology()?.walls)
            .filter(|ids| ids.len() == data.len())
            .ok_or(KernelError::WorkerProtocol)?;
        Ok(keys
            .into_iter()
            .zip(data)
            .map(|(key, [x, y, z, dx, dy, dz, u, v, w, removed])| {
                (
                    key,
                    Bore {
                        entry: [x, y, z],
                        axis: [dx, dy, dz],
                        end: [u, v, w],
                        removed,
                    },
                )
            })
            .collect())
    }

    pub fn preview_bores(&self, call: &registry::Invocation) -> Result<BorePreview, KernelError> {
        call.bores().ok_or(KernelError::InvalidDimensions)?;
        let body = Occt.apply(Some(self), &Operation::Registered(call.clone()))?;
        let centres = body.bores()?;
        Ok(BorePreview { body, centres })
    }
    fn resolve_faces(
        &self,
        call: &registry::Invocation,
        selection: &registry::FaceSelection,
    ) -> Result<(Vec<Member>, Member), KernelError> {
        let neutral = match &selection.neutral {
            registry::Neutral::Plane(r) => self.1.face(r),
            registry::Neutral::Edge(r) => self.1.pinned_edge(r),
        }
        .map_err(KernelError::Reference)?;
        let mut seen = std::collections::BTreeSet::from([neutral[0]]);
        let mut faces = Vec::with_capacity(selection.faces.len());
        for id in &selection.faces {
            let member = self.1.face(id).map_err(KernelError::Reference)?;
            if !seen.insert(member[0]) {
                return Err(call.refused());
            }
            faces.push(member);
        }
        Ok((faces, neutral))
    }

    /// The preview uses the same protected operation as a commit, with no mutation.
    pub fn preview_draft(&self, call: &registry::Invocation) -> Result<DraftPreview, KernelError> {
        let selection = call.selection().ok_or(KernelError::InvalidDimensions)?;
        let (faces, neutral) = self.resolve_faces(call, selection)?;
        let number = |k: &str| call.args()[k].as_f64().ok_or(KernelError::WorkerProtocol);
        let pull = [number("dx")?, number("dy")?, number("dz")?];
        let angle = number("angle")?.to_radians();
        let scale = pull.iter().map(|x| x.abs()).fold(0., f64::max);
        if scale == 0. || angle == 0. {
            return Err(call.refused());
        }
        let unit = pull.map(|x| x / scale);
        let length = unit.iter().map(|x| x * x).sum::<f64>().sqrt();
        let body = Occt.apply(Some(self), &Operation::Registered(call.clone()))?;
        let [_, _, x, y, z] = self.witness(neutral)?;
        Ok(DraftPreview {
            body,
            faces: faces.iter().map(|m| m[0]).collect(),
            neutral: neutral[0],
            point_on_support: [x, y, z],
            removal_direction: unit.map(|v| v * angle.signum() / length),
            inward_per_mm: angle.tan().abs(),
        })
    }

    /// Compute the proposal without publishing. Indices address the exact
    /// source and result of this request only, just like the opening preview.
    pub fn preview_offset(
        &self,
        call: &registry::Invocation,
    ) -> Result<OffsetPreview, KernelError> {
        if call.descriptor().lineage != Some(registry::Lineage::Offset) {
            return Err(KernelError::InvalidDimensions);
        }
        let body = Occt.apply(Some(self), &Operation::Registered(call.clone()))?;
        let source = self.0.topology()?;
        let result = body.0.topology()?;
        let mut transitions = Vec::new();
        for (i, h) in result.history.iter().enumerate() {
            if let [face] = h.generated.as_slice() {
                transitions.push(OffsetTransition {
                    source: i,
                    from_edge: source.kinds.get(i) == Some(&6),
                    face: face[0],
                });
            }
        }
        Ok(OffsetPreview {
            body,
            signed_distance_mm: call.args()["distance"]
                .as_f64()
                .ok_or(KernelError::WorkerProtocol)?,
            round: call.args()["round"].as_f64() == Some(1.),
            transitions,
        })
    }

    /// Signed analytic radius and axis for a cylinder, zero axis for a sphere.
    pub fn curvature(&self, member: Member) -> Result<[f64; 4], KernelError> {
        let _slot = budget::caller()?;
        self.0.curvature(member)
    }

    fn opening_members(&self, call: &registry::Invocation) -> Result<Vec<Member>, KernelError> {
        if call.openings().is_empty() {
            return Err(KernelError::InvalidDimensions);
        }
        let mut chosen = std::collections::BTreeSet::new();
        call.openings()
            .iter()
            .map(|id| {
                let m = self.1.face(id).map_err(KernelError::Reference)?;
                if !chosen.insert(m[0]) {
                    return Err(call.refused());
                }
                Ok(m)
            })
            .collect()
    }

    pub fn preview_openings(
        &self,
        call: &registry::Invocation,
    ) -> Result<OpeningPreview, KernelError> {
        let removed: Vec<_> = self
            .opening_members(call)?
            .into_iter()
            .map(|m| m[0])
            .collect();
        let skin = self
            .0
            .topology()?
            .kinds
            .iter()
            .enumerate()
            .filter_map(|(i, &kind)| (kind == 4 && !removed.contains(&i)).then_some(i))
            .collect::<Vec<_>>();
        if skin.is_empty() {
            return Err(call.refused());
        }
        Ok(OpeningPreview { removed, skin })
    }
    fn sweep(
        shape: Shape,
        operation: Primitive,
        entities: &[String],
        profile: &[[f64; 2]],
    ) -> Result<Self, KernelError> {
        let raw = shape.topology()?;
        let table = Table::from_sweep(Sweep {
            operation,
            profile,
            entities,
            ends: &raw.ends,
            walls: &raw.walls,
            tolerance: opus_occt_sys::part::kernel_tolerance(),
        })
        .ok_or(KernelError::InvalidDimensions)?;
        Ok(Self(shape, table))
    }
    // The operation reports the tool descendants explicitly. Do not recover
    // identity by radius, traversal order of the B-rep, or nearest centre.
    fn bored(
        &self,
        shape: Shape,
        origin: Derivation,
        selection: &registry::BoreSelection,
        through: bool,
    ) -> Result<Self, KernelError> {
        let mut result = self.follow(shape)?;
        let t = result.0.topology()?;
        let previous = self.0.topology()?;
        let count = selection.centres.len();
        if t.history.len() != previous.kinds.len()
            || t.ends.len() != count + 1
            || t.ends[0] != [None, None]
            || t.walls.len() != count
        {
            return Err(KernelError::WorkerProtocol);
        }
        let mut used = std::collections::BTreeSet::new();
        for (&kind, h) in previous.kinds.iter().zip(&t.history) {
            if kind == 4 {
                used.extend(h.retained.iter().chain(&h.modified).map(|m| m[0]));
            }
        }
        for (i, (id, _)) in selection.centres.iter().enumerate() {
            let [Some(wall), floor] = t.ends[i + 1] else {
                return Err(KernelError::WorkerProtocol);
            };
            if t.walls[i] != [wall]
                || through != floor.is_none()
                || [Some(wall), floor]
                    .into_iter()
                    .flatten()
                    .any(|[index, direction]| {
                        direction > 1 || t.kinds.get(index) != Some(&4) || !used.insert(index)
                    })
            {
                return Err(KernelError::WorkerProtocol);
            }
            result
                .1
                .add_bore(&origin, id, wall, floor)
                .ok_or(KernelError::WorkerProtocol)?;
        }
        Ok(result)
    }
    // A one-to-one deformation must not silently merge or split two pinned members.
    fn deformed(&self, shape: Shape) -> Result<Self, KernelError> {
        let source = self.0.topology()?;
        let result = shape.topology()?;
        let mut targets = std::collections::BTreeSet::new();
        for (i, &kind) in source.kinds.iter().enumerate() {
            if !matches!(kind, 4 | 6) {
                continue;
            }
            let h = result.history.get(i).ok_or(KernelError::WorkerProtocol)?;
            let target = match (h.retained, h.modified.as_slice()) {
                (Some(m), []) if !h.deleted && h.generated.is_empty() => m,
                (None, [m]) if !h.deleted && h.generated.is_empty() => *m,
                _ => return Err(KernelError::WorkerProtocol),
            };
            if result.kinds.get(target[0]) != Some(&kind) || !targets.insert(target[0]) {
                return Err(KernelError::WorkerProtocol);
            }
        }
        if targets.len() != result.kinds.iter().filter(|&&k| matches!(k, 4 | 6)).count() {
            return Err(KernelError::WorkerProtocol);
        }
        self.follow(shape)
    }
    // A surviving wall or intersection has one successor of the same kind.
    // A rounded edge or corner creates a new face. Reject aliases, silent
    // transitions in sharp mode and result faces without provenance.
    fn offset_skin(&self, shape: Shape, round: bool) -> Result<Self, KernelError> {
        let source = self.0.topology()?;
        let result = shape.topology()?;
        let mut targets = std::collections::BTreeSet::new();
        for (i, &kind) in source.kinds.iter().enumerate() {
            if !matches!(kind, 4 | 6 | 7) {
                continue;
            }
            let h = result.history.get(i).ok_or(KernelError::WorkerProtocol)?;
            let (target, wanted) = match (
                kind,
                h.deleted,
                h.modified.as_slice(),
                h.generated.as_slice(),
            ) {
                (4 | 6, false, [m], []) => (m, kind),
                (6 | 7, true, [], [m]) if round => (m, 4),
                // Vertices and degenerate edges without successor stay unbound.
                (6 | 7, true, [], []) if h.retained.is_none() => continue,
                _ => return Err(KernelError::WorkerProtocol),
            };
            if h.retained.is_some()
                || result.kinds.get(target[0]) != Some(&wanted)
                || !targets.insert(target[0])
            {
                return Err(KernelError::WorkerProtocol);
            }
        }
        if result
            .kinds
            .iter()
            .enumerate()
            .any(|(i, &kind)| kind == 4 && !targets.contains(&i))
        {
            return Err(KernelError::WorkerProtocol);
        }
        self.follow(shape)
    }
    fn follow(&self, shape: Shape) -> Result<Self, KernelError> {
        let raw = shape.topology()?;
        let mut table = self
            .1
            .advance(
                |i| {
                    let h = raw.history.get(i)?;
                    Some(Change {
                        deleted: h.deleted,
                        retained: h.retained,
                        modified: &h.modified,
                        generated: &h.generated,
                    })
                },
                |i, edge| raw.kinds.get(i) == Some(if edge { &6 } else { &4 }),
            )
            .ok_or(KernelError::OperationFailed)?;
        if shape.supports_edge_vertices() {
            table.identify_fragments(|edges| shape.edge_vertices(edges))?;
        }
        Ok(Self(shape, table))
    }
}
/// The named constructors remain source-compatible with the historical
/// workload programs. New operation kinds enter through Registry::bind.
/// Their worker, version, port schema and argument values form the graph key.
#[derive(Clone, Debug, PartialEq)]
#[non_exhaustive]
pub enum Operation {
    Registered(registry::Invocation),
    Bisect {
        x: f64,
    },
    Extrude {
        entities: Vec<String>,
        profile: Vec<[f64; 2]>,
        height: f64,
    },
    Revolve {
        entities: Vec<String>,
        profile: Vec<[f64; 2]>,
        degrees: f64,
    },
    Holes {
        centers: Vec<[f64; 2]>,
        diameter: f64,
        depth: Option<f64>,
    },
    Finish {
        edge: RefId,
        kind: Finish,
        size: f64,
    },
}
impl Operation {
    /// The graph only needs to know which sketch, if any, owns the root.
    pub fn source_entities(&self) -> Option<&[String]> {
        match self {
            Self::Extrude { entities, .. } | Self::Revolve { entities, .. } => Some(entities),
            Self::Registered(call) => call.source.as_ref().map(|s| s.entities.as_slice()),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Finish {
    Fillet,
    Chamfer,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct Properties {
    pub volume: f64,
    pub faces: usize,
    pub edges: usize,
    pub solids: usize,
    pub holes: Vec<[f64; 3]>,
}

impl Properties {
    /// Join the validation result from the same immutable graph revision.
    pub fn validated(self, valid: bool) -> Measurement {
        Measurement {
            volume: self.volume,
            faces: self.faces,
            edges: self.edges,
            solids: self.solids,
            valid,
            holes: self.holes,
        }
    }
}

#[derive(serde::Serialize, PartialEq, Debug, Clone)]
pub struct Measurement {
    pub volume: f64,
    pub faces: usize,
    pub edges: usize,
    pub solids: usize,
    pub valid: bool,
    pub holes: Vec<[f64; 3]>,
}

impl KernelError {
    fn native(e: opus_occt_sys::Error) -> Self {
        match e {
            opus_occt_sys::Error::InvalidArgument => Self::InvalidDimensions,
            opus_occt_sys::Error::KernelFailure => Self::OperationFailed,
            opus_occt_sys::Error::CopyFailed(i) => Self::CopyFailed(i),
            opus_occt_sys::Error::EdgeFailed(i) => Self::EdgeFailed(i),
            opus_occt_sys::Error::EdgeAmbiguous(_) => Self::Reference(Status::Ambiguous),
            opus_occt_sys::Error::AllocationFailure => Self::AllocationFailed,
        }
    }
}
impl std::fmt::Display for KernelError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if let Self::Refused(details) = self {
            return write!(
                f,
                "{} {} {}",
                details.code, details.feature_id, details.parameters
            );
        }
        if let Self::CopyFailed(i) = self {
            return write!(f, "feature.pattern.copy_failed position={i}");
        }
        write!(f, "kernel.{self:?}")
    }
}
impl std::error::Error for KernelError {}

pub struct Occt;

impl Occt {
    pub fn prism(
        profile: &[[f64; 2]],
        entities: &[String],
        height: f64,
        frame: &[f64; 9],
    ) -> Result<Body, KernelError> {
        if entities.is_empty() {
            return Err(KernelError::InvalidDimensions);
        }
        let _slot = budget::caller()?;
        Body::sweep(
            Shape::prism(profile, height, frame)?,
            Primitive::Extrude,
            entities,
            profile,
        )
    }
    /// Process-wide switch. Unset or 1 enables the guarded single-hole path.
    /// Unknown settings fall back to the full Boolean, as does 0.
    pub fn local_cut_enabled() -> bool {
        static ENABLED: std::sync::LazyLock<bool> = std::sync::LazyLock::new(|| {
            std::env::var_os("OPUS_LOCAL_CUT").is_none_or(|value| value == "1")
        });
        *ENABLED
    }
}

/// Reference path for differential tests: untrimmed workload, exact port comparison.
pub struct FullOcct;
impl Kernel for FullOcct {
    type Body = Body;
    fn identity(&self) -> KernelIdentity {
        Occt.identity()
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        Occt.box_brep(dimensions_mm)
    }
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError> {
        if let Operation::Holes {
            centers,
            diameter,
            depth,
        } = operation
        {
            let body = parent.ok_or(KernelError::InvalidDimensions)?;
            let _slot = budget::caller()?;
            body.follow(body.0.cut(centers, *diameter, *depth, false)?)
        } else {
            Occt.apply(parent, operation)
        }
    }
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError> {
        Occt.measure(body)
    }
    fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError> {
        Occt.serialize(body)
    }
}

impl Kernel for Occt {
    type Body = Body;
    fn identity(&self) -> KernelIdentity {
        KernelIdentity(
            opus_occt_sys::part::kernel_version(),
            "BRepTools.Write/default",
            opus_occt_sys::part::kernel_tolerance().to_bits(),
        )
    }
    fn distinct(&self, a: &Body, b: &Body) -> bool {
        self.try_distinct(a, b).unwrap_or(false)
    }
    fn try_distinct(&self, a: &Body, b: &Body) -> Result<bool, KernelError> {
        let _slot = budget::caller()?;
        a.0.distinct(&b.0)
    }
    fn box_brep(&self, dimensions_mm: [f64; 3]) -> Result<Vec<u8>, KernelError> {
        let _slot = budget::caller()?;
        remote::box_brep(dimensions_mm)
    }
    fn apply(&self, parent: Option<&Body>, operation: &Operation) -> Result<Body, KernelError> {
        let _slot = budget::caller()?;
        let body = || parent.ok_or(KernelError::InvalidDimensions);
        match operation {
            Operation::Extrude {
                profile,
                height,
                entities,
            } if parent.is_none() => Body::sweep(
                Shape::sweep(profile, *height, false)?,
                Primitive::Extrude,
                entities,
                profile,
            ),
            Operation::Revolve {
                profile,
                degrees,
                entities,
            } if parent.is_none() => Body::sweep(
                Shape::sweep(profile, *degrees, true)?,
                Primitive::Revolve,
                entities,
                profile,
            ),
            Operation::Registered(req) => {
                let policy = req.descriptor().lineage;
                if parent.is_none() != req.descriptor().is_root()
                    || matches!(
                        policy,
                        Some(registry::Lineage::Binary | registry::Lineage::Piece)
                    )
                {
                    return Err(KernelError::InvalidDimensions);
                }
                // Resolve pinned face IDs on this exact revision, before dispatch.
                // A worker replay retains the same parent recipe and local indices.
                let mut args = req.args().clone();
                let mut openings = Vec::new();
                let edges = req
                    .edges()
                    .map(|selected| body()?.resolve_edges(req, selected, &mut args))
                    .transpose()?;
                if let Some(selected) = req.bores() {
                    let face = body()?
                        .1
                        .face(&selected.support)
                        .map_err(KernelError::Reference)?;
                    args["support"] = serde_json::json!(face);
                }
                if policy == Some(registry::Lineage::Openings) {
                    if args["thickness"].as_f64().is_none_or(|t| t <= 0.) {
                        return Err(req.refused());
                    }
                    openings = body()?.opening_members(req)?;
                    args["openings"] = serde_json::json!(openings);
                }
                if let Some(selected) = req.selection() {
                    let b = body()?;
                    let (faces, neutral) = b.resolve_faces(req, selected)?;
                    args["faces"] = serde_json::json!(faces);
                    args["neutral"] = serde_json::json!(neutral);
                }
                let shape =
                    Shape::registered(parent.map(|b| &b.0), req, args).map_err(|error| {
                        if let Some(rows) = &edges {
                            return rows.failure(req, error);
                        }
                        if (!openings.is_empty()
                            || req.selection().is_some()
                            || req.bores().is_some()
                            || policy == Some(registry::Lineage::Offset))
                            && matches!(
                                error,
                                KernelError::InvalidDimensions | KernelError::OperationFailed
                            )
                        {
                            req.refused()
                        } else {
                            error
                        }
                    })?;
                let origin = || Derivation {
                    feature: req.feature.clone(),
                    operation: req.name().into(),
                    owner: req.owner().into(),
                    version: req.version(),
                    position: None,
                };
                match policy {
                    Some(registry::Lineage::Profile | registry::Lineage::Sections) => {
                        let source = req.source.as_ref().ok_or(KernelError::InvalidDimensions)?;
                        let spans = if source.sections.is_empty() {
                            req.args()["path"]
                                .as_array()
                                .ok_or(KernelError::WorkerProtocol)?
                                .len()
                        } else {
                            source.sections.len() - 1
                        };
                        if !complete_profile(shape.topology()?, source.points.len(), spans) {
                            return Err(KernelError::WorkerProtocol);
                        }
                        let mut root = Body::sweep(
                            shape,
                            Primitive::Profile,
                            &source.entities,
                            &source.points,
                        )?;
                        root.1.set_registration(origin());
                        if !source.sections.is_empty() {
                            root.1
                                .set_sections(&source.sections)
                                .ok_or(KernelError::WorkerProtocol)?;
                        }
                        Ok(root)
                    }
                    Some(registry::Lineage::Bores) => body()?.bored(
                        shape,
                        origin(),
                        req.bores().ok_or(KernelError::WorkerProtocol)?,
                        req.args()["through"].as_f64() == Some(1.),
                    ),
                    Some(registry::Lineage::Edges) => body()?.finished_edges(
                        shape,
                        origin(),
                        req.edges().ok_or(KernelError::WorkerProtocol)?,
                        edges.as_ref().ok_or(KernelError::WorkerProtocol)?,
                    ),
                    Some(registry::Lineage::Draft) => body()?.deformed(shape),
                    Some(registry::Lineage::Offset) => {
                        body()?.offset_skin(shape, req.args()["round"].as_f64() == Some(1.))
                    }
                    Some(registry::Lineage::Binary | registry::Lineage::Piece) => {
                        Err(KernelError::InvalidDimensions)
                    }
                    None => body()?.follow(shape),
                    Some(
                        policy @ (registry::Lineage::Replica
                        | registry::Lineage::Pattern
                        | registry::Lineage::Openings),
                    ) => {
                        let b = body()?;
                        let raw = shape.topology()?;
                        let change = |i: usize| {
                            let h = raw.history.get(i)?;
                            Some(Change {
                                deleted: h.deleted,
                                retained: h.retained,
                                modified: &h.modified,
                                generated: &h.generated,
                            })
                        };
                        let matches_kind =
                            |i: usize, edge| raw.kinds.get(i) == Some(if edge { &6 } else { &4 });
                        let table = if policy == registry::Lineage::Openings {
                            b.1.open_skin(origin(), &openings, change, matches_kind)
                        } else if policy == registry::Lineage::Replica {
                            b.1.replicate(origin(), change, matches_kind)
                        } else {
                            let count = registry::position_count(req.args())
                                .ok_or(KernelError::WorkerProtocol)?;
                            b.1.pattern(origin(), count, change, matches_kind)
                        }
                        .ok_or(KernelError::WorkerProtocol)?;
                        Ok(Body(shape, table))
                    }
                }
            }
            Operation::Bisect { x } => {
                let b = body()?;
                b.follow(b.0.bisect(*x)?)
            }
            Operation::Holes {
                centers,
                diameter,
                depth,
            } => {
                let b = body()?;
                b.follow(b.0.cut(centers, *diameter, *depth, Self::local_cut_enabled())?)
            }
            Operation::Finish { edge, kind, size } => {
                let b = body()?;
                let member = b.1.edge(edge).map_err(KernelError::Reference)?;
                b.follow(b.0.finish(*size, *kind == Finish::Chamfer, member)?)
            }
            _ => Err(KernelError::InvalidDimensions),
        }
    }
    fn apply_plan(
        &self,
        parent: Option<&Body>,
        steps: &[(&str, &Operation, Option<&Body>)],
    ) -> Result<Option<Vec<Body>>, KernelError> {
        let _slot = budget::caller()?;
        let ops: Vec<_> = steps
            .iter()
            .map(|(_, op, prior)| (*op, prior.map(|b| &b.0)))
            .collect();
        let Some(shapes) = Shape::plan(parent.map(|b| &b.0), &ops)? else {
            return Ok(None);
        };
        if shapes.is_empty() || shapes.len() > steps.len() {
            return Err(KernelError::WorkerProtocol);
        }
        let mut results = Vec::with_capacity(shapes.len());
        for (shape, &(id, op, _)) in shapes.into_iter().zip(steps) {
            let body = if let Some(base) = results.last().or(parent) {
                base.follow(shape)?
            } else if let Operation::Extrude {
                profile, entities, ..
            } = op
            {
                let mut root = Body::sweep(shape, Primitive::Extrude, entities, profile)?;
                root.identify_source(id);
                root
            } else {
                return Err(KernelError::WorkerProtocol);
            };
            results.push(body);
        }
        Ok(Some(results))
    }
    fn measure(&self, body: &Body) -> Result<Measurement, KernelError> {
        let _slot = budget::caller()?;
        body.0.measure()
    }
    fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError> {
        let _slot = budget::caller()?;
        body.0.brep()
    }
}
