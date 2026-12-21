//! Owner-side binding of persistent edge selections, result history and preview.
//! The worker sees only local members, distances and selection boundaries.
use crate::registry::{EdgeMembers, EdgeSelection, Invocation};
use crate::{Body, Derivation, Kernel, KernelError, Member, Occt, Operation, RefId, Shape};
use serde_json::{Value, json};
use std::collections::BTreeSet;

/// One actual fragment. Source belongs to the previous body, the other
/// members to the result. Only the name can be kept as a document selection.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct EdgeTransition {
    pub edge: String,
    pub source: Member,
    pub face: Member,
    pub contacts: [Member; 2],
}

pub struct EdgePreview {
    pub body: Body,
    pub transitions: Vec<EdgeTransition>,
}

impl EdgeMembers {
    pub(crate) fn failure(&self, call: &Invocation, error: KernelError) -> KernelError {
        match error {
            KernelError::EdgeFailed(i) => {
                let i = i as usize;
                let Some(&group) = self.groups.get(i) else {
                    return KernelError::WorkerProtocol;
                };
                let first = self.groups.partition_point(|g| *g < group);
                call.refused_edge(group, i - first)
            }
            KernelError::InvalidDimensions | KernelError::OperationFailed => call.refused(),
            other => other,
        }
    }
}

impl Body {
    /// Store the explicit choice at one named sketch corner. The profile
    /// source must already be pinned. Only a proven unique incident fragment
    /// can be used, including after a rebuild with new local member numbers.
    pub fn pin_fragment_at(&self, edge: &RefId, point: &str) -> Result<RefId, KernelError> {
        let selection = edge.at_endpoint(point).map_err(KernelError::Reference)?;
        self.1.pin(&selection).map_err(KernelError::Reference)
    }

    /// Capture one proven origin even if an earlier operation split the edge.
    /// The common solid is verified by the worker before applying the selection.
    pub fn pin_fragments(&self, id: &RefId) -> Result<RefId, KernelError> {
        self.1.pin_fragments(id).map_err(KernelError::Reference)
    }

    pub fn preview_edges(&self, call: &Invocation) -> Result<EdgePreview, KernelError> {
        call.edges().ok_or(KernelError::InvalidDimensions)?;
        let body = Occt.apply(Some(self), &Operation::Registered(call.clone()))?;
        let transitions = body.edge_transitions()?;
        Ok(EdgePreview { body, transitions })
    }

    /// Recover the correspondence from this result's own recipe and ports.
    /// After an equal-output cutoff the editor can be in a different order.
    pub fn edge_transitions(&self) -> Result<Vec<EdgeTransition>, KernelError> {
        let sources = self.0.edge_sources()?;
        let t = self.0.topology()?;
        let keys = self
            .1
            .transition_keys(&t.walls)
            .filter(|keys| keys.len() == sources.len() && t.ends.len() == keys.len() + 1)
            .ok_or(KernelError::WorkerProtocol)?;
        keys.into_iter()
            .zip(sources)
            .enumerate()
            .map(|(i, (edge, source))| {
                let [Some(a), Some(b)] = t.ends[i + 1] else {
                    return Err(KernelError::WorkerProtocol);
                };
                Ok(EdgeTransition {
                    edge,
                    source,
                    face: t.walls[i][0],
                    contacts: [a, b],
                })
            })
            .collect()
    }

    pub(crate) fn resolve_edges(
        &self,
        call: &Invocation,
        selected: &EdgeSelection,
        args: &mut Value,
    ) -> Result<EdgeMembers, KernelError> {
        if ["radius", "distance", "second"]
            .iter()
            .any(|k| args[*k].as_f64().is_some_and(|v| v <= 0.))
        {
            return Err(call.refused());
        }
        let mut rows = EdgeMembers::default();
        let mut used = BTreeSet::new();
        for (group, edge) in selected.edges.iter().enumerate() {
            let fragments = self
                .1
                .edge_fragments(edge)
                .map_err(KernelError::Reference)?;
            let support = selected
                .supports
                .get(group)
                .map(|id| self.1.face(id))
                .transpose()
                .map_err(KernelError::Reference)?
                .unwrap_or([0, 0]);
            for (fragment, &member) in fragments.iter().enumerate() {
                if rows.edges.len() == 256 || !used.insert(member[0]) {
                    return Err(call.refused_edge(group, fragment));
                }
                rows.edges.push(member);
                rows.supports.push(support);
                rows.groups.push(group);
            }
        }
        args["edges"] = json!(rows.edges);
        args["supports"] = json!(rows.supports);
        args["groups"] = json!(rows.groups);
        Ok(rows)
    }

    /// A transition must be a new face recorded on exactly its source edge.
    /// Do not name a partial set, borrowed old wall, or missing contact pair.
    pub(crate) fn finished_edges(
        &self,
        shape: Shape,
        origin: Derivation,
        selected: &EdgeSelection,
        rows: &EdgeMembers,
    ) -> Result<Self, KernelError> {
        let old = self.0.topology()?;
        let t = shape.topology()?;
        if t.history.len() != old.kinds.len()
            || t.ends.len() != rows.edges.len() + 1
            || t.ends[0] != [None, None]
            || t.walls.len() != rows.edges.len()
        {
            return Err(KernelError::WorkerProtocol);
        }
        let mut claimed = BTreeSet::new();
        for h in &t.history {
            claimed.extend(h.retained.iter().chain(&h.modified).map(|m| m[0]));
        }
        let mut faces = vec![vec![]; selected.edges.len()];
        for (i, &[source, _]) in rows.edges.iter().enumerate() {
            let [Some(a), Some(b)] = t.ends[i + 1] else {
                return Err(KernelError::WorkerProtocol);
            };
            let &[face] = t.walls[i].as_slice() else {
                return Err(KernelError::WorkerProtocol);
            };
            let h = t.history.get(source).ok_or(KernelError::WorkerProtocol)?;
            if old.kinds[source] != 6
                || !h.deleted
                || h.retained.is_some()
                || !h.modified.is_empty()
                || h.generated != [face]
                || [(face, 4), (a, 6), (b, 6)]
                    .into_iter()
                    .any(|([id, dir], kind)| {
                        dir > 1 || t.kinds.get(id) != Some(&kind) || !claimed.insert(id)
                    })
            {
                return Err(KernelError::WorkerProtocol);
            }
            faces[rows.groups[i]].push(face);
        }
        let mut result = self.follow(shape)?;
        for (edge, faces) in selected.edges.iter().zip(faces) {
            result
                .1
                .add_transition(&origin, edge, &faces)
                .ok_or(KernelError::WorkerProtocol)?;
        }
        Ok(result)
    }
}
