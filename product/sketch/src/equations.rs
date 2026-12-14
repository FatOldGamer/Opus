//! Scalar residuals and analytic sparse Jacobian rows in island-local coordinates.
//! Shared endpoints can contribute more than once. The factorization sums their entries.
use crate::constraints::{Point, Segment};

pub(crate) type Gradient = Vec<(usize, f64)>;
pub(crate) struct Row {
    pub id: String,
    pub eq: Equation,
}

pub(crate) enum Equation {
    Linear(Gradient, f64),
    Distance(Segment, f64),
    Radial(Segment, usize),
    EqualLength(Segment, Segment),
    Angle(Segment, Segment, f64, Period),
    OnLine(Segment, Point),
    Tangent(Segment, Point, usize, f64),
    MirrorCenter(Segment, Segment),
    MirrorNormal(Segment, Segment),
}

pub(crate) enum Period {
    Directed,
    Unoriented,
}

pub(crate) fn delta(x: &[f64], [Point(a), Point(b)]: Segment) -> [f64; 2] {
    [x[b] - x[a], x[b + 1] - x[a + 1]]
}

fn along(grad: &mut Gradient, [Point(a), Point(b)]: Segment, dx: f64, dy: f64) {
    grad.extend([(a, -dx), (a + 1, -dy), (b, dx), (b + 1, dy)]);
}

fn length_grad(x: &[f64], seg: Segment, grad: &mut Gradient, sign: f64) -> Option<f64> {
    let [a, b] = delta(x, seg);
    let n = a.hypot(b);
    if n <= 1e-12 {
        return None;
    }
    along(grad, seg, sign * a / n, sign * b / n);
    Some(n)
}

/// Signed distance to an infinite directed line. Differentiate the normalized
/// direction too, so both a free line and a free point can move.
fn height(x: &[f64], s: Segment, p: Point, grad: &mut Gradient, scale: f64) -> Option<f64> {
    let [dx, dy] = delta(x, s);
    let n = dx.hypot(dy);
    if n <= 1e-12 {
        return None;
    }
    let (nx, ny) = (-dy / n, dx / n);
    let [qx, qy] = delta(x, [s[0], p]);
    let h = nx * qx + ny * qy;
    along(
        grad,
        s,
        scale * (qy - h * ny) / n,
        scale * (-qx + h * nx) / n,
    );
    along(grad, [s[0], p], scale * nx, scale * ny);
    Some(scale * h)
}

impl Equation {
    /// Include every coordinate read by this row, even when its derivative is
    /// zero at x. Conflict proofs must distinguish a locally flat free direction
    /// from a coordinate fixed by the linear constraints.
    pub fn row(&self, x: &[f64]) -> Option<(f64, Gradient)> {
        if let Self::Linear(terms, target) = self {
            let r = terms.iter().fold(-*target, |v, &(i, k)| v + k * x[i]);
            return r.is_finite().then(|| (r, terms.clone()));
        }
        let mut grad = Gradient::with_capacity(8);
        let r = match *self {
            Self::Linear(..) => unreachable!(),
            Self::Distance(s, t) => length_grad(x, s, &mut grad, 1.)? - t,
            Self::Radial(s, radius) => {
                grad.push((radius, -1.));
                length_grad(x, s, &mut grad, 1.)? - x[radius]
            }
            Self::EqualLength(a, b) => {
                length_grad(x, a, &mut grad, 1.)? - length_grad(x, b, &mut grad, -1.)?
            }
            Self::Angle(a, b, target, ref period) => {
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
                match period {
                    Period::Directed => v.sin().atan2(v.cos()),
                    Period::Unoriented => (2. * v).sin().atan2((2. * v).cos()) / 2.,
                }
            }
            Self::OnLine(s, p) => height(x, s, p, &mut grad, 1.)?,
            Self::Tangent(s, c, r, side) => {
                grad.push((r, -side));
                height(x, s, c, &mut grad, 1.)? - side * x[r]
            }
            Self::MirrorCenter(s, [p, q]) => {
                height(x, s, p, &mut grad, 0.5)? + height(x, s, q, &mut grad, 0.5)?
            }
            Self::MirrorNormal(s, pair) => {
                // A zero length pair is valid when the two points lie on the axis.
                let [dx, dy] = delta(x, s);
                let n = dx.hypot(dy);
                if n <= 1e-12 {
                    return None;
                }
                let (tx, ty) = (dx / n, dy / n);
                let [px, py] = delta(x, pair);
                let h = -ty * px + tx * py;
                along(&mut grad, s, -h * ty / n, h * tx / n);
                along(&mut grad, pair, tx, ty);
                tx * px + ty * py
            }
        };
        (r.is_finite() && grad.iter().all(|(_, v)| v.is_finite())).then_some((r, grad))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn analytic_sparse_partials_match_central_differences() {
        let s = [Point(0), Point(2)];
        let t = [Point(2), Point(4)];
        let p = Point(6);
        for equation in [
            Equation::Distance(s, 2.),
            Equation::Radial([s[0], p], 8),
            Equation::EqualLength(s, t),
            Equation::Angle(s, t, 0.3, Period::Directed),
            Equation::Angle(s, t, 0., Period::Unoriented),
            Equation::OnLine(s, p),
            Equation::Tangent(s, p, 8, -1.),
            Equation::MirrorCenter(s, [t[1], p]),
            Equation::MirrorNormal(s, [t[1], p]),
        ] {
            let x = [-3., 1., 2., 4., 5., -6., 1., 5., 3.];
            let (_, terms) = equation.row(&x).unwrap();
            for j in 0..x.len() {
                let analytic: f64 = terms.iter().filter(|(k, _)| *k == j).map(|(_, v)| v).sum();
                let residual = |offset| {
                    let mut trial = x;
                    trial[j] += offset;
                    equation.row(&trial).unwrap().0
                };
                let estimate = (residual(1e-5) - residual(-1e-5)) / 2e-5;
                assert!(
                    (analytic - estimate).abs() < 1e-8,
                    "{analytic} != {estimate} at {j}"
                );
            }
        }
    }
}
