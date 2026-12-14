//! Row-wise sparse elimination with scaled column pivots. A pivot stores just
//! `delta[column] = rhs - tail * delta`. Earlier pivots do not occur in its tail.
use super::{Failure, Row, axpy, dot};
use std::collections::BTreeMap;

const RANK_TOL: f64 = 1e-10;

struct Pivot {
    column: usize,
    rhs: f64,
    tail: Vec<(usize, f64)>,
}

pub(super) struct Frame {
    pivots: Vec<Pivot>,
    pub error: f64,
}

impl Frame {
    pub fn new(rows: &[&Row], x: &[f64]) -> Result<Self, Failure> {
        let mut frame = Self {
            pivots: Vec::with_capacity(rows.len().min(x.len())),
            error: 0.,
        };
        let mut owner = vec![usize::MAX; x.len()];
        for row in rows {
            let (r, terms) = row
                .eq
                .row(x)
                .ok_or_else(|| Failure::at("undefined_direction", &row.id))?;
            frame.error = frame.error.max(r.abs());
            // Coalesce shared endpoints before scaling a row or testing its rank.
            let mut active = BTreeMap::<usize, f64>::new();
            let original = terms.iter().map(|(_, a)| a.abs()).fold(0., f64::max);
            for (j, value) in terms {
                *active.entry(j).or_default() += value;
            }
            if !r.is_finite() || active.values().any(|a| !a.is_finite()) {
                return Err(Failure::at("non_finite", &row.id));
            }
            let scale = active.values().map(|a| a.abs()).fold(0., f64::max);
            if scale <= RANK_TOL * original {
                continue;
            }
            for a in active.values_mut() {
                *a /= scale;
            }
            let mut rhs = -r / scale;
            // Process only intersecting pivots. An eliminated column cannot
            // reappear, since all further tails have larger pivot numbers.
            loop {
                let k = active.keys().map(|&j| owner[j]).min().unwrap_or(usize::MAX);
                let Some(prior) = frame.pivots.get(k) else {
                    break;
                };
                let factor = active.remove(&prior.column).unwrap();
                if factor != 0. {
                    rhs -= factor * prior.rhs;
                    for &(j, a) in &prior.tail {
                        *active.entry(j).or_default() -= factor * a;
                    }
                }
            }
            // Max magnitude in the reduced row; stable variable order breaks ties.
            let Some((&column, &pivot)) = active
                .iter()
                .rev()
                .max_by(|a, b| a.1.abs().total_cmp(&b.1.abs()))
            else {
                continue;
            };
            if !rhs.is_finite() || !pivot.is_finite() {
                return Err(Failure::at("non_finite", &row.id));
            }
            if pivot.abs() <= RANK_TOL {
                continue;
            }
            active.remove(&column);
            let tail = active
                .into_iter()
                .filter(|&(_, a)| a != 0.)
                .map(|(j, a)| (j, a / pivot))
                .collect();
            owner[column] = frame.rank();
            frame.pivots.push(Pivot {
                column,
                rhs: rhs / pivot,
                tail,
            });
        }
        Ok(frame)
    }
    pub fn rank(&self) -> usize {
        self.pivots.len()
    }

    // Sufficient certificate that the linear equations fix a variable. A
    // dependency on a free coordinate is never treated as proof of fixation.
    pub fn fixed(&self, n: usize) -> Vec<bool> {
        let mut fixed = vec![false; n];
        for p in self.pivots.iter().rev() {
            fixed[p.column] = p.tail.iter().all(|&(j, _)| fixed[j]);
        }
        fixed
    }

    /// Set dependent coordinates from free ones. For a homogeneous system
    /// this is multiplication by an implicit null-space basis N.
    fn expand(&self, v: &mut [f64], homogeneous: bool) {
        for p in self.pivots.iter().rev() {
            let offset = if homogeneous { 0. } else { p.rhs };
            v[p.column] = p.tail.iter().fold(offset, |a, &(j, k)| a - k * v[j]);
        }
    }

    /// Multiply by Nᵀ. Use the same free-coordinate slots as expand.
    fn reduce(&self, v: &mut [f64]) {
        for p in &self.pivots {
            let value = v[p.column];
            for &(j, a) in &p.tail {
                v[j] -= a * value;
            }
            v[p.column] = 0.;
        }
    }

    /// Orthogonal projection N (NᵀN)⁻¹ Nᵀ v by conjugate gradients. N contains
    /// identity rows on free coordinates, so the reduced problem is SPD.
    /// No dense normal matrix or column-per-degree-of-freedom storage.
    pub fn project(&self, v: &mut [f64]) -> Result<(), Failure> {
        if self.rank() == v.len() {
            v.fill(0.);
            return Ok(());
        }
        if self.rank() == 0 {
            return Ok(());
        }
        let mut residual = v.to_vec();
        self.reduce(&mut residual);
        v.fill(0.);
        let mut rr = dot(&residual, &residual);
        if rr == 0. {
            return Ok(());
        }
        let threshold = rr * 1e-24;
        let mut direction = residual.clone();
        let mut product = vec![0.; v.len()];
        for _ in 0..(2 * (v.len() - self.rank()) + 2).min(256) {
            product.copy_from_slice(&direction);
            self.expand(&mut product, true);
            let denominator = dot(&product, &product);
            if denominator <= 0. || !denominator.is_finite() {
                break;
            }
            self.reduce(&mut product);
            let alpha = rr / denominator;
            axpy(v, alpha, &direction);
            axpy(&mut residual, -alpha, &product);
            let next = dot(&residual, &residual);
            if next <= threshold {
                self.expand(v, true);
                return Ok(());
            }
            for (d, r) in direction.iter_mut().zip(&residual) {
                *d = r + (next / rr) * *d;
            }
            rr = next;
        }
        Err(Failure::plain("not_converged"))
    }

    /// Remove the free motion of a particular solution to preserve the
    /// minimum-change convention for underconstrained edits.
    pub fn step(&self, n: usize) -> Result<Vec<f64>, Failure> {
        let mut step = vec![0.; n];
        self.expand(&mut step, false);
        if self.rank() < n {
            let mut motion = step.clone();
            self.project(&mut motion)?;
            axpy(&mut step, -1., &motion);
        }
        Ok(step)
    }
}
