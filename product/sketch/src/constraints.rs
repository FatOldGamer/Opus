//! Resolve external names, arities and targets once, at the edge of a session.
//! The numerical path only sees typed island-local operands.
use crate::equations::{Equation, Period, Row, delta};
use crate::solver::{Failure, Geometry, Relation};
use serde_json::Value;
use std::collections::BTreeMap;
use std::f64::consts::{FRAC_PI_2, TAU};

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) struct Point(pub usize);
pub(crate) type Segment = [Point; 2];

#[derive(Clone, Copy, Debug, PartialEq)]
struct Sweep {
    start: Point,
    end: Point,
    clockwise: bool,
}

#[derive(Clone, Copy, Debug, PartialEq)]
struct Round {
    center: Point,
    radius: usize,
    sweep: Option<Sweep>,
}

impl Round {
    fn contains(self, x: &[f64], radial: [f64; 2]) -> bool {
        let Some(s) = self.sweep else { return true };
        let [a, b] = delta(x, [self.center, s.start]);
        let orient = if s.clockwise { -1. } else { 1. };
        let angle = |[u, v]: [f64; 2]| {
            (orient * (a * v - b * u))
                .atan2(a * u + b * v)
                .rem_euclid(TAU)
        };
        let end = angle(delta(x, [self.center, s.end]));
        let pick = angle(radial);
        // Include both ends even if roundoff wrapped a start point through 2π.
        pick <= end + 1e-10 || TAU - pick <= 1e-10
    }
}

pub(crate) struct Layout {
    pub points: BTreeMap<String, usize>,
    rounds: BTreeMap<String, Round>,
    pub initial: Vec<f64>,
}

impl Layout {
    /// Point and center references have been checked during partitioning.
    pub fn new(g: &Geometry) -> Result<Self, Failure> {
        let mut initial = vec![];
        let mut points = BTreeMap::new();
        for (id, xy) in &g.points {
            points.insert(id.clone(), initial.len());
            initial.extend(xy);
        }
        let mut rounds = BTreeMap::new();
        for (id, (center, radius)) in &g.circles {
            rounds.insert(
                id.clone(),
                Round {
                    center: Point(points[center]),
                    radius: initial.len(),
                    sweep: None,
                },
            );
            initial.push(*radius);
        }
        for (id, arc) in &g.arcs {
            let center = Point(points[&arc.center]);
            let start = Point(points[&arc.start]);
            let end = Point(points[&arc.end]);
            let distance = |pair| {
                let [a, b] = delta(&initial, pair);
                a.hypot(b)
            };
            let radius = distance([center, start]);
            if radius <= 1e-12
                || distance([center, end]) <= 1e-12
                || distance([start, end]) <= 1e-12
            {
                return Err(Failure::at("degenerate_arc", id));
            }
            rounds.insert(
                id.clone(),
                Round {
                    center,
                    radius: initial.len(),
                    sweep: Some(Sweep {
                        start,
                        end,
                        clockwise: arc.clockwise,
                    }),
                },
            );
            initial.push(radius);
        }
        Ok(Self {
            points,
            rounds,
            initial,
        })
    }
    pub fn radii(&self) -> impl Iterator<Item = (&String, usize)> {
        self.rounds.iter().map(|(id, r)| (id, r.radius))
    }

    pub fn compile(&self, constraints: &[Bound], accepted: &[f64]) -> Vec<Row> {
        let mut rows = Vec::with_capacity(constraints.len());
        for (id, r) in &self.rounds {
            if let Some(s) = r.sweep {
                for p in [s.start, s.end] {
                    rows.push(Row {
                        id: id.clone(),
                        eq: Equation::Radial([r.center, p], r.radius),
                    });
                }
            }
        }
        for bound in constraints {
            bound.constraint.rows(&self.initial, accepted, |eq| {
                rows.push(Row {
                    id: bound.id.clone(),
                    eq,
                })
            });
        }
        rows
    }

    pub fn validate(&self, constraints: &[Bound], x: &[f64]) -> Result<(), Failure> {
        for (id, r) in &self.rounds {
            if x[r.radius] <= 0. {
                return Err(Failure::at("invalid_radius", id));
            }
            if let Some(s) = r.sweep {
                let [a, b] = delta(x, [s.start, s.end]);
                if a.hypot(b) <= 1e-10 {
                    return Err(Failure::at("degenerate_arc", id));
                }
            }
        }
        for bound in constraints {
            let (r, radial) = match bound.constraint {
                Constraint::OnRound(p, r) if r.sweep.is_some() => (r, delta(x, [r.center, p])),
                Constraint::Tangent(s, r) if r.sweep.is_some() => {
                    let [a, b] = delta(x, s);
                    let [u, v] = delta(x, [r.center, s[0]]);
                    let k = (a * u + b * v) / (a * a + b * b);
                    (r, [u - k * a, v - k * b])
                }
                _ => continue,
            };
            if !r.contains(x, radial) {
                return Err(Failure::at("outside_arc", &bound.id));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Axis {
    X,
    Y,
}
impl Axis {
    fn index(self, Point(i): Point) -> usize {
        i + usize::from(self == Self::Y)
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Constraint {
    Fix(Point, Option<[f64; 2]>),
    Position(Axis, Point, f64),
    DistanceAlong(Axis, Segment, f64),
    Distance(Segment, f64),
    Coincident(Segment),
    Horizontal(Segment),
    Vertical(Segment),
    Radius(Round, f64),
    EqualRadii(Round, Round),
    EqualLengths(Segment, Segment),
    Angle(Segment, Segment, f64),
    Tangent(Segment, Round),
    Parallel(Segment, Segment),
    Perpendicular(Segment, Segment),
    Collinear(Segment, Segment),
    Midpoint(Point, Segment),
    OnLine(Point, Segment),
    OnRound(Point, Round),
    Symmetric(Segment, Segment),
}

pub(crate) struct Bound {
    id: String,
    constraint: Constraint,
}
impl Bound {
    pub fn bind(g: &Geometry, l: &Layout) -> Result<Vec<Self>, Failure> {
        g.constraints
            .iter()
            .enumerate()
            .map(|(n, Relation(name, kind, refs, value))| {
                let id = name.clone().unwrap_or_else(|| format!("#{n}"));
                let invalid = || Failure::at("invalid", &id);
                let point = |k: &String| l.points.get(k).copied().map(Point).ok_or_else(invalid);
                let line = |k: &String| -> Result<Segment, Failure> {
                    let [a, b] = g.lines.get(k).ok_or_else(invalid)?;
                    Ok([point(a)?, point(b)?])
                };
                let round = |k: &String| l.rounds.get(k).copied().ok_or_else(invalid);
                use Constraint::*;
                let constraint = match (kind.as_str(), refs.as_slice()) {
                    ("fix", [p]) => Fix(point(p)?, None),
                    ("position_x", [p]) => Position(Axis::X, point(p)?, 0.),
                    ("position_y", [p]) => Position(Axis::Y, point(p)?, 0.),
                    ("distance_x", [p, q]) => DistanceAlong(Axis::X, [point(p)?, point(q)?], 0.),
                    ("distance_y", [p, q]) => DistanceAlong(Axis::Y, [point(p)?, point(q)?], 0.),
                    ("distance", [p, q]) => Distance([point(p)?, point(q)?], 0.),
                    ("length", [s]) => Distance(line(s)?, 0.),
                    ("coincident", [p, q]) => Coincident([point(p)?, point(q)?]),
                    ("horizontal", [s]) => Horizontal(line(s)?),
                    ("vertical", [s]) => Vertical(line(s)?),
                    ("radius", [r]) => Radius(round(r)?, 0.),
                    ("equal", [a, b]) if l.rounds.contains_key(a) => {
                        EqualRadii(round(a)?, round(b)?)
                    }
                    ("equal", [a, b]) => EqualLengths(line(a)?, line(b)?),
                    ("angle", [a, b]) => Angle(line(a)?, line(b)?, 0.),
                    ("tangent", [a, b]) if g.lines.contains_key(a) => Tangent(line(a)?, round(b)?),
                    ("tangent", [a, b]) => Tangent(line(b)?, round(a)?),
                    ("parallel", [a, b]) => Parallel(line(a)?, line(b)?),
                    ("perpendicular", [a, b]) => Perpendicular(line(a)?, line(b)?),
                    ("collinear", [a, b]) => Collinear(line(a)?, line(b)?),
                    ("midpoint", [p, s]) => Midpoint(point(p)?, line(s)?),
                    ("point_on_line", [p, s]) => OnLine(point(p)?, line(s)?),
                    ("point_on_circle", [p, c]) if g.circles.contains_key(c) => {
                        OnRound(point(p)?, round(c)?)
                    }
                    ("point_on_arc", [p, c]) if g.arcs.contains_key(c) => {
                        OnRound(point(p)?, round(c)?)
                    }
                    ("symmetric", [p, q, s]) => Symmetric([point(p)?, point(q)?], line(s)?),
                    _ => return Err(invalid()),
                };
                Self { id, constraint }.edited(value)
            })
            .collect()
    }
    pub fn edited(&self, value: &Value) -> Result<Self, Failure> {
        let mut constraint = self.constraint;
        let invalid = || Failure::at("invalid", &self.id);
        let number = || value.as_f64().filter(|v| v.is_finite()).ok_or_else(invalid);
        use Constraint::*;
        match &mut constraint {
            Fix(_, xy) => *xy = serde_json::from_value(value.clone()).map_err(|_| invalid())?,
            Position(_, _, v) | DistanceAlong(_, _, v) => *v = number()?,
            Distance(_, v) => {
                *v = number()?;
                if *v < 0. {
                    return Err(invalid());
                }
            }
            Radius(_, v) => {
                *v = number()?;
                if *v <= 0. {
                    return Err(invalid());
                }
            }
            Angle(_, _, v) => *v = number()?.to_radians(),
            _ if !value.is_null() => return Err(invalid()),
            _ => {}
        }
        Ok(Self {
            id: self.id.clone(),
            constraint,
        })
    }
    pub fn replace(&mut self, other: Self) -> bool {
        let changed = self.constraint != other.constraint;
        self.constraint = other.constraint;
        changed
    }
}

impl Constraint {
    fn rows(self, initial: &[f64], accepted: &[f64], mut add: impl FnMut(Equation)) {
        use Constraint::*;
        let diff = |a, b, target| Equation::Linear(vec![(b, 1.), (a, -1.)], target);
        match self {
            Fix(Point(i), xy) => {
                let [x, y] = xy.unwrap_or([initial[i], initial[i + 1]]);
                add(Equation::Linear(vec![(i, 1.)], x));
                add(Equation::Linear(vec![(i + 1, 1.)], y));
            }
            Position(axis, p, t) => add(Equation::Linear(vec![(axis.index(p), 1.)], t)),
            DistanceAlong(axis, [p, q], t) => add(diff(axis.index(p), axis.index(q), t)),
            Horizontal([Point(a), Point(b)]) => add(diff(a + 1, b + 1, 0.)),
            Vertical([Point(a), Point(b)]) => add(diff(a, b, 0.)),
            Coincident([Point(a), Point(b)]) | Distance([Point(a), Point(b)], 0.) => {
                add(diff(a, b, 0.));
                add(diff(a + 1, b + 1, 0.));
            }
            Distance(s, t) => add(Equation::Distance(s, t)),
            Radius(r, t) => add(Equation::Linear(vec![(r.radius, 1.)], t)),
            EqualRadii(a, b) => add(diff(a.radius, b.radius, 0.)),
            EqualLengths(a, b) => add(Equation::EqualLength(a, b)),
            Angle(a, b, t) => add(Equation::Angle(a, b, t, Period::Directed)),
            Tangent(s, r) => {
                // Keep the side of the last accepted geometry throughout Newton iteration.
                let [dx, dy] = delta(accepted, s);
                let [qx, qy] = delta(accepted, [s[0], r.center]);
                let side = if dx * qy - dy * qx < 0. { -1. } else { 1. };
                add(Equation::Tangent(s, r.center, r.radius, side));
            }
            Parallel(a, b) => add(Equation::Angle(a, b, 0., Period::Unoriented)),
            Perpendicular(a, b) => add(Equation::Angle(a, b, FRAC_PI_2, Period::Unoriented)),
            Collinear(a, b) => {
                add(Equation::Angle(a, b, 0., Period::Unoriented));
                add(Equation::OnLine(a, b[0]));
            }
            Midpoint(Point(p), [Point(a), Point(b)]) => {
                for j in 0..2 {
                    add(Equation::Linear(
                        vec![(p + j, 1.), (a + j, -0.5), (b + j, -0.5)],
                        0.,
                    ));
                }
            }
            OnLine(p, s) => add(Equation::OnLine(s, p)),
            OnRound(p, r) => add(Equation::Radial([r.center, p], r.radius)),
            Symmetric(pair, s) => {
                add(Equation::MirrorCenter(s, pair));
                add(Equation::MirrorNormal(s, pair));
            }
        }
    }
}
