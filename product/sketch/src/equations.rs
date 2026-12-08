//! Scalar residuals and analytic Jacobians in island-local coordinates.
use crate::solver::{Failure, Geometry, Relation};
use std::collections::BTreeMap;

pub(crate) struct Layout {
    pub points: BTreeMap<String, usize>,
    pub circles: BTreeMap<String, usize>,
    pub initial: Vec<f64>,
}
impl Layout {
    pub fn new(g: &Geometry) -> Self {
        let mut initial = vec![];
        let points = g
            .points
            .iter()
            .map(|(id, xy)| {
                let i = initial.len();
                initial.extend(xy);
                (id.clone(), i)
            })
            .collect();
        let circles = g
            .circles
            .iter()
            .map(|(id, (_, r))| {
                let i = initial.len();
                initial.push(*r);
                (id.clone(), i)
            })
            .collect();
        Self {
            points,
            circles,
            initial,
        }
    }
}
type Segment = [usize; 2];
pub(crate) enum Equation {
    Linear(Vec<(usize, f64)>, f64),
    Distance(Segment, f64),
    EqualLength(Segment, Segment),
    Angle(Segment, Segment, f64),
    Tangent(Segment, usize, usize, f64),
}
fn delta(x: &[f64], [a, b]: Segment) -> [f64; 2] {
    [x[b] - x[a], x[b + 1] - x[a + 1]]
}
fn along(grad: &mut [f64], [a, b]: Segment, dx: f64, dy: f64) {
    grad[a] -= dx;
    grad[a + 1] -= dy;
    grad[b] += dx;
    grad[b + 1] += dy;
}
fn length_grad(x: &[f64], seg: Segment, grad: &mut [f64], sign: f64) -> Option<f64> {
    let [a, b] = delta(x, seg);
    let n = a.hypot(b);
    if n <= 1e-12 {
        return None;
    }
    along(grad, seg, sign * a / n, sign * b / n);
    Some(n)
}
impl Equation {
    pub fn row(&self, x: &[f64]) -> Option<(f64, Vec<f64>)> {
        let mut grad = vec![0.; x.len()];
        let r = match *self {
            Self::Linear(ref terms, target) => {
                let mut v = -target;
                for &(i, k) in terms {
                    v += k * x[i];
                    grad[i] += k;
                }
                v
            }
            Self::Distance(s, t) => length_grad(x, s, &mut grad, 1.)? - t,
            Self::EqualLength(a, b) => {
                length_grad(x, a, &mut grad, 1.)? - length_grad(x, b, &mut grad, -1.)?
            }
            Self::Angle(a, b, target) => {
                let [ax, ay] = delta(x, a);
                let [bx, by] = delta(x, b);
                let aa = ax * ax + ay * ay;
                let bb = bx * bx + by * by;
                if aa <= 1e-24 || bb <= 1e-24 {
                    return None;
                }
                along(&mut grad, a, ay / aa, -ax / aa);
                along(&mut grad, b, -by / bb, bx / bb);
                let v = (ax * by - ay * bx).atan2(ax * bx + ay * by) - target;
                v.sin().atan2(v.cos())
            }
            Self::Tangent(s, c, r, side) => {
                let [dx, dy] = delta(x, s);
                let n = dx.hypot(dy);
                if n <= 1e-12 {
                    return None;
                }
                let (nx, ny) = (-dy / n, dx / n);
                let [qx, qy] = delta(x, [s[0], c]);
                let height = nx * qx + ny * qy;
                along(
                    &mut grad,
                    s,
                    (qy - height * ny) / n,
                    (-qx + height * nx) / n,
                );
                along(&mut grad, [s[0], c], nx, ny);
                grad[r] -= side;
                height - side * x[r]
            }
        };
        r.is_finite().then_some((r, grad))
    }
}
pub(crate) struct Row {
    pub id: String,
    pub eq: Equation,
}
pub(crate) fn compile(g: &Geometry, l: &Layout, accepted: &[f64]) -> Result<Vec<Row>, Failure> {
    let mut rows = vec![];
    for (n, Relation(name, kind, refs, value)) in g.constraints.iter().enumerate() {
        let id = name.clone().unwrap_or_else(|| format!("#{n}"));
        let invalid = || Failure::at("invalid", &id);
        let point = |k: &String| l.points.get(k).copied().ok_or_else(invalid);
        let line = |k: &String| -> Result<Segment, Failure> {
            let [a, b] = g.lines.get(k).ok_or_else(invalid)?;
            Ok([point(a)?, point(b)?])
        };
        let radius = |k: &String| l.circles.get(k).copied().ok_or_else(invalid);
        let number = || value.as_f64().filter(|v| v.is_finite()).ok_or_else(invalid);
        let mut add = |eq| rows.push(Row { id: id.clone(), eq });
        let diff = |a, b, target| Equation::Linear(vec![(b, 1.), (a, -1.)], target);
        match (kind.as_str(), refs.as_slice()) {
            ("fix", [p]) => {
                let i = point(p)?;
                let xy = if value.is_null() {
                    [l.initial[i], l.initial[i + 1]]
                } else {
                    serde_json::from_value(value.clone()).map_err(|_| invalid())?
                };
                for (j, v) in xy.into_iter().enumerate() {
                    add(Equation::Linear(vec![(i + j, 1.)], v));
                }
            }
            ("position_x" | "position_y", [p]) => add(Equation::Linear(
                vec![(point(p)? + usize::from(kind == "position_y"), 1.)],
                number()?,
            )),
            ("radius", [c]) => {
                let v = number()?;
                if v <= 0. {
                    return Err(invalid());
                }
                add(Equation::Linear(vec![(radius(c)?, 1.)], v))
            }
            ("horizontal" | "vertical", [s]) => {
                let [a, b] = line(s)?;
                let j = usize::from(kind == "horizontal");
                add(diff(a + j, b + j, 0.))
            }
            ("distance_x" | "distance_y", [a, b]) => {
                let j = usize::from(kind == "distance_y");
                add(diff(point(a)? + j, point(b)? + j, number()?))
            }
            ("distance" | "coincident", [_, _]) | ("length", [_]) => {
                let [a, b] = if kind == "length" {
                    line(&refs[0])?
                } else {
                    [point(&refs[0])?, point(&refs[1])?]
                };
                let d = if kind == "coincident" { 0. } else { number()? };
                if d < 0. {
                    return Err(invalid());
                }
                if d == 0. {
                    add(diff(a, b, 0.));
                    add(diff(a + 1, b + 1, 0.))
                } else {
                    add(Equation::Distance([a, b], d))
                }
            }
            ("equal", [a, b]) if l.circles.contains_key(a) => add(diff(radius(a)?, radius(b)?, 0.)),
            ("equal", [a, b]) => add(Equation::EqualLength(line(a)?, line(b)?)),
            ("angle", [a, b]) => add(Equation::Angle(line(a)?, line(b)?, number()?.to_radians())),
            ("tangent", [a, b]) => {
                let (s, c) = if g.lines.contains_key(a) {
                    (line(a)?, b)
                } else {
                    (line(b)?, a)
                };
                let center = point(&g.circles.get(c).ok_or_else(invalid)?.0)?;
                let [dx, dy] = delta(accepted, s);
                let [qx, qy] = delta(accepted, [s[0], center]);
                let side = if dx * qy - dy * qx < 0. { -1. } else { 1. };
                add(Equation::Tangent(s, center, radius(c)?, side))
            }
            _ => return Err(invalid()),
        }
    }
    // Diagnose the constraint before entering Newton iteration.
    for row in &rows {
        if row.eq.row(accepted).is_none() {
            return Err(Failure::at("undefined_direction", &row.id));
        }
    }
    Ok(rows)
}
