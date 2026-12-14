//! An island owns its equations and last accepted solution. A dimension edit invalidates
//! only its reader. Candidate solutions become visible together once every island succeeds.
use crate::constraints::{Bound, Layout};
use crate::numeric;
use opus_graph::{Graph, Mode, Port, Rule};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

#[derive(Debug, Clone)]
pub struct Failure {
    pub code: &'static str,
    pub ids: Vec<String>,
}
impl Failure {
    pub(crate) fn at(code: &'static str, id: &str) -> Self {
        Self {
            code,
            ids: vec![id.to_owned()],
        }
    }
    pub(crate) fn plain(code: &'static str) -> Self {
        Self { code, ids: vec![] }
    }
}
impl std::fmt::Display for Failure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "sketch.{} {:?}", self.code, self.ids)
    }
}
impl std::error::Error for Failure {}
/// Compatibility tuple at the document boundary. Islands bind these to typed
/// constraints once, after joining related entities and resolving expressions.
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Relation(
    pub Option<String>,
    pub String,
    pub Vec<String>,
    #[serde(default)] pub Value,
);
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct CircularArc {
    pub center: String,
    pub start: String,
    pub end: String,
    #[serde(default)]
    pub clockwise: bool,
}
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
pub struct Geometry {
    pub points: BTreeMap<String, [f64; 2]>,
    #[serde(default)]
    pub lines: BTreeMap<String, [String; 2]>,
    #[serde(default)]
    pub circles: BTreeMap<String, (String, f64)>,
    #[serde(default)]
    pub arcs: BTreeMap<String, CircularArc>,
    pub constraints: Vec<Relation>,
}
struct Island {
    constraints: Vec<Bound>,
    layout: Layout,
    version: u64,
    accepted: Option<Arc<Solution>>,
}
#[derive(PartialEq)]
struct Solution {
    answer: numeric::Answer,
    rows: usize,
}
impl Island {
    fn new(geometry: Geometry) -> Result<Self, Failure> {
        let layout = Layout::new(&geometry)?;
        let constraints = Bound::bind(&geometry, &layout)?;
        Ok(Self {
            layout,
            constraints,
            version: 0,
            accepted: None,
        })
    }

    fn candidate(&self, cursor: Option<(usize, [f64; 2])>) -> Result<Solution, Failure> {
        let seed = self
            .accepted
            .as_ref()
            .map_or(self.layout.initial.as_slice(), |s| &s.answer.values);
        let rows = self.layout.compile(&self.constraints, seed);
        let answer = numeric::solve(&rows, seed, cursor)?;
        self.layout.validate(&self.constraints, &answer.values)?;
        Ok(Solution {
            answer,
            rows: rows.len(),
        })
    }

    fn positions<'a>(
        &'a self,
        solution: &'a Solution,
    ) -> impl Iterator<Item = (String, [f64; 2])> + 'a {
        let values = &solution.answer.values;
        self.layout
            .points
            .iter()
            .map(move |(k, &i)| (k.clone(), [values[i], values[i + 1]]))
    }
}

/// Evaluate one component already partitioned by the session, without a drag or warm start.
pub(crate) fn solve_profile_island(
    geometry: Geometry,
) -> Result<BTreeMap<String, [f64; 2]>, Failure> {
    let node = Island::new(geometry)?;
    let solution = node.candidate(None)?;
    Ok(node.positions(&solution).collect())
}
#[derive(Serialize)]
pub struct Snapshot {
    pub positions_mm: BTreeMap<String, [f64; 2]>,
    pub radii_mm: BTreeMap<String, f64>,
    pub rank: usize,
    pub dof: usize,
    pub redundant_rows: usize,
    pub executed_islands: Vec<Vec<String>>,
    pub max_residual: f64,
}
struct Partition {
    components: Vec<Geometry>,
    points: BTreeMap<String, usize>,
    dimensions: BTreeMap<String, (usize, usize)>,
    ports: Vec<(usize, usize)>,
}
#[derive(Ord, PartialOrd, Eq, PartialEq, Clone)]
struct Solved;
impl Port<Solution> for Solved {
    fn accepts(&self, value: &Solution) -> bool {
        value.answer.residual.is_finite()
            && value.answer.rank <= value.rows
            && value.answer.values.iter().all(|v| v.is_finite())
    }
}
type Accepted = opus_graph::Snapshot<(usize, u64), Solved, Solution>;
pub struct Session {
    graph: Option<Accepted>,
    islands: Vec<Island>,
    points: BTreeMap<String, usize>,
    dimensions: BTreeMap<String, (usize, usize)>,
    ports: Vec<(usize, usize)>,
}
fn root(parent: &[usize], mut i: usize) -> usize {
    while parent[i] != i {
        i = parent[i]
    }
    i
}
fn join(parent: &mut [usize], head: usize, tail: &[usize]) {
    for &i in tail {
        let a = root(parent, head);
        let b = root(parent, i);
        parent[a.max(b)] = a.min(b);
    }
}

impl Partition {
    fn new(mut g: Geometry) -> Result<Self, Failure> {
        // Arc endpoint rows carry the arc ID. Allocate missing diagnostic IDs
        // before splitting so no two logical constraints collapse in minimization.
        let mut reserved: BTreeSet<_> = g.arcs.keys().cloned().collect();
        for id in g.constraints.iter().filter_map(|r| r.0.as_ref()) {
            if !reserved.insert(id.clone()) {
                return Err(Failure::at("duplicate_constraint", id));
            }
        }
        for (n, rel) in g.constraints.iter_mut().enumerate() {
            if rel.0.is_none() {
                let mut id = format!("#{n}");
                while !reserved.insert(id.clone()) {
                    id.insert(0, '#');
                }
                rel.0 = Some(id);
            }
        }
        for (id, xy) in &g.points {
            if !xy.iter().all(|v| v.is_finite()) {
                return Err(Failure::at("invalid", id));
            }
        }
        let index: BTreeMap<_, _> = g
            .points
            .keys()
            .enumerate()
            .map(|(i, k)| (k.clone(), i))
            .collect();
        let mut parent: Vec<_> = (0..index.len()).collect();
        let mut entities = BTreeMap::new();
        for (id, i) in &index {
            entities.insert(id.clone(), vec![*i]);
        }
        let lookup = |k: &str| {
            index
                .get(k)
                .copied()
                .ok_or_else(|| Failure::at("unknown_point", k))
        };
        for (id, [a, b]) in &g.lines {
            if entities
                .insert(id.clone(), vec![lookup(a)?, lookup(b)?])
                .is_some()
            {
                return Err(Failure::at("duplicate_id", id));
            }
        }
        for (id, (center, r)) in &g.circles {
            if *r <= 0. || !r.is_finite() {
                return Err(Failure::at("invalid_radius", id));
            }
            if entities.insert(id.clone(), vec![lookup(center)?]).is_some() {
                return Err(Failure::at("duplicate_id", id));
            }
        }
        for (id, arc) in &g.arcs {
            let center = lookup(&arc.center)?;
            let ends = [lookup(&arc.start)?, lookup(&arc.end)?];
            // Even an otherwise unconstrained arc has two endpoint equations.
            join(&mut parent, center, &ends);
            if entities
                .insert(id.clone(), vec![center, ends[0], ends[1]])
                .is_some()
            {
                return Err(Failure::at("duplicate_id", id));
            }
        }
        if entities.keys().any(|id| id.trim().is_empty()) {
            return Err(Failure::plain("empty_id"));
        }
        let mut owners = vec![];
        for rel in &g.constraints {
            let mut vars = vec![];
            for id in &rel.2 {
                vars.extend_from_slice(
                    entities
                        .get(id)
                        .ok_or_else(|| Failure::at("unknown_entity", id))?,
                )
            }
            let (&head, tail) = vars
                .split_first()
                .ok_or_else(|| Failure::plain("empty_relation"))?;
            join(&mut parent, head, tail);
            owners.push(head);
        }
        let mut groups: BTreeMap<usize, Geometry> = BTreeMap::new();
        let component = |k: &str| root(&parent, index[k]);
        for (k, v) in g.points {
            groups.entry(component(&k)).or_default().points.insert(k, v);
        }
        for (k, [a, b]) in g.lines {
            if component(&a) == component(&b) {
                groups
                    .get_mut(&component(&a))
                    .unwrap()
                    .lines
                    .insert(k, [a, b]);
            }
        }
        for (k, (c, r)) in g.circles {
            groups
                .get_mut(&component(&c))
                .unwrap()
                .circles
                .insert(k, (c, r));
        }
        for (id, arc) in g.arcs {
            groups
                .get_mut(&component(&arc.center))
                .unwrap()
                .arcs
                .insert(id, arc);
        }
        let group_indices: BTreeMap<_, _> =
            groups.keys().enumerate().map(|(i, k)| (*k, i)).collect();
        let mut ports = vec![];
        for (head, rel) in owners.into_iter().zip(g.constraints) {
            let group = root(&parent, head);
            let constraints = &mut groups.get_mut(&group).unwrap().constraints;
            ports.push((group_indices[&group], constraints.len()));
            constraints.push(rel);
        }
        let components: Vec<_> = groups.into_values().collect();
        let mut points = BTreeMap::new();
        let mut dimensions = BTreeMap::new();
        for (i, geometry) in components.iter().enumerate() {
            for k in geometry.points.keys() {
                points.insert(k.clone(), i);
            }
            for (j, rel) in geometry.constraints.iter().enumerate() {
                if let Some(id) = &rel.0 {
                    if id.trim().is_empty() {
                        return Err(Failure::plain("empty_id"));
                    }
                    dimensions.insert(id.clone(), (i, j));
                }
            }
        }
        Ok(Self {
            components,
            points,
            dimensions,
            ports,
        })
    }
}

pub(crate) fn profile_islands(g: Geometry) -> Result<Vec<Geometry>, Failure> {
    Ok(Partition::new(g)?.components)
}

impl Session {
    pub fn new(g: Geometry) -> Result<Self, Failure> {
        let partition = Partition::new(g)?;
        Ok(Self {
            graph: None,
            islands: partition
                .components
                .into_iter()
                .map(Island::new)
                .collect::<Result<_, _>>()?,
            points: partition.points,
            dimensions: partition.dimensions,
            ports: partition.ports,
        })
    }
    pub fn edit(&mut self, id: &str, value: Value) -> Result<(), Failure> {
        let &(i, j) = self
            .dimensions
            .get(id)
            .ok_or_else(|| Failure::at("unknown_constraint", id))?;
        let bound = self.islands[i].constraints[j].edited(&value)?;
        self.set_port(i, j, bound);
        Ok(())
    }
    pub(crate) fn set_targets(&mut self, values: Vec<Value>) -> Result<(), Failure> {
        assert_eq!(values.len(), self.ports.len());
        // Validate the entire incoming revision before replacing any target.
        let bound = self
            .ports
            .iter()
            .zip(values)
            .map(|(&(i, j), v)| self.islands[i].constraints[j].edited(&v).map(|c| (i, j, c)))
            .collect::<Result<Vec<_>, _>>()?;
        for (i, j, c) in bound {
            self.set_port(i, j, c);
        }
        Ok(())
    }
    fn set_port(&mut self, i: usize, j: usize, value: Bound) {
        let node = &mut self.islands[i];
        if node.constraints[j].replace(value) {
            node.version += 1;
        }
    }
    pub fn solve(&mut self) -> Result<Snapshot, Failure> {
        self.update(None)
    }
    pub fn drag(&mut self, id: &str, target: [f64; 2]) -> Result<Snapshot, Failure> {
        if !target.iter().all(|v| v.is_finite()) {
            return Err(Failure::at("invalid", id));
        }
        let &i = self
            .points
            .get(id)
            .ok_or_else(|| Failure::at("unknown_point", id))?;
        if self.islands[i].accepted.is_none() {
            self.solve()?;
        }
        self.update(Some((i, self.islands[i].layout.points[id], target)))
    }
    fn update(&mut self, drag: Option<(usize, usize, [f64; 2])>) -> Result<Snapshot, Failure> {
        // The partition is immutable for a session. Dimension writes advance only
        // their reader's version. Drag advances it only after the entire wave succeeds.
        let id = |i: usize| format!("island/{i}");
        let cursor = |i| {
            drag.filter(|(which, _, _)| *which == i)
                .map(|(_, j, xy)| (j, xy))
        };
        let rules = self
            .islands
            .iter()
            .enumerate()
            .map(|(i, node)| Rule {
                id: id(i),
                reads: vec![],
                outputs: vec![Solved],
                key: (i, node.version + u64::from(cursor(i).is_some())),
            })
            .collect();
        let graph = Graph::new(rules).map_err(|_| Failure::plain("invalid_graph"))?;
        let mut executed = vec![];
        let mut failure = None;
        // A standalone session runs within its caller's slot. The parallel part
        // evaluator dispatches the same island primitive on the shared worker pool.
        let next = graph
            .run(
                Mode::Fine,
                self.graph.as_ref(),
                || Ok(()),
                |jobs| {
                    jobs.iter()
                        .map(|job| {
                            let i = job.rule.key.0;
                            let node = &self.islands[i];
                            let value = node.candidate(cursor(i)).map_err(|err| {
                                failure = Some(err);
                                String::from("sketch.failed")
                            })?;
                            executed.push(node.layout.points.keys().cloned().collect());
                            Ok(vec![Arc::new(value)])
                        })
                        .collect()
                },
            )
            .map_err(|_| failure.unwrap_or_else(|| Failure::plain("invalid_solution")))?;
        for (i, node) in self.islands.iter_mut().enumerate() {
            node.accepted = Some(
                next.get(&id(i), &Solved)
                    .expect("complete graph snapshot")
                    .clone(),
            );
            node.version += u64::from(cursor(i).is_some());
        }
        self.graph = Some(next);
        let mut snapshot = Snapshot {
            positions_mm: BTreeMap::new(),
            radii_mm: BTreeMap::new(),
            rank: 0,
            dof: 0,
            redundant_rows: 0,
            executed_islands: executed,
            max_residual: 0.,
        };
        for node in &self.islands {
            let s = node.accepted.as_ref().unwrap();
            let a = &s.answer;
            snapshot.rank += a.rank;
            snapshot.dof += a.values.len() - a.rank;
            snapshot.redundant_rows += s.rows - a.rank;
            snapshot.max_residual = snapshot.max_residual.max(a.residual);
            snapshot.positions_mm.extend(node.positions(s));
            for (k, i) in node.layout.radii() {
                snapshot.radii_mm.insert(k.clone(), a.values[i]);
            }
        }
        Ok(snapshot)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn anonymous_diagnoses_do_not_alias_named_constraints_or_arcs() {
        let g = serde_json::from_value(json!({"points":{"A":[0,0]},"constraints":[
        [null,"position_x",["A"],0],["#0","position_x",["A"],1]]}))
        .unwrap();
        let Err(f) = Session::new(g).unwrap().solve() else {
            panic!("conflict")
        };
        assert_eq!(f.ids, ["##0", "#0"]);
        let g = serde_json::from_value(json!({"points":{"A":[0,0],"B":[1,0],"C":[0,1]},
            "arcs":{"r":{"center":"A","start":"B","end":"C"}},
            "constraints":[["r","position_x",["A"],0]]}))
        .unwrap();
        assert!(matches!(
            Session::new(g),
            Err(Failure {
                code: "duplicate_constraint",
                ..
            })
        ));
    }
    #[test]
    fn failing_second_island_keeps_both_accepted_solutions() {
        let geometry = serde_json::from_value(json!({
            "points":{"A":[0,0],"X":[20,0]},
            "constraints":[["left","position_x",["A"],0],["right","position_x",["X"],20],
                           ["also_right","position_x",["X"],20]]
        }))
        .unwrap();
        let mut session = Session::new(geometry).unwrap();
        session.solve().unwrap();
        session.edit("left", json!(5)).unwrap();
        session.edit("right", json!(21)).unwrap();
        let Err(failure) = session.solve() else {
            panic!("conflict published")
        };
        assert_eq!(failure.code, "inconsistent");
        assert_eq!(failure.ids, ["also_right", "right"]);
        for (node, expected) in session.islands.iter().zip([0., 20.]) {
            assert_eq!(node.accepted.as_ref().unwrap().answer.values[0], expected);
        }
        session.edit("also_right", json!(21)).unwrap();
        let recovered = session.solve().unwrap();
        assert_eq!(recovered.positions_mm["A"], [5., 0.]);
        assert_eq!(recovered.positions_mm["X"], [21., 0.]);
        assert!(session.solve().unwrap().executed_islands.is_empty());
    }
    #[test]
    fn successive_drags_keep_the_accepted_lower_side() {
        let geometry = serde_json::from_value(json!({
            "points":{"A":[0,0],"B":[10,0],"P":[2,-3]},
            "lines":{"axis":["A","B"]},"circles":{"circle":["P",3]},
            "constraints":[["a","fix",["A"]],["b","fix",["B"]],["r","radius",["circle"],3],
                           ["t","tangent",["circle","axis"]]]
        }))
        .unwrap();
        let mut session = Session::new(geometry).unwrap();
        for cursor in [[6., 8.], [-3., 2.], [5., -12.]] {
            let result = session.drag("P", cursor).unwrap();
            assert!((result.positions_mm["P"][0] - cursor[0]).abs() < 1e-7);
            assert!((result.positions_mm["P"][1] + 3.).abs() < 1e-7);
        }
    }
}
