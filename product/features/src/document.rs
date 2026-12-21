//! A document plan pairs the worker operations with their document-owned scope.
//! The graph only sees immutable keys and revision tokens. Worker handles stay
//! in this lane, including all intermediate sets needed to restore a revision.
use super::{
    Body, BuildInput, Expression, History, Kernel, KernelIdentity, Operation, Part, Result, Stage,
    Steps,
    bodies::{BodySet, Combine, Failure},
};
use opus_core::{Dimension, Quantity, resolve};
use opus_graph::{Graph, Mode, Port, Rule, Snapshot};
use opus_kernel::{Occt, RefId};
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::rc::Rc;
use std::sync::Arc;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Stock {
    id: String,
    #[serde(rename = "box")]
    bounds: [Expression; 6],
}

type Bounds = BTreeMap<String, [f64; 6]>;
#[derive(Clone, Debug, PartialEq)]
struct Scope {
    bounds: Bounds,
    actions: Vec<Action>,
}
#[derive(Clone, Debug, PartialEq)]
enum Action {
    Combine(Combine),
    Apply(Option<String>),
}
#[derive(Clone, Debug, PartialEq)]
pub struct DocumentSteps {
    steps: Steps,
    scope: Option<Box<Scope>>,
}
impl std::ops::Index<usize> for DocumentSteps {
    type Output = (String, Operation);
    fn index(&self, index: usize) -> &Self::Output {
        &self.steps[index]
    }
}
impl Part {
    pub(super) fn scoped(&self) -> bool {
        !self.bodies.is_empty()
            || self
                .features
                .iter()
                .any(|f| f.command.is_some() || f.body_id.is_some())
    }
}

impl DocumentSteps {
    pub fn last(&self) -> Option<&(String, Operation)> {
        self.steps.last()
    }
    /// An editor of individual linear operations may not silently lose a selection.
    pub fn into_linear(self) -> Result<Steps> {
        if self.scope.is_some() {
            return Err("feature.body_scope_required".into());
        }
        Ok(self.steps)
    }
    pub(super) fn resolve(
        part: &Part,
        steps: Steps,
        table: &BTreeMap<String, Quantity>,
    ) -> Result<Self> {
        if !part.scoped() {
            return Ok(Self { steps, scope: None });
        }
        let mut bounds = Bounds::new();
        for stock in &part.bodies {
            let mut xyz = [0.; 6];
            for (dim, expr) in xyz.iter_mut().zip(&stock.bounds) {
                *dim = resolve(expr, table, Dimension::Length)?;
            }
            if stock.id.trim().is_empty()
                || bounds.insert(stock.id.clone(), xyz).is_some()
                || (0..3).any(|i| xyz[i] >= xyz[i + 3] || !(xyz[i + 3] - xyz[i]).is_finite())
            {
                return Err(Failure::InvalidSelection.into());
            }
        }
        let mut actions = Vec::new();
        if bounds.is_empty() && steps.is_empty() {
            return Err("feature.empty_part".into());
        }
        let mut assigned: BTreeSet<_> = bounds.keys().cloned().collect();
        for (f, (_, op)) in part.features.iter().filter(|f| !f.suppressed).zip(&steps) {
            // Box IDs and feature IDs both name the producer of a persistent
            // reference. A different body_id does not disambiguate its pins.
            if f.id.trim().is_empty()
                || bounds.contains_key(&f.id)
                || f.body_id.as_ref().is_some_and(|v| v.trim().is_empty())
            {
                return Err(Failure::InvalidSelection.into());
            }
            if let Some(c) = &f.command {
                if c.split.iter().any(|p| !assigned.insert(p.id.clone())) {
                    return Err(Failure::InvalidSelection.into());
                }
                actions.push(Action::Combine(c.clone()));
            } else {
                if op.source_entities().is_some() {
                    let id = f.body_id.as_ref().unwrap_or(&f.id);
                    if !assigned.insert(id.clone()) {
                        return Err(Failure::InvalidSelection.into());
                    }
                }
                actions.push(Action::Apply(f.body_id.clone()));
            }
        }
        Ok(Self {
            steps,
            scope: Some(Box::new(Scope { bounds, actions })),
        })
    }
}

// One graph value denotes the *whole* set. Equality requires the same token,
// never just equality of a chosen "active" solid.
struct Token(Arc<()>);
impl PartialEq for Token {
    fn eq(&self, rhs: &Self) -> bool {
        Arc::ptr_eq(&self.0, &rhs.0)
    }
}
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct SetPort;
impl Port<Token> for SetPort {
    fn accepts(&self, _: &Token) -> bool {
        true
    }
}
#[derive(PartialEq)]
enum Key {
    Sources(Bounds),
    Feature(Box<(Operation, Action)>),
}
#[derive(Clone)]
struct Row {
    set: BodySet,
    stages: BTreeMap<String, Rc<Stage>>,
    selection: Option<RefId>,
}
pub(super) struct Revision {
    identity: KernelIdentity,
    graph: Snapshot<Key, SetPort, Token>,
    sources: Bounds,
    rows: BTreeMap<String, Row>,
}
impl Revision {
    pub(super) fn selection_at(&self, feature: &str) -> Option<&RefId> {
        self.rows.get(feature)?.selection.as_ref()
    }
}
impl History {
    /// All live bodies, including retained tools. output() alone is meaningful
    /// only when the final state has a single body.
    pub fn body_set(&self) -> Option<&BodySet> {
        let id = self.order().last().map_or("", String::as_str);
        Some(&self.revision()?.rows.get(id)?.set)
    }
    pub fn source_bodies(&self) -> Option<&BodySet> {
        Some(&self.revision()?.rows.get("")?.set)
    }
    pub fn body_at(&self, feature: &str, body: &str) -> Option<&Stage> {
        self.revision()?
            .rows
            .get(feature)?
            .stages
            .get(body)
            .map(Rc::as_ref)
    }
}

fn stage(body: &Body, identity: KernelIdentity, origin: (String, Vec<String>)) -> Rc<Stage> {
    // Shape clones share the immutable worker recipe, not a second B-rep.
    Rc::new(Stage {
        body: body.clone(),
        origin,
        identity,
        selection: None,
        ports: Default::default(),
    })
}
impl Row {
    fn sources(bounds: &Bounds, old: Option<&Revision>, identity: KernelIdentity) -> Result<Self> {
        let mut map = BTreeMap::new();
        let mut stages = BTreeMap::new();
        for (id, xyz) in bounds {
            if let Some(row) = old
                .filter(|r| r.sources.get(id) == Some(xyz))
                .and_then(|r| r.rows.get(""))
            {
                map.insert(
                    id.clone(),
                    row.set.get(id).ok_or(Failure::InvalidSelection)?.clone(),
                );
                stages.insert(id.clone(), row.stages[id].clone());
                continue;
            }
            let [x, y, z, ex, ey, ez] = *xyz;
            let (w, h) = (ex - x, ey - y);
            let entities = ["A", "B", "C", "D"].map(String::from);
            let mut body = Occt::prism(
                &[[0., 0.], [w, 0.], [w, h], [0., h]],
                &entities,
                ez - z,
                &[x, y, z, 1., 0., 0., 0., 1., 0.],
            )?;
            body.identify_source(id);
            if !body.validate()? || body.properties()?.solids != 1 {
                return Err(Failure::Refused(id.clone()).into());
            }
            stages.insert(
                id.clone(),
                stage(&body, identity, (id.clone(), entities.to_vec())),
            );
            map.insert(id.clone(), Arc::new(body));
        }
        Ok(Self {
            set: BodySet::new(map)?,
            stages,
            selection: None,
        })
    }

    fn combine(
        &self,
        command: &Combine,
        operation: &Operation,
        prior: Option<&Self>,
        identity: KernelIdentity,
    ) -> Result<Self> {
        let set = self
            .set
            .evaluate_bound(command, operation, prior.map(|r| &r.set))?;
        let mut stages = BTreeMap::new();
        for (id, body) in set.iter() {
            let same = |r: &Self| r.set.get(id).is_some_and(|b| Arc::ptr_eq(b, body));
            let view = if let Some(row) = std::iter::once(self).chain(prior).find(|r| same(r)) {
                row.stages[id].clone()
            } else {
                let origin = set
                    .origin(id)
                    .and_then(|source| self.stages.get(source))
                    .ok_or(Failure::InvalidSelection)?;
                stage(body, identity, origin.origin.clone())
            };
            stages.insert(id.clone(), view);
        }
        Ok(Self {
            set,
            stages,
            selection: None,
        })
    }

    fn apply(
        kernel: &impl Kernel<Body = Body>,
        id: &str,
        op: &Operation,
        selected: Option<&str>,
        parent: Option<&Self>,
        prior: Option<&RefId>,
    ) -> Result<Self> {
        let root = op.source_entities().is_some();
        let body_id = match selected {
            Some(target) => target,
            None if root => id,
            None => {
                let mut ids = parent.ok_or(Failure::InvalidSelection)?.stages.keys();
                let first = ids.next().ok_or(Failure::InvalidSelection)?;
                if ids.next().is_some() {
                    return Err(Failure::Ambiguous(id.into()).into());
                }
                first
            }
        };
        let input = if root {
            None
        } else {
            Some(
                parent
                    .and_then(|r| r.stages.get(body_id))
                    .ok_or(Failure::InvalidSelection)?
                    .as_ref(),
            )
        };
        let output = if let Operation::Holes {
            centers,
            diameter,
            depth,
        } = op
        {
            // A boolean no longer has the XY stock-height proof. Use the actual,
            // surviving top face and a supervised bore, never the old stock bounds.
            let before = input.ok_or(Failure::InvalidSelection)?;
            let top = before.pin(&RefId::from("top").with_previous(prior))?;
            let bore = super::bodies::top_bores(id, before, &top, centers, *diameter, *depth)?;
            let mut stage = Stage::compute(kernel, id, &bore, input, None)?;
            stage.selection = Some(top);
            stage
        } else {
            Stage::compute(kernel, id, op, input, prior)?
        };
        let selection = output.selection.clone();
        if !output.body.validate()? || output.body.properties()?.solids != 1 {
            return Err(Failure::Refused(id.into()).into());
        }
        let body = Arc::new(output.body.clone());
        let set = if let Some(r) = parent {
            r.set.with_body(body_id, body)
        } else {
            BodySet::new([(body_id.to_owned(), body)].into())?
        };
        let mut stages = parent.map(|r| r.stages.clone()).unwrap_or_default();
        stages.insert(body_id.to_owned(), Rc::new(output));
        Ok(Self {
            set,
            stages,
            selection,
        })
    }
}

impl<K: Kernel<Body = Body>> BuildInput<K> for DocumentSteps {
    fn execute(
        self,
        kernel: &K,
        previous: Option<&History>,
        mut checkpoint: impl FnMut() -> Result<()>,
    ) -> Result<History> {
        let Some(scope) = self.scope else {
            return self.steps.execute(kernel, previous, checkpoint);
        };
        let identity = kernel.identity();
        if identity != Occt.identity() {
            return Err("feature.kernel_mismatch".into());
        }
        let old = previous
            .and_then(History::revision)
            .filter(|r| r.identity == identity);
        let mut rules = Vec::new();
        let mut order = Vec::new();
        let mut rows = BTreeMap::new();
        if !scope.bounds.is_empty() {
            rules.push(Rule {
                id: String::new(),
                reads: vec![],
                outputs: vec![SetPort],
                key: Key::Sources(scope.bounds.clone()),
            });
        }
        for ((id, op), action) in self.steps.into_iter().zip(scope.actions) {
            let reads = rules
                .last()
                .map(|r| (r.id.clone(), SetPort))
                .into_iter()
                .collect();
            order.push(id.clone());
            rules.push(Rule {
                id,
                reads,
                outputs: vec![SetPort],
                key: Key::Feature(Box::new((op, action))),
            });
        }
        for rule in &rules {
            if let Some(row) = old.and_then(|r| r.rows.get(&rule.id)) {
                rows.insert(rule.id.clone(), row.clone());
            }
        }
        let mut cause = None;
        let mut evaluate = |rule: &Rule<Key, SetPort>| -> Result<()> {
            let id = &rule.id;
            let prior = old.and_then(|r| r.rows.get(id));
            let parent = rule
                .reads
                .first()
                .map(|(p, _)| rows.get(p).ok_or("feature.missing_parent"))
                .transpose()?;
            let next = match &rule.key {
                Key::Sources(bounds) => Row::sources(bounds, old, identity)?,
                Key::Feature(feature) => match &feature.1 {
                    Action::Combine(command) => parent
                        .ok_or(Failure::InvalidSelection)?
                        .combine(command, &feature.0, prior, identity)?,
                    Action::Apply(target) => Row::apply(
                        kernel,
                        id,
                        &feature.0,
                        target.as_deref(),
                        parent,
                        previous.and_then(|h| h.selection_at(id)),
                    )?,
                },
            };
            rows.insert(id.clone(), next);
            Ok(())
        };
        let graph = Graph::new(rules)?
            .run(
                Mode::Fine,
                old.map(|r| &r.graph),
                || checkpoint().map_err(|e| e.to_string()),
                |jobs| {
                    jobs.into_iter()
                        .map(|job| {
                            evaluate(&job.rule).map_err(|e| {
                                let msg = e.to_string();
                                cause = Some(e);
                                msg
                            })?;
                            Ok(vec![Arc::new(Token(Arc::new(())))])
                        })
                        .collect()
                },
            )
            .map_err(|e| cause.unwrap_or_else(|| e.into()))?;
        let executed: BTreeSet<_> = graph.executed.iter().collect();
        let (recomputed, reused) = (0..order.len()).partition(|i| executed.contains(&order[*i]));
        let local = rows
            .iter()
            .filter_map(|(id, r)| {
                if r.stages.len() != 1 {
                    return None;
                }
                Some((id.clone(), r.stages.values().next()?.clone()))
            })
            .collect();
        let revision = Revision {
            identity,
            graph,
            sources: scope.bounds,
            rows,
        };
        Ok(History::scoped(revision, local, order, recomputed, reused))
    }
}
