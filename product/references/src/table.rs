use super::{
    HistoryRecord, Member, NamedPort, NamedPorts, Primitive, Provenance, RefId, Role, Status,
    Witness,
};
use std::collections::{BTreeMap, BTreeSet};

/// Borrowed sweep facts. Row zero contains the two caps, the remaining rows
/// follow the input profile. A full revolution has no end face.
pub struct Sweep<'a> {
    pub operation: Primitive,
    pub profile: &'a [[f64; 2]],
    pub entities: &'a [String],
    pub ends: &'a [[Option<Member>; 2]],
    pub walls: &'a [Vec<Member>],
    pub tolerance: f64,
}

pub struct Change<'a> {
    pub deleted: bool,
    pub retained: Option<Member>,
    pub modified: &'a [Member],
    pub generated: &'a [Member],
}

/// Logical records are immutable between operations. Measurements are requested
/// only for evidence or inspection, never to choose among candidates.
#[derive(Clone, Debug, Default)]
pub struct Table(NamedPorts);

fn escaped(s: &str) -> String {
    s.replace('%', "%25").replace('→', "%E2%86%92")
}
fn merge(names: &mut NamedPorts, name: &str, origin: Provenance, indices: &[Member]) {
    let port = names.entry(name.to_owned()).or_insert_with(|| NamedPort {
        indices: vec![],
        witness: vec![],
        history: vec![],
        provenance: vec![],
        status: Status::Missing,
    });
    port.provenance.push(origin);
    port.indices.extend_from_slice(indices);
    port.status = port.classify();
}

impl Table {
    pub fn from_sweep(s: Sweep<'_>) -> Option<Self> {
        let n = s.profile.len();
        if n < 3 || s.ends.len() != n + 1 || s.walls.len() != n {
            return None;
        }
        let fallback;
        let ids = if s.entities.is_empty() {
            fallback = (0..n).map(|i| format!("#{i}")).collect::<Vec<_>>();
            &fallback[..]
        } else {
            s.entities
        };
        if ids.len() != n
            || ids.iter().any(String::is_empty)
            || ids.iter().collect::<BTreeSet<_>>().len() != n
        {
            return None;
        }
        let mut names = NamedPorts::new();
        let kind = s.operation;
        let origin = |role, entities| Provenance {
            feature: String::new(),
            operation: kind,
            role,
            entities,
        };
        // Cyclic changes to the first point do not change the cap's source.
        let first = ids.iter().enumerate().min_by_key(|(_, id)| *id)?.0;
        let loop_ids = ids
            .iter()
            .cycle()
            .skip(first)
            .take(n)
            .cloned()
            .collect::<Vec<_>>();
        let caps = match kind {
            Primitive::Extrude => ["bottom", "top"],
            Primitive::Revolve => ["start", "end"],
        };
        for (i, key) in caps.iter().enumerate() {
            merge(
                &mut names,
                key,
                origin([Role::CapBottom, Role::CapTop][i], loop_ids.clone()),
                s.ends[0][i].as_slice(),
            );
        }
        let low = s.profile.iter().map(|p| p[1]).fold(f64::INFINITY, f64::min);
        let high = s
            .profile
            .iter()
            .map(|p| p[1])
            .fold(f64::NEG_INFINITY, f64::max);
        for i in 0..n {
            let j = (i + 1) % n;
            let pair = vec![ids[i].clone(), ids[j].clone()];
            let suffix = format!("{}→{}", escaped(&ids[i]), escaped(&ids[j]));
            merge(
                &mut names,
                &format!("swept:{suffix}"),
                origin(Role::Swept, pair.clone()),
                &s.walls[i],
            );
            for (end, role) in [Role::Bottom, Role::Top].into_iter().enumerate() {
                let member = s.ends[i + 1][end].as_slice();
                let source = origin(role, pair.clone());
                merge(
                    &mut names,
                    &format!("{}:{suffix}", caps[end]),
                    source.clone(),
                    member,
                );
                if kind == Primitive::Extrude {
                    let at = |y: f64| {
                        [i, j]
                            .iter()
                            .all(|&index| (s.profile[index][1] - y).abs() <= s.tolerance)
                    };
                    if at(low) {
                        merge(
                            &mut names,
                            ["front_bottom", "front_top"][end],
                            source.clone(),
                            member,
                        );
                    }
                    if end == 1 && at(high) {
                        merge(&mut names, "rear_top", source, member);
                    }
                }
            }
        }
        if kind == Primitive::Extrude {
            names.insert("face".into(), names.get("top")?.clone());
            if let Some(edge) = names.get("front_bottom").cloned() {
                names.insert("edge".into(), edge);
            }
        }
        Some(Self(names))
    }

    pub fn set_source(&mut self, id: &str) {
        for name in self.0.values_mut() {
            for p in &mut name.provenance {
                p.feature = id.into();
            }
        }
    }

    /// Keep a relation per *input* candidate. A face generated by an edge is
    /// part of its history but must never become the new target of that edge.
    pub fn advance<'a>(
        &self,
        mut change: impl FnMut(usize) -> Option<Change<'a>>,
        mut is_kind: impl FnMut(usize, bool) -> bool,
    ) -> Option<Self> {
        let mut next = NamedPorts::new();
        for (key, old) in &self.0 {
            let edge = old.provenance.first()?.role.is_edge();
            let mut candidates = BTreeMap::new();
            let mut history = Vec::with_capacity(old.indices.len());
            for &[id, orientation] in &old.indices {
                let relation = change(id)?;
                if let Some([index, _]) = relation.retained {
                    if !is_kind(index, edge) {
                        return None;
                    }
                    candidates.insert(index, orientation);
                }
                for &[index, dir] in relation.modified.iter().chain(relation.generated) {
                    if is_kind(index, edge) {
                        candidates.entry(index).or_insert(dir);
                    }
                }
                history.push(HistoryRecord {
                    deleted: relation.deleted,
                    retained: relation.retained.is_some(),
                    modified: relation.modified.to_vec(),
                    generated: relation.generated.to_vec(),
                });
            }
            let mut port = NamedPort {
                indices: candidates.into_iter().map(|(i, d)| [i, d]).collect(),
                history,
                witness: vec![],
                provenance: old.provenance.clone(),
                status: Status::Missing,
            };
            port.status = port.classify();
            if port.status == Status::Resolved && old.status == Status::Ambiguous {
                port.status = Status::Ambiguous;
            }
            next.insert(key.clone(), port);
        }
        Some(Self(next))
    }

    pub fn measure<E>(
        &self,
        mut witness: impl FnMut(Member) -> Result<Witness, E>,
    ) -> Result<NamedPorts, E> {
        let mut ports = self.0.clone();
        let mut measured = BTreeMap::new();
        for p in ports.values_mut() {
            for &member in &p.indices {
                let w = match measured.entry(member) {
                    std::collections::btree_map::Entry::Occupied(v) => *v.get(),
                    std::collections::btree_map::Entry::Vacant(v) => *v.insert(witness(member)?),
                };
                p.witness.push(w);
            }
        }
        Ok(ports)
    }

    pub fn pin(&self, id: &RefId) -> Result<RefId, Status> {
        id.pin(&self.0)
    }

    /// Persisted sketch supports must carry a pinned source, never just a current name.
    pub fn face(&self, id: &RefId) -> Result<Member, Status> {
        let (status, p) = id.lookup(&self.0);
        match (status, p) {
            (Status::Resolved, Some(p))
                if !p.provenance[0].role.is_edge() && id.expected.is_some() =>
            {
                Ok(p.indices[0])
            }
            (Status::Resolved, _) => Err(Status::Missing),
            _ => Err(status),
        }
    }

    pub fn edge(&self, id: &RefId) -> Result<Member, Status> {
        let (status, p) = id.lookup(&self.0);
        match (status, p) {
            (Status::Resolved, Some(p)) if p.provenance[0].role.is_edge() => Ok(p.indices[0]),
            (Status::Resolved, _) => Err(Status::Missing),
            _ => Err(status),
        }
    }
}
