//! Only the worker touches live bodies. The document owns immutable recovery
//! recipes, explicit frozen snapshots, reference tables and publication.
use crate::{Kernel, KernelError, Occt, supervision::Process};
use opus_occt_sys::part::{self, Member, Topology};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet, VecDeque};
use std::io::{self, BufReader, BufWriter, Read, Write};
use std::process::{ChildStdin, ChildStdout, Command};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicU64, Ordering},
};
use std::sync::{OnceLock, Weak};
use std::time::{Duration, Instant};

use crate::delta;
use crate::registry::{Descriptor, Invocation, Registry};
use std::collections::BTreeMap;

mod plan;
mod providers;
use providers::Providers;

const OWNER: &str = "opus.occt";
const OPS: &[&str] = &[
    "Box",
    "Sweep",
    "Prism",
    "Bisect",
    "Cut",
    "Finish",
    "Plane",
    "Curvature",
    "BoreInfo",
    "Witness",
    "EdgeVertices",
    "MassBounds",
    "Brep",
    "Validate",
    "Measure",
    "Snapshot",
    "Restore",
    "Properties",
    "Distinct",
];

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Capabilities {
    version: [u16; 2],
    owner: String,
    identity: (String, String, u64),
    #[serde(deserialize_with = "crate::registry::unique")]
    operations: BTreeMap<String, u32>,
    extensions: Vec<Descriptor>,
    limits: [usize; 3],
    restrictions: Vec<String>,
    plans: Vec<u32>,
    deltas: Vec<u32>,
}
impl Capabilities {
    #[cfg(test)]
    fn local() -> Self {
        Self::from_providers(&Providers::deployed().unwrap())
    }
    fn from_providers(providers: &Providers) -> Self {
        Self {
            version: [2, 1],
            owner: OWNER.into(),
            identity: identity(),
            operations: OPS.iter().map(|name| (name.to_string(), 1)).collect(),
            extensions: providers.schemas(),
            limits: [META, IMAGE, part::max_validation_threads()],
            restrictions: [
                "ordered-ccw-profile",
                "one-target-optional-tool",
                "holes-xy-stock",
                "witness-face-edge",
            ]
            .map(String::from)
            .to_vec(),
            plans: vec![1],
            deltas: vec![1],
        }
    }
    fn extensions(&self) -> Result<Registry, KernelError> {
        if self.version != [2, 1]
            || self.identity != identity()
            || self.owner.trim().is_empty()
            || self.limits[0] != META
            || self.limits[1] != IMAGE
            || self.limits[2] == 0
            || self.limits[2] > part::max_validation_threads()
            || self.operations.values().any(|v| *v == 0)
            || self.plans.contains(&0)
            || self.deltas.contains(&0)
            || self.restrictions.iter().any(|s| {
                !matches!(
                    s.as_str(),
                    "ordered-ccw-profile"
                        | "one-parent"
                        | "one-target-optional-tool"
                        | "holes-xy-stock"
                        | "witness-face-edge"
                )
            })
        {
            return Err(KernelError::WorkerProtocol);
        }
        let mut registry = Registry::default();
        for d in &self.extensions {
            registry
                .register(&self.owner, d.clone())
                .map_err(|_| KernelError::WorkerProtocol)?;
        }
        Ok(registry)
    }
    // A configured executable is the sole provider. Refuse an unsupported
    // request before writing, also when a replacement has fewer capabilities.
    fn allows(&self, task: &Task) -> bool {
        let name = match task {
            Task::Box(..) => "Box",
            Task::Sweep(..) => "Sweep",
            Task::Prism(..) => "Prism",
            Task::Bisect(..) => "Bisect",
            Task::Cut(..) => "Cut",
            Task::Finish(..) => "Finish",
            Task::Plane(..) => "Plane",
            Task::Curvature(..) => "Curvature",
            Task::BoreInfo(..) => "BoreInfo",
            Task::Witness(..) => "Witness",
            Task::EdgeVertices(..) => "EdgeVertices",
            Task::MassBounds => "MassBounds",
            Task::Brep => "Brep",
            Task::Validate(n) | Task::Measure(n) if *n > self.limits[2] => return false,
            Task::Validate(..) => "Validate",
            Task::Measure(..) => "Measure",
            Task::Snapshot => "Snapshot",
            Task::Restore => "Restore",
            Task::Properties => "Properties",
            Task::Distinct => "Distinct",
            Task::Plan1(steps) => return self.allows_plan(steps),
            Task::Describe => return false,
            Task::Registered(owner, descriptor, args, _) => {
                return self.owner == *owner
                    && self.extensions.contains(descriptor)
                    && descriptor.accepts(args);
            } // BENCH_ALLOWED
        };
        self.operations.get(name) == Some(&1)
    }
}

static DEPLOYED: OnceLock<Capabilities> = OnceLock::new();

fn describe(child: &mut Process<Input, Output>) -> Result<Capabilities, KernelError> {
    let hello = Input {
        header: Header {
            key: identity(),
            seq: 0,
            parent: None,
            other: None,
            release: vec![],
            task: Task::Describe,
            delta_from: None,
        },
        parent: Arc::default(),
        other: Arc::default(),
    };
    let reply = child.call(hello, LIMIT, part::cancel_requested)?;
    match reply.result {
        Answer::Catalogue(info) if reply.image.is_empty() && reply.topo.is_empty() => {
            info.extensions()?;
            // An executable profile is fixed for the owner's lifetime.
            // Never mix recipes from incompatible providers in a pool.
            if DEPLOYED.get_or_init(|| (*info).clone()) != info.as_ref() {
                return Err(KernelError::WorkerProtocol);
            }
            Ok(*info)
        }
        _ => Err(KernelError::WorkerProtocol),
    }
}

pub(crate) fn registry() -> Result<Registry, KernelError> {
    let slot = lane(None, None)?;
    let result = slot.catalogue.extensions();
    IDLE.lock().unwrap_or_else(|e| e.into_inner()).push(slot);
    result
}

struct Recipe {
    id: u64,
    task: Task,
    parent: Option<Arc<Recipe>>,
    tool: Option<Arc<Recipe>>,
    local: bool,
    topo: Vec<u8>,
    checkpoint: OnceLock<Option<Arc<[u8]>>>,
}
impl Drop for Recipe {
    fn drop(&mut self) {
        // Histories can be much longer than a thread's call stack.
        let mut pending = Vec::new();
        let mut next = self.parent.take();
        if let Some(tool) = self.tool.take() {
            pending.push(tool);
        }
        while let Some(node) = next.take().or_else(|| pending.pop()) {
            if let Some(mut item) = Arc::into_inner(node) {
                next = item.parent.take();
                if let Some(tool) = item.tool.take() {
                    pending.push(tool);
                }
            }
        }
    }
}
impl std::fmt::Debug for Recipe {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Recipe")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}
#[derive(Clone, Debug)]
pub(crate) struct Shape {
    node: Arc<Recipe>,
    topology: Option<Arc<Topology>>,
    // A positive worker proof, bound only to the exact previous recipe.
    different_from: Option<u64>,
}

#[derive(Clone, Serialize, Deserialize)]
enum Task {
    Describe,
    Registered(
        String,
        Descriptor,
        #[serde(deserialize_with = "crate::registry::arguments")] serde_json::Value,
        bool,
    ),
    Box([f64; 3]),
    Sweep(Vec<[f64; 2]>, f64, bool),
    Prism(Vec<[f64; 2]>, f64, [f64; 9]),
    Bisect(f64),
    Cut(Vec<[f64; 2]>, f64, Option<f64>, bool),
    Finish(f64, bool, Member),
    Plane(Member),
    Curvature(Member),
    BoreInfo(usize),
    Witness(Vec<Member>),
    EdgeVertices(Vec<Member>),
    MassBounds,
    Brep,
    Validate(usize),
    Measure(usize),
    Snapshot,
    Restore,
    Properties,
    Distinct,
    Plan1(Vec<plan::Step>),
    // BENCH_TASK
}

impl Task {
    fn requires_other(&self) -> bool {
        matches!(self, Self::Distinct)
            || matches!(self,Self::Registered(_,schema,_,_) if schema.lineage==Some(crate::registry::Lineage::Binary))
    }
    fn bore_count(&self) -> Option<usize> {
        match self {
            Self::Registered(_, schema, args, _)
                if schema.lineage == Some(crate::registry::Lineage::Bores) =>
            {
                args["centres"].as_array().map(Vec::len)
            }
            _ => None,
        }
    }

    // Delta v1 encodes only parent history. Bores and edge treatments also
    // carry pairs in tool/fragment order, including on recipe replay.
    fn derived_shape(&self) -> bool {
        use crate::registry::Lineage;
        !matches!(self, Self::Registered(_, schema, _, _)
            if matches!(schema.lineage, Some(Lineage::Bores | Lineage::Edges)))
            && matches!(
                self,
                Self::Cut(..)
                    | Self::Registered(..)
                    | Self::Bisect(..)
                    | Self::Finish(..)
                    | Self::Plan1(_)
                    | Self::Restore
            )
    }
    // A non-finite optional depth serializes as null, changing a blind hole into a through hole.
    fn finite(&self) -> bool {
        let points = |p: &[[f64; 2]]| p.iter().flatten().all(|n| n.is_finite());
        match self {
            Self::Describe => true,
            Self::Plan1(steps) => steps.iter().all(plan::Step::finite),
            Self::Registered(_, schema, args, _) => schema.accepts(args),
            Self::Box(d) => d.iter().all(|v| v.is_finite()),
            Self::Sweep(p, h, _) => points(p) && h.is_finite(),
            Self::Prism(p, h, f) => points(p) && h.is_finite() && f.iter().all(|v| v.is_finite()),
            Self::Cut(p, d, h, _) => points(p) && d.is_finite() && h.is_none_or(f64::is_finite),
            Self::Bisect(x) | Self::Finish(x, _, _) => x.is_finite(),
            Self::BoreInfo(count) => (1..=256).contains(count),
            Self::EdgeVertices(ms) => EDGE_BATCH.contains(&ms.len()),
            Self::Plane(_)
            | Self::Curvature(_)
            | Self::Witness(_)
            | Self::MassBounds
            | Self::Brep
            | Self::Properties
            | Self::Validate(_)
            | Self::Snapshot
            | Self::Restore
            | Self::Measure(_)
            | Self::Distinct => true,
            // BENCH_FINITE
        }
    }
}

#[derive(Serialize, Deserialize)]
enum Answer {
    Catalogue(Box<Capabilities>),
    Value(bool),
    Properties(crate::Properties),
    Measured(crate::Properties, bool),
    Snapshot(bool),
    Plane([[f64; 3]; 2]),
    Curvature([f64; 4]),
    BoreInfo(Vec<[f64; 10]>),
    Witness(Vec<[f64; 5]>),
    EdgeVertices(Vec<[usize; 2]>),
    MassBounds([f64; 9]),
    Shape(bool),
    Plan1(Vec<plan::Item>),
    PlanError(u64, plan::Fault),
    Bytes,
    Invalid,
    CopyFailed(u32),
    EdgeFailed(u32),
    EdgeAmbiguous(u32),
    Failed,
    Allocation,
    // BENCH_ANSWER
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Header {
    key: (String, String, u64),
    seq: u64,
    parent: Option<u64>,
    other: Option<u64>,
    release: Vec<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    delta_from: Option<u64>,
    task: Task,
}

fn identity() -> (String, String, u64) {
    let k = Occt.identity();
    (k.0.into(), k.1.into(), k.2)
}

struct Input {
    header: Header,
    parent: Arc<[u8]>,
    other: Arc<[u8]>,
}
struct Output {
    result: Answer,
    image: Vec<u8>,
    topo: Vec<u8>,
}

// Private protocol v2. Reject text on stdout before interpreting it as a length.
// Bounds apply to an individual message, not the document or an assembly.
const MAGIC: &[u8; 4] = b"OPW2";
const META: usize = 64 << 20;
const IMAGE: usize = 1 << 30;
// Allow two decimal 64-bit indices per JSON row and space for the envelope.
const EDGE_BATCH: std::ops::RangeInclusive<usize> = 1..=META / 64;
fn read(r: &mut impl Read, max: usize) -> io::Result<Vec<u8>> {
    let mut magic = [0u8; 4];
    r.read_exact(&mut magic)?;
    if &magic != MAGIC {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut len = [0u8; 8];
    r.read_exact(&mut len)?;
    let len = usize::try_from(u64::from_le_bytes(len)).map_err(|_| io::ErrorKind::InvalidData)?;
    if len > max {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut bytes = Vec::new();
    bytes
        .try_reserve_exact(len)
        .map_err(|_| io::ErrorKind::OutOfMemory)?;
    bytes.resize(len, 0);
    r.read_exact(&mut bytes)?;
    Ok(bytes)
}
fn write(w: &mut impl Write, b: &[u8]) -> io::Result<()> {
    w.write_all(MAGIC)?;
    w.write_all(&(b.len() as u64).to_le_bytes())?;
    w.write_all(b)
}

/// Check all three frames while the caller still owns this process.
/// A mismatched reply must never enter the idle pool.
fn compatible(task: &Task, reply: &Answer, image: bool, topo: bool) -> bool {
    use Answer as A;
    use Task as T;
    let empty = !image && !topo;
    match (task, reply) {
        (_, A::Invalid | A::Failed | A::Allocation) => empty,
        (T::Registered(_, schema, args, _), A::CopyFailed(i)) => {
            empty
                && schema.lineage == Some(crate::registry::Lineage::Pattern)
                && crate::registry::position_count(args)
                    .is_some_and(|n| (1..n).contains(&(*i as usize)))
        }
        (T::Registered(_, schema, args, _), A::EdgeFailed(i) | A::EdgeAmbiguous(i)) => {
            empty
                && schema.lineage == Some(crate::registry::Lineage::Edges)
                && args["edges"]
                    .as_array()
                    .is_some_and(|edges| (*i as usize) < edges.len())
        }
        (T::Box(_) | T::Brep, A::Bytes) => image && !topo,
        (T::Snapshot, A::Snapshot(exact)) => *exact == image && !topo,
        (T::Describe, A::Catalogue(_))
        | (T::Properties, A::Properties(_))
        | (T::Measure(_), A::Measured(..))
        | (T::Plane(_), A::Plane(_))
        | (T::Curvature(_), A::Curvature(_))
        | (T::Validate(_) | T::Distinct, A::Value(_))
        | (T::Plan1(_), A::PlanError(..)) => empty,
        (T::Witness(members), A::Witness(records)) => empty && members.len() == records.len(),
        (T::MassBounds, A::MassBounds(v)) => {
            empty
                && v.iter().all(|n| n.is_finite())
                && (0..3).all(|i| v[i] < v[i + 3] && (v[i]..=v[i + 3]).contains(&v[i + 6]))
        }
        (T::EdgeVertices(edges), A::EdgeVertices(rows)) => {
            empty && edges.len() == rows.len() && rows.iter().flatten().all(|&id| id != 0)
        }
        (T::BoreInfo(count), A::BoreInfo(records)) => {
            empty
                && *count == records.len()
                && records.iter().all(|row| {
                    row.iter().all(|v| v.is_finite())
                        && row[9] > 0.
                        && (row[3..6].iter().map(|n| n * n).sum::<f64>() - 1.).abs() <= 1e-12
                        && (0..3)
                            .map(|i| (row[6 + i] - row[i]) * row[3 + i])
                            .sum::<f64>()
                            > 0.
                })
        }
        (T::Plan1(_), A::Plan1(_)) => !image && topo,
        (
            T::Sweep(..)
            | T::Bisect(_)
            | T::Finish(..)
            | T::Prism(..)
            | T::Cut(..)
            | T::Registered(..)
            | T::Restore,
            A::Shape(_),
        ) => !image && topo,
        // BENCH_COMPATIBLE
        _ => false,
    }
}

fn exchange(
    w: &mut ChildStdin,
    r: &mut BufReader<ChildStdout>,
    input: Input,
) -> io::Result<Output> {
    let w = &mut BufWriter::with_capacity(1024, w);
    write(w, &serde_json::to_vec(&input.header)?)?;
    write(w, &input.parent)?;
    write(w, &input.other)?;
    w.flush()?;
    let (seq, result): (u64, Answer) = serde_json::from_slice(&read(r, META)?)?;
    if seq != input.header.seq {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let image = read(r, IMAGE)?;
    let topo = read(r, IMAGE)?;
    if !compatible(
        &input.header.task,
        &result,
        !image.is_empty(),
        !topo.is_empty(),
    ) {
        return Err(io::ErrorKind::InvalidData.into());
    }
    if matches!(result, Answer::Shape(_)) {
        let expected = input.header.delta_from;
        let actual = if topo.first() == Some(&delta::TAG) {
            let prefix = topo.get(1..9).ok_or(io::ErrorKind::InvalidData)?;
            Some(u64::from_le_bytes(
                prefix.try_into().map_err(|_| io::ErrorKind::InvalidData)?,
            ))
        } else {
            None
        };
        if expected != actual {
            return Err(io::ErrorKind::InvalidData.into());
        }
    }
    Ok(Output {
        result,
        image,
        topo,
    })
}

// The membership mirror is private to one supervised process. Eviction only
// affects speed. No document, reference table or recipe lives exclusively here.
const MAX_RESIDENT: usize = 1024;
const MAX_TOPO: usize = 32 << 20;
const LIMIT: Duration = Duration::from_secs(180);
struct Resident {
    id: u64,
    ticket: Weak<Recipe>,
    bytes: usize,
}
#[derive(Default)]
struct Cache {
    known: HashSet<u64>,
    // Protect the live targets of enclosing binary recipes during tool replay.
    protected: Vec<u64>,
    entries: VecDeque<Resident>,
    bytes: usize,
    release: Vec<u64>,
}
impl Cache {
    fn insert(&mut self, node: &Arc<Recipe>, pin: Option<u64>) {
        let size = node.topo.len();
        if self.entries.len() >= MAX_RESIDENT
            || self.bytes + size > MAX_TOPO
            || self.entries.len() % 16 == 15
        {
            self.entries.retain(|e| {
                if e.ticket.strong_count() == 0 {
                    self.known.remove(&e.id);
                    self.bytes -= e.bytes;
                    self.release.push(e.id);
                    false
                } else {
                    true
                }
            });
        }
        // A comparison or a binary operation needs both live inputs.
        while self.entries.len() >= MAX_RESIDENT || self.bytes + size > MAX_TOPO {
            let Some(i) = self
                .entries
                .iter()
                .position(|e| Some(e.id) != pin && !self.protected.contains(&e.id))
            else {
                break;
            };
            let e = self.entries.remove(i).unwrap();
            self.bytes -= e.bytes;
            self.known.remove(&e.id);
            self.release.push(e.id);
        }
        self.bytes += size;
        self.known.insert(node.id);
        self.entries.push_back(Resident {
            id: node.id,
            ticket: Arc::downgrade(node),
            bytes: size,
        });
    }
}
struct Lane {
    catalogue: Capabilities,
    child: Process<Input, Output>,
    cache: Cache,
    owner: std::thread::ThreadId,
}
static IDLE: Mutex<Vec<Lane>> = Mutex::new(Vec::new());
static NEXT: AtomicU64 = AtomicU64::new(1);

fn lane(parent: Option<u64>, other: Option<u64>) -> Result<Lane, KernelError> {
    let owner = std::thread::current().id();
    {
        let mut idle = IDLE.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((i, _)) = idle.iter().enumerate().max_by_key(|(_, lane)| {
            (
                parent.is_some_and(|p| lane.cache.known.contains(&p)),
                other.is_some_and(|p| lane.cache.known.contains(&p)),
                lane.owner == owner,
            )
        }) {
            let mut slot = idle.swap_remove(i);
            slot.owner = owner;
            return Ok(slot);
        }
    }
    let exe = std::env::current_exe().map_err(|_| KernelError::WorkerStart)?;
    let dir = exe.parent().ok_or(KernelError::WorkerStart)?;
    let name = if cfg!(windows) {
        "opus-kernel-worker.exe"
    } else {
        "opus-kernel-worker"
    };
    let sibling = dir.join(name);
    let path = if sibling.is_file() {
        sibling
    } else if dir.ends_with("deps") || dir.ends_with("examples") {
        dir.parent().ok_or(KernelError::WorkerStart)?.join(name)
    } else {
        return Err(KernelError::WorkerStart);
    };
    let mut child = Process::spawn(Command::new(path), exchange)?;
    let catalogue = describe(&mut child)?;
    Ok(Lane {
        catalogue,
        child,
        cache: Cache::default(),
        owner,
    })
}

impl Lane {
    fn call(
        &mut self,
        start: Instant,
        seq: u64,
        parent: Option<u64>,
        other: Option<u64>,
        task: Task,
        image: Arc<[u8]>,
    ) -> Result<Output, KernelError> {
        if !self.catalogue.allows(&task) {
            return Err(KernelError::UnsupportedOperation);
        }
        // Snapshot payloads are complete. To reproduce the recorded delta
        // bytes on restore only its original basis ID is needed.
        let delta_from =
            parent.filter(|_| task.derived_shape() && self.catalogue.deltas.contains(&1));
        let parent = if matches!(task, Task::Restore) {
            None
        } else {
            parent
        };
        let msg = Input {
            header: Header {
                delta_from,
                key: identity(),
                seq,
                parent,
                other,
                release: std::mem::take(&mut self.cache.release),
                task,
            },
            parent: image,
            other: Arc::default(),
        };
        let left = LIMIT
            .checked_sub(start.elapsed())
            .ok_or(KernelError::TimedOut)?;
        self.child.call(msg, left, part::cancel_requested)
    }

    // Only successful predecessors, never the request which failed. The
    // supervisor can stop a replay in exactly the same way as a fresh build.
    fn ensure(
        &mut self,
        start: Instant,
        target: &Arc<Recipe>,
        pin: Option<u64>,
    ) -> Result<(), KernelError> {
        let mut path = Vec::new();
        let mut cursor = Some(target);
        while let Some(node) = cursor {
            if self.cache.known.contains(&node.id) {
                break;
            }
            path.push(node);
            if node.checkpoint.get().is_some_and(Option::is_some) {
                break;
            }
            cursor = node.parent.as_ref();
        }
        for node in path.into_iter().rev() {
            let (task, image, parent) = match node.checkpoint.get().and_then(Option::as_ref) {
                Some(bytes) => (
                    Task::Restore,
                    bytes.clone(),
                    // Reproduce the original wire encoding, including full
                    // topology on derived operations with new named ports.
                    node.parent
                        .as_ref()
                        .filter(|_| node.topo.first() == Some(&delta::TAG))
                        .map(|n| n.id),
                ),
                None => (
                    node.task.clone(),
                    Arc::default(),
                    node.parent.as_ref().map(|n| n.id),
                ),
            };
            let second = if task.requires_other() {
                let tool = node.tool.as_ref().ok_or(KernelError::WorkerProtocol)?;
                // Ordinary single-parent chains remain iterative. Only nested
                // tool branches consume stack, with an explicit depth bound.
                if self.cache.protected.len() >= 32 {
                    return Err(KernelError::InvalidDimensions);
                }
                self.cache.protected.extend(pin);
                let result = self.ensure(start, tool, parent);
                if pin.is_some() {
                    self.cache.protected.pop();
                }
                result?;
                Some(tool.id)
            } else {
                None
            };
            let restored = self.call(start, node.id, parent, second, task, image)?;
            match restored.result {
                Answer::Shape(local) if local == node.local && restored.topo == node.topo => {
                    self.cache.insert(node, pin)
                }
                Answer::Allocation => return Err(KernelError::AllocationFailed),
                Answer::Failed => return Err(KernelError::OperationFailed),
                _ => return Err(KernelError::WorkerProtocol),
            }
        }
        Ok(())
    }
}

fn dispatch(
    body: Option<&Shape>,
    other: Option<&Shape>,
    task: Task,
) -> Result<(Option<Arc<Recipe>>, Output), KernelError> {
    if !task.finite() {
        return Err(KernelError::InvalidDimensions);
    }
    let start = Instant::now();
    let seq = NEXT.fetch_add(1, Ordering::Relaxed);
    let parent = body.map(|b| b.node.id);
    let second = other.map(|b| b.node.id);
    let mut slot = lane(parent, second)?;
    #[cfg(test)]
    KILL_ON_SEND.with(|f| {
        if f.replace(false) {
            slot.child.terminate_test();
        }
    });
    if let Some(b) = body {
        slot.ensure(start, &b.node, None)?;
    }
    if let Some(b) = other {
        slot.ensure(start, &b.node, parent)?;
    }
    let mut reply = slot.call(start, seq, parent, second, task.clone(), Arc::default())?;
    if matches!(reply.result, Answer::Bytes | Answer::Snapshot(true)) && reply.image.is_empty() {
        return Err(KernelError::WorkerProtocol);
    }
    // Reject a foreign index or a non-vertex before returning this worker to the pool.
    if let Answer::EdgeVertices(rows) = &reply.result {
        let kinds = &body.ok_or(KernelError::WorkerProtocol)?.topology()?.kinds;
        if rows.iter().flatten().any(|&id| kinds.get(id) != Some(&7)) {
            return Err(KernelError::WorkerProtocol);
        }
    }
    let node = if let Answer::Shape(local) = reply.result {
        let node = Arc::new(Recipe {
            id: seq,
            task,
            parent: body.map(|b| b.node.clone()),
            tool: other.map(|b| b.node.clone()),
            local,
            topo: std::mem::take(&mut reply.topo),
            checkpoint: OnceLock::new(),
        });
        slot.cache.insert(&node, None);
        Some(node)
    } else {
        None
    };
    IDLE.lock().unwrap_or_else(|e| e.into_inner()).push(slot);
    match reply.result {
        Answer::Invalid => Err(KernelError::InvalidDimensions),
        Answer::CopyFailed(i) => Err(KernelError::CopyFailed(i)),
        Answer::EdgeFailed(i) => Err(KernelError::EdgeFailed(i)),
        Answer::EdgeAmbiguous(_) => Err(KernelError::Reference(crate::Status::Ambiguous)),
        Answer::Failed => Err(KernelError::OperationFailed),
        Answer::Allocation => Err(KernelError::AllocationFailed),
        _ => Ok((node, reply)),
    }
}
pub(crate) fn box_brep(d: [f64; 3]) -> Result<Vec<u8>, KernelError> {
    as_bytes(dispatch(None, None, Task::Box(d))?.1)
}
fn as_bytes(out: Output) -> Result<Vec<u8>, KernelError> {
    match out.result {
        Answer::Bytes if !out.image.is_empty() => Ok(out.image),
        _ => Err(KernelError::WorkerProtocol),
    }
}

impl Shape {
    fn build(parent: Option<&Self>, t: Task) -> Result<Self, KernelError> {
        Self::with_tool(parent, None, t)
    }
    fn with_tool(parent: Option<&Self>, tool: Option<&Self>, t: Task) -> Result<Self, KernelError> {
        if tool.is_some() != t.requires_other() {
            return Err(KernelError::InvalidDimensions);
        }
        let (node, _) = dispatch(parent, tool, t)?;
        let node = node.ok_or(KernelError::WorkerProtocol)?;
        // DELTA_DECODE_BEGIN
        let topology = if node.topo.is_empty() {
            None
        } else if node.topo[0] == delta::TAG {
            let prev = parent.ok_or(KernelError::WorkerProtocol)?;
            Some(Arc::new(delta::decode(
                prev.node.id,
                &prev.topology()?.kinds,
                &node.topo,
            )?))
        } else {
            Some(Arc::new(
                part::decode_topology(&unpack(&node.topo)?)
                    .map_err(|_| KernelError::WorkerProtocol)?,
            ))
        };
        // DELTA_DECODE_END
        Ok(Self {
            node,
            topology,
            different_from: None,
        })
    }
    pub fn registered(
        parent: Option<&Self>,
        req: &Invocation,
        args: serde_json::Value,
    ) -> Result<Self, KernelError> {
        Self::build(
            parent,
            Task::Registered(
                req.owner().into(),
                req.descriptor().clone(),
                args,
                Occt::local_cut_enabled(),
            ),
        )
    }
    pub fn binary(&self, tool: &Self, req: &Invocation) -> Result<Self, KernelError> {
        Self::with_tool(
            Some(self),
            Some(tool),
            Task::Registered(
                req.owner().into(),
                req.descriptor().clone(),
                req.args().clone(),
                false,
            ),
        )
    }
    pub fn mass_bounds(&self) -> Result<[f64; 9], KernelError> {
        match dispatch(Some(self), None, Task::MassBounds)?.1.result {
            Answer::MassBounds(value) => Ok(value),
            _ => Err(KernelError::WorkerProtocol),
        }
    }
    pub fn checkpoint(&self) -> Result<(), KernelError> {
        if self.node.checkpoint.get().is_none() {
            let out = dispatch(Some(self), None, Task::Snapshot)?.1;
            let Answer::Snapshot(exact) = out.result else {
                return Err(KernelError::WorkerProtocol);
            };
            // If BinTools normalizes a direction, retain the recipe instead.
            let _ = self.node.checkpoint.set(exact.then(|| out.image.into()));
        }
        Ok(())
    }
    pub fn measure(&self) -> Result<crate::Measurement, KernelError> {
        let (count, _lease) = crate::budget::validation();
        match dispatch(Some(self), None, Task::Measure(count))?.1.result {
            Answer::Measured(p, ok) => Ok(p.validated(ok)),
            _ => Err(KernelError::WorkerProtocol),
        }
    }
    pub fn topology(&self) -> Result<&Topology, KernelError> {
        self.topology.as_deref().ok_or(KernelError::WorkerProtocol)
    }
    pub fn edge_sources(&self) -> Result<Vec<Member>, KernelError> {
        if let Task::Registered(_, schema, args, _) = &self.node.task
            && schema.lineage == Some(crate::registry::Lineage::Edges)
        {
            return serde_json::from_value(args["edges"].clone())
                .map_err(|_| KernelError::WorkerProtocol);
        }
        Err(KernelError::InvalidDimensions)
    }
    pub fn sweep(p: &[[f64; 2]], a: f64, r: bool) -> Result<Self, KernelError> {
        Self::build(None, Task::Sweep(p.into(), a, r))
    }
    pub fn prism(p: &[[f64; 2]], h: f64, f: &[f64; 9]) -> Result<Self, KernelError> {
        Self::build(None, Task::Prism(p.into(), h, *f))
    }
    pub fn bisect(&self, x: f64) -> Result<Self, KernelError> {
        Self::build(Some(self), Task::Bisect(x))
    }
    pub fn cut(
        &self,
        c: &[[f64; 2]],
        d: f64,
        h: Option<f64>,
        l: bool,
    ) -> Result<Self, KernelError> {
        Self::build(Some(self), Task::Cut(c.into(), d, h, l))
    }
    pub fn finish(&self, x: f64, c: bool, m: Member) -> Result<Self, KernelError> {
        Self::build(Some(self), Task::Finish(x, c, m))
    }
    pub fn localized_cut(&self) -> bool {
        self.node.local
    }
    pub fn distinct(&self, other: &Self) -> Result<bool, KernelError> {
        if self.different_from == Some(other.node.id) {
            return Ok(true);
        }
        match dispatch(Some(self), Some(other), Task::Distinct)?.1.result {
            Answer::Value(different) => Ok(different),
            _ => Err(KernelError::WorkerProtocol),
        }
    }
    pub fn plane(&self, m: Member) -> Result<[[f64; 3]; 2], KernelError> {
        if let Answer::Plane(p) = dispatch(Some(self), None, Task::Plane(m))?.1.result {
            Ok(p)
        } else {
            Err(KernelError::WorkerProtocol)
        }
    }
    pub fn curvature(&self, m: Member) -> Result<[f64; 4], KernelError> {
        if let Answer::Curvature(p) = dispatch(Some(self), None, Task::Curvature(m))?.1.result {
            Ok(p)
        } else {
            Err(KernelError::WorkerProtocol)
        }
    }
    pub fn bore_info(&self) -> Result<Vec<[f64; 10]>, KernelError> {
        let count = self
            .node
            .task
            .bore_count()
            .ok_or(KernelError::InvalidDimensions)?;
        if let Answer::BoreInfo(rows) = dispatch(Some(self), None, Task::BoreInfo(count))?.1.result
        {
            Ok(rows)
        } else {
            Err(KernelError::WorkerProtocol)
        }
    }
    pub fn witnesses(&self, ms: Vec<Member>) -> Result<Vec<[f64; 5]>, KernelError> {
        let n = ms.len();
        if let Answer::Witness(w) = dispatch(Some(self), None, Task::Witness(ms))?.1.result
            && w.len() == n
        {
            return Ok(w);
        }
        Err(KernelError::WorkerProtocol)
    }
    // Older OPW2 providers can still track the whole group. Never infer
    // an individual endpoint from coordinates if incidence is unavailable.
    pub fn supports_edge_vertices(&self) -> bool {
        DEPLOYED
            .get()
            .is_some_and(|cap| cap.allows(&Task::EdgeVertices(Vec::new())))
    }

    /// One pair of body-local vertex indices per edge, in the requested direction.
    pub fn edge_vertices(&self, members: Vec<Member>) -> Result<Vec<[usize; 2]>, KernelError> {
        if members.is_empty() {
            return Ok(Vec::new());
        }
        let kinds = &self.topology()?.kinds;
        if members
            .iter()
            .any(|&[id, dir]| dir > 1 || kinds.get(id) != Some(&6))
        {
            return Err(KernelError::InvalidDimensions);
        }
        match dispatch(Some(self), None, Task::EdgeVertices(members))?
            .1
            .result
        {
            Answer::EdgeVertices(rows) => Ok(rows),
            _ => Err(KernelError::WorkerProtocol),
        }
    }
    pub fn brep(&self) -> Result<Vec<u8>, KernelError> {
        as_bytes(dispatch(Some(self), None, Task::Brep)?.1)
    }
    pub fn properties(&self) -> Result<crate::Properties, KernelError> {
        if let Answer::Properties(p) = dispatch(Some(self), None, Task::Properties)?.1.result {
            Ok(p)
        } else {
            Err(KernelError::WorkerProtocol)
        }
    }
    pub fn validate(&self) -> Result<bool, KernelError> {
        let (count, _lease) = crate::budget::validation();
        if let Answer::Value(ok) = dispatch(Some(self), None, Task::Validate(count))?.1.result {
            Ok(ok)
        } else {
            Err(KernelError::WorkerProtocol)
        }
    }
    // BENCH_CLIENT
}

// Lossless packing of operation-local indices. A large index always falls
// back to the original word width. No geometry or persistent names are rounded.
fn pack(words: Vec<u8>) -> Vec<u8> {
    if words.is_empty() {
        return words;
    }
    if words.len() % size_of::<usize>() != 0 {
        return vec![255]; // invalid native word sequence, rejected by unpack
    }
    let mut packed = Vec::with_capacity(1 + words.len() / size_of::<usize>() * 2);
    packed.push(2);
    for chunk in words.chunks_exact(size_of::<usize>()) {
        let x = usize::from_ne_bytes(chunk.try_into().unwrap());
        if let Ok(v) = u16::try_from(x) {
            packed.extend_from_slice(&v.to_le_bytes());
        } else {
            packed.clear();
            packed.push(0);
            packed.extend_from_slice(&words);
            break;
        }
    }
    packed
}
fn unpack(data: &[u8]) -> Result<Vec<u8>, KernelError> {
    match data {
        [0, raw @ ..] if raw.len() % size_of::<usize>() == 0 => Ok(raw.into()),
        [2, raw @ ..] if raw.len() % 2 == 0 && raw.len() / 2 <= IMAGE / size_of::<usize>() => {
            let mut out = Vec::with_capacity(raw.len() / 2 * size_of::<usize>());
            for chunk in raw.chunks_exact(2) {
                out.extend_from_slice(
                    &usize::from(u16::from_le_bytes([chunk[0], chunk[1]])).to_ne_bytes(),
                );
            }
            Ok(out)
        }
        _ => Err(KernelError::WorkerProtocol),
    }
}
struct Engine {
    live: HashMap<u64, part::Shape>,
    providers: Providers,
}
#[cfg(test)]
impl Default for Engine {
    fn default() -> Self {
        Self {
            live: HashMap::new(),
            providers: Providers::deployed().unwrap(),
        }
    }
}
impl Engine {
    fn execute(
        &mut self,
        h: Header,
        image: Vec<u8>,
        other: Vec<u8>,
        out: &mut Output,
    ) -> Result<Answer, opus_occt_sys::Error> {
        use opus_occt_sys::Error::InvalidArgument;
        use part::Shape as Native;
        if let Some(base) = h.delta_from
            && (!h.task.derived_shape()
                || base == 0
                || base == h.seq
                || (if matches!(h.task, Task::Restore) {
                    h.parent.is_some()
                } else {
                    Some(base) != h.parent
                }))
        {
            return Err(InvalidArgument);
        }
        // Never allow discovery, a bad envelope or a duplicate live ID
        // to discard the object being inspected. A previously evicted ID may
        // legitimately be replayed with its deferred release in this header.
        if (h.seq == 0) != matches!(h.task, Task::Describe)
            || (matches!(h.task, Task::Describe) && (!h.release.is_empty() || h.parent.is_some()))
            || (self.live.contains_key(&h.seq) && !h.release.contains(&h.seq))
            || h.other.is_some() != h.task.requires_other()
            || h.release
                .iter()
                .any(|id| Some(*id) == h.parent || Some(*id) == h.other)
            || (h.parent.is_some()
                && matches!(
                    h.task,
                    Task::Box(..) | Task::Sweep(..) | Task::Prism(..) | Task::Restore
                ))
            || matches!(&h.task, Task::Registered(_, schema, _, _) if schema.is_root() != h.parent.is_none())
            || !other.is_empty()
            || (image.is_empty() == matches!(h.task, Task::Restore))
        {
            return Err(InvalidArgument);
        }
        for id in h.release {
            self.live.remove(&id);
        }
        let get = || {
            h.parent
                .and_then(|id| self.live.get(&id))
                .ok_or(InvalidArgument)
        };
        let shape = match h.task {
            Task::Plan1(steps) => {
                if h.other.is_some() || h.delta_from != h.parent {
                    return Err(InvalidArgument);
                }
                return self.execute_plan(h.seq, h.parent, steps, out);
            }
            Task::Describe => {
                if h.seq != 0 || h.parent.is_some() || h.other.is_some() {
                    return Err(InvalidArgument);
                }
                return Ok(Answer::Catalogue(Box::new(Capabilities::from_providers(
                    &self.providers,
                ))));
            }
            Task::Registered(owner, schema, args, local) => {
                if let Some(id) = h.other {
                    if Some(id) == h.parent || local {
                        return Err(InvalidArgument);
                    }
                    let tool = self.live.get(&id).ok_or(InvalidArgument)?;
                    self.providers
                        .run_binary(&owner, &schema, &args, get()?, tool)?
                } else {
                    let run = self.providers.resolve(&owner, &schema, &args)?;
                    run(h.parent.map(|_| get()).transpose()?, &args, local)?
                }
            }
            Task::Restore => Native::thaw_transport(&image)?,
            Task::Snapshot => {
                let base = get()?;
                let data = base.freeze_transport()?;
                let restored = Native::thaw_transport(&data)?;
                let exact = restored.brep()? == base.brep()?
                    && restored.topology_bytes()? == base.topology_bytes()?
                    && restored.localized_cut() == base.localized_cut();
                if exact {
                    out.image = data;
                }
                return Ok(Answer::Snapshot(exact));
            }
            Task::Box(d) => {
                out.image = opus_occt_sys::box_brep(d)?;
                return Ok(Answer::Bytes);
            }
            Task::Sweep(p, a, r) => Native::sweep(&p, a, r)?,
            Task::Prism(p, a, f) => Native::prism(&p, a, &f)?,
            Task::Bisect(x) => get()?.bisect(x)?,
            Task::Cut(p, d, depth, local) => get()?.cut(&p, d, depth, local)?,
            Task::Finish(s, c, m) => get()?.finish(s, c, m)?,
            Task::MassBounds => return Ok(Answer::MassBounds(get()?.mass_bounds()?)),
            Task::Plane(m) => return Ok(Answer::Plane(get()?.plane(m)?)),
            Task::Curvature(m) => return Ok(Answer::Curvature(get()?.curvature(m)?)),
            Task::BoreInfo(n) => return Ok(Answer::BoreInfo(get()?.bore_info(n)?)),
            Task::Witness(ms) => {
                return Ok(Answer::Witness(
                    ms.into_iter()
                        .map(|m| get()?.witness(m))
                        .collect::<Result<_, _>>()?,
                ));
            }
            Task::EdgeVertices(ms) => {
                if !EDGE_BATCH.contains(&ms.len()) {
                    return Err(InvalidArgument);
                }
                return Ok(Answer::EdgeVertices(get()?.edge_vertices(&ms)?));
            }
            Task::Brep => {
                out.image = get()?.brep()?;
                return Ok(Answer::Bytes);
            }
            Task::Validate(n) => {
                if n == 0 || n > part::max_validation_threads() {
                    return Err(InvalidArgument);
                }
                return Ok(Answer::Value(get()?.validate_budgeted(|| (n, ()))?));
            }
            Task::Properties | Task::Measure(_) => {
                let p = get()?.properties()?;
                let props = crate::Properties {
                    volume: p.volume,
                    faces: p.faces,
                    edges: p.edges,
                    solids: p.solids,
                    holes: p.holes,
                };
                if let Task::Measure(count) = h.task {
                    if count == 0 || count > part::max_validation_threads() {
                        return Err(InvalidArgument);
                    }
                    let ok = get()?.validate_budgeted(|| (count, ()))?;
                    return Ok(Answer::Measured(props, ok));
                }
                return Ok(Answer::Properties(props));
            }
            Task::Distinct => {
                let rhs = h
                    .other
                    .and_then(|id| self.live.get(&id))
                    .ok_or(InvalidArgument)?;
                return Ok(Answer::Value(get()?.distinct(rhs)));
            } // BENCH_EXECUTE
        };
        let local = shape.localized_cut();
        // DELTA_ENCODE_BEGIN
        let words = shape.topology_bytes()?;
        out.topo = match h.delta_from {
            Some(base) => delta::encode(base, &words).ok_or(opus_occt_sys::Error::KernelFailure)?,
            None => pack(words),
        };
        // DELTA_ENCODE_END
        self.live.insert(h.seq, shape);
        Ok(Answer::Shape(local))
    }
}

/// Entry point of the private, standalone native worker.
pub fn serve() -> io::Result<()> {
    let _worker = opus_occt_sys::worker::Worker::enter().map_err(|_| io::ErrorKind::Other)?;
    let mut engine = Engine {
        live: HashMap::new(),
        providers: Providers::deployed()
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?,
    };
    let mut r = io::stdin().lock();
    let mut w = BufWriter::new(io::stdout().lock());
    loop {
        let data = match read(&mut r, META) {
            Ok(bytes) => bytes,
            Err(e) if e.kind() == io::ErrorKind::UnexpectedEof => return Ok(()),
            Err(e) => return Err(e),
        };
        let h: Header = serde_json::from_slice(&data)?;
        if h.key != identity() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let seq = h.seq;
        let mut out = Output {
            result: Answer::Failed,
            image: Vec::new(),
            topo: Vec::new(),
        };
        use opus_occt_sys::Error;
        out.result = match engine.execute(h, read(&mut r, IMAGE)?, read(&mut r, IMAGE)?, &mut out) {
            Ok(a) => a,
            Err(Error::AllocationFailure) => Answer::Allocation,
            Err(Error::InvalidArgument) => Answer::Invalid,
            Err(Error::CopyFailed(i)) => Answer::CopyFailed(i),
            Err(Error::EdgeFailed(i)) => Answer::EdgeFailed(i),
            Err(Error::EdgeAmbiguous(i)) => Answer::EdgeAmbiguous(i),
            Err(Error::KernelFailure) => Answer::Failed,
        };
        write(&mut w, &serde_json::to_vec(&(seq, &out.result))?)?;
        write(&mut w, &out.image)?;
        write(&mut w, &out.topo)?;
        w.flush()?;
    }
}

#[cfg(test)]
thread_local! { static KILL_ON_SEND:std::cell::Cell<bool>=const{std::cell::Cell::new(false)}; }
#[cfg(test)]
#[test]
fn loss_of_live_worker_preserves_snapshot_and_provenance() {
    use crate::{Body, Operation};
    // Host-budget tests in this test binary inspect exact global slot counts.
    // Keep an independent process budget, even with parallel cargo test.
    if std::env::var_os("OPUS_WORKER_LOSS_TEST").is_none() {
        let status = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "remote::loss_of_live_worker_preserves_snapshot_and_provenance",
            ])
            .env("OPUS_WORKER_LOSS_TEST", "1")
            .status()
            .unwrap();
        assert!(status.success());
        return;
    }
    let mut b = Occt
        .apply(
            None,
            &Operation::Extrude {
                profile: vec![[0., 0.], [8., 0.], [8., 10.], [0., 10.]],
                height: 6.,
                entities: ["a", "b", "c", "d"].map(String::from).to_vec(),
            },
        )
        .unwrap();
    b.identify_source("source");
    let frozen = b.freeze().unwrap();
    let bytes = Occt.serialize(&b).unwrap();
    let ports = b.ports().unwrap();
    let op = Operation::Holes {
        centers: vec![[4., 4.]],
        diameter: 2.,
        depth: None,
    };
    for depth in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let bad = Operation::Holes {
            centers: vec![[4., 4.]],
            diameter: 2.,
            depth: Some(depth),
        };
        assert!(matches!(
            Occt.apply(Some(&b), &bad),
            Err(KernelError::InvalidDimensions)
        ));
        assert!(matches!(
            crate::FullOcct.apply(Some(&b), &bad),
            Err(KernelError::InvalidDimensions)
        ));
    }
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.apply(Some(&b), &op),
        Err(KernelError::WorkerExited(_))
    ));
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.try_distinct(&b, &b),
        Err(KernelError::WorkerExited(_))
    ));
    drop(b);
    let restored = Body::thaw(&frozen).unwrap();
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    assert_eq!(restored.ports().unwrap(), ports);
    let bore = crate::registry::available()
        .unwrap()
        .bind_bores(
            "drill",
            "opus.face-hole",
            1,
            [
                ("diameter".into(), 2.),
                ("depth".into(), 3.),
                ("through".into(), 0.),
            ]
            .into(),
            crate::registry::BoreSelection {
                support: restored.pin(&crate::RefId::from("swept:a→b")).unwrap(),
                centres: vec![("p".into(), [4., 0., 3.])],
            },
        )
        .unwrap();
    let drilled = Occt.apply(Some(&restored), &bore).unwrap();
    let saved = drilled.freeze().unwrap();
    let proof = (
        Occt.serialize(&drilled).unwrap(),
        drilled.ports().unwrap(),
        drilled.bores().unwrap(),
    );
    for r in [
        crate::RefId::bore_wall("drill", "p"),
        crate::RefId::bore_floor("drill", "p"),
    ] {
        assert_eq!(r.resolve(&proof.1).status, crate::Status::Resolved);
    }
    KILL_ON_SEND.set(true);
    assert!(matches!(drilled.bores(), Err(KernelError::WorkerExited(_))));
    drop(drilled);
    let replayed = Body::thaw(&saved).unwrap();
    assert_eq!(replayed.bores().unwrap(), proof.2);
    assert_eq!(Occt.serialize(&replayed).unwrap(), proof.0);
    assert_eq!(replayed.ports().unwrap(), proof.1);
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    {
        use crate::{RefId, Status, registry::EdgeSelection};
        let mut plate = Occt
            .apply(
                None,
                &Operation::Extrude {
                    profile: vec![[0., 0.], [40., 0.], [40., 24.], [0., 24.]],
                    height: 10.,
                    entities: ["A", "B", "C", "D"].map(str::to_string).to_vec(),
                },
            )
            .unwrap();
        plate.identify_source("plate");
        let front = plate.pin(&RefId::from("top:A→B")).unwrap();
        let back = plate.pin(&RefId::from("top:C→D")).unwrap();
        let split = Occt
            .apply(Some(&plate), &Operation::Bisect { x: 20. })
            .unwrap();
        let unchanged = Occt.serialize(&split).unwrap();
        assert_eq!(front.resolve(&split.ports().unwrap()).indices.len(), 2);
        for (name, port) in [("opus.fillet", "radius"), ("opus.chamfer", "distance")] {
            let op = crate::registry::available()
                .unwrap()
                .bind_edges(
                    "group",
                    name,
                    1,
                    [(port.into(), 2.)].into(),
                    EdgeSelection {
                        edges: vec![front.clone(), back.clone()],
                        supports: vec![],
                    },
                )
                .unwrap();
            assert!(matches!(
                Occt.apply(Some(&split), &op),
                Err(KernelError::Reference(Status::Ambiguous))
            ));
            assert_eq!(Occt.serialize(&split).unwrap(), unchanged);
            let finished = Occt.apply(Some(&plate), &op).unwrap();
            let snapshot = finished.freeze().unwrap();
            let proof = (
                Occt.serialize(&finished).unwrap(),
                finished.ports().unwrap(),
                finished.edge_transitions().unwrap(),
            );
            assert_eq!(proof.2.len(), 2);
            KILL_ON_SEND.set(true);
            assert!(matches!(
                Occt.serialize(&finished),
                Err(KernelError::WorkerExited(_))
            ));
            drop(finished);
            let recovered = Body::thaw(&snapshot).unwrap();
            assert_eq!(Occt.serialize(&recovered).unwrap(), proof.0);
            assert_eq!(recovered.ports().unwrap(), proof.1);
            assert_eq!(recovered.edge_transitions().unwrap(), proof.2);
        }
    }
    let grow = crate::registry::available()
        .unwrap()
        .bind_feature(
            "outside",
            "opus.offset",
            1,
            [("distance".into(), 1.), ("round".into(), 1.)].into(),
        )
        .unwrap();
    let grown = Occt.apply(Some(&restored), &grow).unwrap();
    let proof = (Occt.serialize(&grown).unwrap(), grown.ports().unwrap());
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&grown),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(Occt.serialize(&grown).unwrap(), proof.0);
    assert_eq!(grown.ports().unwrap(), proof.1);
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    let tilt = crate::registry::available()
        .unwrap()
        .bind_faces(
            "tilt",
            "opus.draft",
            1,
            [
                ("angle".into(), 2.),
                ("dx".into(), 0.),
                ("dy".into(), 0.),
                ("dz".into(), 1.),
            ]
            .into(),
            crate::registry::FaceSelection {
                faces: vec![restored.pin(&crate::RefId::from("swept:a→b")).unwrap()],
                neutral: crate::registry::Neutral::Edge(
                    restored.pin(&crate::RefId::from("front_bottom")).unwrap(),
                ),
            },
        )
        .unwrap();
    let tilted = Occt.apply(Some(&restored), &tilt).unwrap();
    let proof = (Occt.serialize(&tilted).unwrap(), tilted.ports().unwrap());
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&tilted),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(Occt.serialize(&tilted).unwrap(), proof.0);
    assert_eq!(tilted.ports().unwrap(), proof.1);
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    let hollow = crate::registry::available()
        .unwrap()
        .bind_openings(
            "wall",
            "opus.shell",
            1,
            [("thickness".into(), 1.), ("outward".into(), 0.)].into(),
            vec![restored.pin(&crate::RefId::from("top")).unwrap()],
        )
        .unwrap();
    let opened = Occt.apply(Some(&restored), &hollow).unwrap();
    let proof = (Occt.serialize(&opened).unwrap(), opened.ports().unwrap());
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&opened),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(
        (Occt.serialize(&opened).unwrap(), opened.ports().unwrap()),
        proof
    );
    assert!(Occt.measure(&opened).unwrap().valid);
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    // Recover a registered replica from the recipe, including all named ports.
    let mirror = crate::registry::available()
        .unwrap()
        .bind_feature(
            "reflect",
            "opus.mirror-body",
            1,
            [
                ("x", 14.),
                ("y", 0.),
                ("z", 0.),
                ("nx", 2.),
                ("ny", 1.),
                ("nz", 0.),
                ("keep", 1.),
            ]
            .into_iter()
            .map(|(name, v)| (name.to_owned(), v))
            .collect(),
        )
        .unwrap();
    let pair = Occt.apply(Some(&restored), &mirror).unwrap();
    let pair_bytes = Occt.serialize(&pair).unwrap();
    let pair_ports = pair.ports().unwrap();
    assert_eq!(Occt.measure(&pair).unwrap().solids, 2);
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&pair),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(Occt.serialize(&pair).unwrap(), pair_bytes);
    assert_eq!(pair.ports().unwrap(), pair_ports);
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    // Replacement must reproduce generated position order, not merely mass.
    let pattern = crate::registry::available()
        .unwrap()
        .bind_feature(
            "row",
            "opus.linear-pattern",
            1,
            [
                ("dx", 1.),
                ("dy", 0.),
                ("dz", 0.),
                ("step", 15.),
                ("count", 4.),
            ]
            .into_iter()
            .map(|(k, v)| (k.into(), v))
            .collect(),
        )
        .unwrap();
    let row = Occt.apply(Some(&restored), &pattern).unwrap();
    let before = (Occt.serialize(&row).unwrap(), row.ports().unwrap());
    assert_eq!(Occt.measure(&row).unwrap().solids, 4);
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&row),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(
        (Occt.serialize(&row).unwrap(), row.ports().unwrap()),
        before
    );
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    let circle = crate::registry::available()
        .unwrap()
        .bind_feature(
            "circle",
            "opus.circular-pattern",
            1,
            [
                ("x", -12.),
                ("y", -18.),
                ("z", 3.),
                ("dx", 1.),
                ("dy", 2.),
                ("dz", 3.),
                ("angle", 90.),
                ("count", 4.),
            ]
            .into_iter()
            .map(|(k, v)| (k.into(), v))
            .collect(),
        )
        .unwrap();
    let ring = Occt.apply(Some(&restored), &circle).unwrap();
    let expected = (Occt.serialize(&ring).unwrap(), ring.ports().unwrap());
    assert_eq!(Occt.measure(&ring).unwrap().solids, 4);
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&ring),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(
        (Occt.serialize(&ring).unwrap(), ring.ports().unwrap()),
        expected
    );
    assert_eq!(Occt.serialize(&restored).unwrap(), bytes);
    // A profile-root recipe must reproduce both caps and all wall bindings.
    let curved = crate::registry::available()
        .unwrap()
        .bind_input(
            "rail",
            "opus.sweep",
            1,
            [("xx", 1.), ("xy", 0.), ("xz", 0.)]
                .into_iter()
                .map(|(k, v)| (k.into(), v))
                .collect(),
            Some(crate::registry::ProfileInput {
                entities: &["A", "B", "C", "D"].map(String::from),
                points: &[[-2., -1.5], [2., -1.5], [2., 1.5], [-2., 1.5]],
                path: &[
                    vec![[0., 0., 0.], [0., 0., 10.]],
                    vec![[0., 0., 10.], [2., 0., 16.], [10., 0., 20.]],
                ],
            }),
        )
        .unwrap();
    let pipe = Occt.apply(None, &curved).unwrap();
    let proof = (Occt.serialize(&pipe).unwrap(), pipe.ports().unwrap());
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&pipe),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(
        (Occt.serialize(&pipe).unwrap(), pipe.ports().unwrap()),
        proof
    );
    assert!(Occt.measure(&pipe).unwrap().valid);
    let profiles = [0., 4., 9.]
        .into_iter()
        .enumerate()
        .map(|(i, z)| {
            let names = ["A", "B", "C", "D"].map(String::from);
            let k = 1. + i as f64;
            crate::registry::SectionInput {
                id: format!("section-{i}"),
                start: "A".into(),
                links: if i == 0 {
                    vec![]
                } else {
                    names.clone().map(|s| [s.clone(), s]).to_vec()
                },
                points: names
                    .into_iter()
                    .zip([[0., 0., z], [k, 0., z], [k, k, z], [0., k, z]])
                    .collect(),
            }
        })
        .collect();
    let sections = crate::registry::available()
        .unwrap()
        .bind_sections("skin", "opus.loft", 1, Default::default(), profiles)
        .unwrap();
    let skin = Occt.apply(None, &sections).unwrap();
    let saved = (Occt.serialize(&skin).unwrap(), skin.ports().unwrap());
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.serialize(&skin),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(
        (Occt.serialize(&skin).unwrap(), skin.ports().unwrap()),
        saved
    );
    assert!(Occt.measure(&skin).unwrap().valid);
    let next = Occt.apply(Some(&restored), &op).unwrap();
    assert!(Occt.measure(&next).unwrap().valid);
    assert_ne!(Occt.serialize(&next).unwrap(), bytes);
}
#[cfg(test)]
#[test]
fn bore_observations_require_complete_valid_rows() {
    let mut row = [0., 1., 2., 0., 0., -1., 0., 1., 0., 2.];
    let accepts = |r| compatible(&Task::BoreInfo(1), &Answer::BoreInfo(vec![r]), false, false);
    assert!(accepts(row));
    assert!(!compatible(
        &Task::BoreInfo(2),
        &Answer::BoreInfo(vec![row]),
        false,
        false
    ));
    assert!(!compatible(
        &Task::BoreInfo(1),
        &Answer::BoreInfo(vec![row]),
        true,
        false
    ));
    for (index, bad) in [(0, f64::NAN), (5, 0.), (5, 1.), (8, 2.), (9, 0.)] {
        let previous = std::mem::replace(&mut row[index], bad);
        assert!(!accepts(row));
        row[index] = previous;
    }
}

#[cfg(test)]
#[test]
fn rejects_broken_frames_and_empty_proofs() {
    let mut data = Vec::new();
    write(&mut data, b"1234").unwrap();
    assert_eq!(read(&mut &data[..], 4).unwrap(), b"1234");
    assert_eq!(
        read(&mut &data[..], 3).unwrap_err().kind(),
        io::ErrorKind::InvalidData
    );
    assert_eq!(
        read(&mut &b"log message on stdout"[..], META)
            .unwrap_err()
            .kind(),
        io::ErrorKind::InvalidData
    );
    assert_eq!(
        read(&mut &data[..13], META).unwrap_err().kind(),
        io::ErrorKind::UnexpectedEof
    );
    for result in [Answer::Bytes, Answer::Failed] {
        assert!(
            as_bytes(Output {
                result,
                image: vec![],
                topo: vec![]
            })
            .is_err()
        );
    }
}

// Separate test process to avoid disturbing global process and budget tests.
#[cfg(test)]
#[test]
fn restores_unexported_history_after_loss_eviction_and_rejects_bad_replay() {
    use crate::{Body, Operation};
    if std::env::var_os("OPUS_RECIPE_TEST").is_none() {
        let status = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "remote::restores_unexported_history_after_loss_eviction_and_rejects_bad_replay",
            ])
            .env("OPUS_RECIPE_TEST", "1")
            .status()
            .unwrap();
        assert!(status.success());
        return;
    }
    let blank = Operation::Extrude {
        profile: vec![[0., 0.], [40., 0.], [40., 24.], [0., 24.]],
        height: 10.,
        entities: ["a", "b", "c", "d"].map(String::from).to_vec(),
    };
    let hole = |x| Operation::Holes {
        centers: vec![[x, 12.]],
        diameter: 2.,
        depth: None,
    };
    let mut b = Occt.apply(None, &blank).unwrap();
    b.identify_source("plate");
    let left = Occt.apply(Some(&b), &hole(7.)).unwrap();
    let mut right = Occt.apply(Some(&left), &hole(13.)).unwrap();
    right.identify_source("cut");
    let proof = |x: &Body| {
        (
            Occt.serialize(x).unwrap(),
            x.ports().unwrap(),
            Occt.measure(x).unwrap(),
        )
    };
    let expected = proof(&right);
    // Replay a binary result after the process that owned both operands died.
    // The second operand is itself a binary recipe with two disjoint solids.
    let registry = crate::registry::available().unwrap();
    let bind =
        |mode| registry.bind_feature("cut", "opus.combine", 1, [("mode".into(), mode)].into());
    let fuse = bind(0.).unwrap();
    let cut = bind(1.).unwrap();
    assert!(bind(3.).is_err());
    assert!(
        registry
            .bind_feature("cut", "opus.combine", 2, [("mode".into(), 1.)].into())
            .is_err()
    );
    assert!(matches!(
        Occt.apply(Some(&b), &cut),
        Err(KernelError::InvalidDimensions)
    ));
    let punch = |x| {
        Occt::prism(
            &[[0., 0.], [2., 0.], [2., 2.], [0., 2.]],
            &["A", "B", "C", "D"].map(String::from),
            14.,
            &[x, 3., -2., 1., 0., 0., 0., 1., 0.],
        )
        .unwrap()
    };
    let tools = punch(7.).apply_binary(&punch(20.), &fuse).unwrap();
    let cut_result = b.apply_binary(&tools, &cut).unwrap();
    let expected_cut = proof(&cut_result);
    assert!((cut_result.properties().unwrap().volume - 9520.).abs() < 1e-7);
    KILL_ON_SEND.set(true);
    assert!(matches!(
        b.apply_binary(&tools, &cut),
        Err(KernelError::WorkerExited(_))
    ));
    assert_eq!(expected_cut, proof(&cut_result));
    assert_eq!(expected, proof(&right));
    assert_eq!(expected_cut, proof(&b.apply_binary(&tools, &cut).unwrap()));
    let sibling = Occt.apply(Some(&left), &hole(21.)).unwrap();
    let fork = proof(&sibling);
    assert!(right.0.node.checkpoint.get().is_none());
    KILL_ON_SEND.set(true);
    assert!(matches!(
        Occt.apply(Some(&right), &hole(25.)),
        Err(KernelError::WorkerExited(_))
    ));
    assert!(IDLE.lock().unwrap().is_empty());
    assert!(Occt.try_distinct(&right, &sibling).unwrap());
    assert_eq!(expected, proof(&right));
    assert_eq!(fork, proof(&sibling));
    // Keep all of these shapes live in the document. The cache must still
    // evict the earlier native shapes from the very same process.
    let live = IDLE.lock().unwrap()[0].child.pid();
    let retain = (0..MAX_RESIDENT)
        .map(|_| Occt.apply(None, &blank).unwrap())
        .collect::<Vec<_>>();
    {
        let slots = IDLE.lock().unwrap();
        assert_eq!(slots.len(), 1);
        assert_eq!(slots[0].child.pid(), live);
        assert_eq!(slots[0].cache.known.len(), MAX_RESIDENT);
        assert!(!slots[0].cache.known.contains(&right.0.node.id));
    }
    assert!(Occt.try_distinct(&right, &sibling).unwrap());
    assert_eq!(expected, proof(&right));
    assert_eq!(fork, proof(&sibling));
    assert_eq!(IDLE.lock().unwrap()[0].child.pid(), live);
    drop(retain);
    assert_eq!(right.0.node.topo[0], delta::TAG);
    let snap = right.freeze().unwrap();
    IDLE.lock().unwrap().clear();
    assert_eq!(proof(&Body::thaw(&snap).unwrap()), expected);
    drop(snap);
    let mut broken = Occt.apply(Some(&left), &hole(28.)).unwrap();
    IDLE.lock().unwrap().clear();
    *Arc::get_mut(&mut broken.0.node)
        .unwrap()
        .topo
        .last_mut()
        .unwrap() ^= 1;
    assert!(matches!(
        Occt.serialize(&broken),
        Err(KernelError::WorkerProtocol)
    ));
    assert!(IDLE.lock().unwrap().is_empty());
    let rev = Occt
        .apply(
            None,
            &Operation::Revolve {
                profile: vec![[0., 0.], [40., 0.], [40., 24.], [0., 24.]],
                degrees: 90.,
                entities: ["a", "b", "c", "d"].map(String::from).to_vec(),
            },
        )
        .unwrap();
    let original = proof(&rev);
    let frozen = rev.freeze().unwrap();
    IDLE.lock().unwrap().clear();
    assert_eq!(proof(&Body::thaw(&frozen).unwrap()), original);
    // Mismatched topology on replay must dispose of the process before use.
    let mut damaged = Occt.apply(None, &blank).unwrap();
    IDLE.lock().unwrap().clear();
    Arc::get_mut(&mut damaged.0.node).unwrap().topo[1] ^= 1;
    assert!(matches!(
        Occt.serialize(&damaged),
        Err(KernelError::WorkerProtocol)
    ));
    assert!(IDLE.lock().unwrap().is_empty());
    assert_eq!(expected, proof(&right));
}
#[cfg(test)]
#[test]
fn topology_codec_never_narrows_or_accepts_truncation() {
    for x in [0, 1, 255, 65535, 65536, usize::MAX] {
        let data = [1, x, 0]
            .into_iter()
            .flat_map(usize::to_ne_bytes)
            .collect::<Vec<_>>();
        let mut packed = pack(data.clone());
        assert_eq!(unpack(&packed).unwrap(), data);
        packed.pop();
        assert!(unpack(&packed).is_err());
    }
    assert!(unpack(&[7]).is_err());
    assert!(unpack(&pack(vec![42])).is_err());
}

#[cfg(test)]
#[test]
fn edge_failures_are_bound_to_actual_fragments_and_have_no_result() {
    let descriptor = Capabilities::local()
        .extensions
        .into_iter()
        .find(|d| d.name == "opus.chamfer")
        .unwrap();
    let args = serde_json::json!({
        "distance":2,"second":3,"edges":[[42,0],[7,1],[9,0]],
        "supports":[[1,1],[1,1],[2,0]],"groups":[0,0,1]
    });
    for (field, invalid) in [
        ("groups", serde_json::json!([0, 2, 2])),
        ("groups", serde_json::json!([0, 1, 0])),
        ("groups", serde_json::json!([0, 0, 0])),
        ("supports", serde_json::json!([[0, 0], [0, 0], [0, 0]])),
        ("edges", serde_json::json!([[42, 0], [42, 1], [9, 0]])),
        ("edges", serde_json::json!([[42, 0], [7, 0]])),
        ("second", serde_json::json!(0)),
    ] {
        let mut bad = args.clone();
        bad[field] = invalid;
        assert!(!descriptor.accepts(&bad), "{bad}");
    }
    let task = Task::Registered(OWNER.into(), descriptor, args, false);
    assert!(task.finite());
    assert!(!task.derived_shape());
    for reply in [
        Answer::EdgeFailed(0),
        Answer::EdgeAmbiguous(1),
        Answer::EdgeFailed(2),
    ] {
        assert!(compatible(&task, &reply, false, false));
        assert!(!compatible(&task, &reply, true, false));
        assert!(!compatible(&task, &reply, false, true));
        assert!(!compatible(&Task::Brep, &reply, false, false));
    }
    assert!(!compatible(&task, &Answer::EdgeFailed(3), false, false));
    assert!(!compatible(&task, &Answer::EdgeAmbiguous(3), false, false));
}

#[cfg(test)]
#[test]
fn copy_failure_is_only_valid_for_a_requested_image() {
    let descriptor = Capabilities::local()
        .extensions
        .into_iter()
        .find(|d| d.name == "opus.linear-pattern")
        .unwrap();
    let task = Task::Registered(
        OWNER.into(),
        descriptor,
        serde_json::json!({
            "dx":1,"dy":0,"dz":0,"step":0,"count":4
        }),
        false,
    );
    assert!(compatible(&task, &Answer::CopyFailed(3), false, false));
    assert!(!compatible(&task, &Answer::CopyFailed(4), false, false));
    assert!(!compatible(&task, &Answer::CopyFailed(0), false, false));
    assert!(!compatible(&task, &Answer::CopyFailed(1), true, false));
    assert!(!compatible(&task, &Answer::CopyFailed(1), false, true));
    assert!(!compatible(
        &Task::Brep,
        &Answer::CopyFailed(1),
        false,
        false
    ));
}
#[cfg(test)]
#[test]
fn discovery_rejects_unknown_versions_owners_and_limits() {
    let cap = Capabilities::local();
    assert!(cap.extensions().is_ok());
    let mut invalid = cap.clone();
    invalid.version = [3, 0];
    assert!(invalid.extensions().is_err());
    let mut invalid = cap.clone();
    invalid.extensions.push(Descriptor::through_hole());
    assert!(invalid.extensions().is_err());
    let mut invalid = cap.clone();
    invalid.identity.2 += 1;
    assert!(invalid.extensions().is_err());
    let mut fewer = cap.clone();
    fewer.operations.remove("EdgeVertices");
    let incidence = Task::EdgeVertices(vec![[3, 0]]);
    assert!(cap.allows(&incidence));
    assert!(!fewer.allows(&incidence));
    fewer.operations.remove("Cut");
    let cut = Task::Cut(vec![[1., 2.]], 1., None, false);
    assert!(cap.allows(&cut));
    assert!(!fewer.allows(&cut));
    assert!(!cap.allows(&Task::Validate(cap.limits[2] + 1)));
    assert!(!cap.allows(&Task::Registered(
        "other".into(),
        Descriptor::through_hole(),
        serde_json::json!({"x":2.,"y":1.,"diameter":1.}),
        false
    )));
}

#[cfg(test)]
#[test]
fn response_kind_and_payloads_are_bound_to_the_request() {
    let cut = Task::Cut(vec![[1., 2.]], 1., None, false);
    assert!(compatible(&cut, &Answer::Shape(false), false, true));
    assert!(!compatible(&cut, &Answer::Shape(false), false, false));
    assert!(!compatible(&cut, &Answer::Shape(false), true, true));
    assert!(!compatible(
        &Task::Distinct,
        &Answer::Shape(false),
        false,
        true
    ));
    assert!(!compatible(&Task::Brep, &Answer::Value(true), false, false));
    assert!(!compatible(
        &Task::Snapshot,
        &Answer::Snapshot(false),
        true,
        false
    ));
    assert!(!compatible(
        &Task::Snapshot,
        &Answer::Snapshot(true),
        false,
        false
    ));
    assert!(!compatible(
        &Task::Witness(vec![]),
        &Answer::Witness(vec![[0.; 5]]),
        false,
        false
    ));
    let edges = Task::EdgeVertices(vec![[3, 0]]);
    let closed = Answer::EdgeVertices(vec![[6, 6]]);
    assert!(compatible(&edges, &closed, false, false));
    assert!(!compatible(&edges, &closed, true, false));
    assert!(!compatible(&edges, &closed, false, true));
    for bad in [vec![], vec![[6, 0]], vec![[6, 7], [8, 9]]] {
        assert!(!compatible(
            &edges,
            &Answer::EdgeVertices(bad),
            false,
            false
        ));
    }
    for e in [Answer::Allocation, Answer::Failed, Answer::Invalid] {
        assert!(compatible(&cut, &e, false, false));
        assert!(!compatible(&cut, &e, true, false));
        assert!(!compatible(&cut, &e, false, true));
    }
}

#[cfg(test)]
#[test]
fn reject_ambiguous_descriptor_and_arguments_before_invocation() {
    let cap = Capabilities::local();
    let mut unknown = cap.clone();
    unknown.restrictions.push("smaller-profile".into());
    assert!(unknown.extensions().is_err());
    let json = serde_json::to_string(&cap).unwrap();
    let modified = json.replace(r#""Box":1"#, r#""Box":2,"Box":1"#);
    assert_ne!(modified, json);
    assert!(serde_json::from_str::<Capabilities>(&modified).is_err());
    assert!(
        serde_json::from_str::<Descriptor>(
            r#"{"name":"vendor.a","version":1,"ports":{"x":"angle","x":"length"}}"#
        )
        .is_err()
    );
    assert!(serde_json::from_str::<Task>(
        r#"{"Registered":["vendor",{"name":"vendor.a","version":1,"ports":{"x":"length"}},{"x":4,"x":5},false]}"#).is_err());
}
