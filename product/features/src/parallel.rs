//! One parametric part with an optional fan-out of independent modelling branches.
//! Only values and immutable body versions cross the worker boundary. An OCCT
//! handle stays in the local arena for exactly one owner; a fork exports bytes.
use super::{Feature, Part, Stage, Steps};
use opus_core::{Expression, Quantity, evaluate};
use opus_graph::{Graph, Job, Mode, Port, Rule, Snapshot, dispatch_on};
use opus_kernel::{
    Body, FrozenBody, Kernel, KernelIdentity, Measurement, Occt, Operation, Properties, with_cancel,
};
use opus_scheduler::Pool;
use opus_sketch::SketchIsland;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{
    Arc, Weak,
    atomic::{AtomicBool, Ordering},
};

type Result<T> = std::result::Result<T, String>;
type Table = BTreeMap<String, Quantity>;
type Points = BTreeMap<String, [f64; 2]>;

pub struct BranchDocument {
    pub part: Part,
    pub branches: Vec<Steps>,
}
#[derive(Clone, Debug, PartialEq)]
pub struct BranchOutput {
    pub brep: Vec<u8>,
    pub ports: Vec<u8>,
    pub measurement: Measurement,
    pub lane: usize,
}

#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
enum Field {
    Parameters,
    Points,
    Operation(String),
    Shape,
    Properties,
    Valid,
    Output,
}

struct Version {
    owner: usize,
    // Address uniqueness only matters while a strong or weak reference is
    // held. The address never enters persisted keys, hashes or decisions.
    ticket: Arc<()>,
    retired: Arc<AtomicBool>,
    frozen: Option<FrozenBody>,
    origin: (String, Vec<String>),
}
impl Drop for Version {
    fn drop(&mut self) {
        self.retired.store(true, Ordering::Release);
    }
}
impl PartialEq for Version {
    fn eq(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.ticket, &other.ticket)
    }
}
#[derive(PartialEq)]
enum Value {
    Parameters(Table),
    Points(Points),
    Operation(Operation),
    Shape(Version),
    Properties(Properties),
    Valid(bool),
    Output(BranchOutput),
}
impl Port<Value> for Field {
    fn accepts(&self, value: &Value) -> bool {
        matches!(
            (self, value),
            (Self::Parameters, Value::Parameters(_))
                | (Self::Points, Value::Points(_))
                | (Self::Operation(_), Value::Operation(_))
                | (Self::Shape, Value::Shape(_))
                | (Self::Properties, Value::Properties(_))
                | (Self::Valid, Value::Valid(_))
                | (Self::Output, Value::Output(_))
        )
    }
}
#[derive(PartialEq)]
enum Task {
    Parameters(Vec<(String, Expression)>),
    Sketch(SketchIsland),
    Resolve(Vec<String>, Vec<Feature>),
    Feature {
        id: String,
        resolved: Option<Operation>,
        export: bool,
    },
    Properties,
    Validate,
    Finish,
}
#[derive(PartialEq)]
struct Key {
    kernel: KernelIdentity,
    lane: usize,
    task: Task,
}
type Node = Rule<Key, Field>;
type Work = Job<Key, Field, Value>;
type Accepted = Snapshot<Key, Field, Value>;

struct Plan {
    graph: Graph<Key, Field>,
    terminals: Vec<String>,
    trunk: Vec<String>,
}
fn text(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn node(
    id: &str,
    lane: usize,
    task: Task,
    reads: Vec<(String, Field)>,
    outputs: Vec<Field>,
) -> Node {
    Rule {
        id: id.into(),
        key: Key {
            kernel: Occt.identity(),
            lane,
            task,
        },
        reads,
        outputs,
    }
}
fn edge(id: &str, p: Field) -> (String, Field) {
    (id.to_owned(), p)
}

impl Plan {
    fn new(doc: &BranchDocument, width: usize) -> Result<Self> {
        let part = &doc.part;
        if part.scoped() {
            return Err("feature.body_scope_requires_document_build".into());
        }
        let mut rules = vec![node(
            "parameters",
            0,
            Task::Parameters(part.parameters.clone()),
            vec![],
            vec![Field::Parameters],
        )];
        let mut read = vec![edge("parameters", Field::Parameters)];
        for (i, island) in part.sketch.islands().map_err(text)?.into_iter().enumerate() {
            let id = format!("island/{i}");
            rules.push(node(
                &id,
                i % width,
                Task::Sketch(island),
                vec![edge("parameters", Field::Parameters)],
                vec![Field::Points],
            ));
            read.push((id, Field::Points));
        }
        let features: Vec<_> = part.features.iter().filter(|f| !f.suppressed).collect();
        if features.is_empty() {
            return Err("feature.empty_part".into());
        }
        let ports = features
            .iter()
            .map(|f| Field::Operation(f.id.clone()))
            .collect();
        rules.push(node(
            "resolve",
            0,
            Task::Resolve(part.profile.clone(), part.features.clone()),
            read,
            ports,
        ));
        let mut trunk = vec![];
        let mut parent = None::<String>;
        let fork = doc.branches.len() > 1 && width > 1;
        for (i, f) in features.iter().enumerate() {
            let name = format!("part/{}", f.id);
            let mut reads = vec![edge("resolve", Field::Operation(f.id.clone()))];
            if let Some(prev) = parent {
                reads.push((prev, Field::Shape));
            }
            rules.push(node(
                &name,
                0,
                Task::Feature {
                    id: f.id.clone(),
                    resolved: None,
                    export: fork && i + 1 == features.len(),
                },
                reads,
                vec![Field::Shape],
            ));
            parent = Some(name.clone());
            trunk.push(name);
        }
        let root = parent.ok_or("feature.empty_part")?;
        let mut terminals = vec![];
        for branch in 0..doc.branches.len().max(1) {
            let lane = branch % width;
            let mut prev = root.clone();
            if let Some(steps) = doc.branches.get(branch) {
                if steps.is_empty() {
                    return Err("feature.empty_branch".into());
                }
                for (id, op) in steps {
                    let name = format!("branch/{branch}/{id}");
                    rules.push(node(
                        &name,
                        lane,
                        Task::Feature {
                            id: id.clone(),
                            resolved: Some(op.clone()),
                            export: false,
                        },
                        vec![(prev, Field::Shape)],
                        vec![Field::Shape],
                    ));
                    prev = name;
                }
            }
            // Keep the kernel's properties -> validation order on the owner.
            let props = format!("properties/{branch}");
            let valid = format!("validate/{branch}");
            let end = format!("output/{branch}");
            rules.push(node(
                &props,
                lane,
                Task::Properties,
                vec![edge(&prev, Field::Shape)],
                vec![Field::Properties],
            ));
            rules.push(node(
                &valid,
                lane,
                Task::Validate,
                vec![edge(&prev, Field::Shape), edge(&props, Field::Properties)],
                vec![Field::Valid],
            ));
            rules.push(node(
                &end,
                lane,
                Task::Finish,
                vec![
                    edge(&prev, Field::Shape),
                    edge(&props, Field::Properties),
                    edge(&valid, Field::Valid),
                ],
                vec![Field::Output],
            ));
            terminals.push(end);
        }
        Ok(Self {
            graph: Graph::new(rules)?,
            terminals,
            trunk,
        })
    }
}

#[derive(Default)]
struct Lane {
    bodies: BTreeMap<usize, (Weak<()>, Stage)>,
    retired: Arc<AtomicBool>,
}
impl Lane {
    fn reclaim(&mut self) {
        self.bodies.retain(|_, (id, _)| id.strong_count() != 0);
        self.retired.store(false, Ordering::Release);
    }
    fn live(&self, v: &Version) -> Result<&Stage> {
        self.bodies
            .get(&(Arc::as_ptr(&v.ticket) as usize))
            .map(|(_, s)| s)
            .ok_or_else(|| "feature.stale_version".into())
    }
    fn body(&self, work: &Work) -> Result<&Stage> {
        match work.inputs[0].as_ref() {
            Value::Shape(v) if v.owner == work.rule.key.lane => self.live(v),
            _ => Err("feature.wrong_owner".into()),
        }
    }
    fn apply(
        &mut self,
        job: &Work,
        id: &str,
        resolved: Option<&Operation>,
        export: bool,
    ) -> Result<Arc<Value>> {
        let lane = job.rule.key.lane;
        let (op, source) = if let Some(op) = resolved {
            (op, job.inputs.first())
        } else {
            let Value::Operation(op) = job.inputs[0].as_ref() else {
                return Err("feature.operation".into());
            };
            (op, job.inputs.get(1))
        };
        let copy;
        let parent = match source.map(AsRef::as_ref) {
            None => None,
            Some(Value::Shape(v)) if v.owner == lane => Some(self.live(v)?),
            Some(Value::Shape(v)) => {
                let frozen = v.frozen.as_ref().ok_or("feature.unexported")?;
                copy = Stage {
                    selection: None,
                    body: Body::thaw(frozen).map_err(text)?,
                    identity: Occt.identity(),
                    origin: v.origin.clone(),
                    ports: Default::default(),
                };
                Some(&copy)
            }
            _ => return Err("feature.wrong_input".into()),
        };
        let prior_stage = match job.prior.first().map(AsRef::as_ref) {
            Some(Value::Shape(v)) if v.owner == lane => Some(self.live(v)?),
            _ => None,
        };
        let stage = Stage::compute(
            &Occt,
            id,
            op,
            parent,
            prior_stage.and_then(|s| s.selection.as_ref()),
        )
        .map_err(text)?;
        if let Some(prior) = job.prior.first()
            && let Value::Shape(v) = prior.as_ref()
            && v.owner == lane
            && (!export || v.frozen.is_some())
            && stage.same(&Occt, self.live(v)?).map_err(text)?
        {
            return Ok(prior.clone());
        }
        let frozen = if export {
            Some(stage.freeze().map_err(text)?)
        } else {
            None
        };
        let version = Version {
            owner: lane,
            ticket: Arc::new(()),
            retired: self.retired.clone(),
            frozen,
            origin: stage.origin.clone(),
        };
        self.bodies.insert(
            Arc::as_ptr(&version.ticket) as usize,
            (Arc::downgrade(&version.ticket), stage),
        );
        Ok(Arc::new(Value::Shape(version)))
    }
    fn compute(&mut self, job: &Work) -> Result<Vec<Arc<Value>>> {
        let value = match &job.rule.key.task {
            Task::Parameters(expr) => Value::Parameters(evaluate(expr).map_err(text)?),
            Task::Sketch(island) => {
                let Value::Parameters(t) = job.inputs[0].as_ref() else {
                    return Err("graph.parameters".into());
                };
                Value::Points(island.solve(t).map_err(text)?)
            }
            Task::Resolve(order, features) => {
                let Value::Parameters(t) = job.inputs[0].as_ref() else {
                    return Err("graph.parameters".into());
                };
                let mut points = Points::new();
                for input in &job.inputs[1..] {
                    let Value::Points(p) = input.as_ref() else {
                        return Err("graph.points".into());
                    };
                    points.extend(p.iter().map(|(id, value)| (id.clone(), *value)));
                }
                let profile = order
                    .iter()
                    .map(|k| points.get(k).copied().ok_or("sketch.unknown_point"))
                    .collect::<std::result::Result<Vec<_>, _>>()?;
                let steps = Part::resolve_features(features, order, &profile, t).map_err(text)?;
                return Ok(steps
                    .into_iter()
                    .map(|(_, op)| Arc::new(Value::Operation(op)))
                    .collect());
            }
            Task::Feature {
                id,
                resolved,
                export,
            } => return Ok(vec![self.apply(job, id, resolved.as_ref(), *export)?]),
            Task::Properties => Value::Properties(self.body(job)?.properties().map_err(text)?),
            Task::Validate => Value::Valid(self.body(job)?.validate().map_err(text)?),
            Task::Finish => {
                let (Value::Properties(props), Value::Valid(valid)) =
                    (job.inputs[1].as_ref(), job.inputs[2].as_ref())
                else {
                    return Err("graph.measure".into());
                };
                if !valid {
                    return Err("feature.invalid_solid".into());
                }
                let proof = self.body(job)?.evidence(&Occt).map_err(text)?;
                let ports = serde_json::to_vec(&(&proof.encoding, &proof.origin, &proof.names))
                    .map_err(text)?;
                Value::Output(BranchOutput {
                    measurement: props.clone().validated(*valid),
                    brep: proof.brep.clone(),
                    ports,
                    lane: job.rule.key.lane,
                })
            }
        };
        Ok(vec![Arc::new(value)])
    }
}

pub struct Evaluator {
    pool: Pool<Lane>,
    accepted: Option<Accepted>,
    retired: Vec<Arc<AtomicBool>>,
    pub recomputed: Vec<usize>,
    pub reused: Vec<usize>,
}
fn checkpoint(flag: &AtomicBool) -> Result<()> {
    if flag.load(Ordering::Acquire) {
        Err("cancelled".into())
    } else {
        Ok(())
    }
}
impl Evaluator {
    pub fn new(workers: usize) -> Result<Self> {
        let pool = Pool::<Lane>::new(workers).map_err(text)?;
        let retired = pool
            .run(workers, |_, lane| lane.retired.clone())
            .map_err(text)?;
        Ok(Self {
            pool,
            accepted: None,
            retired,
            recomputed: vec![],
            reused: vec![],
        })
    }
    pub fn run(
        &mut self,
        doc: &BranchDocument,
        flag: Arc<AtomicBool>,
    ) -> Result<Vec<BranchOutput>> {
        self.evaluate(doc, flag, false)
    }
    pub fn edit(
        &mut self,
        doc: &BranchDocument,
        flag: Arc<AtomicBool>,
    ) -> Result<Vec<BranchOutput>> {
        self.evaluate(doc, flag, true)
    }
    pub fn executed(&self) -> &[String] {
        self.accepted
            .as_ref()
            .map_or(&[], |s| s.executed.as_slice())
    }
    fn evaluate(
        &mut self,
        doc: &BranchDocument,
        flag: Arc<AtomicBool>,
        incremental: bool,
    ) -> Result<Vec<BranchOutput>> {
        checkpoint(&flag)?;
        let plan = Plan::new(doc, self.pool.workers())?;
        let result = self.execute(plan, flag, incremental);
        // Release retired shapes on their owner, even on cancellation or when
        // a whole branch disappears. A stopped pool drops its own local state.
        // Cleanup cannot turn an already committed edit into a reported failure.
        let retired = self
            .retired
            .iter()
            .enumerate()
            .filter_map(|(i, flag)| flag.load(Ordering::Acquire).then_some(i))
            .collect::<Vec<_>>();
        let _ = self.pool.run_on(&retired, |_, lane| lane.reclaim());
        result
    }
    fn execute(
        &mut self,
        plan: Plan,
        flag: Arc<AtomicBool>,
        incremental: bool,
    ) -> Result<Vec<BranchOutput>> {
        let old = if incremental {
            self.accepted.as_ref()
        } else {
            None
        };
        let snapshot = plan.graph.run(
            Mode::Fine,
            old,
            || checkpoint(&flag),
            |jobs| {
                let stop = flag.clone();
                dispatch_on(
                    &self.pool,
                    jobs,
                    |_, j| j.rule.key.lane,
                    move |_, state, job| {
                        checkpoint(&stop)?;
                        with_cancel(&stop, || state.compute(job))
                    },
                )
            },
        )?;
        let mut outputs = Vec::new();
        for end in plan.terminals {
            let Value::Output(output) = snapshot
                .get(&end, &Field::Output)
                .ok_or("graph.missing_output")?
                .as_ref()
            else {
                return Err("graph.output_type".into());
            };
            outputs.push(output.clone());
        }
        let touched: BTreeSet<_> = snapshot.executed.iter().collect();
        let indices = (0..plan.trunk.len()).partition(|i| touched.contains(&plan.trunk[*i]));
        checkpoint(&flag)?;
        (self.recomputed, self.reused) = indices;
        self.accepted = Some(snapshot);
        Ok(outputs)
    }
}
