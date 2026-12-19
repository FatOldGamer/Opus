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
        "title":"Offset","parameters":[["H","10 mm"],["D","2 mm"]],"profile":ids,
        "sketch":{"points":points,"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"block","kind":"extrude","values":[["height","H"]]}]
    });
    let parent = solve(&doc, None).unwrap();

    doc["features"].as_array_mut().unwrap().push(json!({
        "id":"F2","kind":"opus.offset","operation_version":1,
        "values":[["distance","D/2"],["round",1]]
    }));
    (doc, parent)
}

fn close(a: f64, b: f64) {
    assert!((a - b).abs() < 1e-7, "{a} vs {b}");
}

#[test]
fn preview_identifies_transitions_and_never_redirects_the_replaced_edge() {
    let (mut doc, parent) = fixture();
    let b = parent.output().unwrap();
    let snapshot = Occt.serialize(b).unwrap();
    let edge = b.pin(&RefId::from("front_bottom")).unwrap();
    for (distance, round) in [(1., true), (-1., true), (1., false), (-1., false)] {
        doc["parameters"][1][1] = json!(format!("{} mm", distance * 2.));
        doc["features"][1]["values"][1][1] = json!(u8::from(round));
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
        let preview = b.preview_offset(call).unwrap();
        close(preview.signed_distance_mm, distance);
        assert_eq!(preview.round, round);
        let arc = round && distance > 0.;
        let joins = &preview.transitions;
        assert_eq!(joins.len(), if arc { 20 } else { 0 });
        assert_eq!(
            joins.iter().filter(|t| t.from_edge).count(),
            if arc { 12 } else { 0 }
        );
        for t in joins {
            let [radius, x, y, z] = preview.body.curvature([t.face, 0]).unwrap();
            close(radius, 1.);
            close(x * x + y * y + z * z, if t.from_edge { 1. } else { 0. });
            close(
                b.witness([t.source, 0]).unwrap()[0],
                if t.from_edge { 6. } else { 7. },
            );
        }
        let ports = preview.body.ports().unwrap();
        close(
            RefId::from("top").resolve(&ports).witness[0][4],
            10. + distance,
        );
        close(
            RefId::from("bottom").resolve(&ports).witness[0][4],
            -distance,
        );
        assert_eq!(
            edge.resolve(&ports).status,
            if arc {
                Status::Missing
            } else {
                Status::Resolved
            }
        );
        if arc {
            let finish = Operation::Finish {
                edge: edge.clone(),
                kind: Finish::Chamfer,
                size: 0.2,
            };
            assert!(matches!(
                Occt.apply(Some(&preview.body), &finish),
                Err(KernelError::Reference(Status::Missing))
            ));
        }
        let fresh = solve(&doc, None).unwrap();
        let stage = fresh.output().unwrap();
        assert_eq!(
            Occt.serialize(stage).unwrap(),
            Occt.serialize(&preview.body).unwrap()
        );
        assert_eq!(stage.ports().unwrap(), ports);
        assert_eq!(Occt.serialize(b).unwrap(), snapshot);
    }
}

#[test]
fn persisted_expression_transition_profile_and_source_identity() {
    let (doc, parent) = fixture();
    let src = parent.output().unwrap();
    let top = src.pin(&RefId::from("top")).unwrap();
    let edge = src.pin(&RefId::from("front_bottom")).unwrap();
    let first = solve(&doc, Some(&parent)).unwrap();
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("offset.opus");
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
    for (x, d, round, index) in [
        (40., 2., 1, 1),
        (40., 2., 0, 1),
        (45., 2., 0, 0),
        (45., -1., 0, 1),
    ] {
        reopened["parameters"][1][1] = json!(format!("{} mm", d * 2.));
        reopened["features"][1]["values"][1][1] = json!(round);
        for i in [1, 2] {
            reopened["sketch"]["points"][i]["x"] = json!(x);
        }
        let now = solve(&reopened, Some(&prior)).unwrap();
        assert_eq!(now.recomputed[0], index);
        let fresh = solve(&reopened, None).unwrap();
        let body = now.output().unwrap();
        assert!(
            body.evidence(&Occt)
                .unwrap()
                .equivalent(fresh.output().unwrap().evidence(&Occt).unwrap())
        );
        let ports = body.ports().unwrap();
        let cap = top.resolve(&ports);
        assert_eq!(cap.status, Status::Resolved);
        close(cap.witness[0][4], 10. + d);
        if round == 0 {
            close(
                Occt.measure(body).unwrap().volume,
                (x + 2. * d) * (24. + 2. * d) * (10. + 2. * d),
            );
            assert_eq!(edge.resolve(&ports).status, Status::Resolved);
            close(edge.resolve(&ports).witness[0][3], -d);
        }
        prior = now;
    }
    let b = prior.output().unwrap();
    let finish = Operation::Finish {
        edge: edge.clone(),
        kind: Finish::Chamfer,
        size: 0.25,
    };
    let m = Occt
        .measure(&Occt.apply(Some(b), &finish).unwrap())
        .unwrap();
    assert!(m.valid && m.solids == 1 && m.volume < Occt.measure(b).unwrap().volume);
    reopened["features"][0]["id"] = json!("replacement");
    let other = solve(&reopened, Some(&prior)).unwrap();
    let body = other.output().unwrap();
    assert_eq!(
        top.resolve(&body.ports().unwrap()).status,
        Status::ProvenanceChanged
    );
    assert!(matches!(
        Occt.apply(Some(body), &finish),
        Err(KernelError::Reference(Status::ProvenanceChanged))
    ));
}

#[test]
fn exact_schema_units_and_provider_required() {
    let (mut doc, parent) = fixture();
    for (version, values) in [
        (2, json!([["distance", "D"], ["round", 1]])),
        (1, json!([["distance", "3 deg"], ["round", 1]])),
        (1, json!([["distance", "D"], ["round", "1 mm"]])),
        (1, json!([["distance", "D"], ["round", 0.5]])),
        (1, json!([["distance", "D"]])),
        (1, json!([["distance", "D"], ["round", 1], ["extra", 0]])),
    ] {
        let mut bad = doc.clone();
        bad["features"][1]["operation_version"] = json!(version);
        bad["features"][1]["values"] = values;
        assert!(solve(&bad, Some(&parent)).is_err(), "{bad}");
    }
    let mut reg = Registry::default();
    let mut descriptor = Descriptor {
        name: "vendor.skin".into(),
        version: 1,
        lineage: Some(Lineage::Offset),
        ports: [
            ("distance".into(), Unit::Length),
            ("round".into(), Unit::Scalar),
        ]
        .into(),
    };
    reg.register("external", descriptor.clone()).unwrap();
    assert!(reg.register("impostor", descriptor.clone()).is_err());
    descriptor.ports.insert("round".into(), Unit::Length);
    assert!(
        Registry::default()
            .register("external", descriptor)
            .is_err()
    );
    doc["features"][1]["kind"] = json!("vendor.skin");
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
}

#[test]
fn refusal_cancellation_and_supersession_preserve_revision() {
    let (doc, _) = fixture();
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    for d in [0., -5., -6., 1.] {
        let mut bad = doc.clone();
        bad["parameters"][1][1] = json!(format!("{} mm", d * 2.));
        if d == 1. {
            // Valid distance, deliberately unsupported two-body input.
            bad["features"].as_array_mut().unwrap().insert(
                1,
                json!({
                    "id":"mirror","kind":"opus.mirror-body","operation_version":1,
                    "values":[["x",60],["y",0],["z",0],["nx",1],["ny",0],["nz",0],["keep",1]]
                }),
            );
        }
        let denied=w.begin(bad).evaluate(|v,b,_| {
            let result=solve(v,Some(&b.value));
            let KernelError::Refused(r)=result.as_ref().err().unwrap().downcast_ref::<KernelError>().unwrap()
                else {panic!("expected a structured refusal")};
            assert_eq!(r.feature_id,"F2");
            assert_eq!(r.code,"feature.offset.refused");
            assert_eq!(r.parameters,json!({"signed_distance_mm":d,"side":if d<0. {"inward"}else{"outward"},"transition":"round"}));
            if d==1. {
                assert_eq!(r.message_nl(),"De buitenkant kon niet 1 mm worden verplaatst. Controleer de afstand en de overgangen. Het model is ongewijzigd.");
            }
            result
        });
        assert!(matches!(w.finish(denied), Outcome::Rejected(_)));
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    let mut next = doc.clone();
    next["parameters"][1][1] = json!("3 mm");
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
