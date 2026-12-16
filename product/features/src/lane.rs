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

pub struct History<B = opus_kernel::Body> {
    graph: Snapshot<(KernelIdentity, Operation), BodyPort, Version>,
    local: BTreeMap<String, Rc<Stage<B>>>,
    order: Vec<String>,
    pub recomputed: Vec<usize>,
    pub reused: Vec<usize>,
    pub decisions: Vec<(String, bool)>,
}
impl<B: opus_kernel::ReferenceBody> History<B> {
    pub fn stage(&self, id: &str) -> Option<&Stage<B>> {
        self.local.get(id).map(Rc::as_ref)
    }
    pub fn output(&self) -> Option<&Stage<B>> {
        self.order.last().and_then(|id| self.stage(id))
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
        let mut order = Vec::<String>::with_capacity(steps.len());
        let mut rules = vec![];
        for (id, op) in steps {
            let reads = order
                .last()
                .map(|name| (name.clone(), BodyPort))
                .into_iter()
                .collect();
            order.push(id.clone());
            rules.push(Rule {
                id,
                reads,
                outputs: vec![BodyPort],
                key: (identity, op),
            });
        }
        let plan = Graph::new(rules)?;
        let mut local = previous.map(|old| old.local.clone()).unwrap_or_default();
        let mut decisions = vec![];
        let compute = |id: &str,
                       parent: Option<&str>,
                       op: &Operation,
                       local: &mut BTreeMap<String, Rc<Stage<B>>>|
         -> Result<Arc<Version>> {
            let prev = parent
                .map(|p| local.get(p).ok_or("feature.missing_parent").map(Rc::as_ref))
                .transpose()?;
            let next = Stage::compute(k, id, op, prev, previous.and_then(|h| h.stage(id)))?;
            if let Some(old) = previous.and_then(|h| h.stage(id)) {
                let equal = next.same(k, old)?;
                if equal {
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
        let graph = plan.run(
            Mode::Fine,
            previous.map(|h| &h.graph),
            || checkpoint().map_err(|e| e.to_string()),
            |jobs| {
                jobs.into_iter()
                    .map(|job| {
                        let id = &job.rule.id;
                        let parent = job.rule.reads.first().map(|r| r.0.as_str());
                        let version = compute(id, parent, &job.rule.key.1, &mut local)
                            .map_err(|e| e.to_string())?;
                        if let Some(prior) = job.prior.first() {
                            decisions.push((id.clone(), prior == &version));
                        }
                        Ok(vec![version])
                    })
                    .collect()
            },
        )?;
        let executed: BTreeSet<_> = graph.executed.iter().collect();
        let (recomputed, reused) = (0..order.len()).partition(|i| executed.contains(&order[*i]));
        if local.len() != order.len() {
            let keep: BTreeSet<_> = order.iter().collect();
            local.retain(|id, _| keep.contains(id));
        }
        Ok(Self {
            graph,
            local,
            order,
            recomputed,
            reused,
            decisions,
        })
    }
}
