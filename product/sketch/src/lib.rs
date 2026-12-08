#![forbid(unsafe_code)]
//! Parametric sketch solving for edited sketches and feature profiles.
mod equations;
mod numeric;
pub mod solver;
use opus_core::{Dimension, Expression, Quantity, resolve};
use serde::Deserialize;
use serde_json::{Value, json};
use solver::{Geometry, Relation, Session};
use std::collections::BTreeMap;
use std::error::Error;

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
struct Constraint {
    id: Option<String>,
    kind: String,
    refs: Vec<String>,
    value: Value,
}
#[derive(Deserialize)]
pub struct Sketch {
    points: Vec<Point>,
    lines: Vec<Line>,
    constraints: Vec<Constraint>,
    circles: Vec<Circle>,
    #[serde(skip)]
    session: std::sync::Mutex<Option<Session>>,
}

impl Sketch {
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
        let mut targets = Vec::with_capacity(self.constraints.len());
        for c in &self.constraints {
            let dim = if c.kind == "angle" {
                Dimension::Angle
            } else {
                Dimension::Length
            };
            let eval = |v: &Value| -> Result<Value, Box<dyn Error>> {
                let expr: Expression = serde_json::from_value(v.clone())?;
                Ok(json!(resolve(&expr, values, dim)?))
            };
            let target = match &c.value {
                Value::Null => Value::Null,
                Value::Array(items) => {
                    Value::Array(items.iter().map(eval).collect::<Result<_, _>>()?)
                }
                v => eval(v)?,
            };
            targets.push(target);
        }
        let solver = match session {
            Some(s) => {
                s.set_targets(targets);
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
