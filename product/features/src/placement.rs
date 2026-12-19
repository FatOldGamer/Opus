//! A plane belongs to the sketch, before the sweep. Only local millimetres
//! participate in constraint solving. Re-evaluate the support on each revision.
use opus_core::{Diagnostic, Dimension, Expression, Quantity, resolve};
use opus_kernel::registry::{Descriptor, Registry, RegistryError, Unit};
use opus_kernel::{Body, KernelError, Occt, RefId, Status};
use opus_sketch::Sketch;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

type V = [f64; 3];

#[derive(Debug)]
pub enum PlacementError {
    Reference(Status),
    NonPlanar,
    Parameter(Diagnostic),
    Registration(RegistryError),
    InvalidFrame,
    InvalidProfile,
    Kernel(KernelError),
    Sketch(Box<dyn std::error::Error>),
}
impl std::fmt::Display for PlacementError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "placement.{self:?}")
    }
}
impl std::error::Error for PlacementError {}
type Result<T> = std::result::Result<T, PlacementError>;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Support {
    Plane {
        origin_mm: V,
        normal: V,
        x_direction: V,
    },
    /// Document-owned placement. Only the support query crosses the kernel
    /// boundary. No new solid or shape handle is needed for a datum plane.
    Registered {
        id: String,
        name: String,
        version: u32,
        reference: RefId,
        datum_mm: V,
        x_direction: V,
        distance: Expression,
        reverse: bool,
    },
    /// The projected datum fixes the origin independently of surface parametrization.
    Face {
        reference: RefId,
        datum_mm: V,
        x_direction: V,
    },
}

fn dot(a: V, b: V) -> f64 {
    (0..3).map(|i| a[i] * b[i]).sum()
}
fn cross(a: V, b: V) -> V {
    [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]
}
fn unit(v: V) -> Result<V> {
    let d = v[0].hypot(v[1]).hypot(v[2]);
    if !d.is_finite() || d <= 1e-12 {
        return Err(PlacementError::InvalidFrame);
    }
    Ok(v.map(|x| x / d))
}
fn delta(a: V, b: V) -> V {
    std::array::from_fn(|i| a[i] - b[i])
}

#[derive(Clone, Copy, Debug)]
pub struct Frame {
    origin: V,
    u: V,
    v: V,
}
impl Frame {
    pub fn world(&self, [x, y]: [f64; 2]) -> V {
        std::array::from_fn(|i| self.origin[i] + x * self.u[i] + y * self.v[i])
    }
    /// Project a world-space pointer onto the same plane used for extrusion.
    pub fn project(&self, point: V) -> [f64; 2] {
        let d = delta(point, self.origin);
        [dot(d, self.u), dot(d, self.v)]
    }
    pub fn normal(&self) -> V {
        cross(self.u, self.v)
    }
}
/// Placement is a document command. Resolve the name, version and units
/// against the same registry as other operations, in its own owner domain.
/// The support and its local axes stay in the document like a sketch.
fn placement_call(
    id: &str,
    name: &str,
    version: u32,
    distance: &Expression,
    reverse: bool,
    values: &BTreeMap<String, Quantity>,
) -> Result<(f64, bool)> {
    use opus_kernel::Operation;
    use std::sync::OnceLock;
    static PLACEMENTS: OnceLock<Registry> = OnceLock::new();
    let registry = PLACEMENTS.get_or_init(|| {
        let mut r = Registry::default();
        r.register(
            "opus.document",
            Descriptor {
                name: "opus.work-plane".into(),
                version: 1,
                ports: [
                    ("distance".into(), Unit::Length),
                    ("reverse".into(), Unit::Scalar),
                ]
                .into(),
                lineage: None,
            },
        )
        .expect("valid static placement descriptor");
        r
    });
    if id.trim().is_empty() {
        return Err(PlacementError::InvalidFrame);
    }
    let signed = resolve(distance, values, Dimension::Length).map_err(PlacementError::Parameter)?;
    let op = registry
        .bind_feature(
            id,
            name,
            version,
            [
                ("distance".into(), signed),
                ("reverse".into(), f64::from(u8::from(reverse))),
            ]
            .into(),
        )
        .map_err(PlacementError::Registration)?;
    let Operation::Registered(call) = op else {
        return Err(PlacementError::InvalidFrame);
    };
    let d = call.args()["distance"]
        .as_f64()
        .ok_or(PlacementError::InvalidFrame)?;
    Ok((d, call.args()["reverse"].as_f64() == Some(1.)))
}

fn on_face(
    parent: Option<&Body>,
    reference: &RefId,
    datum: V,
    distance: f64,
    reverse: bool,
) -> Result<(V, V)> {
    let body = parent.ok_or(PlacementError::Reference(Status::Missing))?;
    let [p, n] = body.plane(reference).map_err(|e| match e {
        KernelError::Reference(status) => PlacementError::Reference(status),
        KernelError::InvalidDimensions => PlacementError::NonPlanar,
        other => PlacementError::Kernel(other),
    })?;
    let n = unit(if reverse { n.map(|x| -x) } else { n })?;
    let projection = dot(delta(datum, p), n);
    // Translate after projection, preserving small offsets far from the datum.
    let support = delta(datum, n.map(|a| projection * a));
    Ok((std::array::from_fn(|i| support[i] + distance * n[i]), n))
}

impl Support {
    pub fn frame(&self, parent: Option<&Body>) -> Result<Frame> {
        self.frame_with_values(parent, &BTreeMap::new())
    }

    pub fn frame_with_values(
        &self,
        parent: Option<&Body>,
        values: &BTreeMap<String, Quantity>,
    ) -> Result<Frame> {
        let (origin, n, x) = match self {
            Self::Plane {
                origin_mm,
                normal,
                x_direction,
            } => (*origin_mm, unit(*normal)?, *x_direction),
            Self::Face {
                reference,
                datum_mm,
                x_direction,
            } => {
                let (o, n) = on_face(parent, reference, *datum_mm, 0., false)?;
                (o, n, *x_direction)
            }
            Self::Registered {
                id,
                name,
                version,
                reference,
                datum_mm,
                x_direction,
                distance,
                reverse,
            } => {
                let (d, flip) = placement_call(id, name, *version, distance, *reverse, values)?;
                let (o, n) = on_face(parent, reference, *datum_mm, d, flip)?;
                (o, n, *x_direction)
            }
        };
        if !origin.iter().all(|a| a.is_finite()) {
            return Err(PlacementError::InvalidFrame);
        }
        let v = unit(cross(n, unit(x)?))?;
        Ok(Frame {
            origin,
            u: unit(cross(v, n))?,
            v,
        })
    }

    pub fn solve(
        &self,
        parent: Option<&Body>,
        sketch: &Sketch,
        order: &[String],
        values: &BTreeMap<String, Quantity>,
    ) -> Result<Profile> {
        let frame = self.frame_with_values(parent, values)?;
        if order.len() < 3
            || order.iter().any(String::is_empty)
            || order.iter().collect::<BTreeSet<_>>().len() != order.len()
        {
            return Err(PlacementError::InvalidProfile);
        }
        let local = sketch
            .fresh_profile(order, values)
            .map_err(PlacementError::Sketch)?;
        Ok(Profile {
            frame,
            local,
            entities: order.to_vec(),
        })
    }
}
pub struct Profile {
    frame: Frame,
    local: Vec<[f64; 2]>,
    entities: Vec<String>,
}
impl Profile {
    pub fn vertices(&self) -> impl Iterator<Item = (&str, V)> {
        self.entities
            .iter()
            .zip(&self.local)
            .map(|(id, &p)| (id.as_str(), self.frame.world(p)))
    }
    pub fn extrude(&self, feature_id: &str, height_mm: f64) -> Result<Body> {
        if feature_id.is_empty() {
            return Err(PlacementError::InvalidProfile);
        }
        let Frame {
            origin: [a, b, c],
            u: [d, e, f],
            v: [g, h, i],
        } = self.frame;
        let mut body = Occt::prism(
            &self.local,
            &self.entities,
            height_mm,
            &[a, b, c, d, e, f, g, h, i],
        )
        .map_err(PlacementError::Kernel)?;
        body.identify_source(feature_id);
        Ok(body)
    }
}
