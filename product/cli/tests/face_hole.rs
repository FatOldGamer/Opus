#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::registry::{Descriptor, Lineage, Registry, Unit};
use opus_kernel::{Kernel, KernelError, Occt, Operation, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};
type Error = Box<dyn std::error::Error>;

fn solve(doc: &Value, prior: Option<&History>) -> Result<History, Error> {
    let part: Part = serde_json::from_value(doc.clone())?;
    build(&Occt, part.steps()?, prior)
}
fn fixture() -> (Value, History) {
    let ids = ["A", "B", "C", "D"];
    let fixed = ids.map(|id| json!({"kind":"fix","refs":[id],"value":null}));
    let mut doc = json!({"title":"Boorplaat","profile":ids,
        "parameters":[["H","20 mm"],["X","12 mm"],["D","4 mm"]],
        "sketch":{"points":[{"id":"A","x":0,"y":0},{"id":"B","x":40,"y":0},
          {"id":"C","x":40,"y":24},{"id":"D","x":0,"y":24}],
          "lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"block","kind":"extrude","values":[["height","H"]]}]});
    let prior = solve(&doc, None).unwrap();
    let pin = prior
        .output()
        .unwrap()
        .pin(&RefId::from("swept:A→B"))
        .unwrap();
    doc["features"].as_array_mut().unwrap().push(json!({
        "kind":"opus.face-hole","operation_version":1,"id":"b:é","support":pin,
        "values":[["diameter","D"],["depth","H/4"],["through",0]],
        "centres":[{"id":"a:1","at":["X",0,10]},{"id":"b","at":[27,0,9]}]
    }));
    (doc, prior)
}

#[test]
fn preview_reorder_and_reuse_persisted_floor_as_next_support() {
    let (mut doc, parent) = fixture();
    let source = parent.output().unwrap();
    let part: Part = serde_json::from_value(doc.clone()).unwrap();
    let steps = part.steps().unwrap();
    let Operation::Registered(call) = &steps[1].1 else {
        panic!()
    };
    assert_eq!(call.owner(), "opus.occt");
    assert!(matches!(
        Occt.apply(None, &steps[1].1),
        Err(KernelError::InvalidDimensions)
    ));
    let snapshot = Occt.serialize(source).unwrap();
    let preview = source.preview_bores(call).unwrap();
    let (id, centre) = &preview.centres[0];
    assert_eq!(id, "a:1");
    assert_eq!(centre.axis, [0., 1., 0.]);
    assert_eq!(centre.end, [12., 5., 10.]);
    let first = solve(&doc, Some(&parent)).unwrap();
    let b = first.output().unwrap();
    assert_eq!(
        Occt.serialize(&preview.body).unwrap(),
        Occt.serialize(b).unwrap()
    );
    assert_eq!(preview.body.ports().unwrap(), b.ports().unwrap());
    assert_eq!(Occt.serialize(source).unwrap(), snapshot);
    let floor = b.pin(&RefId::bore_floor("b:é", "a:1")).unwrap();
    let wall = b.pin(&RefId::bore_wall("b:é", "a:1")).unwrap();
    doc["features"].as_array_mut().unwrap().push(json!({
        "kind":"opus.face-hole","operation_version":1,"id":"pilot","support":floor,
        "values":[["diameter","D/2"],["depth",3],["through",0]],
        "centres":[{"id":"p","at":["X","H/4",10]}]}));
    doc["pinned"] = json!([wall, floor]);
    let folder = tempfile::tempdir().unwrap();
    let path = folder.path().join("step.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
    let mut loaded = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(doc, loaded);
    let prior = solve(&loaded, None).unwrap();
    let nested = prior
        .output()
        .unwrap()
        .pin(&RefId::bore_floor("pilot", "p"))
        .unwrap();
    loaded["parameters"][0][1] = json!("24 mm");
    loaded["parameters"][1][1] = json!("14 mm");
    loaded["features"][1]["centres"]
        .as_array_mut()
        .unwrap()
        .reverse();
    let edited = solve(&loaded, Some(&prior)).unwrap();
    let shape = edited.output().unwrap();
    let ports = shape.ports().unwrap();
    for (r, depth) in [(wall, 3.), (floor, 6.), (nested, 9.)] {
        let live = r.resolve(&ports);
        assert_eq!(live.status, Status::Resolved);
        let [_, _, x, y, z] = live.witness[0];
        assert!((x - 14.).abs() + (y - depth).abs() + (z - 10.).abs() < 1e-7);
    }
    let fresh = solve(&loaded, None).unwrap();
    assert!(
        shape
            .evidence(&Occt)
            .unwrap()
            .equivalent(fresh.output().unwrap().evidence(&Occt).unwrap())
    );
    loaded["features"][1]["centres"][1]["id"] = json!("new");
    assert!(matches!(
        solve(&loaded, Some(&edited))
            .err()
            .unwrap()
            .downcast_ref::<KernelError>(),
        Some(KernelError::Reference(Status::Missing))
    ));
}

#[test]
fn changed_end_and_missing_source_never_redirect_an_old_pin() {
    let (mut doc, _) = fixture();
    let original = solve(&doc, None).unwrap();
    let b = original.output().unwrap();
    let wall = b.pin(&RefId::bore_wall("b:é", "b")).unwrap();
    let floor = b.pin(&RefId::bore_floor("b:é", "b")).unwrap();
    doc["features"][1]["values"][1][1] = json!(0);
    doc["features"][1]["values"][2][1] = json!(1);
    let next = solve(&doc, Some(&original)).unwrap();
    let ports = next.output().unwrap().ports().unwrap();
    assert_eq!(wall.resolve(&ports).status, Status::Resolved);
    assert_eq!(floor.resolve(&ports).status, Status::Missing);
    doc["features"][0]["id"] = json!("replacement");
    assert!(matches!(
        solve(&doc, Some(&next))
            .err()
            .unwrap()
            .downcast_ref::<KernelError>(),
        Some(KernelError::Reference(Status::ProvenanceChanged))
    ));
}

#[test]
fn registry_version_owner_schema_units_and_centre_keys() {
    let (mut doc, parent) = fixture();
    for (version, values) in [
        (2, json!([["diameter", 4], ["depth", 5], ["through", 0]])),
        (
            1,
            json!([["diameter", "5 deg"], ["depth", 5], ["through", 0]]),
        ),
        (
            1,
            json!([["diameter", 4], ["depth", 5], ["through", "1 mm"]]),
        ),
        (1, json!([["diameter", 4], ["depth", 5], ["through", 0.5]])),
        (1, json!([["diameter", 4], ["through", 0]])),
        (
            1,
            json!([["diameter", 4], ["depth", 5], ["through", 0], ["extra", 1]]),
        ),
    ] {
        let mut bad = doc.clone();
        bad["features"][1]["operation_version"] = json!(version);
        bad["features"][1]["values"] = values;
        assert!(solve(&bad, Some(&parent)).is_err(), "{bad}");
    }
    for (key, bad) in [
        ("support", Value::Null),
        ("support", json!({"name":"top"})),
        ("centres", json!([])),
        ("centres", json!([{"id":"","at":[9,0,10]}])),
        (
            "centres",
            json!([{"id":"z","at":[9,0,10]},{"id":"z","at":[20,0,10]}]),
        ),
        ("centres", json!([{"id":"z","at":["90 deg",0,10]}])),
    ] {
        let mut v = doc.clone();
        v["features"][1][key] = bad;
        assert!(solve(&v, Some(&parent)).is_err(), "{v}");
    }
    let mut reg = Registry::default();
    let d = Descriptor {
        name: "vendor.bore".into(),
        version: 1,
        lineage: Some(Lineage::Bores),
        ports: [
            ("diameter".into(), Unit::Length),
            ("depth".into(), Unit::Length),
            ("through".into(), Unit::Scalar),
        ]
        .into(),
    };
    reg.register("external", d.clone()).unwrap();
    assert!(reg.register("impostor", d).is_err());
    doc["features"][1]["kind"] = json!("vendor.bore");
    let part: Part = serde_json::from_value(doc).unwrap();
    let steps = part.steps_with_registry(&reg).unwrap();
    assert!(
        Occt.apply(Some(parent.output().unwrap()), &steps[1].1)
            .is_err()
    );
}

#[test]
fn refusal_cancellation_and_supersession_preserve_revision() {
    let (doc, _) = fixture();
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    for x in [1., 25., 27., 45.] {
        let mut bad = doc.clone();
        bad["parameters"][1][1] = json!(format!("{x} mm"));
        let attempt = w.begin(bad).evaluate(|v, b, _| solve(v, Some(&b.value)));
        let Outcome::Rejected(e) = w.finish(attempt) else {
            panic!("expected refusal at {x}")
        };
        let Some(KernelError::Refused(r)) = e.downcast_ref::<KernelError>() else {
            panic!("{e:?}")
        };
        assert_eq!(r.feature_id, "b:é");
        assert_eq!(r.code, "feature.face-hole.refused");
        assert_eq!(r.parameters["centres"][0]["at"][0], x);
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    for (d, depth, through) in [(-2, 4, 0), (0, 4, 0), (4, -2, 0), (4, 25, 0), (4, 1, 1)] {
        let mut bad = doc.clone();
        bad["features"][1]["values"] =
            json!([["diameter", d], ["depth", depth], ["through", through]]);
        assert!(solve(&bad, Some(&last.value)).is_err());
    }
    let mut next = doc.clone();
    next["parameters"][1][1] = json!("14 mm");
    let late = w
        .begin(next.clone())
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let request = w.begin(next.clone());
    let token = request.cancellation();
    let pending = request.evaluate(|v, b, t| {
        let preview = with_cancel(t, || solve(v, Some(&b.value)))?;
        token.store(true, Ordering::Release);
        Ok::<_, Error>(preview)
    });
    assert!(matches!(w.finish(late), Outcome::Superseded));
    assert!(matches!(w.finish(pending), Outcome::Cancelled));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let good = w.begin(next).evaluate(|v, b, _| solve(v, Some(&b.value)));
    assert!(matches!(w.finish(good), Outcome::Committed));
}

fn rail() -> Value {
    let fixed = ["A", "B", "C", "D"].map(|p| json!({"kind":"fix","refs":[p],"value":null}));
    json!({
        "title":"Bocht","profile":["A","B","C","D"],"parameters":[["R","10 mm"]],
        "sketch":{"points":[{"id":"A","x":-2,"y":-1.5},{"id":"B","x":2,"y":-1.5},
            {"id":"C","x":2,"y":1.5},{"id":"D","x":-2,"y":1.5}],
            "lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"rail","kind":"opus.sweep","operation_version":1,
            "values":[["xx",2],["xy",0],["xz",0]],
            "path":[[[0,0,0],["R/5",0,"R*3/5"],["R",0,"R"]]]}]
    })
}

#[test]
fn one_side_split_across_two_segments_is_not_a_single_wall() {
    let mut doc = rail();
    let before = solve(&doc, None).unwrap();
    let side = before
        .output()
        .unwrap()
        .pin(&RefId::from("swept:A→B"))
        .unwrap();
    doc["features"][0]["path"] = json!([
        [[0, 0, 0], [0, 0, 10]],
        [[0, 0, 10], [2, 0, 16], [10, 0, 20]]
    ]);
    let changed = solve(&doc, Some(&before)).unwrap();
    let b = changed.output().unwrap();
    let op = opus_kernel::registry::available()
        .unwrap()
        .bind_bores(
            "bores",
            "opus.face-hole",
            1,
            [
                ("diameter".into(), 1.),
                ("depth".into(), 1.),
                ("through".into(), 0.),
            ]
            .into(),
            opus_kernel::registry::BoreSelection {
                support: side,
                centres: vec![("a".into(), [0., -1.5, 4.])],
            },
        )
        .unwrap();
    let Operation::Registered(call) = &op else {
        panic!()
    };
    assert!(matches!(
        b.preview_bores(call),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
    assert!(matches!(
        Occt.apply(Some(b), &op),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
}
