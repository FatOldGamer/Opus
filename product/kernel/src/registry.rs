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
}

pub(crate) fn position_count(args: &Value) -> Option<usize> {
    let n = args.get("count")?.as_f64()?;
    ((2.0..=1024.0).contains(&n) && n.fract() == 0.).then_some(n as usize)
}

/// Version 1 of the extension interface modifies one parent body. Each
/// argument is required, finite and expressed in mm, degrees or scalar units.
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
            self.ports.len() == values.len()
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
    args: Value,
}
impl Invocation {
    pub(crate) fn descriptor(&self) -> &Descriptor {
        &self.registration.descriptor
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
        Ok(Operation::Registered(Invocation {
            registration: route.clone(),
            feature: feature.into(),
            args: Value::Object(
                values
                    .into_iter()
                    .map(|(k, v)| (k, Value::from(v)))
                    .collect(),
            ),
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
