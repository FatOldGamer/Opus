#![forbid(unsafe_code)]
//! A single-predecessor task chain for sequential body operations.
//! Only a matching input key and the same immutable upstream result permit reuse.
use std::rc::Rc;
pub mod chain;
pub mod ports;

struct Node<K, V> {
    key: K,
    output: Rc<V>,
}

pub struct Snapshot<K, V> {
    nodes: Vec<Node<K, V>>,
    pub recomputed: Vec<usize>,
    pub reused: Vec<usize>,
}

impl<K: PartialEq, V> Snapshot<K, V> {
    pub fn evaluate<E>(
        keys: Vec<K>,
        previous: Option<&Self>,
        mut compute: impl FnMut(Option<&V>, &K) -> Result<V, E>,
    ) -> Result<Self, E> {
        let mut result = Self {
            nodes: vec![],
            recomputed: vec![],
            reused: vec![],
        };
        for (i, key) in keys.into_iter().enumerate() {
            let parent = result.nodes.last().map(|n| &n.output);
            let cached = previous.and_then(|old| {
                let node = old.nodes.get(i)?;
                let same_parent = i == 0 || Rc::ptr_eq(parent?, &old.nodes[i - 1].output);
                (same_parent && node.key == key).then_some(&node.output)
            });
            let output = if let Some(value) = cached {
                result.reused.push(i);
                Rc::clone(value)
            } else {
                result.recomputed.push(i);
                Rc::new(compute(parent.map(Rc::as_ref), &key)?)
            };
            result.nodes.push(Node { key, output });
        }
        Ok(result)
    }
    pub fn output(&self) -> Option<&V> {
        self.nodes.last().map(|n| n.output.as_ref())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn edits_reuse_only_nodes_with_the_same_parent_and_ports() {
        fn sum(parent: Option<&i32>, key: &i32) -> Result<i32, ()> {
            if *key < 0 {
                return Err(());
            }
            Ok(parent.copied().unwrap_or_default() + key)
        }
        let base = Snapshot::evaluate(vec![1, 2, 3], None, sum).unwrap();
        let edit = Snapshot::evaluate(vec![1, 4, 3], Some(&base), sum).unwrap();
        assert_eq!(edit.reused, [0]);
        assert_eq!(edit.recomputed, [1, 2]);
        assert_eq!(edit.output(), Some(&8));
        assert!(Snapshot::evaluate(vec![1, -2, 3], Some(&base), sum).is_err());
        assert_eq!(base.output(), Some(&6));
    }
}
