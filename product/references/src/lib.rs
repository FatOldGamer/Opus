#![forbid(unsafe_code)]
//! Persistent topology identity. A kernel index is meaningful for one body only.
//! A stored reference identifies the source feature, operation, role and entities.
//! Never match a missing descendant to a nearby shape or to an extremum.
mod table;
pub use table::{Change, Sweep, Table};

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub type Member = [usize; 2];
pub type Witness = [f64; 5];
pub type NamedPorts = BTreeMap<String, NamedPort>;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    Missing,
    Ambiguous,
    ProvenanceChanged,
    Resolved,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct HistoryRecord {
    pub deleted: bool,
    pub retained: bool,
    pub modified: Vec<Member>,
    pub generated: Vec<Member>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Primitive {
    Extrude,
    Revolve,
    Profile,
    FaceHole,
    EdgeFinish,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    Bottom,
    Top,
    Swept,
    CapBottom,
    CapTop,
    BoreWall,
    BoreFloor,
    Transition,
}

impl Role {
    pub fn is_edge(self) -> bool {
        matches!(self, Self::Bottom | Self::Top)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Derivation {
    pub feature: String,
    pub operation: String,
    pub owner: String,
    pub version: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub position: Option<usize>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Provenance {
    pub feature: String,
    pub operation: Primitive,
    pub role: Role,
    pub entities: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub lineage: Vec<Derivation>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct NamedPort {
    pub indices: Vec<Member>,
    pub witness: Vec<Witness>,
    pub history: Vec<HistoryRecord>,
    pub provenance: Vec<Provenance>,
    pub status: Status,
}

impl NamedPort {
    fn classify(&self) -> Status {
        match (self.indices.len(), self.provenance.len()) {
            (0, _) => Status::Missing,
            (1, 1) => Status::Resolved,
            _ => Status::Ambiguous,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RefId {
    name: String,
    expected: Option<Provenance>,
}

#[derive(Debug, PartialEq, Clone)]
pub struct Binding {
    pub status: Status,
    pub indices: Vec<Member>,
    pub witness: Vec<Witness>,
}

impl From<&str> for RefId {
    /// A selection in the current revision. Capture its origin before storing.
    fn from(name: &str) -> Self {
        Self {
            name: match name {
                "top_face" => "face",
                "front_bottom_edge" => "front_bottom",
                other => other,
            }
            .to_owned(),
            expected: None,
        }
    }
}
impl RefId {
    /// An explicit choice on a split profile edge. The endpoint is a stable
    /// sketch entity. Neither a fragment ordinal nor a world coordinate is saved.
    pub fn at_endpoint(&self, point: &str) -> Result<Self, Status> {
        let origin = self.expected.as_ref().ok_or(Status::Missing)?;
        if !origin.role.is_edge()
            || !origin.entities.iter().any(|id| id == point)
            || self.name.starts_with("fragment:")
        {
            return Err(Status::Missing);
        }
        Ok(Self {
            name: format!("fragment:{}:{}:{point}", self.name.len(), self.name),
            expected: self.expected.clone(),
        })
    }

    /// One source edge, including all its proven fragments. The face name
    /// contains no selection ordinal, transient member or dimensional input.
    pub fn transition(feature: &str, edge: &str) -> Self {
        Self::from(format!("transition:{}:{feature}:{edge}", feature.len()).as_str())
    }

    /// The length prefix separates arbitrary UTF-8 feature and centre IDs.
    /// Neither ordering nor the position of the tool occurs in this name.
    pub fn bore_wall(feature: &str, centre: &str) -> Self {
        Self::from(format!("bore:{}:{feature}:wall:{centre}", feature.len()).as_str())
    }

    pub fn bore_floor(feature: &str, centre: &str) -> Self {
        Self::from(format!("bore:{}:{feature}:floor:{centre}", feature.len()).as_str())
    }

    /// Existing hole commands support the original stock plane only.
    pub fn accepts_stock_plane(anchor: Option<&str>) -> bool {
        matches!(anchor, None | Some("face" | "top"))
    }

    /// Unambiguous even if the feature ID contains a colon or non-ASCII text.
    pub fn derived(feature: &str, source_port: &str) -> Self {
        Self {
            name: format!("derived:{}:{}:{}", feature.len(), feature, source_port),
            expected: None,
        }
    }

    /// A named port can itself be the source of a nested pattern.
    pub fn name(&self) -> &str {
        &self.name
    }

    /// Position zero is the retained source. All other names are independent
    /// of the pitch, direction, current count and transient kernel indices.
    pub fn pattern(feature: &str, position: usize, source_port: &str) -> Self {
        if position == 0 {
            return Self::from(source_port);
        }
        Self {
            name: format!(
                "pattern:{}:{feature}:{position}:{source_port}",
                feature.len()
            ),
            expected: None,
        }
    }

    pub fn capture(name: &str, before: &NamedPorts) -> Option<Self> {
        Self::from(name).pin(before).ok()
    }

    fn lookup<'a>(&self, ports: &'a NamedPorts) -> (Status, Option<&'a NamedPort>) {
        let p = ports.get(&self.name);
        let mut status = p.map_or(Status::Missing, NamedPort::classify);
        if let Some(port) = p {
            // A split that subsequently lost one of its fragments still requires
            // an explicit choice. Cardinality alone cannot undo that decision.
            if status == Status::Resolved && port.status != Status::Resolved {
                status = port.status;
            }
            if status == Status::Resolved
                && self
                    .expected
                    .as_ref()
                    .is_some_and(|o| o != &port.provenance[0])
            {
                status = Status::ProvenanceChanged;
            }
        }
        (status, p)
    }

    /// Bind an initial selection or verify a persisted source against this revision.
    pub fn pin(&self, ports: &NamedPorts) -> Result<Self, Status> {
        let (status, port) = self.lookup(ports);
        match (status, port) {
            (Status::Resolved, Some(p)) => Ok(Self {
                name: self.name.clone(),
                expected: Some(p.provenance[0].clone()),
            }),
            _ => Err(status),
        }
    }

    fn fragments<'a>(&self, ports: &'a NamedPorts) -> Result<&'a NamedPort, Status> {
        let p = ports.get(&self.name).ok_or(Status::Missing)?;
        if p.indices.is_empty() || p.status == Status::Missing {
            return Err(Status::Missing);
        }
        let [source] = p.provenance.as_slice() else {
            return Err(Status::Ambiguous);
        };
        if p.status == Status::ProvenanceChanged
            || self
                .expected
                .as_ref()
                .is_some_and(|expected| expected != source)
        {
            return Err(Status::ProvenanceChanged);
        }
        if !source.role.is_edge() {
            return Err(Status::Missing);
        }
        Ok(p)
    }

    /// Pin the single origin of an entire edge selection. The builder still
    /// has to prove that all these fragments belong to the same solid.
    pub fn pin_fragments(&self, ports: &NamedPorts) -> Result<Self, Status> {
        let p = self.fragments(ports)?;
        Ok(Self {
            name: self.name.clone(),
            expected: Some(p.provenance[0].clone()),
        })
    }

    /// Candidates remain available to diagnostics, even when execution is blocked.
    pub fn resolve(&self, after: &NamedPorts) -> Binding {
        let (status, p) = self.lookup(after);
        Binding {
            status,
            indices: p.map_or_else(Vec::new, |p| p.indices.clone()),
            witness: p.map_or_else(Vec::new, |p| p.witness.clone()),
        }
    }

    pub fn with_previous(&self, previous: Option<&Self>) -> Self {
        if self.expected.is_none()
            && let Some(p) = previous
            && p.name == self.name
        {
            return p.clone();
        }
        self.clone()
    }
}

/// Prefer explicit segment IDs. The two historic defaults are only selections
/// at creation time, never fallback targets during history traversal.
pub fn finish_reference(chamfer: bool, anchor: Option<&str>) -> RefId {
    RefId::from(anchor.unwrap_or(if chamfer { "front_bottom" } else { "rear_top" }))
}

#[cfg(test)]
mod tests;
