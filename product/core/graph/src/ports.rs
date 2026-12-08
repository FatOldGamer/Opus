//! An acyclic graph of named output ports. Full and incremental execution share node functions.
use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;
type Result<T> = std::result::Result<T, Box<dyn Error>>;
pub type Values<T> = BTreeMap<(String, String), T>;
pub struct Rule<R> {
    pub id: String,
    pub reads: Vec<(String, String)>,
    pub rule: R,
}
pub struct Graph<R> {
    source: String,
    nodes: Vec<Rule<R>>,
    levels: Vec<usize>,
}
pub enum Mode {
    Full,
    Coarse,
    Fine,
    Reverse,
}
impl<R> Graph<R> {
    pub fn new(source: String, nodes: Vec<Rule<R>>) -> Result<Self> {
        let mut depth = BTreeMap::from([(source.clone(), 0)]);
        let mut levels = vec![];
        for n in &nodes {
            let mut level = 1;
            for (p, _) in &n.reads {
                level = level.max(1 + depth.get(p).ok_or("graph.missing_predecessor")?);
            }
            if depth.insert(n.id.clone(), level).is_some() {
                return Err("graph.duplicate_node".into());
            }
            levels.push(level);
        }
        Ok(Self {
            source,
            nodes,
            levels,
        })
    }
    pub fn run<T: Clone + PartialEq>(
        &self,
        mode: Mode,
        base: &Values<T>,
        source: BTreeMap<String, T>,
        compute: impl Fn(&R, &[T]) -> Result<BTreeMap<String, T>>,
    ) -> Result<(Values<T>, Vec<String>)> {
        let mut values = base.clone();
        let mut changed = BTreeSet::new();
        let mut executed = vec![self.source.clone()];
        let mut touched = BTreeSet::from([self.source.as_str()]);
        fn write<T: PartialEq>(
            node: &str,
            outputs: BTreeMap<String, T>,
            values: &mut Values<T>,
            changed: &mut BTreeSet<(String, String)>,
        ) {
            for (port, value) in outputs {
                let k = (node.to_owned(), port);
                if values.get(&k) != Some(&value) {
                    changed.insert(k.clone());
                }
                values.insert(k, value);
            }
        }
        write(&self.source, source, &mut values, &mut changed);
        let mut order: Vec<_> = (0..self.nodes.len()).collect();
        order.sort_by_key(|&i| {
            (
                self.levels[i],
                if matches!(mode, Mode::Reverse) {
                    usize::MAX - i
                } else {
                    i
                },
            )
        });
        for i in order {
            let n = &self.nodes[i];
            let run = match mode {
                Mode::Full => true,
                Mode::Coarse => n.reads.iter().any(|(p, _)| touched.contains(p.as_str())),
                Mode::Fine | Mode::Reverse => n.reads.iter().any(|p| changed.contains(p)),
            };
            if run {
                let args = n
                    .reads
                    .iter()
                    .map(|p| values.get(p).cloned().ok_or("graph.missing_port"))
                    .collect::<std::result::Result<Vec<_>, _>>()?;
                write(&n.id, compute(&n.rule, &args)?, &mut values, &mut changed);
                executed.push(n.id.clone());
                touched.insert(&n.id);
            }
        }
        Ok((values, executed))
    }
}
