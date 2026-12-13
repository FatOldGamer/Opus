#![forbid(unsafe_code)]
//! Resolve parametric feature ports and evaluate their ordered body dependencies.
use opus_core::{Dimension, Expression, evaluate, resolve};
use opus_graph::chain::Chain;
use opus_kernel::{Body, Edge, Finish, Kernel, KernelIdentity, Operation};
use opus_sketch::Sketch;
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;

type Result<T> = std::result::Result<T, Box<dyn Error>>;
pub type Steps = Vec<(String, Operation)>;
pub type History = Chain<Operation, Stage>;
pub struct Stage {
    pub body: Body,
    pub origin: (String, Vec<String>),
    identity: KernelIdentity,
    ports: std::cell::OnceCell<Evidence>,
}
impl std::ops::Deref for Stage {
    type Target = Body;
    fn deref(&self) -> &Body {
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
                b.names
                    .get(k)
                    .is_some_and(|p| a.indices == p.indices && a.history == p.history)
            })
    }
}
impl Stage {
    pub fn evidence(&self, k: &impl Kernel) -> Result<&Evidence> {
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
    sketch: Sketch,
    profile: Vec<String>,
    features: Vec<Feature>,
}
#[derive(Deserialize)]
struct Feature {
    id: String,
    kind: String,
    values: Vec<(String, Option<Expression>)>,
    anchor: Option<String>,
    #[serde(default)]
    suppressed: bool,
}
impl Part {
    pub fn edit(&mut self, name: &str, value: Expression) -> Result<()> {
        self.parameters
            .iter_mut()
            .find(|(k, _)| k == name)
            .ok_or("parameter.unknown")?
            .1 = value;
        Ok(())
    }
    pub fn steps(&self) -> Result<Steps> {
        self.resolve_steps(false)
    }
    pub fn fresh_steps(&self) -> Result<Steps> {
        self.resolve_steps(true)
    }
    fn resolve_steps(&self, cold: bool) -> Result<Steps> {
        let table = evaluate(&self.parameters)?;
        let profile = if cold {
            self.sketch.fresh_profile(&self.profile, &table)?
        } else {
            self.sketch.profile(&self.profile, &table)?
        };
        let mut steps = Vec::new();
        let mut ids = BTreeSet::new();
        for f in &self.features {
            if !ids.insert(&f.id) {
                return Err("feature.duplicate_id".into());
            }
            if f.suppressed {
                continue;
            }
            let mut ports = BTreeMap::new();
            for (name, expr) in &f.values {
                let dim = match name.as_str() {
                    "angle_degrees" => Dimension::Angle,
                    "count" => Dimension::Scalar,
                    _ => Dimension::Length,
                };
                let value = expr.as_ref().map(|e| resolve(e, &table, dim)).transpose()?;
                if ports.insert(name.as_str(), value).is_some() {
                    return Err("feature.duplicate_port".into());
                }
            }
            let mut op = operation(&profile, &f.kind, f.anchor.as_deref(), ports)?;
            if let Operation::Extrude { entities, .. } | Operation::Revolve { entities, .. } =
                &mut op
            {
                entities.clone_from(&self.profile);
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
            if !matches!(anchor, None | Some("face" | "top")) {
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
            let (finish, name, default) = if kind == "fillet" {
                (Finish::Fillet, "radius", "rear_top")
            } else {
                (Finish::Chamfer, "distance", "front_bottom")
            };
            let edge = match anchor.unwrap_or(default) {
                "rear_top" => Edge::RearTop,
                "front_bottom" | "edge" => Edge::FrontBottom,
                _ => return Err("feature.unresolved_edge".into()),
            };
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
pub fn build(kernel: &impl Kernel, steps: Steps, previous: Option<&History>) -> Result<History> {
    build_checked(kernel, steps, previous, || Ok(()))
}
pub fn build_checked(
    kernel: &impl Kernel,
    steps: Steps,
    previous: Option<&History>,
    checkpoint: impl FnMut() -> Result<()>,
) -> Result<History> {
    if steps.is_empty() {
        return Err("feature.empty_part".into());
    }
    // Even identical input keys must miss after a kernel/writer/tolerance change.
    let identity = kernel.identity();
    let previous = previous.filter(|h| h.output().is_some_and(|s| s.identity == identity));
    History::run(
        steps,
        previous,
        |id, op, parent| {
            let origin = match op {
                Operation::Extrude { entities, .. } | Operation::Revolve { entities, .. } => {
                    (id.to_owned(), entities.clone())
                }
                _ => parent.ok_or("feature.missing_parent")?.origin.clone(),
            };
            Ok(Stage {
                body: kernel.apply(parent.map(|s| &s.body), op)?,
                origin,
                identity,
                ports: Default::default(),
            })
        },
        |a, b| {
            if kernel.distinct(a, b) {
                return Ok(false);
            }
            Ok(a.evidence(kernel)?.equivalent(b.evidence(kernel)?))
        },
        checkpoint,
    )
}
