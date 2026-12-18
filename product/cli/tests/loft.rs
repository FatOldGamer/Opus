#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::registry::{Descriptor, Lineage, Registry, Unit};
use opus_kernel::{Finish, Kernel, Occt, Operation, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};

fn fixture() -> Value {
    // The contours deliberately have different storage order and vertex IDs.
    let points = ["A", "B", "C", "D", "E", "F", "G", "H"];
    let coordinates = [[-2., -1.5], [2., -1.5], [2., 1.5], [-2., 1.5]];
    let fixed = points.map(|p| json!({"kind":"fix","refs":[p],"value":null}));
    let vertices = points
        .iter()
        .zip(coordinates.into_iter().cycle())
        .map(|(id, [x, y])| json!({"id":id,"x":x,"y":y}))
        .collect::<Vec<_>>();
    json!({
        "title":"Overgang", "profile":points, "parameters":[["H","9 mm"],["U","6 mm"],["K",2]],
        "sketch":{"points":vertices,"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"skin","kind":"opus.loft","operation_version":1,"values":[],
            "sections":[
                {"id":"base","order":["A","B","C","D"],"start":"A","origin":[0,0,0],"scale":1,"links":[]},
                {"id":"tip","order":["G","H","E","F"],"start":"E","origin":["U",0,"H"],"scale":"K",
                 "links":[["C","G"],["B","F"],["A","E"],["D","H"]]}
            ]}]
    })
}
type Error = Box<dyn std::error::Error>;
fn solve(v: &Value, base: Option<&History>) -> Result<History, Error> {
    let part: Part = serde_json::from_value(v.clone())?;
    build(&Occt, part.steps()?, base)
}

#[test]
fn preview_connectors_use_selected_starts_before_build() {
    let mut reg = Registry::default();
    let mut descriptor = Descriptor {
        name: "vendor.ruled".into(),
        ports: Default::default(),
        version: 1,
        lineage: Some(Lineage::Sections),
    };
    reg.register("external", descriptor.clone()).unwrap();
    descriptor.ports.insert("sections".into(), Unit::Scalar);
    assert!(
        Registry::default()
            .register("external", descriptor)
            .is_err()
    );
    let mut doc = fixture();
    doc["features"][0]["kind"] = json!("vendor.ruled");
    let bind = |v: Value| {
        serde_json::from_value::<Part>(v)
            .unwrap()
            .steps_with_registry(&reg)
    };
    let steps = bind(doc.clone()).unwrap();
    let Operation::Registered(call) = &steps[0].1 else {
        panic!()
    };
    assert_eq!(call.owner(), "external");
    let lines = call.connectors().unwrap();
    assert_eq!(
        lines,
        vec![
            [[-2., -1.5, 0.], [2., -3., 9.]],
            [[2., -1.5, 0.], [10., -3., 9.]],
            [[2., 1.5, 0.], [10., 3., 9.]],
            [[-2., 1.5, 0.], [2., 3., 9.]]
        ]
    );
    for (field, bad) in [
        ("start", json!("H")),
        ("start", json!("?")),
        ("id", json!("base")),
        ("links", json!([])),
        (
            "links",
            json!([["A", "E"], ["B", "F"], ["C", "G"], ["A", "H"]]),
        ),
        (
            "links",
            json!([["A", "E"], ["B", "E"], ["C", "G"], ["D", "H"]]),
        ),
        (
            "links",
            json!([["A", "E"], ["B", "G"], ["C", "F"], ["D", "H"]]),
        ),
        ("order", json!(["E", "F", "G", "G"])),
        ("order", json!(["E", "F", "G"])),
        ("origin", json!([0, 0, "90 deg"])),
        ("scale", json!("10 mm")),
        ("scale", json!(0)),
    ] {
        let mut bad_doc = doc.clone();
        bad_doc["features"][0]["sections"][1][field] = bad;
        assert!(bind(bad_doc).is_err(), "{field}");
    }
    for (key, bad) in [
        ("operation_version", json!(2)),
        ("path", json!([])),
        ("sections", json!(null)),
    ] {
        let mut bad_doc = doc.clone();
        bad_doc["features"][0][key] = bad;
        assert!(bind(bad_doc).is_err());
    }
}

#[test]
fn saved_links_control_history_and_equal_geometry_cannot_hide_source_change() {
    let mut doc = fixture();
    let first = solve(&doc, None).unwrap();
    let b = first.output().unwrap();
    let m = Occt.measure(b).unwrap();
    assert!(m.valid && (m.volume - 252.).abs() < 1e-7);
    let pins = ["start", "end", "swept:A→B", "end:C→D"].map(|s| b.pin(&RefId::from(s)).unwrap());
    doc["pinned"] = json!(pins);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("skin.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
    let mut reopened = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(doc, reopened);
    let stored: [RefId; 4] = serde_json::from_value(reopened["pinned"].clone()).unwrap();
    let mut prior = solve(&reopened, None).unwrap();
    assert!(
        b.evidence(&Occt)
            .unwrap()
            .equivalent(prior.output().unwrap().evidence(&Occt).unwrap())
    );
    for (shift, k) in [(7., 2.), (7., 1.5)] {
        reopened["parameters"][1][1] = json!(format!("{shift} mm"));
        reopened["parameters"][2][1] = json!(k);
        let now = solve(&reopened, Some(&prior)).unwrap();
        assert_eq!(now.recomputed, [0]);
        let stage = now.output().unwrap();
        let other = solve(&reopened, None).unwrap();
        assert!(
            stage
                .evidence(&Occt)
                .unwrap()
                .equivalent(other.output().unwrap().evidence(&Occt).unwrap())
        );
        let ports = stage.ports().unwrap();
        for r in &stored {
            assert_eq!(r.resolve(&ports).status, Status::Resolved);
        }
        assert!((stored[1].resolve(&ports).witness[0][2] - shift).abs() < 1e-7);
        assert!((Occt.measure(stage).unwrap().volume - 36. * (1. + k + k * k)).abs() < 1e-7);
        prior = now;
    }
    let old = prior.output().unwrap();
    let before = Occt.serialize(old).unwrap();
    let finish = Operation::Finish {
        edge: stored[3].clone(),
        kind: Finish::Chamfer,
        size: 0.1,
    };
    let cut = Occt.apply(Some(old), &finish).unwrap();
    let m = Occt.measure(&cut).unwrap();
    assert!(m.valid && m.solids == 1 && m.volume < Occt.measure(old).unwrap().volume);
    assert_eq!(before, Occt.serialize(old).unwrap());
    reopened["features"][0]["sections"][1]["id"] = json!("replacement");
    let replaced = solve(&reopened, Some(&prior)).unwrap();
    let new = replaced.output().unwrap();
    assert_eq!(before, Occt.serialize(new).unwrap());
    assert!(
        !old.evidence(&Occt)
            .unwrap()
            .equivalent(new.evidence(&Occt).unwrap())
    );
    let ports = new.ports().unwrap();
    assert_eq!(stored[0].resolve(&ports).status, Status::Resolved);
    for id in &stored[1..] {
        assert_eq!(id.resolve(&ports).status, Status::ProvenanceChanged);
    }
    assert!(Occt.apply(Some(new), &finish).is_err());
}

#[test]
fn intermediate_contour_splits_the_wall_and_preserves_end_binding() {
    let mut doc = fixture();
    let one = solve(&doc, None).unwrap();
    let stage = one.output().unwrap();
    let side = stage.pin(&RefId::from("swept:A→B")).unwrap();
    let end = stage.pin(&RefId::from("end:C→D")).unwrap();
    doc["features"][0]["sections"]
        .as_array_mut()
        .unwrap()
        .insert(
            1,
            json!({
                "id":"mid","order":["B","C","D","A"],"start":"A","scale":1.25,
                "origin":[-1,2,"H/2"],"links":[["A","A"],["B","B"],["C","C"],["D","D"]]
            }),
        );
    let changed = solve(&doc, Some(&one)).unwrap();
    let updated = changed.output().unwrap();
    let ports = updated.ports().unwrap();
    assert_eq!(end.resolve(&ports).status, Status::Resolved);
    let split = side.resolve(&ports);
    assert_eq!(split.status, Status::Ambiguous);
    assert_eq!(split.indices.len(), 2);
    assert!(updated.pin(&side).is_err());
}

#[test]
fn invalid_correspondence_and_cancellation_never_replace_a_revision() {
    let doc = fixture();
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    for (k, v) in [
        ("links", json!([])),
        ("origin", json!([0, 0, -1])),
        ("scale", json!(0)),
    ] {
        let mut bad = doc.clone();
        bad["features"][0]["sections"][1][k] = v;
        let refusal = w.begin(bad).evaluate(|v, b, _| solve(v, Some(&b.value)));
        assert!(matches!(w.finish(refusal), Outcome::Rejected(_)));
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    let mut next = doc.clone();
    next["parameters"][0][1] = json!("14 mm");
    let stale = w
        .begin(next.clone())
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let request = w.begin(next.clone());
    let flag = request.cancellation();
    let pending = request.evaluate(|v, b, t| {
        let preview = with_cancel(t, || solve(v, Some(&b.value)))?;
        assert!(Arc::ptr_eq(&last, &w.current()));
        flag.store(true, Ordering::Release);
        Ok::<_, Error>(preview)
    });
    assert!(matches!(w.finish(stale), Outcome::Superseded));
    assert!(matches!(w.finish(pending), Outcome::Cancelled));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let good = w.begin(next).evaluate(|v, b, _| solve(v, Some(&b.value)));
    assert!(matches!(w.finish(good), Outcome::Committed));
}
