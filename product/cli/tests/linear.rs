#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::{Finish, Kernel, KernelError, Occt, Operation, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};

const ID: &str = "rij:é";
const EDGE: &str = "bottom:A→B";

fn row(id: &str, step: Value, count: f64) -> Value {
    json!({"id":id, "kind":"opus.linear-pattern", "operation_version":1,
        "values":[["dx",2],["dy",0],["dz",0],["step",step],["count",count]]})
}
fn fixture(step: f64, count: f64) -> Value {
    let fixed = ["A", "B", "C", "D"].map(|p| json!({"kind":"fix","refs":[p],"value":null}));
    json!({
        "title":"Rij", "profile":["A","B","C","D"],
        "parameters":[["pitch",format!("{step} mm")]],
        "sketch":{"points":[{"id":"A","x":0,"y":0},{"id":"B","x":6,"y":0},
          {"id":"C","x":6,"y":4},{"id":"D","x":0,"y":4}],"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"plate","kind":"extrude","values":[["height",2]]},
        row(ID,json!("pitch"),count)]
    })
}
fn solve(value: &Value, base: Option<&History>) -> Result<History, Box<dyn std::error::Error>> {
    let part: Part = serde_json::from_value(value.clone())?;
    build(&Occt, part.steps()?, base)
}
fn x(id: &RefId, h: &History) -> f64 {
    let b = id.resolve(&h.output().unwrap().ports().unwrap());
    assert_eq!(b.status, Status::Resolved);
    assert_eq!(b.witness.len(), 1);
    b.witness[0][2]
}

#[test]
fn stored_positions_survive_reordering_of_space_and_count_edits() {
    let mut doc = fixture(15., 4.);
    let start = solve(&doc, None).unwrap();
    let body = start.output().unwrap();
    let pins: Vec<_> = (0..4)
        .map(|i| body.pin(&RefId::pattern(ID, i, EDGE)).unwrap())
        .collect();
    doc["pinned"] = json!(pins);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("row.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
    let persisted = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(persisted, doc);
    let after = solve(&persisted, None).unwrap();
    assert!(
        body.evidence(&Occt)
            .unwrap()
            .equivalent(after.output().unwrap().evidence(&Occt).unwrap())
    );
    let ids: Vec<RefId> = serde_json::from_value(persisted["pinned"].clone()).unwrap();
    // Image 1 takes the former place of image 2. Identity follows the slot.
    let moved = solve(&fixture(30., 3.), Some(&after)).unwrap();
    assert_eq!(moved.recomputed, [1]);
    for (i, pin) in ids.iter().enumerate().take(3) {
        assert!((x(pin, &moved) - (3. + 30. * i as f64)).abs() < 1e-7);
    }
    let table = moved.output().unwrap().ports().unwrap();
    assert_eq!(ids[3].resolve(&table).status, Status::Missing);
    let mut reversed = fixture(15., 5.);
    reversed["features"][1]["values"][0][1] = json!(-1.);
    let back = solve(&reversed, Some(&moved)).unwrap();
    for (i, pin) in ids.iter().enumerate() {
        assert!((x(pin, &back) - (3. - 15. * i as f64)).abs() < 1e-7);
    }
    let mut renamed = doc.clone();
    renamed["features"][0]["id"] = json!("new");
    let other = solve(&renamed, None).unwrap();
    assert_eq!(
        ids[2]
            .resolve(&other.output().unwrap().ports().unwrap())
            .status,
        Status::ProvenanceChanged
    );
    doc["features"][1]["suppressed"] = json!(true);
    let hidden = solve(&doc, Some(&after)).unwrap();
    let table = hidden.output().unwrap().ports().unwrap();
    assert_eq!(ids[0].resolve(&table).status, Status::Resolved);
    assert!(
        ids[1..]
            .iter()
            .all(|id| id.resolve(&table).status == Status::Missing)
    );
}

#[test]
fn only_the_selected_copy_is_chamfered() {
    let h = solve(&fixture(15., 4.), None).unwrap();
    let shape = h.output().unwrap();
    let pins: Vec<_> = (0..4)
        .map(|i| shape.pin(&RefId::pattern(ID, i, EDGE)).unwrap())
        .collect();
    let old = Occt.serialize(shape).unwrap();
    let chamfer = Operation::Finish {
        edge: pins[2].clone(),
        kind: Finish::Chamfer,
        size: 0.5,
    };
    let finished = Occt.apply(Some(shape), &chamfer).unwrap();
    let m = Occt.measure(&finished).unwrap();
    assert!(m.valid && m.solids == 4);
    assert!((m.volume - (192. - 6. * 0.5 * 0.5 / 2.)).abs() < 1e-7);
    let ports = finished.ports().unwrap();
    for (i, pin) in pins.iter().enumerate() {
        assert_eq!(
            pin.resolve(&ports).status,
            if i == 2 {
                Status::Missing
            } else {
                Status::Resolved
            }
        );
    }
    assert_eq!(old, Occt.serialize(shape).unwrap());
}

#[test]
fn nested_row_preserves_both_positions_and_reports_a_collision_at_two() {
    let mut doc = fixture(30., 2.);
    doc["features"]
        .as_array_mut()
        .unwrap()
        .push(row("nested", json!(15), 3.));
    let err = solve(&doc, None).err().unwrap();
    assert_eq!(err.to_string(), "feature.pattern.copy_failed position=2");
    doc["features"][2]["values"][1][1] = json!(2);
    let h = solve(&doc, None).unwrap();
    let first = RefId::pattern(ID, 1, EDGE);
    let nested = RefId::pattern("nested", 2, first.name());
    let body = h.output().unwrap();
    let ports = body.ports().unwrap();
    let b = body.pin(&nested).unwrap().resolve(&ports);
    assert_eq!(b.status, Status::Resolved);
    assert!((b.witness[0][2] - 33. - 30. / 2f64.sqrt()).abs() < 1e-7);
    assert!((b.witness[0][3] - 30. / 2f64.sqrt()).abs() < 1e-7);
    assert_eq!(Occt.measure(body).unwrap().solids, 6);
}

#[test]
fn preview_all_positions_before_publication_and_keep_last_revision_on_error() {
    let doc = fixture(12., 4.);
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let last = w.current();
    let mut missing = doc.clone();
    missing["features"][0]["suppressed"] = json!(true);
    let mut wrong_unit = doc.clone();
    wrong_unit["features"][1]["values"][4][1] = json!("4 mm");
    let mut wrong_version = doc.clone();
    wrong_version["features"][1]["operation_version"] = json!(9);
    for broken in [
        missing,
        wrong_unit,
        wrong_version,
        fixture(15., 2.5),
        fixture(15., 1025.),
    ] {
        let proposal = w.begin(broken).evaluate(|v, b, _| solve(v, Some(&b.value)));
        assert!(matches!(w.finish(proposal), Outcome::Rejected(_)));
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    let mut conflict = fixture(30., 2.);
    conflict["features"]
        .as_array_mut()
        .unwrap()
        .push(row("conflict", json!(15), 3.));
    let proposal = w
        .begin(conflict)
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let Outcome::Rejected(error) = w.finish(proposal) else {
        panic!("coincident item committed")
    };
    assert!(matches!(
        error.downcast_ref::<KernelError>(),
        Some(KernelError::CopyFailed(2))
    ));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let stale = w
        .begin(fixture(21., 4.))
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let request = w.begin(fixture(15., 4.));
    let cancellation = request.cancellation();
    let stopped = request.evaluate(|v, b, t| {
        let staged = with_cancel(t, || solve(v, Some(&b.value)))?;
        // Inspect the exact, unpublished geometry instead of a second sketch model.
        for (i, offset) in [0., 15., 30., 45.].into_iter().enumerate() {
            assert!((x(&RefId::pattern(ID, i, EDGE), &staged) - 3. - offset).abs() < 1e-7);
        }
        assert!(Arc::ptr_eq(&last, &w.current()));
        cancellation.store(true, Ordering::Release);
        Ok::<_, Box<dyn std::error::Error>>(staged)
    });
    assert!(matches!(w.finish(stale), Outcome::Superseded));
    assert!(matches!(w.finish(stopped), Outcome::Cancelled));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let proposal = w
        .begin(fixture(20., 4.))
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    assert!(matches!(w.finish(proposal), Outcome::Committed));
    assert!((x(&RefId::pattern(ID, 3, EDGE), &w.current().value) - 63.).abs() < 1e-7);
}

#[test]
fn first_unrepresentable_position_is_reported() {
    let err = solve(&fixture(300_000_000., 3.), None).err().unwrap();
    assert!(matches!(
        err.downcast_ref::<KernelError>(),
        Some(KernelError::CopyFailed(2))
    ));
}

#[test]
fn upper_count_limit_preserves_the_final_member() {
    let h = solve(&fixture(15., 1024.), None).unwrap();
    let body = h.output().unwrap();
    let pin = body.pin(&RefId::pattern(ID, 1023, EDGE)).unwrap();
    let properties = body.properties().unwrap();
    assert_eq!(properties.solids, 1024);
    assert!((properties.volume - 48. * 1024.).abs() < 1e-7);
    assert!((x(&pin, &h) - 3. - 1023. * 15.).abs() < 1e-7);
}

#[test]
fn identical_bounds_without_identical_material_do_not_prove_coincidence() {
    // The mirror and the first translated box both span X = 15..21.
    let mut doc = fixture(15., 2.);
    let steps = doc["features"].as_array_mut().unwrap();
    steps.insert(
        1,
        json!({"id":"mirror","kind":"opus.mirror-body","operation_version":1,
         "values":[["x",10.5],["y",0],["z",0],["nx",1],["ny",0],["nz",0],["keep",1]]}),
    );
    let error = solve(&doc, None).err().unwrap();
    assert!(matches!(
        error.downcast_ref::<KernelError>(),
        Some(KernelError::CopyFailed(1))
    ));
    // With an eccentric bore, the reflected hole lands at 19 and the translated
    // hole at 17. Both solids remain separately addressable despite overlap.
    doc["features"].as_array_mut().unwrap().insert(
        1,
        json!({"id":"hole","kind":"hole",
        "values":[["x",2],["y",2],["diameter",1]]}),
    );
    let h = solve(&doc, None).unwrap();
    let m = Occt.measure(h.output().unwrap()).unwrap();
    assert!(m.valid && m.solids == 4);
    let mut centers: Vec<_> = m.holes.iter().map(|p| p[0]).collect();
    centers.sort_by(f64::total_cmp);
    assert_eq!(centers.len(), 4);
    for (x, expected) in centers.iter().zip([2., 17., 19., 34.]) {
        assert!((x - expected).abs() < 1e-7);
    }
    assert!((m.volume - (192. - 2. * std::f64::consts::PI)).abs() < 1e-7);
}
