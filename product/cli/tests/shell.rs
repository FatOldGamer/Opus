#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::registry::{Descriptor, Lineage, Registry, Unit};
use opus_kernel::{Finish, Kernel, KernelError, Occt, Operation, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};
type Error = Box<dyn std::error::Error>;

fn solve(doc: &Value, prior: Option<&History>) -> Result<History, Error> {
    let part: Part = serde_json::from_value(doc.clone())?;
    build(&Occt, part.steps()?, prior)
}
fn fixture() -> (Value, History) {
    let ids = ["A", "B", "C", "D"];
    let points = ids
        .into_iter()
        .zip([[0, 0], [40, 0], [40, 24], [0, 24]])
        .map(|(id, [x, y])| json!({"id":id,"x":x,"y":y}))
        .collect::<Vec<_>>();
    let fixed = ids.map(|id| json!({"kind":"fix","refs":[id],"value":null}));
    let mut doc = json!({
        "title":"Bak","parameters":[["H","10 mm"],["T","H/5"]],"profile":ids,
        "sketch":{"points":points,"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"block","kind":"extrude","values":[["height","H"]]}]
    });
    let parent = solve(&doc, None).unwrap();
    let top = parent.output().unwrap().pin(&RefId::from("top")).unwrap();
    doc["features"].as_array_mut().unwrap().push(json!({
        "id":"F2","kind":"opus.shell","operation_version":1,
        "values":[["thickness","T"],["outward",0]],"open_faces":[top]
    }));
    (doc, parent)
}

#[test]
fn preview_partitions_the_original_skin_and_requires_one_named_owner() {
    let (mut doc, parent) = fixture();
    let before = parent.output().unwrap();
    let part: Part = serde_json::from_value(doc.clone()).unwrap();
    let steps = part.steps().unwrap();
    let Operation::Registered(call) = &steps[1].1 else {
        panic!()
    };
    assert_eq!(call.owner(), "opus.occt");
    let view = before.preview_openings(call).unwrap();
    assert_eq!(view.removed.len(), 1);
    assert_eq!(view.skin.len(), 5);
    assert!(!view.skin.contains(&view.removed[0]));
    assert_eq!(
        call.openings()[0].resolve(&before.ports().unwrap()).indices[0][0],
        view.removed[0]
    );
    assert!(Occt.apply(None, &steps[1].1).is_err());
    let mut reg = Registry::default();
    let mut descriptor = Descriptor {
        name: "vendor.hollow".into(),
        version: 1,
        lineage: Some(Lineage::Openings),
        ports: [
            ("thickness".into(), Unit::Length),
            ("outward".into(), Unit::Scalar),
        ]
        .into(),
    };
    reg.register("external", descriptor.clone()).unwrap();
    assert!(reg.register("impostor", descriptor.clone()).is_err());
    descriptor.ports.insert("open_faces".into(), Unit::Length);
    assert!(
        Registry::default()
            .register("external", descriptor)
            .is_err()
    );
    doc["features"][1]["kind"] = json!("vendor.hollow");
    let part: Part = serde_json::from_value(doc).unwrap();
    let bound = part.steps_with_registry(&reg).unwrap();
    let Operation::Registered(other) = &bound[1].1 else {
        panic!()
    };
    assert_eq!(other.owner(), "external");
    assert_eq!(
        before.preview_openings(other).unwrap().removed,
        view.removed
    );
    assert!(Occt.apply(Some(before), &bound[1].1).is_err());
}

#[test]
fn persisted_opening_keeps_its_source_and_distinct_offset_through_edits() {
    let (mut doc, parent) = fixture();
    let src = parent.output().unwrap();
    let snapshot = Occt.serialize(src).unwrap();
    let top = src.pin(&RefId::from("top")).unwrap();
    let bottom = src.pin(&RefId::from("bottom")).unwrap();
    let first = solve(&doc, Some(&parent)).unwrap();
    let body = first.output().unwrap();
    assert!((Occt.measure(body).unwrap().volume - 3840.).abs() < 1e-7);
    let floor = body.pin(&RefId::derived("F2", "bottom")).unwrap();
    let edge = body.pin(&RefId::from("bottom:A→B")).unwrap();
    doc["pinned"] = json!([floor, edge]);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("tray.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
    let mut reopened = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(doc, reopened);
    let [floor, edge]: [RefId; 2] = serde_json::from_value(reopened["pinned"].clone()).unwrap();
    let mut prior = solve(&reopened, None).unwrap();
    assert!(
        body.evidence(&Occt)
            .unwrap()
            .equivalent(prior.output().unwrap().evidence(&Occt).unwrap())
    );
    for (x, t, side, index) in [(40., 1., 0, 1), (45., 1., 0, 0), (45., 1., 1, 1)] {
        reopened["parameters"][1][1] = json!(format!("{t} mm"));
        for i in [1, 2] {
            reopened["sketch"]["points"][i]["x"] = json!(x);
        }
        reopened["features"][1]["values"][1][1] = json!(side);
        let now = solve(&reopened, Some(&prior)).unwrap();
        let other = solve(&reopened, None).unwrap();
        assert_eq!(now.recomputed[0], index);
        let stage = now.output().unwrap();
        assert!(
            stage
                .evidence(&Occt)
                .unwrap()
                .equivalent(other.output().unwrap().evidence(&Occt).unwrap())
        );
        let ports = stage.ports().unwrap();
        assert_eq!(top.resolve(&ports).status, Status::Missing);
        let dir = if side == 0 { 1. } else { -1. };
        let d = dir * t;
        let expected = dir * (x * 24. * 10. - (x - 2. * d) * (24. - 2. * d) * (10. - d));
        assert!((Occt.measure(stage).unwrap().volume - expected).abs() < 1e-7);
        let p = stage.plane(&floor).unwrap();
        assert!((p[0][2] - d).abs() < 1e-7 && (p[1][2] - dir).abs() < 1e-10);
        assert!((stage.plane(&bottom).unwrap()[1][2] + dir).abs() < 1e-10);
        assert_eq!(edge.resolve(&ports).status, Status::Resolved);
        prior = now;
    }
    let cut = Occt
        .apply(
            Some(body),
            &Operation::Finish {
                edge,
                kind: Finish::Chamfer,
                size: 0.25,
            },
        )
        .unwrap();
    let m = Occt.measure(&cut).unwrap();
    assert!(m.valid && m.solids == 1 && m.volume < 3840.);
    assert_eq!(snapshot, Occt.serialize(src).unwrap());
    reopened["features"][0]["id"] = json!("replacement");
    assert!(matches!(
        solve(&reopened, Some(&prior))
            .err()
            .unwrap()
            .downcast_ref::<KernelError>(),
        Some(KernelError::Reference(Status::ProvenanceChanged))
    ));
}

#[test]
fn reject_invalid_selections_units_and_versions() {
    let (doc, parent) = fixture();
    let b = parent.output().unwrap();
    let pin = |name: &str| b.pin(&RefId::from(name)).unwrap();
    for (field, input) in [
        ("open_faces", json!([])),
        ("open_faces", json!([{"name":"top"}])),
        ("open_faces", json!([pin("bottom:A→B")])),
        ("open_faces", json!([pin("face"), pin("top")])),
        ("open_faces", json!([pin("top"), pin("top")])),
        ("operation_version", json!(2)),
        ("sections", json!([])),
        ("path", json!([])),
        ("values", json!([["thickness", "2 deg"], ["outward", 0]])),
        ("values", json!([["thickness", "T"], ["outward", "2 mm"]])),
        ("values", json!([["thickness", "T"], ["outward", 0.5]])),
        ("values", json!([["thickness", "T"]])),
        ("values", json!([["thickness", "0 mm"], ["outward", 1]])),
        ("values", json!([["thickness", "-2 mm"], ["outward", 0]])),
        ("values", json!([["thickness", "10 mm"], ["outward", 0]])),
    ] {
        let mut bad = doc.clone();
        bad["features"][1][field] = input;
        assert!(solve(&bad, Some(&parent)).is_err(), "{bad}");
    }
}

#[test]
fn refusal_is_not_a_cancellation_or_a_publication() {
    let (doc, _) = fixture();
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    let mut short = doc.clone();
    short["parameters"] = json!([["H", "2 mm"], ["T", "2 mm"]]);
    let denied=w.begin(short).evaluate(|v,b,_| {
        let result=solve(v,Some(&b.value));
        let KernelError::Refused(r)=result.as_ref().err().unwrap().downcast_ref::<KernelError>().unwrap()
            else {panic!("expected a structured refusal")};
        assert_eq!(r.feature_id,"F2");
        assert_eq!(r.code,"feature.shell.refused");
        assert_eq!(r.parameters,json!({"side":"inward","thickness_mm":2.0,"open_faces":["top"]}));
        assert_eq!(r.message_nl(),"Uithollen met een wand van 2 mm is niet gelukt. Controleer de openingen en de wanddikte. Het model is ongewijzigd.");
        result
    });
    assert!(matches!(w.finish(denied), Outcome::Rejected(_)));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let mut next = doc.clone();
    next["parameters"][1][1] = json!("1 mm");
    let stale = w
        .begin(next.clone())
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let request = w.begin(next.clone());
    let flag = request.cancellation();
    let pending = request.evaluate(|v, b, t| {
        let preview = with_cancel(t, || solve(v, Some(&b.value)))?;
        flag.store(true, Ordering::Release);
        Ok::<_, Error>(preview)
    });
    assert!(matches!(w.finish(stale), Outcome::Superseded));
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
fn one_side_split_across_two_segments_is_not_a_valid_opening() {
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
        .bind_openings(
            "F2",
            "opus.shell",
            1,
            [("thickness".into(), 0.25), ("outward".into(), 0.)].into(),
            vec![side],
        )
        .unwrap();
    let Operation::Registered(call) = &op else {
        panic!()
    };
    assert!(matches!(
        b.preview_openings(call),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
    assert!(matches!(
        Occt.apply(Some(b), &op),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
}
