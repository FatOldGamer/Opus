#![forbid(unsafe_code)]
//! Solve the axial distance, alignment and fixed-point equations used by profile sweeps.
use opus_core::{Dimension, Expression, Quantity, resolve};
use serde::Deserialize;
use serde_json::Value;
use std::collections::{BTreeMap, VecDeque};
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
struct Constraint {
    kind: String,
    refs: Vec<String>,
    value: Value,
}
#[derive(Deserialize)]
pub struct Sketch {
    points: Vec<Point>,
    lines: Vec<Line>,
    constraints: Vec<Constraint>,
    circles: Vec<Value>,
}

#[derive(Default)]
struct Axis {
    links: Vec<Vec<(usize, f64)>>,
    fixed: Vec<(usize, f64)>,
}
impl Axis {
    fn link(&mut self, a: usize, b: usize, d: f64) {
        self.links[a].push((b, d));
        self.links[b].push((a, -d));
    }
    fn solve(&self, seed: &[f64]) -> Result<Vec<f64>, Box<dyn Error>> {
        let mut coords = vec![None; seed.len()];
        // Visiting fixed nodes first pins each connected component to its datum.
        for (root, origin) in self
            .fixed
            .iter()
            .copied()
            .chain(seed.iter().copied().enumerate())
        {
            if coords[root].is_some() {
                continue;
            }
            coords[root] = Some(origin);
            let mut queue = VecDeque::from([(root, origin)]);
            while let Some((i, x)) = queue.pop_front() {
                for &(j, d) in &self.links[i] {
                    let y = x + d;
                    if let Some(old) = coords[j] {
                        if (old - y).abs() > 1e-8 {
                            return Err("sketch.conflict".into());
                        }
                    } else {
                        coords[j] = Some(y);
                        queue.push_back((j, y));
                    }
                }
            }
        }
        let answer: Vec<_> = coords.into_iter().map(Option::unwrap).collect();
        if self
            .fixed
            .iter()
            .any(|&(i, x)| (answer[i] - x).abs() > 1e-8)
        {
            return Err("sketch.conflict".into());
        }
        Ok(answer)
    }
}

impl Sketch {
    pub fn profile(
        &self,
        order: &[String],
        values: &BTreeMap<String, Quantity>,
    ) -> Result<Vec<[f64; 2]>, Box<dyn Error>> {
        if !self.circles.is_empty() {
            return Err("sketch.unsupported_profile".into());
        }
        let ids: BTreeMap<_, _> = self
            .points
            .iter()
            .enumerate()
            .map(|(i, p)| (p.id.as_str(), i))
            .collect();
        let lines: BTreeMap<_, _> = self.lines.iter().map(|l| (l.id.as_str(), l)).collect();
        if ids.len() != self.points.len() || lines.len() != self.lines.len() {
            return Err("sketch.duplicate_id".into());
        }
        let index = |id: &str| ids.get(id).copied().ok_or("sketch.unknown_point");
        let mut axes: [Axis; 2] = std::array::from_fn(|_| Axis {
            links: vec![vec![]; ids.len()],
            ..Axis::default()
        });
        for c in &self.constraints {
            match (c.kind.as_str(), c.refs.as_slice()) {
                ("fix", [p]) => {
                    let xy: [Expression; 2] = serde_json::from_value(c.value.clone())?;
                    for (axis, value) in axes.iter_mut().zip(xy) {
                        axis.fixed
                            .push((index(p)?, resolve(&value, values, Dimension::Length)?));
                    }
                }
                (kind @ ("horizontal" | "vertical"), [l]) => {
                    let line = lines.get(l.as_str()).ok_or("sketch.unknown_line")?;
                    axes[usize::from(kind == "horizontal")].link(
                        index(&line.start)?,
                        index(&line.end)?,
                        0.,
                    );
                }
                (kind @ ("distance_x" | "distance_y"), [a, b]) => {
                    let expr = serde_json::from_value(c.value.clone())?;
                    axes[usize::from(kind == "distance_y")].link(
                        index(a)?,
                        index(b)?,
                        resolve(&expr, values, Dimension::Length)?,
                    );
                }
                _ => return Err("sketch.unsupported_profile_constraint".into()),
            }
        }
        let x = axes[0].solve(&self.points.iter().map(|p| p.x).collect::<Vec<_>>())?;
        let y = axes[1].solve(&self.points.iter().map(|p| p.y).collect::<Vec<_>>())?;
        order
            .iter()
            .map(|name| {
                let i = index(name)?;
                Ok([x[i], y[i]])
            })
            .collect()
    }
}
