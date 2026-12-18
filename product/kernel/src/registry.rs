//! An operation belongs to exactly one worker. The catalogue is a value,
//! never a mutable process-global callback table. Only validated, bound
//! invocations may become graph keys.
use crate::{KernelError, Operation, budget, remote};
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
}

pub type Path = Vec<Vec<[f64; 3]>>;

/// Geometry goes to the worker. Entity IDs stay with the owner.
pub struct ProfileInput<'a> {
    pub entities: &'a [String],
    pub points: &'a [[f64; 2]],
    pub path: &'a [Vec<[f64; 3]>],
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Source {
    pub entities: Vec<String>,
    pub points: Vec<[f64; 2]>,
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
            let profile = self.lineage == Some(Lineage::Profile);
            self.ports.len() + if profile { 2 } else { 0 } == values.len()
                && (!profile || profile_values(&args["profile"], &args["path"]))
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
    args: Value,
}
impl Invocation {
    pub(crate) fn descriptor(&self) -> &Descriptor {
        &self.registration.descriptor
    }
    pub fn source_id(&self) -> Option<&str> {
        self.source.as_ref().map(|_| self.feature.as_str())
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
            || (descriptor.lineage == Some(Lineage::Pattern)
                && descriptor.ports.get("count") != Some(&Unit::Scalar))
            || (descriptor.lineage == Some(Lineage::Profile)
                && (descriptor.ports.contains_key("profile")
                    || descriptor.ports.contains_key("path")))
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
        let mut args = Value::Object(
            values
                .into_iter()
                .map(|(k, v)| (k, Value::from(v)))
                .collect(),
        );
        let source = match (route.descriptor.lineage, input) {
            (Some(Lineage::Profile), Some(p)) => {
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
