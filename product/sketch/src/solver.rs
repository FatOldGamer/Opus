//! An island owns its equations and last accepted solution. A dimension edit invalidates
//! only its reader. Candidate solutions become visible together once every island succeeds.
use crate::equations::{Layout, compile};
use crate::numeric;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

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
#[derive(Clone, Debug, Deserialize, PartialEq)]
pub struct Relation(
    pub Option<String>,
    pub String,
    pub Vec<String>,
    #[serde(default)] pub Value,
);
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
pub struct Geometry {
    pub points: BTreeMap<String, [f64; 2]>,
    #[serde(default)]
    pub lines: BTreeMap<String, [String; 2]>,
    #[serde(default)]
    pub circles: BTreeMap<String, (String, f64)>,
    pub constraints: Vec<Relation>,
}
struct Island {
    geometry: Geometry,
    layout: Layout,
    dirty: bool,
    accepted: Option<Solution>,
}
struct Solution {
    answer: numeric::Answer,
    rows: usize,
}
impl Island {
    fn new(geometry: Geometry) -> Self {
        Self {
            layout: Layout::new(&geometry),
            geometry,
            dirty: true,
            accepted: None,
        }
    }

    fn candidate(&self, cursor: Option<(usize, [f64; 2])>) -> Result<Solution, Failure> {
        let seed = self
            .accepted
            .as_ref()
            .map_or(self.layout.initial.as_slice(), |s| &s.answer.values);
        let rows = compile(&self.geometry, &self.layout, seed)?;
        let answer = numeric::solve(&rows, seed, cursor)?;
        if self
            .layout
            .circles
            .values()
            .any(|&r| answer.values[r] <= 0.)
        {
            return Err(Failure::plain("invalid_radius"));
        }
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
    let node = Island::new(geometry);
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
pub struct Session {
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

impl Partition {
    fn new(g: Geometry) -> Result<Self, Failure> {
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
            for &i in tail {
                let a = root(&parent, head);
                let b = root(&parent, i);
                parent[a.max(b)] = a.min(b);
            }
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
        let mut ids = BTreeSet::new();
        for (i, geometry) in components.iter().enumerate() {
            for k in geometry.points.keys() {
                points.insert(k.clone(), i);
            }
            for (j, rel) in geometry.constraints.iter().enumerate() {
                if let Some(id) = &rel.0 {
                    if !ids.insert(id.clone()) {
                        return Err(Failure::at("duplicate_constraint", id));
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
            islands: partition.components.into_iter().map(Island::new).collect(),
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
        self.set_port(i, j, value);
        Ok(())
    }
    pub(crate) fn set_targets(&mut self, values: Vec<Value>) {
        assert_eq!(values.len(), self.ports.len());
        for (slot, value) in values.into_iter().enumerate() {
            let (i, j) = self.ports[slot];
            self.set_port(i, j, value);
        }
    }
    fn set_port(&mut self, i: usize, j: usize, value: Value) {
        let node = &mut self.islands[i];
        let port = &mut node.geometry.constraints[j].3;
        if *port != value {
            *port = value;
            node.dirty = true
        }
    }
    pub fn solve(&mut self) -> Result<Snapshot, Failure> {
        self.update(None)
    }
    pub fn drag(&mut self, id: &str, target: [f64; 2]) -> Result<Snapshot, Failure> {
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
        let mut candidates = vec![];
        let mut executed = vec![];
        for (i, node) in self.islands.iter().enumerate() {
            let cursor = drag
                .filter(|(which, _, _)| *which == i)
                .map(|(_, j, xy)| (j, xy));
            if !node.dirty && cursor.is_none() {
                continue;
            }
            let solution = node.candidate(cursor)?;
            executed.push(node.layout.points.keys().cloned().collect());
            candidates.push((i, solution));
        }
        for (i, s) in candidates {
            self.islands[i].accepted = Some(s);
            self.islands[i].dirty = false
        }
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
            for (k, &i) in &node.layout.circles {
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
