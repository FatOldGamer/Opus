#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::{Finish, Kernel, KernelError, Occt, Operation, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};

const ID: &str = "kring:é";
const EDGE: &str = "bottom:A→B";

fn fixture(angle: f64, count: f64) -> Value {
    let fixed = ["A", "B", "C", "D"].map(|p| json!({"kind":"fix","refs":[p],"value":null}));
    json!({
        "title":"Kring", "profile":["A","B","C","D"],
        "parameters":[["turn",format!("{angle} deg")]],
        "sketch":{"points":[{"id":"A","x":0,"y":0},{"id":"B","x":6,"y":0},
          {"id":"C","x":6,"y":4},{"id":"D","x":0,"y":4}],"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"plate","kind":"extrude","values":[["height",2]]},
        {"id":ID,"kind":"opus.circular-pattern","operation_version":1,
        "values":[["x",-11],["y",0],["z",-5],["dx",0],["dy",0],["dz",2],["angle","turn"],["count",count]]}]
    })
}
fn solve(value: &Value, base: Option<&History>) -> Result<History, Box<dyn std::error::Error>> {
    let part: Part = serde_json::from_value(value.clone())?;
    build(&Occt, part.steps()?, base)
}
fn at(h: &History, pin: &RefId, expected: [f64; 3]) {
    let found = pin.resolve(&h.output().unwrap().ports().unwrap());
    assert_eq!(found.status, Status::Resolved);
    assert_eq!(found.witness.len(), 1);
    for (x, y) in found.witness[0][2..].iter().zip(expected) {
        assert!((x - y).abs() < 1e-7, "{found:?} vs {expected:?}");
    }
}

#[test]
fn pin_survives_storage_and_moves_with_index_instead_of_location() {
    let mut doc = fixture(90., 4.);
    let h = solve(&doc, None).unwrap();
    let body = h.output().unwrap();
    let pins: Vec<_> = (0..4)
        .map(|i| body.pin(&RefId::pattern(ID, i, EDGE)).unwrap())
        .collect();
    doc["pinned"] = json!(pins);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("circle.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone()).unwrap()).unwrap();
    let persisted = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(persisted, doc);
    let ids: Vec<RefId> = serde_json::from_value(persisted["pinned"].clone()).unwrap();
    let opened = solve(&persisted, None).unwrap();
    assert!(
        body.evidence(&Occt)
            .unwrap()
            .equivalent(opened.output().unwrap().evidence(&Occt).unwrap())
    );
    at(&opened, &ids[1], [-11., 14., 0.]);
    let reversed = solve(&fixture(-90., 3.), Some(&opened)).unwrap();
    assert_eq!(reversed.recomputed, [1]);
    at(&reversed, &ids[1], [-11., -14., 0.]);
    at(&reversed, &ids[2], [-25., 0., 0.]);
    assert_eq!(
        ids[3]
            .resolve(&reversed.output().unwrap().ports().unwrap())
            .status,
        Status::Missing
    );
    let mut changed = fixture(45., 5.);
    changed["features"][1]["values"][0][1] = json!(-13.);
    let moved = solve(&changed, Some(&reversed)).unwrap();
    at(&moved, &ids[2], [-13., 16., 0.]);
    changed["features"][0]["id"] = json!("another");
    let other = solve(&changed, Some(&moved)).unwrap();
    assert_eq!(
        ids[2]
            .resolve(&other.output().unwrap().ports().unwrap())
            .status,
        Status::ProvenanceChanged
    );
    doc["features"][1]["suppressed"] = json!(true);
    let hidden = solve(&doc, Some(&opened)).unwrap();
    let table = hidden.output().unwrap().ports().unwrap();
    assert_eq!(ids[0].resolve(&table).status, Status::Resolved);
    assert!(
        ids[1..]
            .iter()
            .all(|id| id.resolve(&table).status == Status::Missing)
    );
}

#[test]
fn chamfer_removes_only_the_selected_rotated_edge() {
    let h = solve(&fixture(90., 4.), None).unwrap();
    let source = h.output().unwrap();
    let before = Occt.serialize(source).unwrap();
    let pins: Vec<_> = (0..4)
        .map(|i| source.pin(&RefId::pattern(ID, i, EDGE)).unwrap())
        .collect();
    let after = Occt
        .apply(
            Some(source),
            &Operation::Finish {
                edge: pins[1].clone(),
                kind: Finish::Chamfer,
                size: 0.5,
            },
        )
        .unwrap();
    let m = Occt.measure(&after).unwrap();
    assert!(m.valid && m.solids == 4);
    assert!((m.volume - (192. - 6. * 0.5 * 0.5 / 2.)).abs() < 1e-7);
    let ports = after.ports().unwrap();
    for (i, pin) in pins.iter().enumerate() {
        assert_eq!(
            pin.resolve(&ports).status,
            if i == 1 {
                Status::Missing
            } else {
                Status::Resolved
            }
        );
    }
    assert_eq!(before, Occt.serialize(source).unwrap());
}

#[test]
fn rotation_about_x_moves_the_plane_and_blocks_stale_xy_stock() {
    let mut doc = fixture(90., 2.);
    let v = &mut doc["features"][1]["values"];
    v[3][1] = json!(1.);
    v[5][1] = json!(0.);
    let h = solve(&doc, None).unwrap();
    let body = h.output().unwrap();
    let face = body.pin(&RefId::pattern(ID, 1, "top")).unwrap();
    let [_, n] = body.plane(&face).unwrap();
    assert!(n[0].abs() < 1e-10 && (n[1] + 1.).abs() < 1e-10 && n[2].abs() < 1e-10);
    at(&h, &RefId::pattern(ID, 1, EDGE), [3., -5., -5.]);
    assert!(
        Occt.apply(
            Some(body),
            &Operation::Holes {
                centers: vec![[2., 2.]],
                diameter: 1.,
                depth: None
            }
        )
        .is_err()
    );
}

#[test]
fn preview_then_cancel_and_refuse_the_first_coincident_position() {
    let initial = fixture(60., 4.);
    let w = Workspace::new(initial.clone(), solve(&initial, None).unwrap());
    let last = w.current();
    let mut missing = initial.clone();
    missing["features"][0]["suppressed"] = json!(true);
    let mut bad_unit = initial.clone();
    bad_unit["features"][1]["values"][6][1] = json!("90 mm");
    let mut wrong_version = initial.clone();
    wrong_version["features"][1]["operation_version"] = json!(9);
    for value in [missing, bad_unit, wrong_version, fixture(90., 2.5)] {
        let proposal = w.begin(value).evaluate(|v, b, _| solve(v, Some(&b.value)));
        assert!(matches!(w.finish(proposal), Outcome::Rejected(_)));
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    for (step, count, i) in [
        (0., 4., 1),
        (360., 2., 1),
        (-120., 4., 3),
        (90., 5., 4),
        (450., 5., 4),
    ] {
        let proposal = w
            .begin(fixture(step, count))
            .evaluate(|v, b, _| solve(v, Some(&b.value)));
        let Outcome::Rejected(err) = w.finish(proposal) else {
            panic!("coincidence published")
        };
        assert!(
            matches!(err.downcast_ref::<KernelError>(),Some(KernelError::CopyFailed(pos)) if *pos==i)
        );
        assert!(Arc::ptr_eq(&last, &w.current()));
    }
    let stale = w
        .begin(fixture(70., 4.))
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let request = w.begin(fixture(90., 4.));
    let flag = request.cancellation();
    let proposal = request.evaluate(|v, b, t| {
        let preview = with_cancel(t, || solve(v, Some(&b.value)))?;
        for (i, xyz) in [
            [3., 0., 0.],
            [-11., 14., 0.],
            [-25., 0., 0.],
            [-11., -14., 0.],
        ]
        .into_iter()
        .enumerate()
        {
            at(&preview, &RefId::pattern(ID, i, EDGE), xyz);
        }
        assert!(Arc::ptr_eq(&last, &w.current()));
        flag.store(true, Ordering::Release);
        Ok::<_, Box<dyn std::error::Error>>(preview)
    });
    assert!(matches!(w.finish(stale), Outcome::Superseded));
    assert!(matches!(w.finish(proposal), Outcome::Cancelled));
    assert!(Arc::ptr_eq(&last, &w.current()));
    let final_edit = w
        .begin(fixture(-90., 4.))
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    assert!(matches!(w.finish(final_edit), Outcome::Committed));
    at(
        &w.current().value,
        &RefId::pattern(ID, 3, EDGE),
        [-11., 14., 0.],
    );
}
