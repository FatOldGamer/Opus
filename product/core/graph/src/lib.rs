#![forbid(unsafe_code)]
//! A node declares every input and output. Only complete levels become visible
//! to their successors. Failed evaluations never mutate the accepted snapshot.
#[cfg(feature = "dispatch")]
use opus_scheduler::Pool;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

pub type Result<T> = std::result::Result<T, String>;
pub type Outputs<V> = Vec<Arc<V>>;

/// A port identifies a field and its permitted value type in the domain.
pub trait Port<V>: Ord + Clone + Send + Sync + 'static {
    fn accepts(&self, value: &V) -> bool;
}

#[derive(PartialEq)]
pub struct Rule<K, P> {
    pub id: String,
    pub reads: Vec<(String, P)>,
    pub outputs: Vec<P>,
    pub key: K,
}

pub struct Job<K, P, V> {
    pub rule: Arc<Rule<K, P>>,
    pub inputs: Outputs<V>,
    pub prior: Outputs<V>,
}

struct Entry<K, P, V> {
    job: Job<K, P, V>,
    values: Outputs<V>,
}

pub struct Snapshot<K, P, V> {
    entries: BTreeMap<String, Entry<K, P, V>>,
    pub executed: Vec<String>,
}

impl<K, P: PartialEq, V: PartialEq> Snapshot<K, P, V> {
    pub fn get(&self, id: &str, port: &P) -> Option<&Arc<V>> {
        let entry = self.entries.get(id)?;
        let i = entry.job.rule.outputs.iter().position(|p| p == port)?;
        entry.values.get(i)
    }
    pub fn same_outputs(&self, other: &Self) -> bool {
        self.entries.len() == other.entries.len()
            && self.entries.iter().all(|(id, entry)| {
                other.entries.get(id).is_some_and(|rhs| {
                    entry.job.rule.outputs == rhs.job.rule.outputs && entry.values == rhs.values
                })
            })
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Mode {
    Full,
    Coarse,
    Fine,
    Reverse,
}

pub struct Graph<K, P> {
    levels: Vec<Vec<Arc<Rule<K, P>>>>,
}

impl<K: PartialEq + Send + Sync + 'static, P: Ord + Clone + Send + Sync + 'static> Graph<K, P> {
    /// Input order is the deterministic tie breaker, including after a parallel wave.
    /// Predecessors must already be declared, which also excludes cycles.
    pub fn new(nodes: Vec<Rule<K, P>>) -> Result<Self> {
        let mut levels: Vec<Vec<Arc<Rule<K, P>>>> = vec![];
        let mut known = BTreeMap::<String, (usize, BTreeSet<P>)>::new();
        for node in nodes {
            let mut depth = 0;
            for (id, p) in &node.reads {
                let (d, ports) = known.get(id).ok_or("graph.missing_predecessor")?;
                if !ports.contains(p) {
                    return Err("graph.missing_port".into());
                }
                depth = depth.max(d + 1);
            }
            let ports: BTreeSet<_> = node.outputs.iter().cloned().collect();
            if ports.len() != node.outputs.len() || ports.is_empty() {
                return Err("graph.invalid_outputs".into());
            }
            if known.insert(node.id.clone(), (depth, ports)).is_some() {
                return Err("graph.duplicate_node".into());
            }
            if levels.len() == depth {
                levels.push(vec![]);
            }
            levels[depth].push(Arc::new(node));
        }
        Ok(Self { levels })
    }

    pub fn run<V: PartialEq + Send + Sync + 'static>(
        &self,
        mode: Mode,
        old: Option<&Snapshot<K, P, V>>,
        mut checkpoint: impl FnMut() -> Result<()>,
        mut execute: impl FnMut(Vec<Job<K, P, V>>) -> Result<Vec<Outputs<V>>>,
    ) -> Result<Snapshot<K, P, V>>
    where
        P: Port<V>,
    {
        // Full execution is an independent control, even if a caller supplied history.
        let old = if mode == Mode::Full { None } else { old };
        let mut result = Snapshot {
            entries: BTreeMap::new(),
            executed: vec![],
        };
        let mut touched = BTreeSet::new();
        for level in &self.levels {
            checkpoint()?;
            let mut jobs = Vec::new();
            for rule in level {
                let inputs = rule
                    .reads
                    .iter()
                    .map(|(id, p)| result.get(id, p).cloned().ok_or("graph.missing_value"))
                    .collect::<std::result::Result<_, _>>()?;
                let prior = old.and_then(|s| s.entries.get(&rule.id));
                let job = Job {
                    rule: rule.clone(),
                    inputs,
                    prior: prior.map_or_else(Vec::new, |e| e.values.clone()),
                };
                let hit = prior.filter(|entry| {
                    if entry.job.rule != job.rule {
                        return false;
                    }
                    if mode == Mode::Coarse {
                        return !rule.reads.is_empty()
                            && !rule.reads.iter().any(|(id, _)| touched.contains(id));
                    }
                    entry
                        .job
                        .inputs
                        .iter()
                        .zip(&job.inputs)
                        .all(|(a, b)| Arc::ptr_eq(a, b))
                });
                if let Some(entry) = hit {
                    result.entries.insert(
                        rule.id.clone(),
                        Entry {
                            job: Job {
                                prior: vec![],
                                ..job
                            },
                            values: entry.values.clone(),
                        },
                    );
                } else {
                    jobs.push(job);
                }
            }
            if jobs.is_empty() {
                continue;
            }
            if mode == Mode::Reverse {
                jobs.reverse();
            }
            let pending: Vec<_> = jobs
                .iter()
                .map(|j| Job {
                    rule: j.rule.clone(),
                    inputs: j.inputs.clone(),
                    prior: vec![],
                })
                .collect();
            let replies = execute(jobs)?;
            if pending.len() != replies.len() {
                return Err("graph.incomplete_level".into());
            }
            for (job, mut values) in pending.into_iter().zip(replies) {
                let rule = &job.rule;
                if values.len() != rule.outputs.len() {
                    return Err("graph.arity".into());
                }
                for (port, value) in rule.outputs.iter().zip(&mut values) {
                    if !port.accepts(value) {
                        return Err("graph.port_type".into());
                    }
                    if let Some(prev) = old.and_then(|s| s.get(&rule.id, port))
                        && (*prev == *value)
                    {
                        *value = prev.clone();
                    }
                }
                result.executed.push(rule.id.clone());
                touched.insert(rule.id.clone());
                result
                    .entries
                    .insert(rule.id.clone(), Entry { job, values });
            }
        }
        checkpoint()?;
        Ok(result)
    }
}

/// One closure per active lane. Jobs are distributed deterministically and
/// joined before returning. Reply order never depends on completion order.
#[cfg(feature = "dispatch")]
pub fn dispatch<
    S: Default + 'static,
    K: Send + Sync + 'static,
    P: Send + Sync + 'static,
    V: Send + Sync + 'static,
>(
    pool: &Pool<S>,
    jobs: Vec<Job<K, P, V>>,
    compute: impl Fn(usize, &mut S, &Job<K, P, V>) -> Result<Outputs<V>> + Send + Sync + 'static,
) -> Result<Vec<Outputs<V>>> {
    let width = pool.workers().min(jobs.len());
    dispatch_on(pool, jobs, move |i, _| i % width, compute)
}

#[cfg(feature = "dispatch")]
pub fn dispatch_on<
    S: Default + 'static,
    K: Send + Sync + 'static,
    P: Send + Sync + 'static,
    V: Send + Sync + 'static,
>(
    pool: &Pool<S>,
    jobs: Vec<Job<K, P, V>>,
    lane_of: impl Fn(usize, &Job<K, P, V>) -> usize,
    compute: impl Fn(usize, &mut S, &Job<K, P, V>) -> Result<Outputs<V>> + Send + Sync + 'static,
) -> Result<Vec<Outputs<V>>> {
    if jobs.is_empty() {
        return Ok(vec![]);
    }
    let n = jobs.len();
    let mut groups = Vec::new();
    for (i, job) in jobs.into_iter().enumerate() {
        let lane = lane_of(i, &job);
        if lane >= pool.workers() {
            return Err("graph.bad_lane".into());
        }
        if groups.len() <= lane {
            groups.resize_with(lane + 1, Vec::new);
        }
        groups[lane].push((i, job));
    }
    let active = groups
        .iter()
        .enumerate()
        .filter_map(|(i, jobs)| (!jobs.is_empty()).then_some(i))
        .collect::<Vec<_>>();
    let lanes = pool
        .run_on(&active, move |lane, state| {
            groups[lane]
                .iter()
                .map(|(i, j)| (*i, compute(lane, state, j)))
                .collect::<Vec<_>>()
        })
        .map_err(|e| e.to_string())?;
    let mut out: Vec<_> = lanes.into_iter().flatten().collect();
    out.sort_unstable_by_key(|r| r.0);
    if out.len() != n {
        return Err("graph.incomplete_dispatch".into());
    }
    out.into_iter().map(|(_, r)| r).collect()
}
