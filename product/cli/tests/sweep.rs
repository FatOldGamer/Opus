#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::registry::{Descriptor, Lineage, Registry, Unit};
use opus_kernel::{Finish, Kernel, KernelError, Occt, Operation, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};

fn fixture() -> Value {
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
fn solve(v: &Value, base: Option<&History>) -> Result<History, Box<dyn std::error::Error>> {
    let part: Part = serde_json::from_value(v.clone())?;
    build(&Occt, part.steps()?, base)
}
fn end(h: &History, pin: &RefId, center: [f64; 3], normal: [f64; 3]) {
    let b = h.output().unwrap();
    let found = pin.resolve(&b.ports().unwrap());
    assert_eq!(found.status, Status::Resolved);
    let [_, n] = b.plane(pin).unwrap();
    for i in 0..3 {
        assert!((found.witness[0][i + 2] - center[i]).abs() < 1e-7);
        assert!((n[i] - normal[i]).abs() < 1e-10);
    }
}

#[test]
fn registered_root_reopens_with_expressions_and_follows_both_edits() {
    let mut doc = fixture();
    let part: Part = serde_json::from_value(doc.clone()).unwrap();
    let mut renamed = part.steps().unwrap().into_linear().unwrap();
    renamed[0].0 = "other".to_string();
    assert!(matches!(build(&Occt,renamed,None),Err(e) if e.to_string()=="feature.source_mismatch"));
    let first = solve(&doc, None).unwrap();
    let b = first.output().unwrap();
    let pins = ["start", "end", "swept:A→B", "end:C→D"].map(|s| b.pin(&RefId::from(s)).unwrap());
    doc["pinned"] = json!(pins);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("rail.opus");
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
    for (r, half) in [(13., 2.), (13., 3.)] {
        reopened["parameters"][0][1] = json!(format!("{r} mm"));
        for (i, x) in [-half, half, half, -half].into_iter().enumerate() {
            reopened["sketch"]["points"][i]["x"] = json!(x);
        }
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
        end(&now, &stored[0], [0.; 3], [0., 0., -1.]);
        end(&now, &stored[1], [r, 0., r], [1., 0., 0.]);
        assert!(
            (Occt.measure(stage).unwrap().volume - 6. * half * r * std::f64::consts::FRAC_PI_2)
                .abs()
                < 1e-7
        );
        for id in &stored {
            assert_eq!(id.resolve(&stage.ports().unwrap()).status, Status::Resolved);
        }
        prior = now;
    }
    reopened["features"][0]["id"] = json!("replacement");
    let other = solve(&reopened, Some(&prior)).unwrap();
    assert_eq!(
        stored[1]
            .resolve(&other.output().unwrap().ports().unwrap())
            .status,
        Status::ProvenanceChanged
    );
}

#[test]
fn split_walls_are_not_bound_to_arbitrary_segments() {
    let mut doc = fixture();
    let one = solve(&doc, None).unwrap();
    let first = one.output().unwrap();
    let side = first.pin(&RefId::from("swept:A→B")).unwrap();
    let tip = first.pin(&RefId::from("end")).unwrap();
    doc["features"][0]["path"] = json!([
        [[0, 0, 0], [0, 0, 10]],
        [[0, 0, 10], [2, 0, 16], [10, 0, 20]]
    ]);
    let chained = solve(&doc, Some(&one)).unwrap();
    let b = chained.output().unwrap();
    end(&chained, &tip, [10., 0., 20.], [1., 0., 0.]);
    let selection = side.resolve(&b.ports().unwrap());
    assert_eq!(selection.status, Status::Ambiguous);
    assert_eq!(selection.indices.len(), 2);
    assert!(b.pin(&side).is_err());
    let edge = b.pin(&RefId::from("end:C→D")).unwrap();
    let before = Occt.serialize(b).unwrap();
    let cut = Occt
        .apply(
            Some(b),
            &Operation::Finish {
                edge: edge.clone(),
                kind: Finish::Chamfer,
                size: 0.25,
            },
        )
        .unwrap();
    let m = Occt.measure(&cut).unwrap();
    assert!(m.valid && m.solids == 1 && m.volume < Occt.measure(b).unwrap().volume);
    assert_eq!(edge.resolve(&cut.ports().unwrap()).status, Status::Missing);
    assert_eq!(before, Occt.serialize(b).unwrap());
}

#[test]
fn only_complete_current_revisions_publish() {
    let doc = fixture();
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    for path in [
        json!([[[0, 0, 0], [0, 0, 5]], [[0, 0, 6], [0, 0, 7]]]),
        json!([[[0, 0, 0], [2, 0, 0]]]),
        json!([[[0, 0, 0], [1, 0, 1], [2, 0, 0]]]),
    ] {
        let mut bad = doc.clone();
        bad["features"][0]["path"] = path;
        let rejected = w.begin(bad).evaluate(|v, b, _| solve(v, Some(&b.value)));
        let Outcome::Rejected(err) = w.finish(rejected) else {
            panic!("published invalid path")
        };
        assert!(matches!(
            err.downcast_ref::<KernelError>(),
            Some(KernelError::InvalidDimensions)
        ));
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    let mut straight = doc.clone();
    straight["features"][0]["path"] = json!([[[0, 0, 0], [0, 0, 30]]]);
    let stale = w
        .begin(straight.clone())
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let request = w.begin(straight.clone());
    let flag = request.cancellation();
    let pending = request.evaluate(|v, b, t| {
        let p = with_cancel(t, || solve(v, Some(&b.value)))?;
        let preview = p.output().unwrap();
        end(
            &p,
            &preview.pin(&RefId::from("start"))?,
            [0.; 3],
            [0., 0., -1.],
        );
        end(
            &p,
            &preview.pin(&RefId::from("end"))?,
            [0., 0., 30.],
            [0., 0., 1.],
        );
        assert!((Occt.measure(p.output().unwrap()).unwrap().volume - 360.).abs() < 1e-7);
        assert!(Arc::ptr_eq(&last, &w.current()));
        flag.store(true, Ordering::Release);
        Ok::<_, Box<dyn std::error::Error>>(p)
    });
    assert!(matches!(w.finish(stale), Outcome::Superseded));
    assert!(matches!(w.finish(pending), Outcome::Cancelled));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let final_edit = w
        .begin(straight)
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    assert!(matches!(w.finish(final_edit), Outcome::Committed));
}

#[test]
fn external_profile_descriptor_binds_without_an_operation_name_in_the_evaluator() {
    let mut doc = fixture();
    doc["features"][0]["kind"] = json!("vendor.path");
    let mut reg = Registry::default();
    let mut d = Descriptor {
        name: "vendor.path".into(),
        version: 1,
        lineage: Some(Lineage::Profile),
        ports: ["xx", "xy", "xz"]
            .map(|s| (s.into(), Unit::Scalar))
            .into_iter()
            .collect(),
    };
    reg.register("external", d.clone()).unwrap();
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
    assert_eq!(call.args()["path"][0][1], json!([2., 0., 6.]));
    assert_eq!(call.args()["profile"][0], json!([-2., -1.5]));
    for key in ["path", "profile"] {
        let mut wrong = Registry::default();
        d.ports.insert(key.into(), Unit::Length);
        assert!(wrong.register("external", d.clone()).is_err());
        d.ports.remove(key);
    }
    let mut missing = doc.clone();
    missing["features"][0]
        .as_object_mut()
        .unwrap()
        .remove("path");
    assert!(bind(missing).is_err());
    let mut angle = doc.clone();
    angle["features"][0]["path"][0][0][2] = json!("90 deg");
    assert!(bind(angle).is_err());
    doc["features"][0]["operation_version"] = json!(2);
    assert!(bind(doc).is_err());
}
