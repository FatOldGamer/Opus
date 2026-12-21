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

const FRONT: &str = "top:A→B";
const BACK: &str = "top:C→D";
const ID: &str = "randgroep:é";

fn fixture(kind: &str) -> (Value, History) {
    let ids = ["A", "B", "C", "D"];
    let fixed = ids.map(|id| json!({"kind":"fix","refs":[id],"value":null}));
    let mut doc = json!({"title":"Randgroep","profile":ids,
        "parameters":[["H","10 mm"],["R","2 mm"]],
        "sketch":{"points":[{"id":"A","x":0,"y":0},{"id":"B","x":40,"y":0},
          {"id":"C","x":40,"y":24},{"id":"D","x":0,"y":24}],
          "lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"block","kind":"extrude","values":[["height","H"]]}]});
    let prior = solve(&doc, None).unwrap();
    let body = prior.output().unwrap();
    let pins = [FRONT, BACK].map(|key| body.pin(&RefId::from(key)).unwrap());
    let field = if kind == "fillet" {
        "radius"
    } else {
        "distance"
    };
    doc["features"].as_array_mut().unwrap().push(json!({
        "kind":format!("opus.{kind}"),"operation_version":1,"id":ID,"edges":pins,
        "values":[[field,"R"]]
    }));
    (doc, prior)
}

#[test]
fn preview_both_contacts_and_persist_generated_faces() {
    for kind in ["fillet", "chamfer"] {
        let (mut doc, parent) = fixture(kind);
        let source = parent.output().unwrap();
        let part: Part = serde_json::from_value(doc.clone()).unwrap();
        let steps = part.steps().unwrap();
        let Operation::Registered(call) = &steps[1].1 else {
            panic!()
        };
        assert_eq!(call.owner(), "opus.occt");
        assert!(Occt.apply(None, &steps[1].1).is_err());
        let snapshot = Occt.serialize(source).unwrap();
        let preview = source.preview_edges(call).unwrap();
        assert_eq!(preview.transitions.len(), 2);
        for transition in &preview.transitions {
            let [a, b] = transition.contacts;
            assert_ne!(a[0], b[0]);
            for contact in [a, b] {
                let [k, len, x, _, _] = preview.body.witness(contact).unwrap();
                assert_eq!(k, 6.);
                assert!((len - 40.).abs() + (x - 20.).abs() < 1e-7);
            }
        }
        let history = solve(&doc, Some(&parent)).unwrap();
        let result = history.output().unwrap();
        assert_eq!(
            Occt.serialize(&preview.body).unwrap(),
            Occt.serialize(result).unwrap()
        );
        assert_eq!(preview.body.ports().unwrap(), result.ports().unwrap());
        assert_eq!(snapshot, Occt.serialize(source).unwrap());
        let pins = [FRONT, BACK].map(|key| result.pin(&RefId::transition(ID, key)).unwrap());
        doc["pinned"] = json!(pins);
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("randen.opus");
        opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
        let mut loaded = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
        assert_eq!(doc, loaded);
        loaded["features"][1]["edges"]
            .as_array_mut()
            .unwrap()
            .reverse();
        loaded["parameters"][0][1] = json!("14 mm");
        loaded["parameters"][1][1] = json!("3 mm");
        let edited = solve(&loaded, Some(&history)).unwrap();
        let fresh = solve(&loaded, None).unwrap();
        let body = edited.output().unwrap();
        assert!(
            body.evidence(&Occt)
                .unwrap()
                .equivalent(fresh.output().unwrap().evidence(&Occt).unwrap())
        );
        let ports = body.ports().unwrap();
        for (i, pin) in pins.iter().enumerate() {
            let binding = pin.resolve(&ports);
            assert_eq!(binding.status, Status::Resolved);
            let [_, _, _, y, z] = binding.witness[0];
            assert!(z > 11. && z < 14.);
            assert!(if i == 0 { y < 3. } else { y > 21. });
        }
        // Removing the original edge must not silently retarget its old face.
        loaded["features"][1]["edges"].as_array_mut().unwrap().pop();
        let reduced = solve(&loaded, Some(&edited)).unwrap();
        let ports = reduced.output().unwrap().ports().unwrap();
        assert_eq!(pins[0].resolve(&ports).status, Status::Missing);
        assert_eq!(pins[1].resolve(&ports).status, Status::Resolved);
    }
}

#[test]
fn reject_wrong_version_units_owner_and_bad_selections() {
    for (kind, field) in [("fillet", "radius"), ("chamfer", "distance")] {
        let (mut doc, parent) = fixture(kind);
        let edge = doc["features"][1]["edges"][0].clone();
        for (key, value) in [
            ("operation_version", json!(2)),
            ("values", json!([[field, "5 deg"]])),
            ("values", json!([[field, 2], ["extra", 1]])),
            ("values", json!([])),
            ("edges", json!([])),
            ("edges", json!([edge, edge])),
            ("edges", json!([{"name":FRONT}])),
            ("supports", json!([edge])),
        ] {
            let mut bad = doc.clone();
            bad["features"][1][key] = value;
            assert!(solve(&bad, Some(&parent)).is_err(), "{bad}");
        }
        if kind == "chamfer" {
            let mut bad = doc.clone();
            bad["features"][1]["values"] = json!([["distance", 2], ["second", 3]]);
            assert!(solve(&bad, Some(&parent)).is_err());
        }
        let mut reg = Registry::default();
        let mut ports = std::collections::BTreeMap::from([(field.into(), Unit::Length)]);
        if kind == "chamfer" {
            ports.insert("second".into(), Unit::Length);
        }
        let d = Descriptor {
            name: format!("vendor.{kind}"),
            version: 1,
            lineage: Some(Lineage::Edges),
            ports,
        };
        reg.register("external", d.clone()).unwrap();
        assert!(reg.register("impostor", d).is_err());
        doc["features"][1]["kind"] = json!(format!("vendor.{kind}"));
        let part: Part = serde_json::from_value(doc).unwrap();
        let steps = part.steps_with_registry(&reg).unwrap();
        assert!(
            Occt.apply(Some(parent.output().unwrap()), &steps[1].1)
                .is_err()
        );
    }
}

#[test]
fn no_partial_publication_after_refusal_cancel_or_late_reply() {
    for kind in ["fillet", "chamfer"] {
        let (doc, _) = fixture(kind);
        let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
        let last = w.current();
        let mut bad = doc.clone();
        bad["parameters"][1][1] = json!("99 mm");
        let failed = w.begin(bad).evaluate(|v, b, _| solve(v, Some(&b.value)));
        let Outcome::Rejected(e) = w.finish(failed) else {
            panic!()
        };
        let Some(KernelError::Refused(r)) = e.downcast_ref::<KernelError>() else {
            panic!("{e:?}")
        };
        assert_eq!(r.feature_id, ID);
        assert_eq!(r.code, format!("feature.{kind}.refused"));
        assert_eq!(r.parameters["edges"], json!([FRONT, BACK]));
        assert!(Arc::ptr_eq(&last, &w.current()));
        let mut next = doc.clone();
        next["parameters"][1][1] = json!("1 mm");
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
}

#[test]
fn a_bad_second_edge_reports_its_pin_and_keeps_the_first_intact() {
    for kind in ["fillet", "chamfer"] {
        let (mut doc, _) = fixture(kind);
        let mut operation = doc["features"].as_array_mut().unwrap().pop().unwrap();
        doc["parameters"][0][1] = json!("60 mm");
        doc["parameters"][1][1] = json!("25 mm");
        let stock = solve(&doc, None).unwrap();
        let b = stock.output().unwrap();
        let unchanged = Occt.serialize(b).unwrap();
        let first = b.pin(&RefId::from("top:D→A")).unwrap();
        let impossible = b.pin(&RefId::from(FRONT)).unwrap();
        // The first face spans 40 mm. The second offers only 24 mm.
        operation["edges"] = json!([first]);
        doc["features"].as_array_mut().unwrap().push(operation);
        let alone = solve(&doc, Some(&stock)).unwrap();
        assert!(alone.output().unwrap().validate().unwrap());
        doc["features"][1]["edges"] = json!([first, impossible]);
        let err = solve(&doc, Some(&alone)).err().unwrap();
        let Some(KernelError::Refused(r)) = err.downcast_ref::<KernelError>() else {
            panic!("{err:?}")
        };
        assert_eq!(r.parameters["failed_edge"], FRONT);
        assert_eq!(r.parameters["fragment"], 0);
        assert_eq!(Occt.serialize(b).unwrap(), unchanged);
    }
}

#[test]
fn no_automatic_cross_solid_selection() {
    for kind in ["fillet", "chamfer"] {
        let (mut doc, _) = fixture(kind);
        let features = doc["features"].as_array_mut().unwrap();
        let mut finish = features.pop().unwrap();
        features.push(
            json!({"id":"row","kind":"opus.linear-pattern","operation_version":1,
            "values":[["dx",1],["dy",0],["dz",0],["step",70],["count",2]]}),
        );
        let copies = solve(&doc, None).unwrap();
        let body = copies.output().unwrap();
        let snapshot = Occt.serialize(body).unwrap();
        let pins = [0, 1].map(|i| body.pin(&RefId::pattern("row", i, FRONT)).unwrap());
        finish["edges"] = json!(pins);
        doc["features"].as_array_mut().unwrap().push(finish);
        let error = solve(&doc, Some(&copies)).err().unwrap();
        assert!(
            matches!(
                error.downcast_ref::<KernelError>(),
                Some(KernelError::Reference(Status::Ambiguous)) | Some(KernelError::Refused(_))
            ),
            "{error:?}"
        );
        assert_eq!(snapshot, Occt.serialize(body).unwrap());
    }
}
