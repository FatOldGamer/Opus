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
    /// Prove endpoint selections from actual shared vertices. Re-evaluate the
    /// proof after every cut, including cuts on the neighbouring profile edge.
    /// A consumed selection retains its deletion history for the transition.
    pub fn identify_fragments<E>(
        &mut self,
        vertices: impl FnOnce(Vec<Member>) -> Result<Vec<[usize; 2]>, E>,
    ) -> Result<(), E> {
        // The parent stays ambiguous if one fragment has been consumed.
        // Preserve the other endpoint only if the new incidence still proves it.
        let mut previous = NamedPorts::new();
        self.0.retain(|name, port| {
            if name.starts_with("fragment:") && !port.indices.is_empty() {
                previous.insert(name.clone(), port.clone());
                return false;
            }
            true
        });
        let profile_edge = |key: &str| key.starts_with("top:") || key.starts_with("bottom:");
        if !self
            .0
            .iter()
            .any(|(key, p)| p.status == Status::Ambiguous && profile_edge(key))
        {
            return Ok(());
        }
        let mut edges = Vec::new();
        for (key, p) in &self.0 {
            if !profile_edge(key) || p.indices.is_empty() {
                continue;
            }
            let [source] = p.provenance.as_slice() else {
                continue;
            };
            if source.operation != Primitive::Extrude || source.entities.len() != 2 {
                continue;
            }
            for &member in &p.indices {
                edges.push((key, source, member));
            }
        }
        let ends = vertices(edges.iter().map(|e| e.2).collect())?;
        if ends.len() != edges.len() {
            return Ok(());
        }
        let mut incident: BTreeMap<usize, Vec<usize>> = BTreeMap::new();
        for (i, pair) in ends.iter().enumerate() {
            for &vertex in pair {
                incident.entry(vertex).or_default().push(i);
            }
        }
        let mut aliases = NamedPorts::new();
        for (i, &(key, source, member)) in edges.iter().enumerate() {
            if self.0[key].status != Status::Ambiguous {
                continue;
            }
            let parent = RefId {
                name: key.clone(),
                expected: Some(source.clone()),
            };
            for vertex in ends[i] {
                let adjacent = &incident[&vertex];
                if vertex == 0 || adjacent.len() != 2 {
                    continue;
                }
                let j = if adjacent[0] == i {
                    adjacent[1]
                } else {
                    adjacent[0]
                };
                let (other, neighbour, _) = edges[j];
                if key == other
                    || source.feature != neighbour.feature
                    || source.operation != neighbour.operation
                    || source.role != neighbour.role
                    || source.lineage != neighbour.lineage
                {
                    continue;
                }
                let point = if source.entities[1] == neighbour.entities[0] {
                    &source.entities[1]
                } else if source.entities[0] == neighbour.entities[1] {
                    &source.entities[0]
                } else {
                    continue;
                };
                if let Ok(pin) = parent.at_endpoint(point)
                    && !self.0.contains_key(pin.name())
                    && previous
                        .get(pin.name())
                        .is_none_or(|p| p.indices.contains(&member))
                {
                    merge(&mut aliases, pin.name(), source.clone(), &[member]);
                }
            }
        }
        for (key, mut port) in aliases {
            if let Some(old) = previous.remove(&key) {
                port.history = old.history;
            }
            self.0.insert(key, port);
        }
        Ok(())
    }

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
            lineage: vec![],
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
            Primitive::Revolve | Primitive::Profile => ["start", "end"],
            Primitive::FaceHole | Primitive::EdgeFinish => return None,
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

    /// Registered roots retain the declared provider/version even after edits.
    pub fn set_registration(&mut self, registration: super::Derivation) {
        for port in self.0.values_mut() {
            for source in &mut port.provenance {
                source.feature.clone_from(&registration.feature);
                source.lineage.push(registration.clone());
            }
        }
    }

    /// Port names stay in the coordinate system of the first contour.
    /// End selections track their actual section. Walls also track the
    /// chosen correspondence, even when swapping IDs leaves geometry equal.
    pub fn set_sections(&mut self, sections: &[(String, Vec<String>)]) -> Option<()> {
        let (_, base) = sections.first()?;
        let positions: BTreeMap<_, _> = base.iter().enumerate().map(|(i, id)| (id, i)).collect();
        for port in self.0.values_mut() {
            for source in &mut port.provenance {
                let rows = match source.role {
                    Role::BoreWall | Role::BoreFloor | Role::Transition => return None,
                    Role::Swept => sections,
                    Role::Bottom | Role::CapBottom => sections.get(..1)?,
                    Role::Top | Role::CapTop => sections.get(sections.len().checked_sub(1)?..)?,
                };
                let mut ids = Vec::new();
                for (id, names) in rows {
                    ids.push(id.clone());
                    for point in &source.entities {
                        ids.push(names.get(*positions.get(point)?)?.clone());
                    }
                }
                source.entities = ids;
            }
        }
        Some(())
    }

    pub fn set_source(&mut self, id: &str) {
        for name in self.0.values_mut() {
            for p in &mut name.provenance {
                p.feature = id.into();
            }
        }
    }

    /// An equal-output cutoff may retain a previous tool order. Recover its
    /// keys from the exact wall members of that same immutable result.
    pub fn bore_keys(&self, walls: &[Vec<Member>]) -> Option<Vec<String>> {
        let mut keys = BTreeMap::new();
        for port in self.0.values() {
            if let ([member], [origin]) = (port.indices.as_slice(), port.provenance.as_slice())
                && origin.role == Role::BoreWall
                && port.status == Status::Resolved
                && let [centre] = origin.entities.as_slice()
                && keys.insert(*member, centre).is_some()
            {
                return None;
            }
        }
        let mut seen = BTreeSet::new();
        walls
            .iter()
            .map(|members| {
                let [wall] = members.as_slice() else {
                    return None;
                };
                let id = keys.remove(wall)?;
                seen.insert(id).then(|| id.clone())
            })
            .collect()
    }

    /// Add just the new faces, after following every existing port through the
    /// boolean. A through cut does not expose a floor. A duplicate name is an
    /// invalid request, even if an earlier feature has since lost that face.
    pub fn add_bore(
        &mut self,
        registration: &super::Derivation,
        centre: &str,
        wall: Member,
        floor: Option<Member>,
    ) -> Option<()> {
        let feature = &registration.feature;
        let wall_id = RefId::bore_wall(feature, centre);
        let floor_id = RefId::bore_floor(feature, centre);
        if self.0.contains_key(wall_id.name()) || self.0.contains_key(floor_id.name()) {
            return None;
        }
        let mut add = |id: RefId, role, member| {
            let source = Provenance {
                feature: feature.clone(),
                operation: Primitive::FaceHole,
                role,
                entities: vec![centre.to_owned()],
                lineage: vec![registration.clone()],
            };
            merge(&mut self.0, id.name(), source, &[member]);
        };
        add(wall_id, Role::BoreWall, wall);
        if let Some(bottom) = floor {
            add(floor_id, Role::BoreFloor, bottom);
        }
        Some(())
    }

    /// The original port records the consumed fragments. Their transition
    /// faces form a new port with the same per-fragment generation links.
    pub fn add_transition(
        &mut self,
        registration: &super::Derivation,
        edge: &RefId,
        faces: &[Member],
    ) -> Option<()> {
        let key = RefId::transition(&registration.feature, edge.name());
        let old = self.0.get(edge.name())?;
        let [source] = old.provenance.as_slice() else {
            return None;
        };
        if self.0.contains_key(key.name())
            || !source.role.is_edge()
            || !old.indices.is_empty()
            || faces.is_empty()
            || old.history.len() != faces.len()
            || old
                .history
                .iter()
                .zip(faces)
                .any(|(h, face)| h.generated != [*face])
        {
            return None;
        }
        let mut entities = vec![edge.name().to_owned(), source.feature.clone()];
        entities.extend_from_slice(&source.entities);
        let mut lineage = source.lineage.clone();
        lineage.push(registration.clone());
        let mut port = NamedPort {
            indices: faces.to_vec(),
            witness: vec![],
            history: old.history.clone(),
            provenance: vec![Provenance {
                feature: registration.feature.clone(),
                operation: Primitive::EdgeFinish,
                role: Role::Transition,
                entities,
                lineage,
            }],
            status: Status::Missing,
        };
        port.status = port.classify();
        self.0.insert(key.name, port);
        Some(())
    }

    /// Use the immutable result's own order after a cache hit on reordered
    /// inputs. Other operations may already have their own transition ports.
    pub fn transition_keys(&self, walls: &[Vec<Member>]) -> Option<Vec<String>> {
        let mut names = BTreeMap::new();
        for port in self.0.values() {
            if let [source] = port.provenance.as_slice()
                && source.role == Role::Transition
            {
                for &face in &port.indices {
                    names.insert(face, source.entities.first()?);
                }
            }
        }
        walls
            .iter()
            .map(|row| {
                let [face] = row.as_slice() else { return None };
                names.remove(face).cloned()
            })
            .collect()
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
                // A new intersection edge is not a fragment of the old edge.
                // Explicit replica/pattern policies bind their images separately.
                let generated = if edge { &[][..] } else { relation.generated };
                for &[index, dir] in relation.modified.iter().chain(generated) {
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

    /// Generated wall faces have their own names. Neither a new rim nor the
    /// offset skin can inherit the identity of an opening. The retained face
    /// may have been reversed, so take its orientation from the result.
    pub fn open_skin<'a>(
        &self,
        origin: super::Derivation,
        openings: &[Member],
        mut change: impl FnMut(usize) -> Option<Change<'a>>,
        mut is_kind: impl FnMut(usize, bool) -> bool,
    ) -> Option<Self> {
        let mut next = NamedPorts::new();
        let mut claims = BTreeMap::new();
        let removed: BTreeSet<_> = openings.iter().map(|m| m[0]).collect();
        if removed.is_empty() || removed.len() != openings.len() {
            return None;
        }
        for (key, old) in &self.0 {
            let edge = old.provenance.first()?.role.is_edge();
            let mut original = NamedPort {
                indices: vec![],
                witness: vec![],
                history: vec![],
                provenance: old.provenance.clone(),
                status: Status::Missing,
            };
            let mut derived = original.clone();
            for &[id, _] in &old.indices {
                let h = change(id)?;
                if !h.modified.is_empty()
                    || h.deleted != h.retained.is_none()
                    || (!edge && h.deleted != removed.contains(&id))
                    || (edge || h.deleted) != h.generated.is_empty()
                {
                    return None;
                }
                for (offset, member) in h
                    .retained
                    .into_iter()
                    .map(|m| (false, m))
                    .chain(h.generated.iter().map(|&m| (true, m)))
                {
                    if member[0] == 0
                        || member[1] > 1
                        || !is_kind(member[0], edge)
                        || claims
                            .insert(member[0], (id, offset))
                            .is_some_and(|prev| prev != (id, offset))
                    {
                        return None;
                    }
                    if offset {
                        derived.indices.push(member)
                    } else {
                        original.indices.push(member)
                    }
                }
                let record = HistoryRecord {
                    deleted: h.deleted,
                    retained: h.retained.is_some(),
                    modified: vec![],
                    generated: h.generated.to_vec(),
                };
                if !h.generated.is_empty() {
                    derived.history.push(record.clone());
                }
                original.history.push(record);
            }
            for target in [&mut original, &mut derived] {
                target.status = target.classify();
                if target.status == Status::Resolved && old.status == Status::Ambiguous {
                    target.status = Status::Ambiguous;
                }
            }
            if !derived.indices.is_empty() {
                for source in &mut derived.provenance {
                    source.lineage.push(origin.clone());
                }
                if next
                    .insert(RefId::derived(&origin.feature, key).name, derived)
                    .is_some()
                {
                    return None;
                }
            }
            if next.insert(key.clone(), original).is_some() {
                return None;
            }
        }
        Some(Self(next))
    }

    /// One selected original remains one selected original, even when many
    /// images are generated. Preserve the full sibling list only on the source
    /// and store a single generation link on each child (linear space).
    pub fn pattern<'a>(
        &self,
        origin: super::Derivation,
        count: usize,
        mut change: impl FnMut(usize) -> Option<Change<'a>>,
        mut is_kind: impl FnMut(usize, bool) -> bool,
    ) -> Option<Self> {
        if count < 2 {
            return None;
        }
        let mut next = NamedPorts::new();
        // Aliases may name the same member, but distinct positions and sources
        // must never claim the same target, including the retained positions.
        let mut claims = BTreeMap::new();
        for (key, old) in &self.0 {
            let edge = old.provenance.first()?.role.is_edge();
            let links = old
                .indices
                .iter()
                .map(|&[id, dir]| {
                    let h = change(id)?;
                    let [retained, _] = h.retained?;
                    if h.deleted || !h.modified.is_empty() || h.generated.len() != count - 1 {
                        return None;
                    }
                    Some((id, [retained, dir], h.generated))
                })
                .collect::<Option<Vec<_>>>()?;
            for position in 0..count {
                let mut port = NamedPort {
                    indices: Vec::with_capacity(links.len()),
                    history: Vec::with_capacity(links.len()),
                    witness: vec![],
                    provenance: old.provenance.clone(),
                    status: old.status,
                };
                if position > 0 {
                    for p in &mut port.provenance {
                        p.lineage.push(super::Derivation {
                            position: Some(position),
                            ..origin.clone()
                        });
                    }
                }
                for &(id, retained, images) in &links {
                    let target = if position == 0 {
                        retained
                    } else {
                        images[position - 1]
                    };
                    if !is_kind(target[0], edge)
                        || claims
                            .insert(target[0], (id, position))
                            .is_some_and(|prior| prior != (id, position))
                    {
                        return None;
                    }
                    port.indices.push(target);
                    port.history.push(HistoryRecord {
                        deleted: false,
                        retained: true,
                        modified: vec![],
                        generated: if position == 0 {
                            images.to_vec()
                        } else {
                            vec![target]
                        },
                    });
                }
                let name = RefId::pattern(&origin.feature, position, key).name;
                if next.insert(name, port).is_some() {
                    return None;
                }
            }
        }
        Some(Self(next))
    }

    /// Apply a total, one-to-one history. Generated copies must not make
    /// the retained original ambiguous. A second alias gives each image its
    /// own identity without losing the source's pinned identity on movement.
    pub fn replicate<'a>(
        &self,
        origin: super::Derivation,
        mut change: impl FnMut(usize) -> Option<Change<'a>>,
        mut is_kind: impl FnMut(usize, bool) -> bool,
    ) -> Option<Self> {
        let mut next = NamedPorts::new();
        let mut mode = None;
        let mut owners = BTreeMap::new();
        let mut retained = BTreeSet::new();
        let mut existing = BTreeSet::new();
        for (key, old) in &self.0 {
            let edge = old.provenance.first()?.role.is_edge();
            let mut original = Vec::new();
            let mut image = Vec::new();
            let mut history = Vec::new();
            for &[id, dir] in &old.indices {
                let relation = change(id)?;
                let keep = relation.retained.is_some();
                if relation.deleted || mode.replace(keep).is_some_and(|m| m != keep) {
                    return None;
                }
                let target = match (relation.retained, relation.modified, relation.generated) {
                    (None, [mapped], []) => *mapped,
                    (Some([index, _]), [], [mapped]) if is_kind(index, edge) => {
                        retained.insert(index);
                        original.push([index, dir]);
                        *mapped
                    }
                    _ => return None,
                };
                if !is_kind(target[0], edge)
                    || owners
                        .insert(target[0], id)
                        .is_some_and(|prior| prior != id)
                {
                    return None;
                }
                history.push(HistoryRecord {
                    deleted: false,
                    retained: keep,
                    modified: relation.modified.to_vec(),
                    generated: relation.generated.to_vec(),
                });
                image.push(target);
            }
            let mut source = NamedPort {
                indices: if original.is_empty() {
                    image.clone()
                } else {
                    original
                },
                status: old.status,
                history,
                witness: vec![],
                provenance: old.provenance.clone(),
            };
            // Preserve all existing names. Create only one additional alias
            // for a previous alias of a moved member, never a doubling chain.
            if next.insert(key.clone(), source.clone()).is_some() {
                return None;
            }
            let covered = !existing.insert(old.indices.clone());
            if mode == Some(false) && key.starts_with("derived:") && covered {
                continue;
            }
            source.indices = image;
            for p in &mut source.provenance {
                p.lineage.push(origin.clone());
            }
            let name = RefId::derived(&origin.feature, key).name;
            if next.insert(name, source).is_some() {
                return None;
            }
        }
        if owners.keys().any(|k| retained.contains(k)) {
            return None;
        }
        Some(Self(next))
    }

    /// Order of the first observation of each member in `measure`.
    pub fn members(&self) -> Vec<Member> {
        let mut seen = BTreeSet::new();
        self.0
            .values()
            .flat_map(|p| p.indices.iter().copied())
            .filter(|m| seen.insert(*m))
            .collect()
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

    pub fn pin_fragments(&self, id: &RefId) -> Result<RefId, Status> {
        id.pin_fragments(&self.0)
    }

    pub fn edge_fragments(&self, id: &RefId) -> Result<&[Member], Status> {
        if id.expected.is_none() {
            return Err(Status::Missing);
        }
        Ok(&id.fragments(&self.0)?.indices)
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

    /// A persisted support may never fall back to a live edge name.
    pub fn pinned_edge(&self, id: &RefId) -> Result<Member, Status> {
        if id.expected.is_none() {
            return Err(Status::Missing);
        }
        self.edge(id)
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
