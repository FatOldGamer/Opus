//! An operation belongs to exactly one worker. The catalogue is a value,
//! never a mutable process-global callback table. Only validated, bound
//! invocations may become graph keys.
use crate::{KernelError, Operation, RefId, budget, remote};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, btree_map::Entry};
use std::sync::Arc;

/// Do not silently let a second JSON member replace a capability or input.
pub(crate) fn unique<'de, D, V>(d: D) -> Result<BTreeMap<String, V>, D::Error>
where
    D: serde::Deserializer<'de>,
    V: Deserialize<'de>,
{
    use serde::de::{Error, MapAccess, Visitor};
    struct Map<V>(std::marker::PhantomData<V>);
    impl<'de, V: Deserialize<'de>> Visitor<'de> for Map<V> {
        type Value = BTreeMap<String, V>;
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("object with unique keys")
        }
        fn visit_map<A: MapAccess<'de>>(self, mut a: A) -> Result<Self::Value, A::Error> {
            let mut out = BTreeMap::new();
            while let Some((name, value)) = a.next_entry::<String, V>()? {
                if out.insert(name, value).is_some() {
                    return Err(A::Error::custom("duplicate key"));
                }
            }
            Ok(out)
        }
    }
    d.deserialize_map(Map(std::marker::PhantomData))
}

pub(crate) fn arguments<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Value, D::Error> {
    Ok(Value::Object(unique::<_, Value>(d)?.into_iter().collect()))
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Unit {
    Length,
    Angle,
    Scalar,
}

/// Optional policy for same-kind descendants. Without a declaration the
/// ordinary change history applies.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Lineage {
    Replica,
    /// Retained source and an ordered image for each further position.
    Pattern,
    /// A source with a local sketch, path, cap pair and walls per segment.
    Profile,
    /// Ordered, explicitly paired contours. Their IDs stay in the document owner.
    Sections,
    /// Remove selected faces, retaining the original skin and deriving a second skin.
    Openings,
    /// Faces rotate about a neutral support and retain their individual identities.
    Draft,
    /// Parallel skin. A sharp edge may disappear into a generated transition.
    Offset,
    /// One pinned support, one wall and an optional floor per named centre.
    Bores,
    /// One transition and two contact edges for every selected edge fragment.
    Edges,
    /// Two resident shapes, with history mapped relative to the first.
    Binary,
    /// Extract one component via an owner-resolved face.
    Piece,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Neutral {
    Edge(RefId),
    Plane(RefId),
}

#[derive(Clone, Debug, PartialEq)]
pub struct FaceSelection {
    pub faces: Vec<RefId>,
    pub neutral: Neutral,
}

#[derive(Clone, Debug, PartialEq)]
pub struct BoreSelection {
    pub support: RefId,
    pub centres: Vec<(String, [f64; 3])>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct EdgeSelection {
    pub edges: Vec<RefId>,
    /// Empty for a radius or a symmetric cut without an explicit first side.
    /// Otherwise one pinned face per selection, even when two faces coincide.
    pub supports: Vec<RefId>,
}

/// Flat worker input. Groups preserve the original selection boundaries
/// without sending document identities or reference history to the worker.
#[derive(Default, Deserialize)]
pub(crate) struct EdgeMembers {
    pub edges: Vec<opus_references::Member>,
    pub supports: Vec<opus_references::Member>,
    pub groups: Vec<usize>,
}

impl EdgeMembers {
    pub fn from_args(args: &Value) -> Option<Self> {
        let rows: Self = serde_json::from_value(args.clone()).ok()?;
        let n = rows.edges.len();
        if !(1..=256).contains(&n)
            || rows.groups.len() != n
            || rows.supports.len() != n
            || rows.groups[0] != 0
        {
            return None;
        }
        let sided = rows.supports[0] != [0, 0];
        let valid = |[i, o]: [usize; 2]| i > 0 && o <= 1;
        let mut seen = std::collections::BTreeSet::new();
        for i in 0..n {
            let support = rows.supports[i];
            if !valid(rows.edges[i])
                || !seen.insert(rows.edges[i][0])
                || (if sided {
                    !valid(support)
                } else {
                    support != [0, 0]
                })
            {
                return None;
            }
            if i > 0 {
                let prev = rows.groups[i - 1];
                if rows.groups[i] == prev {
                    if rows.supports[i - 1] != support {
                        return None;
                    }
                } else if rows.groups[i] != prev + 1 {
                    return None;
                }
            }
        }
        if let Some(radius) = args.get("radius") {
            if sided || radius.as_f64()? <= 0. {
                return None;
            }
        } else {
            let a = args["distance"].as_f64()?;
            let b = args["second"].as_f64()?;
            if a <= 0. || b <= 0. || (a != b && !sided) {
                return None;
            }
        }
        Some(rows)
    }
}

fn centres(v: &Value) -> bool {
    v.as_array().is_some_and(|rows| {
        (1..=256).contains(&rows.len())
            && rows.iter().all(|row| {
                row.as_array().is_some_and(|xyz| {
                    xyz.len() == 3 && xyz.iter().all(|n| n.as_f64().is_some_and(f64::is_finite))
                })
            })
    })
}

fn member(v: &Value) -> bool {
    v.as_array().is_some_and(|pair| {
        pair.len() == 2
            && pair[0].as_u64().is_some_and(|id| id > 0)
            && pair[1].as_u64().is_some_and(|dir| dir <= 1)
    })
}
fn members(v: &Value) -> bool {
    v.as_array()
        .is_some_and(|faces| (1..=256).contains(&faces.len()) && faces.iter().all(member))
}

pub type Path = Vec<Vec<[f64; 3]>>;

/// Geometry goes to the worker. Entity IDs stay with the owner.
pub struct ProfileInput<'a> {
    pub entities: &'a [String],
    pub points: &'a [[f64; 2]],
    pub path: &'a [Vec<[f64; 3]>],
}

/// One loop in drawing order. Each link maps the start of an incoming
/// segment to the start of its corresponding segment on this loop.
pub struct SectionInput {
    pub id: String,
    pub points: Vec<(String, [f64; 3])>,
    pub start: String,
    pub links: Vec<[String; 2]>,
}

enum StructuredInput<'a> {
    Path(ProfileInput<'a>),
    Sections(Vec<SectionInput>),
    Openings(Vec<RefId>),
    Faces(FaceSelection),
    Bores(BoreSelection),
    Edges(EdgeSelection),
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Source {
    pub entities: Vec<String>,
    pub points: Vec<[f64; 2]>,
    pub sections: Vec<(String, Vec<String>)>,
}

fn sections_values(value: &Value) -> bool {
    let Some(rows) = value.as_array().filter(|v| (2..=32).contains(&v.len())) else {
        return false;
    };
    let Some(count) = rows[0]
        .as_array()
        .map(Vec::len)
        .filter(|n| (3..=256).contains(n))
    else {
        return false;
    };
    rows.iter().all(|row| {
        row.as_array().is_some_and(|points| {
            points.len() == count
                && points.iter().all(|p| {
                    p.as_array().is_some_and(|xyz| {
                        xyz.len() == 3 && xyz.iter().all(|v| v.as_f64().is_some_and(f64::is_finite))
                    })
                })
        })
    })
}

fn paired_sections(rows: Vec<SectionInput>, args: &mut Value) -> Result<Source, RegistryError> {
    use std::collections::BTreeSet;
    let invalid = || RegistryError::InvalidDescriptor("section_correspondence".into());
    if !(2..=32).contains(&rows.len()) {
        return Err(invalid());
    }
    let sides = rows[0].points.len();
    let mut ids = BTreeSet::new();
    let mut sections: Vec<(String, Vec<String>)> = Vec::new();
    let mut contours = Vec::new();
    for mut row in rows {
        if !(3..=256).contains(&sides)
            || row.points.len() != sides
            || row.id.trim().is_empty()
            || !ids.insert(row.id.clone())
            || row.points.iter().any(|(id, _)| id.trim().is_empty())
            || row
                .points
                .iter()
                .map(|(id, _)| id)
                .collect::<BTreeSet<_>>()
                .len()
                != sides
        {
            return Err(invalid());
        }
        let start = row
            .points
            .iter()
            .position(|(id, _)| id == &row.start)
            .ok_or_else(invalid)?;
        row.points.rotate_left(start);
        let (names, xyz): (Vec<_>, Vec<_>) = row.points.into_iter().unzip();
        if let Some((_, previous)) = sections.last() {
            let links: BTreeMap<_, _> = row.links.iter().map(|[a, b]| (a, b)).collect();
            if row.links.len() != sides
                || previous
                    .iter()
                    .zip(&names)
                    .any(|(a, b)| links.get(a) != Some(&b))
            {
                return Err(invalid());
            }
        } else if !row.links.is_empty() {
            return Err(invalid());
        }
        sections.push((row.id, names));
        contours.push(xyz);
    }
    args["sections"] = serde_json::json!(&contours);
    Ok(Source {
        entities: sections[0].1.clone(),
        points: contours[0].iter().map(|&[x, y, _]| [x, y]).collect(),
        sections,
    })
}

fn profile_values(profile: &Value, path: &Value) -> bool {
    let point = |p: &Value, n| {
        p.as_array().is_some_and(|p| {
            p.len() == n && p.iter().all(|v| v.as_f64().is_some_and(f64::is_finite))
        })
    };
    profile
        .as_array()
        .is_some_and(|p| (3..=256).contains(&p.len()) && p.iter().all(|v| point(v, 2)))
        && path.as_array().is_some_and(|p| {
            (1..=32).contains(&p.len())
                && p.iter().all(|s| {
                    s.as_array().is_some_and(|s| {
                        (2..=3).contains(&s.len()) && s.iter().all(|v| point(v, 3))
                    })
                })
        })
}

pub(crate) fn position_count(args: &Value) -> Option<usize> {
    let n = args.get("count")?.as_f64()?;
    ((2.0..=1024.0).contains(&n) && n.fract() == 0.).then_some(n as usize)
}

/// A profile source starts a body, other policies modify one parent.
/// All named scalar ports are required, in mm, degrees or scalar units.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Descriptor {
    pub name: String,
    pub version: u32,
    #[serde(deserialize_with = "unique")]
    pub ports: BTreeMap<String, Unit>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lineage: Option<Lineage>,
}

impl Descriptor {
    pub(crate) fn is_root(&self) -> bool {
        matches!(self.lineage, Some(Lineage::Profile | Lineage::Sections))
    }
    /// An alternative spelling of the existing single through cut, exposed
    /// solely by a worker registration. The feature layer knows no such name.
    pub fn through_hole() -> Self {
        Self {
            name: "opus.through-hole".into(),
            version: 1,
            lineage: None,
            ports: ["x", "y", "diameter"]
                .into_iter()
                .map(|name| (name.into(), Unit::Length))
                .collect(),
        }
    }

    pub fn unit(&self, port: &str) -> Result<Unit, RegistryError> {
        self.ports
            .get(port)
            .copied()
            .ok_or_else(|| RegistryError::UnknownPort(port.into()))
    }

    pub fn accepts(&self, args: &Value) -> bool {
        args.as_object().is_some_and(|values| {
            let extra = match self.lineage {
                Some(Lineage::Profile) if profile_values(&args["profile"], &args["path"]) => 2,
                Some(Lineage::Sections) if sections_values(&args["sections"]) => 1,
                Some(Lineage::Openings) if members(&args["openings"]) => 1,
                Some(Lineage::Draft) if members(&args["faces"]) && member(&args["neutral"]) => 2,
                Some(Lineage::Binary) if !matches!(args["mode"].as_f64(), Some(0. | 1. | 2.)) => {
                    return false;
                }
                Some(Lineage::Piece) => {
                    if !member(&args["face"]) {
                        return false;
                    }
                    1
                }
                Some(Lineage::Edges) => {
                    if EdgeMembers::from_args(args).is_none() {
                        return false;
                    }
                    3
                }
                Some(Lineage::Bores) => {
                    if !member(&args["support"])
                        || !centres(&args["centres"])
                        || !matches!(args["through"].as_f64(), Some(0. | 1.))
                    {
                        return false;
                    }
                    2
                }
                Some(Lineage::Sections | Lineage::Profile | Lineage::Openings | Lineage::Draft) => {
                    return false;
                }
                _ => 0,
            };
            self.ports.len() + extra == values.len()
                && self.ports.keys().all(|key| {
                    values
                        .get(key)
                        .and_then(Value::as_f64)
                        .is_some_and(f64::is_finite)
                })
        })
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum RegistryError {
    InvalidDescriptor(String),
    DuplicateOwner(String),
    UnknownOperation(String),
    UnsupportedVersion(String, u32),
    MissingPort(String),
    UnknownPort(String),
    InvalidNumber(String),
}

impl std::fmt::Display for RegistryError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidDescriptor(name) => write!(f, "operation.invalid_descriptor {name}"),
            Self::DuplicateOwner(name) => write!(f, "operation.duplicate_owner {name}"),
            Self::UnknownOperation(name) => write!(f, "feature.unsupported {name}"),
            Self::UnsupportedVersion(name, version) => {
                write!(f, "operation.unsupported_version {name} {version}")
            }
            Self::MissingPort(name) => write!(f, "feature.missing_port {name}"),
            Self::UnknownPort(name) => write!(f, "feature.unknown_port {name}"),
            Self::InvalidNumber(name) => write!(f, "feature.invalid_number {name}"),
        }
    }
}
impl std::error::Error for RegistryError {}

#[derive(Clone, Debug, PartialEq)]
struct Registration {
    owner: String,
    descriptor: Descriptor,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Invocation {
    registration: Arc<Registration>,
    pub(crate) feature: String,
    pub(crate) source: Option<Arc<Source>>,
    openings: Vec<RefId>,
    selection: Option<Arc<FaceSelection>>,
    bores: Option<Arc<BoreSelection>>,
    edges: Option<Arc<EdgeSelection>>,
    args: Value,
}

#[derive(Debug, Serialize)]
pub struct Refusal {
    pub code: String,
    pub feature_id: String,
    pub parameters: Value,
}

impl Refusal {
    pub fn message_nl(&self) -> String {
        if matches!(
            self.code.as_str(),
            "feature.fillet.refused" | "feature.chamfer.refused"
        ) {
            let p = &self.parameters;
            let mm = |key: &str| p[key].as_f64().map(|n| n.to_string().replace('.', ","));
            let operation = if let Some(radius) = mm("radius_mm") {
                format!("Afronden met straal {radius} mm")
            } else if let (Some(a), Some(b)) = (mm("distance_mm"), mm("second_mm")) {
                format!("Afschuinen met afstanden {a} mm en {b} mm")
            } else {
                "De randbewerking".into()
            };
            let edges = p["failed_edge"]
                .as_str()
                .map(str::to_owned)
                .unwrap_or_else(|| {
                    p["edges"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(Value::as_str)
                        .collect::<Vec<_>>()
                        .join(", ")
                });
            return format!(
                "{operation} is niet gelukt bij {edges}. Controleer de maat en de aangrenzende vlakken. Het model is ongewijzigd."
            );
        }
        if self.code == "feature.face-hole.refused"
            && let Some(number) = self.parameters["diameter_mm"].as_f64()
        {
            let d = number.to_string().replace('.', ",");
            return format!(
                "Boren met diameter {d} mm is niet gelukt. Controleer het intreevlak, de middelpunten en de diepte. Het model is ongewijzigd."
            );
        }
        if self.code == "feature.offset.refused"
            && let Some(number) = self.parameters["signed_distance_mm"].as_f64()
        {
            let d = number.abs().to_string().replace('.', ",");
            let side = if number < 0. {
                "binnenkant"
            } else {
                "buitenkant"
            };
            return format!(
                "De {side} kon niet {d} mm worden verplaatst. Controleer de afstand en de overgangen. Het model is ongewijzigd."
            );
        }
        if self.code == "feature.draft.refused"
            && let Some(number) = self.parameters["angle_deg"].as_f64()
        {
            let angle = number.abs().to_string().replace('.', ",");
            let direction = if number < 0. { "buiten" } else { "binnen" };
            let subject = if self.parameters["faces"]
                .as_array()
                .is_some_and(|v| v.len() > 1)
            {
                "De gekozen wanden konden"
            } else {
                "De gekozen wand kon"
            };
            let support = if self.parameters.get("neutral_edge").is_some() {
                "de vaste rand"
            } else {
                "het neutrale vlak"
            };
            return format!(
                "{subject} niet {angle}° naar {direction} kantelen. Controleer {support} en de trekrichting. Het model is ongewijzigd."
            );
        }
        if self.code == "feature.shell.refused"
            && let Some(number) = self.parameters["thickness_mm"].as_f64()
        {
            let t = number.to_string().replace('.', ",");
            return format!(
                "Uithollen met een wand van {t} mm is niet gelukt. Controleer de openingen en de wanddikte. Het model is ongewijzigd."
            );
        }
        format!(
            "Bewerking {} is geweigerd. Het model is ongewijzigd.",
            self.feature_id
        )
    }
}

impl Invocation {
    pub fn openings(&self) -> &[RefId] {
        &self.openings
    }

    pub fn selection(&self) -> Option<&FaceSelection> {
        self.selection.as_deref()
    }

    pub fn bores(&self) -> Option<&BoreSelection> {
        self.bores.as_deref()
    }

    pub fn edges(&self) -> Option<&EdgeSelection> {
        self.edges.as_deref()
    }

    pub(crate) fn refused(&self) -> KernelError {
        self.refusal(None)
    }

    pub(crate) fn refused_edge(&self, group: usize, fragment: usize) -> KernelError {
        self.refusal(Some((group, fragment)))
    }

    fn refusal(&self, failure: Option<(usize, usize)>) -> KernelError {
        let name = self.name().strip_prefix("opus.").unwrap_or(self.name());
        KernelError::Refused(Box::new(Refusal {
            code: format!("feature.{name}.refused"),
            feature_id: self.feature.clone(),
            parameters: if let Some(selected) = self.edges() {
                let mut p = serde_json::json!({
                    "edges":selected.edges.iter().map(RefId::name).collect::<Vec<_>>(),
                    "supports":selected.supports.iter().map(RefId::name).collect::<Vec<_>>(),
                });
                if let Some(radius) = self.args.get("radius") {
                    p["radius_mm"] = radius.clone();
                } else {
                    p["distance_mm"] = self.args["distance"].clone();
                    p["second_mm"] = self.args["second"].clone();
                }
                if let Some((group, fragment)) = failure {
                    p["failed_edge"] = Value::from(selected.edges[group].name());
                    p["fragment"] = Value::from(fragment);
                }
                p
            } else if let Some(selected) = self.selection() {
                let (key, support) = match &selected.neutral {
                    Neutral::Edge(id) => ("neutral_edge", id),
                    Neutral::Plane(id) => ("neutral_plane", id),
                };
                serde_json::json!({
                    "faces":selected.faces.iter().map(RefId::name).collect::<Vec<_>>(),
                    (key):support.name(),
                    "pull_direction":[self.args["dx"],self.args["dy"],self.args["dz"]],
                    "angle_deg":self.args["angle"],
                    "side":if self.args["angle"].as_f64().is_some_and(|a| a < 0.) {"outward"}else{"inward"}
                })
            } else if let Some(selected) = self.bores() {
                serde_json::json!({
                    "support":selected.support.name(),
                    "centres":selected.centres.iter().map(|(id, at)|serde_json::json!({"id":id,"at":at})).collect::<Vec<_>>(),
                    "diameter_mm":self.args["diameter"],
                    "depth_mm":self.args["depth"],
                    "through":self.args["through"].as_f64()==Some(1.),
                })
            } else if self.descriptor().lineage == Some(Lineage::Offset) {
                serde_json::json!({
                    "signed_distance_mm": self.args["distance"],
                    "side": if self.args["distance"].as_f64().is_some_and(|d| d < 0.) {"inward"}else{"outward"},
                    "transition": if self.args["round"].as_f64()==Some(1.) {"round"}else{"sharp"},
                })
            } else {
                serde_json::json!({
                    "thickness_mm":self.args["thickness"],
                    "side":if self.args["outward"].as_f64()==Some(1.) {"outward"}else{"inward"},
                    "open_faces":self.openings.iter().map(RefId::name).collect::<Vec<_>>(),
                })
            },
        }))
    }
    pub(crate) fn descriptor(&self) -> &Descriptor {
        &self.registration.descriptor
    }
    pub fn source_id(&self) -> Option<&str> {
        (self.source.is_some()
            || !self.openings.is_empty()
            || self.selection.is_some()
            || self.bores.is_some()
            || self.edges.is_some()
            || self.descriptor().lineage == Some(Lineage::Offset))
        .then_some(self.feature.as_str())
    }
    pub fn owner(&self) -> &str {
        &self.registration.owner
    }
    pub fn name(&self) -> &str {
        &self.registration.descriptor.name
    }
    pub fn version(&self) -> u32 {
        self.registration.descriptor.version
    }
    pub fn args(&self) -> &Value {
        &self.args
    }

    /// Preview ordered connectors without scheduling native geometry.
    pub fn connectors(&self) -> Option<Vec<[[f64; 3]; 2]>> {
        if self.descriptor().lineage != Some(Lineage::Sections) {
            return None;
        }
        let contours: Path = serde_json::from_value(self.args["sections"].clone()).ok()?;
        Some(
            contours
                .windows(2)
                .flat_map(|w| w[0].iter().zip(&w[1]).map(|(&a, &b)| [a, b]))
                .collect(),
        )
    }
}

#[derive(Clone, Default, Debug)]
pub struct Registry(BTreeMap<String, Arc<Registration>>);

impl Registry {
    pub fn register(&mut self, owner: &str, descriptor: Descriptor) -> Result<(), RegistryError> {
        let ident = |s: &str| {
            !s.is_empty()
                && s.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
        };
        // Require a namespace. Built-ins can never be silently shadowed.
        if owner.trim().is_empty()
            || descriptor.version == 0
            || !descriptor.name.contains('.')
            || !descriptor.name.split('.').all(ident)
            || (descriptor.lineage == Some(Lineage::Binary)
                && (descriptor.ports.len() != 1
                    || descriptor.ports.get("mode") != Some(&Unit::Scalar)))
            || (descriptor.lineage == Some(Lineage::Piece) && !descriptor.ports.is_empty())
            || (descriptor.lineage == Some(Lineage::Pattern)
                && descriptor.ports.get("count") != Some(&Unit::Scalar))
            || (descriptor.lineage == Some(Lineage::Profile)
                && (descriptor.ports.contains_key("profile")
                    || descriptor.ports.contains_key("path")))
            || (descriptor.lineage == Some(Lineage::Sections)
                && descriptor.ports.contains_key("sections"))
            || (descriptor.lineage == Some(Lineage::Offset)
                && (descriptor.ports.get("distance") != Some(&Unit::Length)
                    || descriptor.ports.get("round") != Some(&Unit::Scalar)))
            || (descriptor.lineage == Some(Lineage::Bores)
                && (descriptor.ports.contains_key("support")
                    || descriptor.ports.contains_key("centres")
                    || descriptor.ports.get("diameter") != Some(&Unit::Length)
                    || descriptor.ports.get("depth") != Some(&Unit::Length)
                    || descriptor.ports.get("through") != Some(&Unit::Scalar)))
            || (descriptor.lineage == Some(Lineage::Edges)
                && !(descriptor.ports.len() == 1
                    && descriptor.ports.get("radius") == Some(&Unit::Length)
                    || descriptor.ports.len() == 2
                        && descriptor.ports.get("distance") == Some(&Unit::Length)
                        && descriptor.ports.get("second") == Some(&Unit::Length)))
            || (descriptor.lineage == Some(Lineage::Draft)
                && (["faces", "neutral", "neutral_plane", "neutral_edge"]
                    .iter()
                    .any(|k| descriptor.ports.contains_key(*k))
                    || descriptor.ports.get("angle") != Some(&Unit::Angle)
                    || ["dx", "dy", "dz"]
                        .iter()
                        .any(|k| descriptor.ports.get(*k) != Some(&Unit::Scalar))))
            || (descriptor.lineage == Some(Lineage::Openings)
                && (descriptor.ports.contains_key("openings")
                    || descriptor.ports.contains_key("open_faces")
                    || descriptor.ports.get("thickness") != Some(&Unit::Length)
                    || descriptor.ports.get("outward") != Some(&Unit::Scalar)))
            || descriptor.ports.keys().any(|key| !ident(key))
        {
            return Err(RegistryError::InvalidDescriptor(descriptor.name));
        }
        match self.0.entry(descriptor.name.clone()) {
            Entry::Occupied(_) => Err(RegistryError::DuplicateOwner(descriptor.name)),
            Entry::Vacant(slot) => {
                slot.insert(Arc::new(Registration {
                    owner: owner.to_owned(),
                    descriptor,
                }));
                Ok(())
            }
        }
    }
    fn lookup(&self, name: &str, version: u32) -> Result<&Arc<Registration>, RegistryError> {
        let route = self
            .0
            .get(name)
            .ok_or_else(|| RegistryError::UnknownOperation(name.into()))?;
        if route.descriptor.version != version {
            return Err(RegistryError::UnsupportedVersion(name.into(), version));
        }
        Ok(route)
    }
    pub fn descriptor(&self, name: &str, version: u32) -> Result<&Descriptor, RegistryError> {
        Ok(&self.lookup(name, version)?.descriptor)
    }
    pub fn entries(&self) -> impl Iterator<Item = (&str, &Descriptor)> {
        self.0
            .values()
            .map(|route| (route.owner.as_str(), &route.descriptor))
    }
    pub fn bind(
        &self,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
    ) -> Result<Operation, RegistryError> {
        self.bind_feature(name, name, version, values)
    }

    /// The feature ID belongs to the document, never to the native implementation.
    pub fn bind_feature(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
    ) -> Result<Operation, RegistryError> {
        self.bind_input(feature, name, version, values, None)
    }

    pub fn bind_input(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
        input: Option<ProfileInput<'_>>,
    ) -> Result<Operation, RegistryError> {
        self.bind_structured(
            feature,
            name,
            version,
            values,
            input.map(StructuredInput::Path),
        )
    }

    pub fn bind_sections(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
        sections: Vec<SectionInput>,
    ) -> Result<Operation, RegistryError> {
        self.bind_structured(
            feature,
            name,
            version,
            values,
            Some(StructuredInput::Sections(sections)),
        )
    }

    pub fn bind_faces(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
        selection: FaceSelection,
    ) -> Result<Operation, RegistryError> {
        self.bind_structured(
            feature,
            name,
            version,
            values,
            Some(StructuredInput::Faces(selection)),
        )
    }

    pub fn bind_bores(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
        selection: BoreSelection,
    ) -> Result<Operation, RegistryError> {
        self.bind_structured(
            feature,
            name,
            version,
            values,
            Some(StructuredInput::Bores(selection)),
        )
    }

    pub fn bind_edges(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        mut values: BTreeMap<String, f64>,
        selection: EdgeSelection,
    ) -> Result<Operation, RegistryError> {
        let schema = self.descriptor(name, version)?;
        if schema.lineage == Some(Lineage::Edges)
            && schema.ports.contains_key("second")
            && let Some(&first) = values.get("distance")
        {
            values.entry("second".into()).or_insert(first);
        }
        self.bind_structured(
            feature,
            name,
            version,
            values,
            Some(StructuredInput::Edges(selection)),
        )
    }

    pub fn bind_openings(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
        openings: Vec<RefId>,
    ) -> Result<Operation, RegistryError> {
        self.bind_structured(
            feature,
            name,
            version,
            values,
            Some(StructuredInput::Openings(openings)),
        )
    }

    fn bind_structured(
        &self,
        feature: &str,
        name: &str,
        version: u32,
        values: BTreeMap<String, f64>,
        input: Option<StructuredInput<'_>>,
    ) -> Result<Operation, RegistryError> {
        let route = self.lookup(name, version)?;
        if feature.is_empty() {
            return Err(RegistryError::InvalidDescriptor(feature.into()));
        }
        for (port, value) in &values {
            route.descriptor.unit(port)?;
            if !value.is_finite() {
                return Err(RegistryError::InvalidNumber(port.clone()));
            }
        }
        for port in route.descriptor.ports.keys() {
            if !values.contains_key(port) {
                return Err(RegistryError::MissingPort(port.clone()));
            }
        }
        if route.descriptor.lineage == Some(Lineage::Offset) && !matches!(values["round"], 0. | 1.)
        {
            return Err(RegistryError::InvalidNumber("round".into()));
        }
        if route.descriptor.lineage == Some(Lineage::Binary)
            && !matches!(values["mode"], 0. | 1. | 2.)
        {
            return Err(RegistryError::InvalidNumber("mode".into()));
        }
        let mut args = Value::Object(
            values
                .into_iter()
                .map(|(k, v)| (k, Value::from(v)))
                .collect(),
        );
        let mut openings = Vec::new();
        let mut selection = None;
        let mut bores = None;
        let mut edges = None;
        let source = match (route.descriptor.lineage, input) {
            (Some(Lineage::Edges), Some(StructuredInput::Edges(s))) => {
                if !(1..=256).contains(&s.edges.len()) {
                    return Err(RegistryError::InvalidDescriptor("edges".into()));
                }
                if !s.supports.is_empty()
                    && (s.supports.len() != s.edges.len() || args.get("radius").is_some())
                {
                    return Err(RegistryError::InvalidDescriptor("supports".into()));
                }
                if s.supports.is_empty() && args["distance"] != args["second"] {
                    return Err(RegistryError::MissingPort("supports".into()));
                }
                edges = Some(Arc::new(s));
                None
            }
            (Some(Lineage::Edges), None) => return Err(RegistryError::MissingPort("edges".into())),
            (_, Some(StructuredInput::Edges(_))) => {
                return Err(RegistryError::UnknownPort("edges".into()));
            }
            (Some(Lineage::Bores), Some(StructuredInput::Bores(s))) => {
                let mut ids = std::collections::BTreeSet::new();
                if !(1..=256).contains(&s.centres.len())
                    || s.centres.iter().any(|(id, at)| {
                        id.trim().is_empty() || !ids.insert(id) || !at.iter().all(|v| v.is_finite())
                    })
                {
                    return Err(RegistryError::InvalidDescriptor("centres".into()));
                }
                if !matches!(args["through"].as_f64(), Some(0. | 1.)) {
                    return Err(RegistryError::InvalidNumber("through".into()));
                }
                // Persistent identities and support provenance are part of
                // invocation equality, never of the native argument payload.
                args["centres"] =
                    serde_json::json!(s.centres.iter().map(|(_, p)| p).collect::<Vec<_>>());
                bores = Some(Arc::new(s));
                None
            }
            (Some(Lineage::Bores), None) => {
                return Err(RegistryError::MissingPort("support".into()));
            }
            (_, Some(StructuredInput::Bores(_))) => {
                return Err(RegistryError::UnknownPort("centres".into()));
            }
            (Some(Lineage::Draft), Some(StructuredInput::Faces(s))) => {
                if !(1..=256).contains(&s.faces.len()) {
                    return Err(RegistryError::InvalidDescriptor("faces".into()));
                }
                selection = Some(Arc::new(s));
                None
            }
            (Some(Lineage::Draft), None) => return Err(RegistryError::MissingPort("faces".into())),
            (_, Some(StructuredInput::Faces(_))) => {
                return Err(RegistryError::UnknownPort("faces".into()));
            }
            (Some(Lineage::Openings), Some(StructuredInput::Openings(faces))) => {
                if !(1..=256).contains(&faces.len()) {
                    return Err(RegistryError::InvalidDescriptor("open_faces".into()));
                }
                if !matches!(args["outward"].as_f64(), Some(0. | 1.)) {
                    return Err(RegistryError::InvalidNumber("outward".into()));
                }
                openings = faces;
                None
            }
            (Some(Lineage::Openings), None) => {
                return Err(RegistryError::MissingPort("open_faces".into()));
            }
            (_, Some(StructuredInput::Openings(_))) => {
                return Err(RegistryError::UnknownPort("open_faces".into()));
            }
            (Some(Lineage::Sections), Some(StructuredInput::Sections(rows))) => {
                let source = paired_sections(rows, &mut args)?;
                if !route.descriptor.accepts(&args) {
                    return Err(RegistryError::InvalidNumber("sections".into()));
                }
                Some(Arc::new(source))
            }
            (Some(Lineage::Sections), None) => {
                return Err(RegistryError::MissingPort("sections".into()));
            }
            (_, Some(StructuredInput::Sections(_))) => {
                return Err(RegistryError::UnknownPort("sections".into()));
            }
            (Some(Lineage::Profile), Some(StructuredInput::Path(p))) => {
                if p.entities.len() != p.points.len()
                    || p.entities.iter().any(String::is_empty)
                    || p.entities
                        .iter()
                        .collect::<std::collections::BTreeSet<_>>()
                        .len()
                        != p.entities.len()
                {
                    return Err(RegistryError::InvalidDescriptor("profile".into()));
                }
                args["profile"] = serde_json::json!(p.points);
                args["path"] = serde_json::json!(p.path);
                if !route.descriptor.accepts(&args) {
                    return Err(RegistryError::InvalidNumber("profile_or_path".into()));
                }
                Some(Arc::new(Source {
                    entities: p.entities.to_vec(),
                    points: p.points.to_vec(),
                    sections: Vec::new(),
                }))
            }
            (Some(Lineage::Profile), None) => {
                return Err(RegistryError::MissingPort("path".into()));
            }
            (_, Some(_)) => return Err(RegistryError::UnknownPort("path".into())),
            (_, None) => None,
        };
        Ok(Operation::Registered(Invocation {
            registration: route.clone(),
            feature: feature.into(),
            source,
            openings,
            selection,
            bores,
            edges,
            args,
        }))
    }
    /// Recheck owner, schema and version after replacement of a worker.
    pub fn accepts(&self, req: &Invocation) -> bool {
        self.0.get(req.name()) == Some(&req.registration)
    }
}

/// Read the catalogue from the selected, supervised worker.
pub fn available() -> Result<Registry, KernelError> {
    let _slot = budget::caller()?;
    remote::registry()
}
