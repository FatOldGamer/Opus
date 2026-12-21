//! Lane-local backing store for feature nodes. The same Graph drives ordered
//! rebuilds, port equality and fan-out. A live body never enters Graph.
use super::{Kernel, KernelIdentity, Operation, Result, Stage, Steps};
use opus_graph::{Graph, Mode, Port, Rule, Snapshot};
use std::collections::{BTreeMap, BTreeSet};
use std::rc::Rc;
use std::sync::Arc;

#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct BodyPort;
struct Version {
    identity: KernelIdentity,
    proof: Arc<std::sync::OnceLock<super::Evidence>>,
}
impl PartialEq for Version {
    fn eq(&self, other: &Self) -> bool {
        self.identity == other.identity && Arc::ptr_eq(&self.proof, &other.proof)
    }
}
impl Port<Version> for BodyPort {
    fn accepts(&self, _: &Version) -> bool {
        true
    }
}

enum Backing {
    Linear(Snapshot<(KernelIdentity, Operation), BodyPort, Version>),
    Scoped(Box<super::document::Revision>),
}
pub struct History<B = opus_kernel::Body> {
    backing: Backing,
    local: BTreeMap<String, Rc<Stage<B>>>,
    order: Vec<String>,
    pub recomputed: Vec<usize>,
    pub reused: Vec<usize>,
    pub decisions: Vec<(String, bool)>,
}
impl History {
    pub(super) fn scoped(
        revision: super::document::Revision,
        local: BTreeMap<String, Rc<Stage>>,
        order: Vec<String>,
        recomputed: Vec<usize>,
        reused: Vec<usize>,
    ) -> Self {
        Self {
            backing: Backing::Scoped(Box::new(revision)),
            local,
            order,
            recomputed,
            reused,
            decisions: vec![],
        }
    }
    pub(super) fn revision(&self) -> Option<&super::document::Revision> {
        match &self.backing {
            Backing::Scoped(r) => Some(r),
            Backing::Linear(_) => None,
        }
    }
}
impl<B: opus_kernel::ReferenceBody> History<B> {
    pub(super) fn selection_at(&self, id: &str) -> Option<&super::RefId> {
        match &self.backing {
            Backing::Linear(_) => self.stage(id)?.selection.as_ref(),
            Backing::Scoped(r) => r.selection_at(id),
        }
    }
    pub fn stage(&self, id: &str) -> Option<&Stage<B>> {
        self.local.get(id).map(Rc::as_ref)
    }
    pub fn output(&self) -> Option<&Stage<B>> {
        self.stage(self.order.last().map_or("", String::as_str))
    }
    pub fn order(&self) -> &[String] {
        &self.order
    }

    pub(super) fn run(
        steps: Steps,
        previous: Option<&Self>,
        k: &impl Kernel<Body = B>,
        mut checkpoint: impl FnMut() -> Result<()>,
    ) -> Result<Self> {
        let identity = k.identity();
        // A route change invalidates graph reuse but never releases a pin.
        let bindings = previous;
        let previous = previous.filter(|h| {
            matches!(h.backing, Backing::Linear(_))
                && h.output().is_some_and(|s| s.identity == identity)
        });
        let mut order = Vec::<String>::with_capacity(steps.len());
        let mut rules = vec![];
        let mut positions = BTreeMap::new();
        for (i, (id, op)) in steps.iter().enumerate() {
            positions.insert(id.as_str(), i);
            let reads = order
                .last()
                .map(|name| (name.clone(), BodyPort))
                .into_iter()
                .collect();
            order.push(id.clone());
            rules.push(Rule {
                id: id.clone(),
                reads,
                outputs: vec![BodyPort],
                key: (identity, op.clone()),
            });
        }
        let plan = Graph::new(rules)?;
        let mut local = previous.map(|old| old.local.clone()).unwrap_or_default();
        let mut decisions = vec![];
        let mut ready = std::collections::VecDeque::new();
        let mut compute = |id: &str,
                           parent: Option<&str>,
                           op: &Operation,
                           local: &mut BTreeMap<String, Rc<Stage<B>>>|
         -> Result<Arc<Version>> {
            let prev = parent
                .map(|p| local.get(p).ok_or("feature.missing_parent").map(Rc::as_ref))
                .transpose()?;
            let i = positions[id];
            if ready.is_empty() {
                let mut ops = Vec::new();
                // Only an ordered, selection-free chain. A new proof necessarily
                // invalidates its direct successor. A possible cutoff ends the
                // prefix in the worker, before evaluating any successor.
                for (idx, (name, operation)) in steps.iter().enumerate().skip(i).take(8) {
                    let prior = previous.and_then(|h| h.stage(name));
                    match operation {
                        Operation::Extrude { .. } if idx == 0 && previous.is_none() => {}
                        Operation::Holes { .. } | Operation::Bisect { .. } if idx != 0 => {}
                        _ => break,
                    }
                    ops.push((name.as_str(), operation, prior.map(|s| &s.body)));
                }
                if (ops.len() > 1 || ops.first().is_some_and(|s| s.2.is_some()))
                    && let Some(prefix) = k.apply_plan(prev.map(|s| &s.body), &ops)?
                {
                    if prefix.is_empty() || prefix.len() > ops.len() {
                        return Err("feature.invalid_plan".into());
                    }
                    ready.extend((i..).zip(prefix));
                }
            }
            // The graph still visits each level, checks cancellation, resolves
            // history and owns publication. No reference can escape a failed run.
            let next = match ready.pop_front() {
                Some((index, body)) if index == i => {
                    let origin = match (op, prev) {
                        (Operation::Extrude { entities, .. }, None) => {
                            (id.to_owned(), entities.clone())
                        }
                        (_, Some(stage)) => stage.origin.clone(),
                        _ => return Err("feature.invalid_plan".into()),
                    };
                    Stage {
                        body,
                        origin,
                        selection: None,
                        identity,
                        ports: Default::default(),
                    }
                }
                Some(_) => return Err("feature.plan_out_of_order".into()),
                None => Stage::compute(k, id, op, prev, bindings.and_then(|h| h.selection_at(id)))?,
            };
            if let Some(old) = previous.and_then(|h| h.stage(id)) {
                let equal = next.same(k, old)?;
                if equal {
                    if !ready.is_empty() {
                        return Err("feature.plan_past_cutoff".into());
                    }
                    return Ok(Arc::new(Version {
                        identity,
                        proof: old.ports.clone(),
                    }));
                }
            }
            let proof = next.ports.clone();
            local.insert(id.to_owned(), Rc::new(next));
            Ok(Arc::new(Version { identity, proof }))
        };
        // Graph reports failures as text. Retain the original typed error in
        // this synchronous lane so callers can inspect its structured fields.
        let mut cause = None;
        let graph = plan
            .run(
                Mode::Fine,
                previous.and_then(|h| match &h.backing {
                    Backing::Linear(graph) => Some(graph),
                    Backing::Scoped(_) => None,
                }),
                || checkpoint().map_err(|e| e.to_string()),
                |jobs| {
                    jobs.into_iter()
                        .map(|job| {
                            let id = &job.rule.id;
                            let parent = job.rule.reads.first().map(|r| r.0.as_str());
                            let version = compute(id, parent, &job.rule.key.1, &mut local)
                                .map_err(|e| {
                                    let message = e.to_string();
                                    cause = Some(e);
                                    message
                                })?;
                            if let Some(prior) = job.prior.first() {
                                decisions.push((id.clone(), prior == &version));
                            }
                            Ok(vec![version])
                        })
                        .collect()
                },
            )
            .map_err(|message| cause.unwrap_or_else(|| message.into()))?;
        if !ready.is_empty() {
            return Err("feature.incomplete_plan".into());
        }
        let executed: BTreeSet<_> = graph.executed.iter().collect();
        let (recomputed, reused) = (0..order.len()).partition(|i| executed.contains(&order[*i]));
        if local.len() != order.len() {
            let keep: BTreeSet<_> = order.iter().collect();
            local.retain(|id, _| keep.contains(id));
        }
        Ok(Self {
            backing: Backing::Linear(graph),
            local,
            order,
            recomputed,
            reused,
            decisions,
        })
    }
}
