//! Cached feature chain keyed by stable node identity. Suppression can remove a node.
use std::collections::BTreeMap;
use std::rc::Rc;

struct Node<K, V> {
    key: K,
    parent: Option<Rc<V>>,
    value: Rc<V>,
}
pub struct Chain<K, V> {
    nodes: BTreeMap<String, Node<K, V>>,
    order: Vec<String>,
    pub recomputed: Vec<usize>,
    pub reused: Vec<usize>,
    pub decisions: Vec<(String, bool)>,
}
impl<K: PartialEq, V> Chain<K, V> {
    pub fn run<E>(
        steps: Vec<(String, K)>,
        old: Option<&Self>,
        mut compute: impl FnMut(&str, &K, Option<&V>) -> Result<V, E>,
        mut equivalent: impl FnMut(&V, &V) -> Result<bool, E>,
        mut checkpoint: impl FnMut() -> Result<(), E>,
    ) -> Result<Self, E> {
        let mut result = Self {
            nodes: BTreeMap::new(),
            order: vec![],
            recomputed: vec![],
            reused: vec![],
            decisions: vec![],
        };
        let mut parent = None;
        for (i, (id, key)) in steps.into_iter().enumerate() {
            checkpoint()?;
            let prior = old.and_then(|s| s.nodes.get(&id));
            let hit = prior.filter(|n| {
                n.key == key
                    && match (&parent, &n.parent) {
                        (None, None) => true,
                        (Some(a), Some(b)) => Rc::ptr_eq(a, b),
                        _ => false,
                    }
            });
            let value = if let Some(n) = hit {
                result.reused.push(i);
                Rc::clone(&n.value)
            } else {
                result.recomputed.push(i);
                let candidate = Rc::new(compute(&id, &key, parent.as_deref())?);
                if let Some(n) = prior {
                    let equal = equivalent(&candidate, &n.value)?;
                    result.decisions.push((id.clone(), equal));
                    if equal {
                        Rc::clone(&n.value)
                    } else {
                        candidate
                    }
                } else {
                    candidate
                }
            };
            result.order.push(id.clone());
            result.nodes.insert(
                id,
                Node {
                    key,
                    parent,
                    value: Rc::clone(&value),
                },
            );
            parent = Some(value);
        }
        checkpoint()?;
        Ok(result)
    }
    pub fn stage(&self, id: &str) -> Option<&V> {
        self.nodes.get(id).map(|n| n.value.as_ref())
    }
    pub fn output(&self) -> Option<&V> {
        self.order.last().and_then(|id| self.stage(id))
    }
    pub fn order(&self) -> &[String] {
        &self.order
    }
}
