#![forbid(unsafe_code)]
//! Parametric sketch solving for edited sketches and feature profiles.
mod constraints;
mod equations;
mod numeric;
pub mod solver;
#[cfg(test)]
mod typed_tests;
use opus_core::{Dimension, Expression, Quantity, resolve};
use serde::Deserialize;
use serde_json::{Value, json};
use solver::{CircularArc, Geometry, Relation, Session};
use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;
use std::sync::Arc;

#[derive(Deserialize)]
struct Point {
    id: String,
    x: f64,
    y: f64,
}
#[derive(Deserialize)]
struct Line {
    id: String,
    start: String,
    end: String,
}
#[derive(Deserialize)]
struct Circle {
    id: String,
    center: String,
    radius: f64,
}
#[derive(Deserialize)]
struct ArcInput {
    id: String,
    #[serde(flatten)]
    shape: CircularArc,
}
#[derive(Deserialize)]
struct ConstraintInput {
    id: Option<String>,
    kind: String,
    refs: Vec<String>,
    #[serde(default)]
    value: Value,
}
#[derive(Deserialize)]
pub struct Sketch {
    points: Vec<Point>,
    lines: Vec<Line>,
    constraints: Vec<ConstraintInput>,
    circles: Vec<Circle>,
    #[serde(default)]
    arcs: Vec<ArcInput>,
    #[serde(skip)]
    session: std::sync::Mutex<Option<Session>>,
}

/// Immutable, independently solvable profile input. Dimensions are still expressions.
#[derive(Clone, Debug, PartialEq)]
pub struct SketchIsland(Arc<Geometry>);

fn target(
    kind: &str,
    value: &Value,
    values: &BTreeMap<String, Quantity>,
) -> Result<Value, Box<dyn Error>> {
    let dim = if kind == "angle" {
        Dimension::Angle
    } else {
        Dimension::Length
    };
    let eval = |v: &Value| -> Result<Value, Box<dyn Error>> {
        let expr: Expression = serde_json::from_value(v.clone())?;
        Ok(json!(resolve(&expr, values, dim)?))
    };
    match value {
        Value::Null => Ok(Value::Null),
        Value::Array(items) => Ok(Value::Array(
            items.iter().map(eval).collect::<Result<_, _>>()?,
        )),
        v => eval(v),
    }
}

impl SketchIsland {
    /// Resolve just this component's targets from the graph revision being evaluated.
    pub fn solve(
        &self,
        values: &BTreeMap<String, Quantity>,
    ) -> Result<BTreeMap<String, [f64; 2]>, Box<dyn Error>> {
        let mut geometry = (*self.0).clone();
        for Relation(_, kind, _, value) in &mut geometry.constraints {
            *value = target(kind, value, values)?;
        }
        Ok(solver::solve_profile_island(geometry)?)
    }
}

impl Sketch {
    /// Partition in ascending order of the smallest point ID in each component.
    /// The interactive session and its accepted drag state are untouched.
    pub fn islands(&self) -> Result<Vec<SketchIsland>, Box<dyn Error>> {
        let targets = self.constraints.iter().map(|c| c.value.clone()).collect();
        Ok(solver::profile_islands(self.geometry(targets)?)?
            .into_iter()
            .map(|geometry| SketchIsland(Arc::new(geometry)))
            .collect())
    }

    pub fn profile(
        &self,
        order: &[String],
        values: &BTreeMap<String, Quantity>,
    ) -> Result<Vec<[f64; 2]>, Box<dyn Error>> {
        let mut cache = self
            .session
            .lock()
            .map_err(|_| "sketch.session_unavailable")?;
        self.profile_in(order, values, &mut cache)
    }
    pub fn fresh_profile(
        &self,
        order: &[String],
        values: &BTreeMap<String, Quantity>,
    ) -> Result<Vec<[f64; 2]>, Box<dyn Error>> {
        self.profile_in(order, values, &mut None)
    }
    fn geometry(&self, targets: Vec<Value>) -> Result<Geometry, Box<dyn Error>> {
        let mut geometry = Geometry::default();
        for p in &self.points {
            if geometry.points.insert(p.id.clone(), [p.x, p.y]).is_some() {
                return Err("sketch.duplicate_id".into());
            }
        }
        for l in &self.lines {
            if geometry
                .lines
                .insert(l.id.clone(), [l.start.clone(), l.end.clone()])
                .is_some()
            {
                return Err("sketch.duplicate_id".into());
            }
        }
        for c in &self.circles {
            if geometry
                .circles
                .insert(c.id.clone(), (c.center.clone(), c.radius))
                .is_some()
            {
                return Err("sketch.duplicate_id".into());
            }
        }
        for arc in &self.arcs {
            if geometry
                .arcs
                .insert(arc.id.clone(), arc.shape.clone())
                .is_some()
            {
                return Err("sketch.duplicate_id".into());
            }
        }
        for (c, target) in self.constraints.iter().zip(targets) {
            geometry.constraints.push(Relation(
                c.id.clone(),
                c.kind.clone(),
                c.refs.clone(),
                target,
            ));
        }
        Ok(geometry)
    }
    fn profile_in(
        &self,
        order: &[String],
        values: &BTreeMap<String, Quantity>,
        session: &mut Option<Session>,
    ) -> Result<Vec<[f64; 2]>, Box<dyn Error>> {
        if order.iter().any(|id| id.trim().is_empty()) {
            return Err("sketch.empty_id".into());
        }
        if order.iter().collect::<BTreeSet<_>>().len() != order.len() {
            return Err("sketch.duplicate_id".into());
        }
        let mut targets = Vec::with_capacity(self.constraints.len());
        for c in &self.constraints {
            targets.push(target(&c.kind, &c.value, values)?);
        }
        let solver = match session {
            Some(s) => {
                s.set_targets(targets)?;
                s
            }
            None => session.insert(Session::new(self.geometry(targets)?)?),
        };
        let solved = solver.solve()?;
        order
            .iter()
            .map(|name| {
                solved
                    .positions_mm
                    .get(name)
                    .copied()
                    .ok_or_else(|| "sketch.unknown_point".into())
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn profile_islands_resolve_only_their_own_dimensions_at_execution() {
        fn graph_input<T: Clone + Send + Sync + PartialEq>() {}
        graph_input::<SketchIsland>();
        let sketch: Sketch = serde_json::from_value(json!({
            "points": [
                {"id":"D", "x":20, "y":1}, {"id":"C", "x":20, "y":0},
                {"id":"B", "x":1, "y":0}, {"id":"A", "x":0, "y":0}
            ],
            "lines": [
                {"id":"right", "start":"C", "end":"D"},
                {"id":"left", "start":"A", "end":"B"}
            ],
            "circles": [],
            "constraints": [
                {"kind":"fix", "refs":["C"], "value":[20,0]},
                {"kind":"fix", "refs":["A"], "value":null},
                {"kind":"vertical", "refs":["right"], "value":null},
                {"kind":"horizontal", "refs":["left"], "value":null},
                {"kind":"distance_y", "refs":["C","D"], "value":"height"},
                {"kind":"distance_x", "refs":["A","B"], "value":"width"}
            ]
        }))
        .unwrap();
        let islands = sketch.islands().unwrap();
        assert_eq!(islands.len(), 2);
        let mm = |value| Quantity {
            value,
            unit: Dimension::Length,
        };
        let mut values = BTreeMap::from([("width".to_owned(), mm(8.))]);
        let left = islands[0].solve(&values).unwrap();
        assert_eq!(left.len(), 2);
        assert!((left["B"][0] - 8.).abs() < 1e-8);
        assert!(islands[1].solve(&values).is_err());
        values.insert("height".to_owned(), mm(6.));
        let right = islands[1].solve(&values).unwrap();
        assert_eq!(right.len(), 2);
        assert!((right["D"][1] - 6.).abs() < 1e-8);
        let order = ["A", "B", "C", "D"].map(str::to_owned);
        assert_eq!(
            sketch.fresh_profile(&order, &values).unwrap(),
            [left["A"], left["B"], right["C"], right["D"]]
        );
        values.insert("height".to_owned(), mm(9.));
        assert!((islands[1].solve(&values).unwrap()["D"][1] - 9.).abs() < 1e-8);
        assert_eq!(islands[0].solve(&values).unwrap(), left);
        assert_eq!(islands, sketch.islands().unwrap());
    }
}
