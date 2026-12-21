//! Explicit body scope for part features. Only complete revisions leave this module.
use opus_kernel::{
    Body, Kernel, KernelError, Occt, Operation, RefId,
    registry::{self, Registry},
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Weak};

#[derive(Clone, Copy, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum Mode {
    Union,
    Cut,
    Common,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct TargetPiece {
    pub target: String,
    pub id: String,
    pub face: RefId,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Combine {
    pub id: String,
    pub targets: Vec<String>,
    pub tools: Vec<String>,
    pub mode: Mode,
    pub keep_tools: bool,
    pub split: Vec<TargetPiece>,
}

#[derive(Debug)]
pub enum Failure {
    InvalidSelection,
    Ambiguous(String),
    SelectionLost(String),
    Refused(String),
    Kernel(KernelError),
    Registry(registry::RegistryError),
}
impl Failure {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidSelection => "invalid_selection",
            Self::Ambiguous(_) => "ambiguous",
            Self::SelectionLost(_) => "selection_lost",
            Self::Refused(_) => "refused",
            Self::Kernel(KernelError::Cancelled) => "cancelled",
            Self::Kernel(KernelError::WorkerExited(_)) => "worker_exited",
            Self::Kernel(_) => "kernel",
            Self::Registry(_) => "registry",
        }
    }
    fn operation(id: &str, error: KernelError) -> Self {
        match error {
            KernelError::OperationFailed
            | KernelError::InvalidDimensions
            | KernelError::Refused(_) => Self::Refused(id.into()),
            other => Self::Kernel(other),
        }
    }
}
impl std::fmt::Display for Failure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "combine.{} ({self:?})", self.code())
    }
}
impl std::error::Error for Failure {}
impl From<KernelError> for Failure {
    fn from(v: KernelError) -> Self {
        Self::Kernel(v)
    }
}
impl From<registry::RegistryError> for Failure {
    fn from(v: registry::RegistryError) -> Self {
        Self::Registry(v)
    }
}

// Reuse only results for exactly the same live target, command and tool instances.
// Weak keys cannot accidentally equal a later allocation at the same address.
#[derive(Clone)]
struct Evaluation {
    command: Combine,
    operation: Operation,
    inputs: BTreeMap<String, Weak<Body>>,
}
#[derive(Clone)]
pub struct BodySet {
    bodies: BTreeMap<String, Arc<Body>>,
    origins: BTreeMap<String, String>,
    evaluation: Option<Arc<Evaluation>>,
}

impl Mode {
    pub(super) fn arguments(self) -> BTreeMap<String, f64> {
        let value = match self {
            Mode::Union => 0.,
            Mode::Cut => 1.,
            Mode::Common => 2.,
        };
        [("mode".into(), value)].into()
    }
}

pub(super) fn top_bores(
    id: &str,
    parent: &Body,
    top: &RefId,
    centers: &[[f64; 2]],
    diameter: f64,
    depth: Option<f64>,
) -> Result<Operation, Failure> {
    let [[_, _, z], normal] = parent.plane(top)?;
    if normal[0].abs() > 1e-10 || normal[1].abs() > 1e-10 || normal[2] <= 0. {
        return Err(Failure::SelectionLost(id.into()));
    }
    let centres = centers
        .iter()
        .enumerate()
        .map(|(i, &[x, y])| (i.to_string(), [x, y, z]))
        .collect();
    let args = [
        ("through".into(), if depth.is_some() { 0. } else { 1. }),
        ("depth".into(), depth.unwrap_or(0.)),
        ("diameter".into(), diameter),
    ]
    .into();
    Ok(registry::available()?.bind_bores(
        id,
        "opus.face-hole",
        1,
        args,
        registry::BoreSelection {
            support: top.clone(),
            centres,
        },
    )?)
}

fn operation(reg: &Registry, id: &str, mode: Mode) -> Result<Operation, Failure> {
    Ok(reg.bind_feature(id, "opus.combine", 1, mode.arguments())?)
}

impl BodySet {
    pub fn new(bodies: BTreeMap<String, Arc<Body>>) -> Result<Self, Failure> {
        if bodies.is_empty() || bodies.keys().any(|id| id.trim().is_empty()) {
            return Err(Failure::InvalidSelection);
        }
        let origins = bodies.keys().map(|id| (id.clone(), id.clone())).collect();
        Ok(Self {
            bodies,
            origins,
            evaluation: None,
        })
    }
    pub fn iter(&self) -> impl Iterator<Item = (&String, &Arc<Body>)> {
        self.bodies.iter()
    }
    pub fn origin(&self, id: &str) -> Option<&str> {
        self.origins.get(id).map(String::as_str)
    }
    pub fn get(&self, id: &str) -> Option<&Arc<Body>> {
        self.bodies.get(id)
    }

    pub(super) fn with_body(&self, id: &str, body: Arc<Body>) -> Self {
        let mut next = self.clone();
        next.evaluation = None;
        next.bodies.insert(id.to_owned(), body);
        next.origins
            .entry(id.to_owned())
            .or_insert_with(|| id.to_owned());
        next
    }

    fn selections(&self, c: &Combine) -> Result<(), Failure> {
        let mut assigned = BTreeSet::new();
        if c.id.trim().is_empty()
            || c.targets.is_empty()
            || c.tools.is_empty()
            || c.targets
                .iter()
                .chain(&c.tools)
                .any(|s| !self.bodies.contains_key(s) || !assigned.insert(s))
            || c.split.iter().any(|p| {
                p.id.trim().is_empty()
                    || !c.targets.contains(&p.target)
                    || self.bodies.contains_key(&p.id)
                    || !assigned.insert(&p.id)
            })
        {
            return Err(Failure::InvalidSelection);
        }
        Ok(())
    }

    /// Build a preview without altering the source. Publish this entire value
    /// via Workspace::finish only after successful validation of every target.
    pub fn evaluate(&self, command: &Combine, previous: Option<&Self>) -> Result<Self, Failure> {
        let reg = registry::available()?;
        let op = operation(&reg, &command.id, command.mode)?;
        self.evaluate_bound(command, &op, previous)
    }

    pub(super) fn evaluate_bound(
        &self,
        command: &Combine,
        combine: &Operation,
        previous: Option<&Self>,
    ) -> Result<Self, Failure> {
        self.selections(command)?;
        let mut normalized = command.clone();
        normalized.targets.sort();
        normalized.tools.sort();
        normalized.split.sort_by(|a, b| a.id.cmp(&b.id));
        let c = &normalized;
        let inputs: BTreeMap<_, _> = c
            .targets
            .iter()
            .chain(&c.tools)
            .map(|id| (id.clone(), Arc::downgrade(&self.bodies[id])))
            .collect();
        let same = |id: &String, old: &Evaluation| {
            old.inputs.get(id).is_some_and(|p| p.ptr_eq(&inputs[id]))
        };
        let compatible = previous
            .and_then(|p| p.evaluation.as_ref().map(|e| (p, e)))
            .filter(|(_, e)| {
                e.command == *c && e.operation == *combine && c.tools.iter().all(|t| same(t, e))
            });
        let mut output = self.clone();
        let reg = registry::available()?;
        let mut prepared = None;
        for target in &c.targets {
            let parts: Vec<_> = c.split.iter().filter(|p| p.target == *target).collect();
            let results = if let Some((old, _)) = compatible.filter(|(_, e)| same(target, e)) {
                if parts.is_empty() {
                    vec![(target.clone(), old.bodies[target].clone())]
                } else {
                    parts
                        .iter()
                        .map(|p| (p.id.clone(), old.bodies[&p.id].clone()))
                        .collect()
                }
            } else {
                if prepared.is_none() {
                    prepared = Some(self.tool_union(c, &reg)?);
                }
                let tool = prepared.as_ref().ok_or(Failure::InvalidSelection)?;
                let body = &self.bodies[target];
                let prior = body.properties()?;
                if prior.solids != 1 || !body.validate()? {
                    return Err(Failure::Refused(target.clone()));
                }
                let shape = body
                    .apply_binary(tool, combine)
                    .map_err(|e| Failure::operation(target, e))?;
                let props = shape.properties()?;
                if props.solids == 0
                    || !shape.validate()?
                    || (c.mode == Mode::Cut && props.volume >= prior.volume - 1e-10 * prior.volume)
                {
                    return Err(Failure::Refused(target.clone()));
                }
                if props.solids == 1 {
                    if !parts.is_empty() {
                        return Err(Failure::SelectionLost(target.clone()));
                    }
                    vec![(target.clone(), Arc::new(shape))]
                } else {
                    if parts.is_empty() {
                        return Err(Failure::Ambiguous(target.clone()));
                    }
                    let pick = reg.bind_feature(&c.id, "opus.select-solid", 1, BTreeMap::new())?;
                    extract(target, body, &shape, &pick, parts)?
                }
            };
            output.bodies.remove(target);
            output.origins.remove(target);
            for (id, body) in results {
                output.origins.insert(id.clone(), target.clone());
                output.bodies.insert(id, body);
            }
        }
        if !c.keep_tools {
            for id in &c.tools {
                output.bodies.remove(id);
                output.origins.remove(id);
            }
        }
        output.evaluation = Some(Arc::new(Evaluation {
            command: normalized,
            operation: combine.clone(),
            inputs,
        }));
        Ok(output)
    }

    fn tool_union(&self, c: &Combine, reg: &Registry) -> Result<Arc<Body>, Failure> {
        let merge = operation(reg, &c.id, Mode::Union)?;
        let mut operand = None::<Arc<Body>>;
        for id in &c.tools {
            let next = &self.bodies[id];
            if next.properties()?.solids != 1 || !next.validate()? {
                return Err(Failure::Refused(id.clone()));
            }
            operand = Some(match operand {
                None => next.clone(),
                Some(left) => Arc::new(
                    left.apply_binary(next, &merge)
                        .map_err(|e| Failure::operation(id, e))?,
                ),
            });
        }
        operand.ok_or(Failure::InvalidSelection)
    }
}

fn extract(
    target: &str,
    source: &Body,
    result: &Body,
    pick: &Operation,
    pieces: Vec<&TargetPiece>,
) -> Result<Vec<(String, Arc<Body>)>, Failure> {
    let lost = || Failure::SelectionLost(target.into());
    let mut seen = BTreeSet::new();
    let mut output = Vec::new();
    for piece in pieces {
        if source.pin(&piece.face).map_err(|_| lost())? != piece.face {
            return Err(lost());
        }
        let solid = result
            .select_solid(&piece.face, pick)
            .map_err(|e| match e {
                KernelError::Reference(_)
                | KernelError::OperationFailed
                | KernelError::InvalidDimensions => lost(),
                other => Failure::Kernel(other),
            })?;
        if solid.properties()?.solids != 1
            || !solid.validate()?
            || !seen.insert(Occt.serialize(&solid)?)
        {
            return Err(lost());
        }
        output.push((piece.id.clone(), Arc::new(solid)));
    }
    Ok(output)
}
