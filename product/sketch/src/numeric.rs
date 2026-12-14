//! Sparse Newton projection and a tangent-space cursor update. The factors
//! give the rank and linear null space of the current island.
mod factor;
use crate::equations::{Equation, Row};
use crate::solver::Failure;
use factor::Frame;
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
fn feasible(rows: &[&Row], seed: &[f64]) -> Result<Option<(Vec<f64>, Frame)>, Failure> {
    let mut x = seed.to_vec();
    let mut frame = Frame::new(rows, &x)?;
    for _ in 0..80 {
        if frame.error <= FEASIBLE {
            return Ok(Some((x, frame)));
        }
        let step = frame.step(x.len())?;
        let mut scale = 1.;
        let mut next = None;
        for _ in 0..18 {
            let mut candidate = x.clone();
            axpy(&mut candidate, scale, &step);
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
// Only label geometric contradictions when the linear equations fix
// every coordinate read by the violated row. Failure of an arbitrary
// nonlinear iteration is not proof of inconsistency.
fn contradiction(rows: &[&Row], seed: &[f64]) -> Result<bool, Failure> {
    let linear: Rows = rows
        .iter()
        .copied()
        .filter(|r| matches!(r.eq, Equation::Linear(..)))
        .collect();
    let Some((x, frame)) = feasible(&linear, seed)? else {
        return Ok(true);
    };
    let fixed = frame.fixed(x.len());
    Ok(rows.iter().any(|row| {
        !matches!(row.eq, Equation::Linear(..))
            && row.eq.row(&x).is_some_and(|(r, terms)| {
                // Rows include structurally present zero partials as well.
                r.abs() > FEASIBLE && terms.iter().all(|&(i, _)| fixed[i])
            })
    }))
}

#[derive(PartialEq)]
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
    if seed.iter().any(|v| !v.is_finite())
        || pointer.is_some_and(|(_, p)| p.iter().any(|v| !v.is_finite()))
    {
        return Err(Failure::plain("non_finite"));
    }
    let all: Rows = rows.iter().collect();
    let Some((mut x, mut frame)) = feasible(&all, seed)? else {
        if !contradiction(&all, seed)? {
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
            if contradiction(&subset, seed)? {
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
        let mut previous: Option<(Vec<f64>, Vec<f64>)> = None;
        for _ in 0..150 {
            if error(&x) <= FEASIBLE || frame.rank() == x.len() {
                break;
            }
            let mut d = vec![0.; x.len()];
            d[i] = target[0] - x[i];
            d[i + 1] = target[1] - x[i + 1];
            frame.project(&mut d)?;
            if dot(&d, &d).sqrt() < 1e-10 {
                // A pointer exactly across a circle has a zero projected gradient at
                // the farthest point too. Test real feasible motion before accepting it.
                let distance = error(&x);
                let mut escape = None;
                if distance > FEASIBLE {
                    for axis in [i, i + 1] {
                        let mut tangent = vec![0.; x.len()];
                        tangent[axis] = 1.;
                        frame.project(&mut tangent)?;
                        if dot(&tangent, &tangent) < 1e-20 {
                            continue;
                        }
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
                    previous = None;
                    x = point;
                    frame = f;
                    continue;
                }
                break;
            }
            let prior = error(&x);
            // Minimize cursor distance along the projected direction in
            // the tangent model. For a rigidly translating island the
            // unscaled projection moves each point by only 1/n of the drag.
            let denom = d[i] * d[i] + d[i + 1] * d[i + 1];
            if denom == 0. {
                break;
            }
            let mut scale = (d[i] * (target[0] - x[i]) + d[i + 1] * (target[1] - x[i + 1])) / denom;
            // On a curved locus, the previous pair of feasible points gives
            // an estimate of actual curvature. Use the safeguarded inverse
            // secant slope (Barzilai-Borwein), still requiring descent below.
            if let Some((prior_x, mut prior_d)) = previous.take() {
                axpy(&mut prior_d, -1., &d);
                let curvature = dot(&prior_d, &prior_d);
                let slope: f64 = x
                    .iter()
                    .zip(prior_x)
                    .zip(prior_d)
                    .map(|((&a, b), c)| (a - b) * c)
                    .sum();
                if slope > 0. && curvature > 0. && scale > 0. {
                    scale = (slope / curvature).clamp(scale * 0.1, scale * 10.);
                }
            }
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
            previous = Some((x, d));
            x = point;
            frame = f;
        }
    }
    Ok(Answer {
        values: x,
        rank: frame.rank(),
        residual: frame.error,
    })
}

#[cfg(test)]
mod tests;
