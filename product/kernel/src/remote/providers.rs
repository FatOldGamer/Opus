//! Worker-private operation table. An advertised operation and its implementation
//! are installed together before the first message. No handles leave this module.
use super::{Descriptor, OWNER, Registry, part::Shape};
use crate::registry::RegistryError;
use opus_occt_sys::Error;
use serde_json::Value;
use std::collections::BTreeMap;

type Handler = fn(Option<&Shape>, &Value, bool) -> Result<Shape, Error>;
type BinaryHandler = fn(&Shape, &Shape, &Value) -> Result<Shape, Error>;

pub(super) struct Providers {
    descriptors: Registry,
    handlers: BTreeMap<String, Handler>,
    binary: BTreeMap<String, BinaryHandler>,
}

impl Providers {
    fn new(
        entries: impl IntoIterator<Item = (Descriptor, Handler)>,
    ) -> Result<Self, RegistryError> {
        let mut descriptors = Registry::default();
        let mut handlers = BTreeMap::new();
        for (schema, handler) in entries {
            descriptors.register(OWNER, schema.clone())?;
            handlers.insert(schema.name, handler);
        }
        Ok(Self {
            descriptors,
            handlers,
            binary: BTreeMap::new(),
        })
    }

    pub(super) fn deployed() -> Result<Self, RegistryError> {
        use crate::registry::{Lineage, Unit};
        let mut table = Self::new([
            (
                Descriptor {
                    name: "opus.select-solid".into(),
                    version: 1,
                    lineage: Some(Lineage::Piece),
                    ports: BTreeMap::new(),
                },
                select_solid as Handler,
            ),
            (Descriptor::through_hole(), through_hole as Handler),
            (strip_descriptor(), remove_strip as Handler),
            (mirror_descriptor(), mirror as Handler),
            (linear_descriptor(), linear as Handler),
            (circular_descriptor(), circular as Handler),
            (sweep_descriptor(), sweep as Handler),
            (loft_descriptor(), loft as Handler),
            (shell_descriptor(), shell as Handler),
            (draft_descriptor(), draft as Handler),
            (offset_descriptor(), offset as Handler),
            (face_hole_descriptor(), face_hole as Handler),
            (
                edge_descriptor("opus.fillet", &["radius"]),
                finish_edges as Handler,
            ),
            (
                edge_descriptor("opus.chamfer", &["distance", "second"]),
                finish_edges as Handler,
            ),
        ])?;
        let schema = Descriptor {
            name: "opus.combine".into(),
            version: 1,
            lineage: Some(Lineage::Binary),
            ports: [("mode".into(), Unit::Scalar)].into(),
        };
        table.descriptors.register(OWNER, schema.clone())?;
        table.binary.insert(schema.name, combine);
        Ok(table)
    }

    pub(super) fn run_binary(
        &self,
        owner: &str,
        schema: &Descriptor,
        args: &Value,
        body: &Shape,
        tool: &Shape,
    ) -> Result<Shape, Error> {
        self.check(owner, schema, args)?;
        self.binary
            .get(&schema.name)
            .ok_or(Error::InvalidArgument)?(body, tool, args)
    }

    pub(super) fn schemas(&self) -> Vec<Descriptor> {
        self.descriptors.entries().map(|(_, d)| d.clone()).collect()
    }

    pub(super) fn resolve(
        &self,
        owner: &str,
        schema: &Descriptor,
        args: &Value,
    ) -> Result<Handler, Error> {
        self.check(owner, schema, args)?;
        self.handlers
            .get(&schema.name)
            .copied()
            .ok_or(Error::InvalidArgument)
    }
    fn check(&self, owner: &str, schema: &Descriptor, args: &Value) -> Result<(), Error> {
        let declared = self
            .descriptors
            .descriptor(&schema.name, schema.version)
            .map_err(|_| Error::InvalidArgument)?;
        if owner != OWNER || schema != declared || !declared.accepts(args) {
            return Err(Error::InvalidArgument);
        }
        Ok(())
    }
}

fn combine(body: &Shape, tool: &Shape, args: &Value) -> Result<Shape, Error> {
    body.combine(
        tool,
        args["mode"].as_f64().ok_or(Error::InvalidArgument)? as usize,
    )
}
fn select_solid(body: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let face = serde_json::from_value(args["face"].clone()).map_err(|_| Error::InvalidArgument)?;
    body.ok_or(Error::InvalidArgument)?.select_solid(face)
}

fn strip_descriptor() -> Descriptor {
    use crate::registry::Unit;
    Descriptor {
        name: "opus.remove-strip-x".into(),
        version: 1,
        ports: [
            ("left".into(), Unit::Length),
            ("right".into(), Unit::Length),
        ]
        .into(),
        lineage: None,
    }
}

fn remove_strip(body: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let bound = |key: &str| args[key].as_f64().ok_or(Error::InvalidArgument);
    body.ok_or(Error::InvalidArgument)?
        .remove_strip_x(bound("left")?, bound("right")?)
}

fn edge_descriptor(name: &str, sizes: &[&str]) -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: name.into(),
        version: 1,
        ports: sizes.iter().map(|&s| (s.into(), Unit::Length)).collect(),
        lineage: Some(Lineage::Edges),
    }
}

fn finish_edges(parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let rows = crate::registry::EdgeMembers::from_args(args).ok_or(Error::InvalidArgument)?;
    let first = args["radius"]
        .as_f64()
        .or_else(|| args["distance"].as_f64())
        .ok_or(Error::InvalidArgument)?;
    parent.ok_or(Error::InvalidArgument)?.finish_edges(
        &rows.edges,
        &rows.supports,
        &rows.groups,
        first,
        args["second"].as_f64(),
    )
}

fn face_hole_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.face-hole".into(),
        version: 1,
        ports: [
            ("diameter".into(), Unit::Length),
            ("depth".into(), Unit::Length),
            ("through".into(), Unit::Scalar),
        ]
        .into(),
        lineage: Some(Lineage::Bores),
    }
}

fn face_hole(parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let support =
        serde_json::from_value(args["support"].clone()).map_err(|_| Error::InvalidArgument)?;
    let centres: Vec<[f64; 3]> =
        serde_json::from_value(args["centres"].clone()).map_err(|_| Error::InvalidArgument)?;
    let number = |name: &str| args[name].as_f64().ok_or(Error::InvalidArgument);
    let through = match number("through")? {
        0. => false,
        1. => true,
        _ => return Err(Error::InvalidArgument),
    };
    parent.ok_or(Error::InvalidArgument)?.face_hole(
        support,
        &centres,
        number("diameter")?,
        number("depth")?,
        through,
    )
}

fn offset_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.offset".into(),
        version: 1,
        ports: [
            ("distance".into(), Unit::Length),
            ("round".into(), Unit::Scalar),
        ]
        .into(),
        lineage: Some(Lineage::Offset),
    }
}

fn offset(parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let round = match args["round"].as_f64() {
        Some(1.) => true,
        Some(0.) => false,
        _ => return Err(Error::InvalidArgument),
    };
    let distance = args["distance"].as_f64().ok_or(Error::InvalidArgument)?;
    parent
        .ok_or(Error::InvalidArgument)?
        .offset(distance, round)
}

fn draft_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.draft".into(),
        version: 1,
        ports: [
            ("dx", Unit::Scalar),
            ("dy", Unit::Scalar),
            ("dz", Unit::Scalar),
            ("angle", Unit::Angle),
        ]
        .map(|(k, v)| (k.into(), v))
        .into_iter()
        .collect(),
        lineage: Some(Lineage::Draft),
    }
}

fn draft(parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let faces: Vec<[usize; 2]> =
        serde_json::from_value(args["faces"].clone()).map_err(|_| Error::InvalidArgument)?;
    let neutral =
        serde_json::from_value(args["neutral"].clone()).map_err(|_| Error::InvalidArgument)?;
    let number = |name: &str| args[name].as_f64().ok_or(Error::InvalidArgument);
    let pull = [number("dx")?, number("dy")?, number("dz")?];
    parent
        .ok_or(Error::InvalidArgument)?
        .draft(&faces, neutral, pull, number("angle")?)
}

fn shell_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.shell".into(),
        version: 1,
        ports: [
            ("thickness".into(), Unit::Length),
            ("outward".into(), Unit::Scalar),
        ]
        .into(),
        lineage: Some(Lineage::Openings),
    }
}

fn shell(parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let openings: Vec<[usize; 2]> =
        serde_json::from_value(args["openings"].clone()).map_err(|_| Error::InvalidArgument)?;
    let thickness = args["thickness"]
        .as_f64()
        .filter(|x| *x > 0.)
        .ok_or(Error::InvalidArgument)?;
    let outward = match args["outward"].as_f64() {
        Some(0.) => false,
        Some(1.) => true,
        _ => return Err(Error::InvalidArgument),
    };
    parent
        .ok_or(Error::InvalidArgument)?
        .shell(&openings, thickness, outward)
}

fn loft_descriptor() -> Descriptor {
    Descriptor {
        name: "opus.loft".into(),
        version: 1,
        ports: BTreeMap::new(),
        lineage: Some(crate::registry::Lineage::Sections),
    }
}

fn loft(_parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let rows: Vec<Vec<[f64; 3]>> =
        serde_json::from_value(args["sections"].clone()).map_err(|_| Error::InvalidArgument)?;
    Shape::loft(&rows)
}

fn sweep_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.sweep".into(),
        version: 1,
        ports: ["xx", "xy", "xz"]
            .map(|k| (k.into(), Unit::Scalar))
            .into_iter()
            .collect(),
        lineage: Some(Lineage::Profile),
    }
}

fn sweep(_parent: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let profile: Vec<[f64; 2]> =
        serde_json::from_value(args["profile"].clone()).map_err(|_| Error::InvalidArgument)?;
    let path: crate::registry::Path =
        serde_json::from_value(args["path"].clone()).map_err(|_| Error::InvalidArgument)?;
    let val = |k: &str| args[k].as_f64().ok_or(Error::InvalidArgument);
    Shape::path_sweep(&profile, &path, [val("xx")?, val("xy")?, val("xz")?])
}

fn circular_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.circular-pattern".into(),
        version: 1,
        ports: [
            ("x", Unit::Length),
            ("y", Unit::Length),
            ("z", Unit::Length),
            ("dx", Unit::Scalar),
            ("dy", Unit::Scalar),
            ("dz", Unit::Scalar),
            ("angle", Unit::Angle),
            ("count", Unit::Scalar),
        ]
        .into_iter()
        .map(|(k, unit)| (k.into(), unit))
        .collect(),
        lineage: Some(Lineage::Pattern),
    }
}

fn circular(body: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let body = body.ok_or(Error::InvalidArgument)?;
    let v = |name| {
        args.get(name)
            .and_then(Value::as_f64)
            .ok_or(Error::InvalidArgument)
    };
    let count = crate::registry::position_count(args).ok_or(Error::InvalidArgument)?;
    body.circular_pattern(
        [v("x")?, v("y")?, v("z")?],
        [v("dx")?, v("dy")?, v("dz")?],
        v("angle")?,
        count,
    )
}

fn linear_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.linear-pattern".into(),
        version: 1,
        ports: [
            ("dx", Unit::Scalar),
            ("dy", Unit::Scalar),
            ("dz", Unit::Scalar),
            ("step", Unit::Length),
            ("count", Unit::Scalar),
        ]
        .into_iter()
        .map(|(k, unit)| (k.into(), unit))
        .collect(),
        lineage: Some(Lineage::Pattern),
    }
}

fn linear(body: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let body = body.ok_or(Error::InvalidArgument)?;
    let v = |name| {
        args.get(name)
            .and_then(Value::as_f64)
            .ok_or(Error::InvalidArgument)
    };
    let count = crate::registry::position_count(args).ok_or(Error::InvalidArgument)?;
    body.linear_pattern([v("dx")?, v("dy")?, v("dz")?], v("step")?, count)
}

fn mirror_descriptor() -> Descriptor {
    use crate::registry::{Lineage, Unit};
    Descriptor {
        name: "opus.mirror-body".into(),
        version: 1,
        ports: [
            ("x", Unit::Length),
            ("y", Unit::Length),
            ("z", Unit::Length),
            ("nx", Unit::Scalar),
            ("ny", Unit::Scalar),
            ("nz", Unit::Scalar),
            ("keep", Unit::Scalar),
        ]
        .into_iter()
        .map(|(k, unit)| (k.into(), unit))
        .collect(),
        lineage: Some(Lineage::Replica),
    }
}

fn mirror(body: Option<&Shape>, args: &Value, _local: bool) -> Result<Shape, Error> {
    let body = body.ok_or(Error::InvalidArgument)?;
    let v = |name| {
        args.get(name)
            .and_then(Value::as_f64)
            .ok_or(Error::InvalidArgument)
    };
    let keep = match v("keep")? {
        0. => false,
        1. => true,
        _ => return Err(Error::InvalidArgument),
    };
    body.mirror(
        [v("x")?, v("y")?, v("z")?],
        [v("nx")?, v("ny")?, v("nz")?],
        keep,
    )
}

fn through_hole(body: Option<&Shape>, args: &Value, local: bool) -> Result<Shape, Error> {
    let body = body.ok_or(Error::InvalidArgument)?;
    let value = |k: &str| {
        args.get(k)
            .and_then(Value::as_f64)
            .ok_or(Error::InvalidArgument)
    };
    body.cut(
        &[[value("x")?, value("y")?]],
        value("diameter")?,
        None,
        local,
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::registry::Unit;
    use serde_json::json;

    #[test]
    fn registration_is_atomic_and_binds_the_actual_handler() {
        let mut d = Descriptor::through_hole();
        d.name = "third.party".into();
        d.version = 3;
        let entry = (d.clone(), through_hole as Handler);
        assert!(matches!(
            Providers::new([entry.clone(), entry.clone()]),
            Err(RegistryError::DuplicateOwner(_))
        ));
        let providers = Providers::new([entry]).unwrap();
        assert_eq!(providers.schemas(), vec![d.clone()]);
        let args = json!({"x":2.,"y":1.,"diameter":1.});
        let handler = providers.resolve(OWNER, &d, &args).unwrap();
        assert!(std::ptr::fn_addr_eq(handler, through_hole as Handler));
        assert!(providers.resolve("elsewhere", &d, &args).is_err());
        assert!(
            providers
                .resolve(OWNER, &Descriptor::through_hole(), &args)
                .is_err()
        );
        assert!(
            providers
                .resolve(OWNER, &d, &json!({"x":2.,"y":1.}))
                .is_err()
        );
        assert!(
            providers
                .resolve(OWNER, &d, &json!({"x":2.,"y":1.,"diameter":1.,"z":0}))
                .is_err()
        );
        d.version += 1;
        assert!(providers.resolve(OWNER, &d, &args).is_err());
        d.version -= 1;
        d.ports.insert("x".into(), Unit::Angle);
        assert!(providers.resolve(OWNER, &d, &args).is_err());
    }
}
