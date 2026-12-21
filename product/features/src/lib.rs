#![forbid(unsafe_code)]
//! Resolve parametric feature ports and evaluate their ordered body dependencies.
use opus_core::{Dimension, Expression, evaluate, resolve};
pub mod bodies;
mod document;
pub use document::DocumentSteps;
mod lane;
pub mod parallel;
pub mod placement;
pub use lane::History;
use opus_kernel::registry::{self, Registry, Unit};
use opus_kernel::{
    Body, Finish, Kernel, KernelIdentity, Operation, RefId, ReferenceBody, finish_reference,
};
use opus_sketch::Sketch;
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;

type Result<T> = std::result::Result<T, Box<dyn Error>>;
pub type Steps = Vec<(String, Operation)>;
pub struct Stage<B = Body> {
    pub body: B,
    selection: Option<RefId>,
    pub origin: (String, Vec<String>),
    identity: KernelIdentity,
    ports: std::sync::Arc<std::sync::OnceLock<Evidence>>,
}
impl<B> std::ops::Deref for Stage<B> {
    type Target = B;
    fn deref(&self) -> &B {
        &self.body
    }
}
#[derive(Clone)]
pub struct Evidence {
    pub encoding: KernelIdentity,
    pub brep: Vec<u8>,
    pub names: opus_kernel::NamedPorts,
    pub origin: (String, Vec<String>),
}
impl Evidence {
    pub fn equivalent(&self, b: &Self) -> bool {
        self.encoding == b.encoding
            && self.brep == b.brep
            && self.origin == b.origin
            && self.names.len() == b.names.len()
            && self.names.iter().all(|(k, a)| {
                b.names.get(k).is_some_and(|p| {
                    a.indices == p.indices
                        && a.history == p.history
                        && a.status == p.status
                        && a.provenance == p.provenance
                })
            })
    }
}
impl<B: ReferenceBody> Stage<B> {
    pub fn evidence(&self, k: &impl Kernel<Body = B>) -> Result<&Evidence> {
        if self.identity != k.identity() {
            return Err("feature.kernel_mismatch".into());
        }
        if self.ports.get().is_none() {
            let e = Evidence {
                encoding: self.identity,
                brep: k.serialize(self)?,
                names: self.ports()?,
                origin: self.origin.clone(),
            };
            let _ = self.ports.set(e);
        }
        Ok(self.ports.get().unwrap())
    }
}

#[derive(Deserialize)]
pub struct Part {
    pub parameters: Vec<(String, Expression)>,
    #[serde(default)]
    bodies: Vec<document::Stock>,
    sketch: Sketch,
    profile: Vec<String>,
    features: Vec<Feature>,
}
#[derive(Clone, PartialEq, Deserialize)]
struct Feature {
    id: String,
    kind: String,
    operation_version: Option<u32>,
    values: Option<Vec<(String, Option<Expression>)>>,
    body_id: Option<String>,
    command: Option<bodies::Combine>,
    anchor: Option<String>,
    path: Option<Vec<Vec<[Expression; 3]>>>,
    sections: Option<Vec<Section>>,
    open_faces: Option<Vec<RefId>>,
    edges: Option<Vec<RefId>>,
    supports: Option<Vec<RefId>>,
    faces: Option<Vec<RefId>>,
    neutral_edge: Option<RefId>,
    neutral_plane: Option<RefId>,
    support: Option<RefId>,
    centres: Option<Vec<Centre>>,
    #[serde(default)]
    suppressed: bool,
}
#[derive(Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
struct Centre {
    id: String,
    at: [Expression; 3],
}
#[derive(Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
struct Section {
    id: String,
    order: Vec<String>,
    start: String,
    links: Vec<[String; 2]>,
    origin: [Expression; 3],
    scale: Expression,
}

impl Section {
    fn resolve(
        &self,
        points: &BTreeMap<&String, &[f64; 2]>,
        table: &BTreeMap<String, opus_core::Quantity>,
    ) -> Result<registry::SectionInput> {
        let k = resolve(&self.scale, table, Dimension::Scalar)?;
        if k <= 0. || !(3..=256).contains(&self.order.len()) || self.links.len() > 256 {
            return Err("feature.invalid_section".into());
        }
        let [x, y, z] = &self.origin;
        let mm = |v| resolve(v, table, Dimension::Length);
        let (x, y, z) = (mm(x)?, mm(y)?, mm(z)?);
        let coordinates = self
            .order
            .iter()
            .map(|name| {
                let [u, v] = points.get(name).ok_or("sketch.unknown_point")?;
                Ok((name.clone(), [x + k * u, y + k * v, z]))
            })
            .collect::<Result<Vec<_>>>()?;
        Ok(registry::SectionInput {
            id: self.id.clone(),
            start: self.start.clone(),
            links: self.links.clone(),
            points: coordinates,
        })
    }
}
impl Part {
    pub fn parallel_width(&self) -> Result<usize> {
        let available = std::thread::available_parallelism().map_or(1, usize::from);
        Ok(self.sketch.islands()?.len().max(1).min(available))
    }
    pub fn edit(&mut self, name: &str, value: Expression) -> Result<()> {
        self.parameters
            .iter_mut()
            .find(|(k, _)| k == name)
            .ok_or("parameter.unknown")?
            .1 = value;
        Ok(())
    }
    pub fn steps(&self) -> Result<DocumentSteps> {
        self.resolve_steps(false)
    }
    pub fn fresh_steps(&self) -> Result<DocumentSteps> {
        self.resolve_steps(true)
    }
    /// Resolve extensions against a supplied worker catalogue. This also
    /// allows other headless kernels to use exactly the same document parser.
    pub fn steps_with_registry(&self, registry: &Registry) -> Result<DocumentSteps> {
        self.resolve_from(false, Some(registry))
    }
    fn resolve_steps(&self, cold: bool) -> Result<DocumentSteps> {
        self.resolve_from(cold, None)
    }
    fn resolve_from(&self, cold: bool, registry: Option<&Registry>) -> Result<DocumentSteps> {
        let table = evaluate(&self.parameters)?;
        let profile = if !self.bodies.is_empty() && self.profile.is_empty() {
            Vec::new()
        } else if cold {
            self.sketch.fresh_profile(&self.profile, &table)?
        } else {
            self.sketch.profile(&self.profile, &table)?
        };
        let steps =
            Self::resolve_registered(&self.features, &self.profile, &profile, &table, registry)?;
        DocumentSteps::resolve(self, steps, &table)
    }
    fn resolve_features(
        features: &[Feature],
        entity_ids: &[String],
        profile: &[[f64; 2]],
        table: &BTreeMap<String, opus_core::Quantity>,
    ) -> Result<Steps> {
        Self::resolve_registered(features, entity_ids, profile, table, None)
    }
    fn resolve_registered(
        features: &[Feature],
        entity_ids: &[String],
        profile: &[[f64; 2]],
        table: &BTreeMap<String, opus_core::Quantity>,
        registry: Option<&Registry>,
    ) -> Result<Steps> {
        let mut discovered = None;
        let mut steps = Vec::new();
        let mut ids = BTreeSet::new();
        for f in features {
            if !ids.insert(&f.id) {
                return Err("feature.duplicate_id".into());
            }
            if f.suppressed {
                continue;
            }
            let version = f.operation_version.unwrap_or(1);
            let has_selection =
                f.faces.is_some() || f.neutral_edge.is_some() || f.neutral_plane.is_some();
            let has_centres = f.centres.is_some() || f.support.is_some();
            let has_edges = f.edges.is_some() || f.supports.is_some();
            if f.command.is_some() && !f.kind.contains('.') {
                return Err("feature.unexpected_command".into());
            }
            if f.kind.contains('.') {
                if f.anchor.is_some() {
                    return Err("feature.unsupported_anchor".into());
                }
                let index = match registry {
                    Some(value) => value,
                    None => {
                        if discovered.is_none() {
                            discovered = Some(registry::available()?);
                        }
                        discovered.as_ref().unwrap()
                    }
                };
                let descriptor = index.descriptor(&f.kind, version)?;
                if descriptor.lineage == Some(registry::Lineage::Binary) {
                    let c = f.command.as_ref().ok_or("feature.missing_command")?;
                    if c.id != f.id
                        || f.body_id.is_some()
                        || f.values.as_ref().is_some_and(|v| !v.is_empty())
                        || has_edges
                        || has_centres
                        || has_selection
                        || f.open_faces.is_some()
                        || f.path.is_some()
                        || f.sections.is_some()
                    {
                        return Err("feature.conflicting_inputs".into());
                    }
                    steps.push((
                        f.id.clone(),
                        index.bind_feature(&f.id, &f.kind, version, c.mode.arguments())?,
                    ));
                    continue;
                }
                if f.command.is_some() {
                    return Err("feature.unexpected_command".into());
                }
                let mut args = BTreeMap::new();
                for (port, expr) in f.values.as_ref().ok_or("feature.missing_values")? {
                    let unit = match descriptor.unit(port)? {
                        Unit::Scalar => Dimension::Scalar,
                        Unit::Length => Dimension::Length,
                        Unit::Angle => Dimension::Angle,
                    };
                    let input = expr
                        .as_ref()
                        .ok_or_else(|| format!("feature.missing_port {port}"))?;
                    let value = resolve(input, table, unit)?;
                    if args.insert(port.clone(), value).is_some() {
                        return Err("feature.duplicate_port".into());
                    }
                }
                if has_edges {
                    if has_centres
                        || has_selection
                        || f.open_faces.is_some()
                        || f.path.is_some()
                        || f.sections.is_some()
                    {
                        return Err("feature.conflicting_inputs".into());
                    }
                    let edges = f.edges.clone().ok_or("feature.missing_port edges")?;
                    if f.supports.as_ref().is_some_and(|s| s.len() != edges.len()) {
                        return Err("feature.invalid_supports".into());
                    }
                    let selected = registry::EdgeSelection {
                        edges,
                        supports: f.supports.clone().unwrap_or_default(),
                    };
                    let op = index.bind_edges(&f.id, &f.kind, version, args, selected)?;
                    steps.push((f.id.clone(), op));
                    continue;
                }
                if has_centres {
                    if has_selection
                        || f.open_faces.is_some()
                        || f.path.is_some()
                        || f.sections.is_some()
                    {
                        return Err("feature.conflicting_inputs".into());
                    }
                    let support = f.support.clone().ok_or("feature.missing_port support")?;
                    let centres = f.centres.as_ref().ok_or("feature.missing_port centres")?;
                    if !(1..=256).contains(&centres.len()) {
                        return Err("feature.invalid_centres".into());
                    }
                    let mm = |v| resolve(v, table, Dimension::Length);
                    let centres = centres
                        .iter()
                        .map(|centre| {
                            let [x, y, z] = &centre.at;
                            Ok((centre.id.clone(), [mm(x)?, mm(y)?, mm(z)?]))
                        })
                        .collect::<Result<Vec<_>>>()?;
                    let selected = registry::BoreSelection { support, centres };
                    let op = index.bind_bores(&f.id, &f.kind, version, args, selected)?;
                    steps.push((f.id.clone(), op));
                    continue;
                }
                if has_selection {
                    if f.open_faces.is_some() || f.path.is_some() || f.sections.is_some() {
                        return Err("feature.conflicting_inputs".into());
                    }
                    let faces = f.faces.clone().ok_or("feature.missing_port faces")?;
                    let neutral = match (&f.neutral_edge, &f.neutral_plane) {
                        (Some(r), None) => registry::Neutral::Edge(r.clone()),
                        (None, Some(r)) => registry::Neutral::Plane(r.clone()),
                        (None, None) => return Err("feature.missing_port neutral".into()),
                        _ => return Err("feature.conflicting_inputs".into()),
                    };
                    let selected = registry::FaceSelection { faces, neutral };
                    steps.push((
                        f.id.clone(),
                        index.bind_faces(&f.id, &f.kind, version, args, selected)?,
                    ));
                    continue;
                }
                if let Some(openings) = &f.open_faces {
                    if f.path.is_some() || f.sections.is_some() {
                        return Err("feature.conflicting_inputs".into());
                    }
                    let op =
                        index.bind_openings(&f.id, &f.kind, version, args, openings.clone())?;
                    steps.push((f.id.clone(), op));
                    continue;
                }
                if let Some(sections) = &f.sections {
                    if f.path.is_some() || !(2..=32).contains(&sections.len()) {
                        return Err("feature.invalid_sections".into());
                    }
                    let points = entity_ids.iter().zip(profile).collect();
                    let rows = sections
                        .iter()
                        .map(|s| s.resolve(&points, table))
                        .collect::<Result<_>>()?;
                    let op = index.bind_sections(&f.id, &f.kind, version, args, rows)?;
                    steps.push((f.id.clone(), op));
                    continue;
                }
                let path = f
                    .path
                    .as_ref()
                    .map(|spans| -> Result<registry::Path> {
                        spans
                            .iter()
                            .map(|span| {
                                span.iter()
                                    .map(|[x, y, z]| {
                                        Ok([
                                            resolve(x, table, Dimension::Length)?,
                                            resolve(y, table, Dimension::Length)?,
                                            resolve(z, table, Dimension::Length)?,
                                        ])
                                    })
                                    .collect()
                            })
                            .collect()
                    })
                    .transpose()?;
                let input = path.as_ref().map(|path| registry::ProfileInput {
                    entities: entity_ids,
                    points: profile,
                    path,
                });
                steps.push((
                    f.id.clone(),
                    index.bind_input(&f.id, &f.kind, version, args, input)?,
                ));
                continue;
            }
            if f.path.is_some() {
                return Err("feature.unknown_port path".into());
            }
            if has_edges {
                return Err("feature.unknown_port edges".into());
            }
            if has_centres {
                return Err("feature.unknown_port centres".into());
            }
            if f.sections.is_some() {
                return Err("feature.unknown_port sections".into());
            }
            if has_selection {
                return Err("feature.unknown_port faces".into());
            }
            if f.open_faces.is_some() {
                return Err("feature.unknown_port open_faces".into());
            }
            if version != 1 {
                return Err(
                    registry::RegistryError::UnsupportedVersion(f.kind.clone(), version).into(),
                );
            }
            let mut ports = BTreeMap::new();
            for (name, expr) in f.values.as_ref().ok_or("feature.missing_values")? {
                let dim = match name.as_str() {
                    "angle_degrees" => Dimension::Angle,
                    "count" => Dimension::Scalar,
                    _ => Dimension::Length,
                };
                let value = expr.as_ref().map(|e| resolve(e, table, dim)).transpose()?;
                if ports.insert(name.as_str(), value).is_some() {
                    return Err("feature.duplicate_port".into());
                }
            }
            let mut op = operation(profile, &f.kind, f.anchor.as_deref(), ports)?;
            if let Operation::Extrude { entities, .. } | Operation::Revolve { entities, .. } =
                &mut op
            {
                *entities = entity_ids.to_vec();
            }
            steps.push((f.id.clone(), op));
        }
        Ok(steps)
    }
}
type Ports<'a> = BTreeMap<&'a str, Option<f64>>;
fn take(ports: &mut Ports<'_>, name: &str) -> Result<f64> {
    ports
        .remove(name)
        .flatten()
        .ok_or_else(|| format!("feature.missing_port {name}").into())
}

fn operation(
    profile: &[[f64; 2]],
    kind: &str,
    anchor: Option<&str>,
    mut ports: Ports<'_>,
) -> Result<Operation> {
    let op = match kind {
        "extrude" => Operation::Extrude {
            entities: vec![],
            profile: profile.to_vec(),
            height: take(&mut ports, "height")?,
        },
        "revolve" => Operation::Revolve {
            entities: vec![],
            profile: profile.to_vec(),
            degrees: take(&mut ports, "angle_degrees")?,
        },
        "hole" | "pattern" => {
            if !RefId::accepts_stock_plane(anchor) {
                return Err("feature.unresolved_face".into());
            }
            let x = take(&mut ports, "x")?;
            let y = take(&mut ports, "y")?;
            let diameter = take(&mut ports, "diameter")?;
            let depth = ports.remove("depth").flatten();
            let centers = if kind == "pattern" {
                let n = take(&mut ports, "count")?;
                let dx = take(&mut ports, "step_x")?;
                let dy = take(&mut ports, "step_y")?;
                if n < 1. || n.fract() != 0. || (n > 1. && dx == 0. && dy == 0.) {
                    return Err("feature.invalid_pattern".into());
                }
                let mut pts = Vec::new();
                pts.try_reserve_exact(n as usize)?;
                for i in 0..n as usize {
                    pts.push([x + i as f64 * dx, y + i as f64 * dy])
                }
                pts
            } else {
                vec![[x, y]]
            };
            Operation::Holes {
                centers,
                diameter,
                depth,
            }
        }
        "fillet" | "chamfer" => {
            let (finish, name) = if kind == "fillet" {
                (Finish::Fillet, "radius")
            } else {
                (Finish::Chamfer, "distance")
            };
            let edge = finish_reference(finish == Finish::Chamfer, anchor);
            Operation::Finish {
                edge,
                kind: finish,
                size: take(&mut ports, name)?,
            }
        }
        _ => return Err(format!("feature.unsupported {kind}").into()),
    };
    if !ports.is_empty() {
        return Err("feature.unknown_port".into());
    }
    Ok(op)
}

/// Positional profile commands use the same typed operations as document features.
pub fn profile_steps(
    profile: &[[f64; 2]],
    height: f64,
    kind: &str,
    arguments: &[f64],
) -> Result<Steps> {
    let names: &[&str] = match (kind, arguments.len()) {
        ("hole", 3) => &["x", "y", "diameter"],
        ("hole", 4) => &["x", "y", "diameter", "depth"],
        ("pattern", 6) => &["x", "y", "diameter", "count", "step_x", "step_y"],
        ("pattern", 7) => &["x", "y", "diameter", "count", "step_x", "step_y", "depth"],
        ("revolve", 1) => &["angle_degrees"],
        ("fillet", 1) => &["radius"],
        ("chamfer", 1) => &["distance"],
        _ => return Err("feature.arguments".into()),
    };
    let mut steps = vec![];
    if kind != "revolve" {
        steps.push((
            "extrude".into(),
            Operation::Extrude {
                entities: vec![],
                profile: profile.to_vec(),
                height,
            },
        ));
    }
    let ports = names
        .iter()
        .copied()
        .zip(arguments.iter().copied().map(Some))
        .collect();
    steps.push((kind.to_owned(), operation(profile, kind, None, ports)?));
    Ok(steps)
}
/// Raw linear steps remain available to alternate kernels. Document steps
/// additionally carry the resolved body scope, which must never be discarded.
pub trait BuildInput<K: Kernel> {
    fn execute(
        self,
        kernel: &K,
        previous: Option<&History<K::Body>>,
        checkpoint: impl FnMut() -> Result<()>,
    ) -> Result<History<K::Body>>;
}
pub fn build<K: Kernel>(
    kernel: &K,
    steps: impl BuildInput<K>,
    previous: Option<&History<K::Body>>,
) -> Result<History<K::Body>> {
    build_checked(kernel, steps, previous, || Ok(()))
}
pub fn build_checked<K: Kernel>(
    kernel: &K,
    steps: impl BuildInput<K>,
    previous: Option<&History<K::Body>>,
    checkpoint: impl FnMut() -> Result<()>,
) -> Result<History<K::Body>> {
    steps.execute(kernel, previous, checkpoint)
}
impl<K: Kernel> BuildInput<K> for Steps {
    fn execute(
        self,
        kernel: &K,
        previous: Option<&History<K::Body>>,
        checkpoint: impl FnMut() -> Result<()>,
    ) -> Result<History<K::Body>> {
        let steps = self;
        if steps.is_empty() {
            return Err("feature.empty_part".into());
        }
        // Even identical input keys must miss after a kernel/writer/tolerance change.
        let identity = kernel.identity();
        let previous = previous
            .filter(|h| h.is_linear() && h.output().is_some_and(|s| s.identity == identity));
        History::run(steps, previous, kernel, checkpoint)
    }
}
impl<B: ReferenceBody> Stage<B> {
    fn compute(
        k: &impl Kernel<Body = B>,
        id: &str,
        op: &Operation,
        parent: Option<&Self>,
        prior: Option<&Self>,
    ) -> Result<Self> {
        if matches!(op,Operation::Registered(r) if r.source_id().is_some_and(|source|source!=id)) {
            return Err("feature.source_mismatch".into());
        }
        let origin = match op.source_entities() {
            Some(entities) => (id.to_owned(), entities.to_vec()),
            None => parent.ok_or("feature.missing_parent")?.origin.clone(),
        };
        let selected;
        let mut selection = None;
        let operation = if let Operation::Finish { edge, size, kind } = op {
            let request = edge.with_previous(prior.and_then(|stage| stage.selection.as_ref()));
            let target = parent.ok_or("feature.missing_parent")?.pin(&request)?;
            selection = Some(target.clone());
            selected = Operation::Finish {
                edge: target,
                size: *size,
                kind: *kind,
            };
            &selected
        } else {
            op
        };
        let mut body = k.apply(parent.map(|s| &s.body), operation)?;
        if parent.is_none() {
            body.identify_source(id);
        }
        Ok(Self {
            body,
            selection,
            origin,
            identity: k.identity(),
            ports: Default::default(),
        })
    }
    fn same(&self, k: &impl Kernel<Body = B>, previous: &Self) -> Result<bool> {
        if self.selection != previous.selection || k.try_distinct(self, previous)? {
            return Ok(false);
        }
        Ok(self.evidence(k)?.equivalent(previous.evidence(k)?))
    }
}
