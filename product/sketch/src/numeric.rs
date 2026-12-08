//! Newton projection on independent Jacobian rows. The same row basis gives numerical rank
//! and the null-space direction for a constrained pointer move.
use crate::equations::{Equation, Row};
use crate::solver::Failure;
use std::collections::BTreeSet;

const FEASIBLE: f64 = 1e-11;
type Rows<'a> = Vec<&'a Row>;
fn dot(a: &[f64], b: &[f64]) -> f64 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}
fn axpy(x: &mut [f64], a: f64, y: &[f64]) {
    for (v, w) in x.iter_mut().zip(y) {
        *v += a * w;
    }
}
struct Frame {
    basis: Vec<Vec<f64>>,
    step: Vec<f64>,
    error: f64,
}
impl Frame {
    fn new(rows: &[&Row], x: &[f64]) -> Result<Self, Failure> {
        let mut frame = Self {
            basis: vec![],
            step: vec![0.; x.len()],
            error: 0.,
        };
        for row in rows {
            let (r, mut normal) = row
                .eq
                .row(x)
                .ok_or_else(|| Failure::at("undefined_direction", &row.id))?;
            frame.error = frame.error.max(r.abs());
            let norm = dot(&normal, &normal).sqrt();
            let rhs = -r - dot(&normal, &frame.step);
            frame.project(&mut normal);
            let len = dot(&normal, &normal).sqrt();
            if len > 1e-10 * norm.max(1.) {
                for v in &mut normal {
                    *v /= len
                }
                axpy(&mut frame.step, rhs / len, &normal);
                frame.basis.push(normal)
            }
        }
        Ok(frame)
    }
    fn project(&self, v: &mut [f64]) {
        for _ in 0..2 {
            for b in &self.basis {
                axpy(v, -dot(v, b), b)
            }
        }
    }
}
fn feasible(rows: &[&Row], seed: &[f64]) -> Result<Option<(Vec<f64>, Frame)>, Failure> {
    let mut x = seed.to_vec();
    let mut frame = Frame::new(rows, &x)?;
    for _ in 0..80 {
        if frame.error <= FEASIBLE {
            return Ok(Some((x, frame)));
        }
        let mut scale = 1.;
        let mut next = None;
        for _ in 0..18 {
            let mut candidate = x.clone();
            axpy(&mut candidate, scale, &frame.step);
            if let Ok(trial) = Frame::new(rows, &candidate)
                && trial.error < frame.error
            {
                next = Some((candidate, trial));
                break;
            }
            scale *= 0.5;
        }
        let Some((point, f)) = next else {
            return Ok(None);
        };
        x = point;
        frame = f;
    }
    Ok(None)
}
pub(crate) struct Answer {
    pub values: Vec<f64>,
    pub rank: usize,
    pub residual: f64,
}
pub(crate) fn solve(
    rows: &[Row],
    seed: &[f64],
    pointer: Option<(usize, [f64; 2])>,
) -> Result<Answer, Failure> {
    let all: Rows = rows.iter().collect();
    let Some((mut x, mut frame)) = feasible(&all, seed)? else {
        if rows.iter().any(|r| !matches!(r.eq, Equation::Linear(..))) {
            return Err(Failure::plain("not_converged"));
        }
        // Irreducible conflict by constraint ID, including constraints with multiple rows.
        let mut ids: BTreeSet<_> = rows.iter().map(|r| r.id.clone()).collect();
        for id in ids.clone() {
            let subset: Rows = all
                .iter()
                .copied()
                .filter(|r| ids.contains(&r.id) && r.id != id)
                .collect();
            if feasible(&subset, seed)?.is_none() {
                ids.remove(&id);
            }
        }
        return Err(Failure {
            code: "inconsistent",
            ids: ids.into_iter().collect(),
        });
    };
    if let Some((i, target)) = pointer {
        let error = |v: &[f64]| (target[0] - v[i]).hypot(target[1] - v[i + 1]);
        for _ in 0..150 {
            let mut d = vec![0.; x.len()];
            d[i] = target[0] - x[i];
            d[i + 1] = target[1] - x[i + 1];
            frame.project(&mut d);
            if dot(&d, &d).sqrt() < 1e-10 {
                // A pointer exactly across a circle has a zero projected gradient at
                // the farthest point too. Test real feasible motion before accepting it.
                let distance = error(&x);
                let mut escape = None;
                if distance > FEASIBLE {
                    for axis in [i, i + 1] {
                        let mut tangent = vec![0.; x.len()];
                        tangent[axis] = 1.;
                        frame.project(&mut tangent);
                        for sign in [1., -1.] {
                            let mut trial = x.clone();
                            axpy(&mut trial, sign * distance * 1e-3, &tangent);
                            if let Ok(Some((point, f))) = feasible(&all, &trial)
                                && error(&point) + FEASIBLE < distance
                            {
                                escape = Some((point, f));
                                break;
                            }
                        }
                        if escape.is_some() {
                            break;
                        }
                    }
                }
                if let Some((point, f)) = escape {
                    x = point;
                    frame = f;
                    continue;
                }
                break;
            }
            let prior = error(&x);
            let mut scale = 1.;
            let mut next = None;
            for _ in 0..24 {
                let mut trial = x.clone();
                axpy(&mut trial, scale, &d);
                if let Ok(Some((point, f))) = feasible(&all, &trial)
                    && error(&point) < prior
                {
                    next = Some((point, f));
                    break;
                }
                scale *= 0.5;
            }
            let Some((point, f)) = next else { break };
            x = point;
            frame = f;
        }
    }
    Ok(Answer {
        values: x,
        rank: frame.basis.len(),
        residual: frame.error,
    })
}
