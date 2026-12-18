#![forbid(unsafe_code)]
use opus_core::Expression;
use opus_features::{Part, build};
use opus_kernel::{
    Kernel, Occt, Operation,
    registry::{Descriptor, Registry, RegistryError, Unit, available},
};
use serde_json::json;
use std::collections::BTreeMap;

fn plate(kind: &str, version: u32) -> Part {
    let fixed = ["A", "B", "C", "D"].map(|name| json!({"kind":"fix","refs":[name],"value":null}));
    serde_json::from_value(json!({
        "parameters":[["diameter","4 mm"]],
        "profile":["A","B","C","D"],
        "sketch":{
            "points":[{"id":"A","x":0,"y":0},{"id":"B","x":40,"y":0},
                      {"id":"C","x":40,"y":20},{"id":"D","x":0,"y":20}],
            "lines":[],"circles":[],
            "constraints":fixed
        },
        "features":[
            {"id":"base","kind":"extrude","values":[["height",5]]},
            {"id":"edit","kind":kind,"operation_version":version,
             "values":[["x",10],["y",10],["diameter","diameter"]]}
        ]
    }))
    .unwrap()
}

#[test]
fn supervised_worker_adds_a_document_operation_without_a_feature_handler() {
    let registry = available().unwrap();
    let mut doc = plate("opus.through-hole", 1);
    let steps = doc.steps().unwrap();
    assert_eq!(steps, doc.steps_with_registry(&registry).unwrap());
    assert_eq!(steps, doc.fresh_steps().unwrap());
    let Operation::Registered(call) = &steps[1].1 else {
        panic!("missing binding")
    };
    assert!(registry.accepts(call));
    assert_eq!(call.args()["diameter"], 4.);
    let first = build(&Occt, steps, None).unwrap();
    let shape = first.output().unwrap();
    let m = Occt.measure(shape).unwrap();
    assert!(m.valid);
    assert_eq!(m.holes, [[10., 10., 2.]]);
    assert!((m.volume - (4000. - 20. * std::f64::consts::PI)).abs() < 1e-7);
    let builtin = build(&Occt, plate("hole", 1).steps().unwrap(), None).unwrap();
    assert!(
        shape
            .evidence(&Occt)
            .unwrap()
            .equivalent(builtin.output().unwrap().evidence(&Occt).unwrap())
    );
    doc.edit("diameter", Expression::Number(6.)).unwrap();
    let next = build(&Occt, doc.steps().unwrap(), Some(&first)).unwrap();
    assert_eq!(next.recomputed, [1]);
    assert_eq!(
        Occt.measure(next.output().unwrap()).unwrap().holes,
        [[10., 10., 3.]]
    );
    assert_eq!(Occt.measure(shape).unwrap(), m);
}

#[test]
fn worker_descriptor_controls_version_units_arguments_and_ownership() {
    let mut index = Registry::default();
    let mut descriptor = Descriptor::through_hole();
    descriptor.name = "vendor.operation".into();
    descriptor.version = 2;
    index.register("worker-a", descriptor.clone()).unwrap();
    assert!(matches!(
        index.register("worker-b", descriptor.clone()),
        Err(RegistryError::DuplicateOwner(_))
    ));
    assert!(
        plate("vendor.operation", 1)
            .steps_with_registry(&index)
            .is_err()
    );
    let mut doc = plate("vendor.operation", 2);
    let steps = doc.steps_with_registry(&index).unwrap();
    let Operation::Registered(call) = &steps[1].1 else {
        panic!("missing binding")
    };
    assert_eq!(call.owner(), "worker-a");
    assert_eq!(call.name(), "vendor.operation");
    assert_eq!(call.version(), 2);
    let mut other = Registry::default();
    other.register("worker-b", descriptor.clone()).unwrap();
    assert!(!other.accepts(call));
    assert_ne!(steps, doc.steps_with_registry(&other).unwrap());
    let mut changed = Registry::default();
    descriptor.ports.insert("diameter".into(), Unit::Angle);
    changed.register("worker-a", descriptor).unwrap();
    assert!(!changed.accepts(call));
    assert!(doc.steps_with_registry(&changed).is_err());
    doc.edit("diameter", Expression::Text("30 deg".into()))
        .unwrap();
    assert!(doc.steps_with_registry(&index).is_err());
    assert!(matches!(
        index.bind("vendor.operation", 2, BTreeMap::new()),
        Err(RegistryError::MissingPort(_))
    ));
    assert!(matches!(
        index.bind(
            "vendor.operation",
            2,
            BTreeMap::from([("diameter".into(), f64::NAN)])
        ),
        Err(RegistryError::InvalidNumber(_))
    ));
    assert!(matches!(
        index.bind("vendor.operation", 2, BTreeMap::from([("side".into(), 4.)])),
        Err(RegistryError::UnknownPort(_))
    ));
    assert!(matches!(
        index.bind("vendor.missing", 2, BTreeMap::new()),
        Err(RegistryError::UnknownOperation(_))
    ));
}
