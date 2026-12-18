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
        "title":"Lossing","parameters":[["H","10 mm"],["S","4 deg"]],"profile":ids,
        "sketch":{"points":points,"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"block","kind":"extrude","values":[["height","H"]]}]
    });
    let parent = solve(&doc, None).unwrap();

    let b = parent.output().unwrap();
    let pin = |name: &str| b.pin(&RefId::from(name)).unwrap();
    doc["features"].as_array_mut().unwrap().push(json!({
        "id":"F2","kind":"opus.draft","operation_version":1,
        "values":[["angle","S/2"],["dx",0],["dy",0],["dz",1]],
        "faces":[pin("swept:A→B")],"neutral_edge":pin("front_bottom")
    }));
    (doc, parent)
}

fn close(a: f64, b: f64) {
    assert!((a - b).abs() < 1e-7, "{a} vs {b}");
}

#[test]
fn preview_tracks_material_side_and_fixed_section_before_publication() {
    let (mut doc, parent) = fixture();
    let b = parent.output().unwrap();
    let snapshot = Occt.serialize(b).unwrap();
    for (degrees, pull, z) in [(2.0_f64, 1., 0.), (-2., 1., 0.), (2., -3., 10.)] {
        doc["parameters"][1][1] = json!(format!("{} deg", degrees * 2.));
        let f = &mut doc["features"][1];
        f["values"][3][1] = json!(pull);
        if pull < 0. {
            f.as_object_mut().unwrap().remove("neutral_edge");
            f["neutral_plane"] = json!(b.pin(&RefId::from("top")).unwrap());
        }
        let part: Part = serde_json::from_value(doc.clone()).unwrap();
        let steps = part.steps().unwrap();
        let Operation::Registered(call) = &steps[1].1 else {
            panic!()
        };
        assert_eq!(call.owner(), "opus.occt");
        let preview = b.preview_draft(call).unwrap();
        assert_eq!(preview.faces.len(), 1);
        assert_ne!(preview.faces[0], preview.neutral);
        close(preview.inward_at([20., 0., z]), 0.);
        let shift = 10. * degrees.to_radians().tan();
        close(preview.inward_at([20., 0., 10. - z]), shift);
        close(
            Occt.measure(&preview.body).unwrap().volume,
            9600. - 200. * shift,
        );
        let fresh = solve(&doc, None).unwrap();
        let stage = fresh.output().unwrap();
        assert_eq!(
            Occt.serialize(stage).unwrap(),
            Occt.serialize(&preview.body).unwrap()
        );
        let ports = stage.ports().unwrap();
        let y = |k: &str| RefId::from(k).resolve(&ports).witness[0][3];
        close(
            y(if pull > 0. {
                "front_bottom"
            } else {
                "front_top"
            }),
            0.,
        );
        close(
            y(if pull > 0. {
                "front_top"
            } else {
                "front_bottom"
            }),
            shift,
        );
        assert_eq!(Occt.serialize(b).unwrap(), snapshot);
    }
}

#[test]
fn persisted_choice_rebuilds_after_angle_profile_and_source_changes() {
    let (doc, parent) = fixture();
    let src = parent.output().unwrap();
    let frozen = ["front_bottom", "top:A→B", "swept:A→B", "top:C→D"]
        .map(|s| src.pin(&RefId::from(s)).unwrap());
    let first = solve(&doc, Some(&parent)).unwrap();
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("draft.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
    let mut reopened = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(doc, reopened);
    let mut prior = solve(&reopened, None).unwrap();
    assert!(
        first
            .output()
            .unwrap()
            .evidence(&Occt)
            .unwrap()
            .equivalent(prior.output().unwrap().evidence(&Occt).unwrap())
    );
    for (x, degrees, index) in [(40., 3.0_f64, 1), (45., 3., 0), (45., -2., 1)] {
        reopened["parameters"][1][1] = json!(format!("{} deg", degrees * 2.));
        for i in [1, 2] {
            reopened["sketch"]["points"][i]["x"] = json!(x);
        }
        let now = solve(&reopened, Some(&prior)).unwrap();
        assert_eq!(now.recomputed[0], index);
        let fresh = solve(&reopened, None).unwrap();
        let b = now.output().unwrap();
        assert!(
            b.evidence(&Occt)
                .unwrap()
                .equivalent(fresh.output().unwrap().evidence(&Occt).unwrap())
        );
        let ports = b.ports().unwrap();
        for r in &frozen {
            assert_eq!(r.resolve(&ports).status, Status::Resolved);
        }
        close(frozen[0].resolve(&ports).witness[0][3], 0.);
        let delta = 10. * degrees.to_radians().tan();
        close(frozen[1].resolve(&ports).witness[0][3], delta);
        close(
            Occt.measure(b).unwrap().volume,
            x * 10. * (24. - delta / 2.),
        );
        let n = b.plane(&frozen[2]).unwrap()[1];
        assert!((n[2] - degrees.to_radians().sin()).abs() < 1e-10);
        prior = now;
    }
    let b = prior.output().unwrap();
    let finish = Operation::Finish {
        edge: frozen[1].clone(),
        kind: Finish::Chamfer,
        size: 0.25,
    };
    let m = Occt
        .measure(&Occt.apply(Some(b), &finish).unwrap())
        .unwrap();
    assert!(m.valid && m.solids == 1 && m.volume < Occt.measure(b).unwrap().volume);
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
fn external_selection_has_one_registered_owner_and_no_default_provider() {
    let (mut doc, parent) = fixture();
    let mut reg = Registry::default();
    let mut descriptor = Descriptor {
        name: "vendor.tilt".into(),
        version: 1,
        lineage: Some(Lineage::Draft),
        ports: [
            ("angle".into(), Unit::Angle),
            ("dx".into(), Unit::Scalar),
            ("dy".into(), Unit::Scalar),
            ("dz".into(), Unit::Scalar),
        ]
        .into(),
    };
    reg.register("external", descriptor.clone()).unwrap();
    assert!(reg.register("impostor", descriptor.clone()).is_err());
    descriptor.ports.insert("neutral".into(), Unit::Length);
    assert!(
        Registry::default()
            .register("external", descriptor)
            .is_err()
    );
    doc["features"][1]["kind"] = json!("vendor.tilt");
    let part: Part = serde_json::from_value(doc).unwrap();
    let bound = part.steps_with_registry(&reg).unwrap();
    let Operation::Registered(other) = &bound[1].1 else {
        panic!()
    };
    assert_eq!(other.owner(), "external");
    assert!(
        Occt.apply(Some(parent.output().unwrap()), &bound[1].1)
            .is_err()
    );
    assert!(Occt.apply(None, &bound[1].1).is_err());
}

#[test]
fn selection_requires_distinct_pinned_faces_and_exactly_one_pinned_support() {
    let (doc, parent) = fixture();
    let b = parent.output().unwrap();
    let pin = |name: &str| b.pin(&RefId::from(name)).unwrap();
    for (field, input) in [
        ("faces", json!([])),
        ("faces", json!([{"name":"swept:A→B"}])),
        ("faces", json!([pin("bottom:A→B")])),
        ("faces", json!([pin("swept:A→B"), pin("swept:A→B")])),
        ("neutral_edge", json!({"name":"front_bottom"})),
        ("neutral_edge", json!(pin("bottom"))),
        ("neutral_edge", json!(pin("bottom:C→D"))),
        ("neutral_edge", Value::Null),
        ("neutral_plane", json!(pin("bottom"))),
        ("operation_version", json!(2)),
        ("sections", json!([])),
        ("path", json!([])),
        ("open_faces", json!([])),
        (
            "values",
            json!([["angle", "2 mm"], ["dx", 0], ["dy", 0], ["dz", 1]]),
        ),
        (
            "values",
            json!([["angle", "S"], ["dx", 0], ["dy", 0], ["dz", "1 mm"]]),
        ),
        ("values", json!([["angle", "S"], ["dx", 0], ["dy", 0]])),
        (
            "values",
            json!([["angle", "S"], ["dx", 0], ["dy", 0], ["dz", 0]]),
        ),
        (
            "values",
            json!([["angle", "S"], ["dx", 1], ["dy", 0], ["dz", 0]]),
        ),
        (
            "values",
            json!([["angle", "0 deg"], ["dx", 0], ["dy", 0], ["dz", 1]]),
        ),
    ] {
        let mut bad = doc.clone();
        bad["features"][1][field] = input;
        assert!(solve(&bad, Some(&parent)).is_err(), "{bad}");
    }
}

#[test]
fn refusal_cancellation_and_supersession_preserve_revision() {
    let (doc, _) = fixture();
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    let mut too_tall = doc.clone();
    too_tall["parameters"][0][1] = json!("800 mm");
    let denied=w.begin(too_tall).evaluate(|v,b,_| {
        let result=solve(v,Some(&b.value));
        let KernelError::Refused(r)=result.as_ref().err().unwrap().downcast_ref::<KernelError>().unwrap()
            else {panic!("expected a structured refusal")};
        assert_eq!(r.feature_id,"F2");
        assert_eq!(r.code,"feature.draft.refused");
        assert_eq!(r.parameters,json!({"faces":["swept:A→B"],"neutral_edge":"front_bottom","pull_direction":[0.,0.,1.],"angle_deg":2.,"side":"inward"}));
        assert_eq!(r.message_nl(),"De gekozen wand kon niet 2° naar binnen kantelen. Controleer de vaste rand en de trekrichting. Het model is ongewijzigd.");
        result
    });
    assert!(matches!(w.finish(denied), Outcome::Rejected(_)));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let mut next = doc.clone();
    next["parameters"][1][1] = json!("6 deg");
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
        .bind_faces(
            "F2",
            "opus.draft",
            1,
            [
                ("angle".into(), 2.),
                ("dx".into(), 0.),
                ("dy".into(), 0.),
                ("dz".into(), 1.),
            ]
            .into(),
            opus_kernel::registry::FaceSelection {
                faces: vec![side],
                neutral: opus_kernel::registry::Neutral::Plane(
                    b.pin(&RefId::from("start")).unwrap(),
                ),
            },
        )
        .unwrap();
    let Operation::Registered(call) = &op else {
        panic!()
    };
    assert!(matches!(
        b.preview_draft(call),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
    assert!(matches!(
        Occt.apply(Some(b), &op),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
}
