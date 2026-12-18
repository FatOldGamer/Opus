#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::{Kernel, Occt, RefId, Status, with_cancel};
use serde_json::{Value, json};
use std::sync::{Arc, atomic::Ordering};

fn fixture(x: f64, keep: f64) -> Value {
    let fixed = ["A", "B", "C", "D"].map(|p| json!({"kind":"fix","refs":[p],"value":null}));
    json!({
        "title":"Spiegelplaat", "profile":["A","B","C","D"],
        "parameters":[["station",format!("{x} mm")]],
        "sketch":{"points":[{"id":"A","x":0,"y":0},{"id":"B","x":6,"y":0},
          {"id":"C","x":6,"y":4},{"id":"D","x":0,"y":4}],"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"plate","kind":"extrude","values":[["height",2]]},
        {"id":"beeld:é","kind":"opus.mirror-body","operation_version":1,
         "values":[["x","station"],["y",0],["z",0],["nx",1],["ny",0],["nz",0],["keep",keep]]}]
    })
}
fn solve(value: &Value, base: Option<&History>) -> Result<History, Box<dyn std::error::Error>> {
    let part: Part = serde_json::from_value(value.clone())?;
    build(&Occt, part.steps()?, base)
}
fn x_at(id: &RefId, h: &History) -> f64 {
    let ports = h.output().unwrap().ports().unwrap();
    let b = id.resolve(&ports);
    assert_eq!(b.status, Status::Resolved);
    assert_eq!(b.witness.len(), 1);
    b.witness[0][2]
}

#[test]
fn stored_selection_tracks_its_own_image_and_moved_plane() {
    let mut value = fixture(10., 1.);
    let start = solve(&value, None).unwrap();
    let end = start.output().unwrap();
    let src = end.pin(&RefId::from("bottom:A→B")).unwrap();
    let img = end.pin(&RefId::derived("beeld:é", "bottom:A→B")).unwrap();
    let face = end.pin(&RefId::derived("beeld:é", "top")).unwrap();
    assert_eq!(end.plane(&face).unwrap()[1], [0., 0., 1.]);
    for (id, x) in [(&src, 3.), (&img, 17.)] {
        assert!((x_at(id, &start) - x).abs() < 1e-7);
    }
    value["pinned"] = json!([src, img, face]);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("mirror.opus");
    let doc = serde_json::from_value(value.clone()).unwrap();
    opus_storage::save(&path, &doc).unwrap();
    let persisted = serde_json::to_value(opus_storage::load(&path).unwrap()).unwrap();
    assert_eq!(persisted, value);
    let reopened = solve(&persisted, None).unwrap();
    assert!(
        end.evidence(&Occt)
            .unwrap()
            .equivalent(reopened.output().unwrap().evidence(&Occt).unwrap())
    );
    let ids: Vec<RefId> = serde_json::from_value(persisted["pinned"].clone()).unwrap();
    let moved = solve(&fixture(12., 1.), Some(&reopened)).unwrap();
    assert_eq!(moved.recomputed, [1]);
    assert!((x_at(&ids[0], &moved) - 3.).abs() < 1e-7);
    assert!((x_at(&ids[1], &moved) - 21.).abs() < 1e-7);
    let mut renamed = fixture(12., 1.);
    renamed["features"][0]["id"] = json!("another");
    let other = solve(&renamed, None).unwrap();
    assert_eq!(
        img.resolve(&other.output().unwrap().ports().unwrap())
            .status,
        Status::ProvenanceChanged
    );
    let mut suppressed = fixture(12., 1.);
    suppressed["features"][1]["suppressed"] = json!(true);
    let prior = solve(&suppressed, Some(&moved)).unwrap();
    assert_eq!(
        img.resolve(&prior.output().unwrap().ports().unwrap())
            .status,
        Status::Missing
    );
    assert_eq!(
        src.resolve(&prior.output().unwrap().ports().unwrap())
            .status,
        Status::Resolved
    );
}

#[test]
fn second_reflection_recovers_the_original_and_keeps_each_history() {
    let mut doc = fixture(10., 0.);
    let mut second = doc["features"][1].clone();
    second["id"] = json!("second");
    second["values"][3][1] = json!(-12);
    doc["features"].as_array_mut().unwrap().push(second);
    let history = solve(&doc, None).unwrap();
    let p = history.output().unwrap().ports().unwrap();
    let r = RefId::derived("second", "bottom:A→B");
    assert!((x_at(&r, &history) - 3.).abs() < 1e-7);
    assert!(r.pin(&p).is_ok());
    let m = Occt.measure(history.output().unwrap()).unwrap();
    assert!(m.valid && (m.volume - 48.).abs() < 1e-7);
    assert_eq!((m.faces, m.edges, m.solids), (6, 12, 1));
}

#[test]
fn invalid_cancelled_and_superseded_edits_do_not_publish() {
    let doc = fixture(10., 1.);
    let w = Workspace::new(doc.clone(), solve(&doc, None).unwrap());
    let previous = w.current();
    let mut missing = doc.clone();
    missing["features"][0]["suppressed"] = json!(true);
    let mut wrong_unit = doc.clone();
    wrong_unit["features"][1]["values"][3][1] = json!("2 mm");
    let mut wrong_version = doc.clone();
    wrong_version["features"][1]["operation_version"] = json!(9);
    let mut zero = doc.clone();
    zero["features"][1]["values"][3][1] = json!(0);
    for broken in [missing, wrong_unit, wrong_version, zero, fixture(10., 0.5)] {
        let c = w.begin(broken).evaluate(|v, b, _| solve(v, Some(&b.value)));
        assert!(matches!(w.finish(c), Outcome::Rejected(_)));
        assert!(Arc::ptr_eq(&previous, &w.current()));
    }
    let late = w
        .begin(fixture(11., 1.))
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    let cancelling = w.begin(fixture(12., 0.));
    let token = cancelling.cancellation();
    let c = cancelling.evaluate(|v, b, t| {
        let built = with_cancel(t, || solve(v, Some(&b.value)));
        assert!(built.is_ok());
        token.store(true, Ordering::Release);
        built
    });
    assert!(matches!(w.finish(late), Outcome::Superseded));
    assert!(matches!(w.finish(c), Outcome::Cancelled));
    assert!(Arc::ptr_eq(&previous, &w.current()));
    let next = w
        .begin(fixture(13., 0.))
        .evaluate(|v, b, _| solve(v, Some(&b.value)));
    assert!(matches!(w.finish(next), Outcome::Committed));
    assert!((x_at(&RefId::derived("beeld:é", "top"), &w.current().value) - 23.).abs() < 1e-7);
}

#[test]
fn edit_only_the_image_edge_on_a_preserved_pair() {
    let history = solve(&fixture(10., 1.), None).unwrap();
    let pair = history.output().unwrap();
    let src = pair.pin(&RefId::from("bottom:A→B")).unwrap();
    let img = pair.pin(&RefId::derived("beeld:é", "bottom:A→B")).unwrap();
    let chamfer = opus_kernel::Operation::Finish {
        edge: img.clone(),
        kind: opus_kernel::Finish::Chamfer,
        size: 0.5,
    };
    let finished = Occt.apply(Some(pair), &chamfer).unwrap();
    let observed = Occt.measure(&finished).unwrap();
    // Two 6x4x2 solids. One removed triangular prism of length six.
    assert!(observed.valid && observed.solids == 2);
    assert!((observed.volume - (96. - 6. * 0.5 * 0.5 / 2.)).abs() < 1e-7);
    let after = finished.ports().unwrap();
    assert_eq!(src.resolve(&after).status, Status::Resolved);
    assert_eq!(img.resolve(&after).status, Status::Missing);
    assert_eq!(Occt.measure(pair).unwrap().edges, 24);
}

#[test]
fn flipped_and_scaled_normals_describe_the_same_plane() {
    let baseline = solve(&fixture(10., 0.), None).unwrap();
    let shape = baseline.output().unwrap();
    let expected = Occt.measure(shape).unwrap();
    let anchor = shape.pin(&RefId::derived("beeld:é", "top")).unwrap();
    for nx in [-1e300, 1e-280] {
        let mut doc = fixture(10., 0.);
        doc["features"][1]["values"][3][1] = json!(nx);
        let rebuilt = solve(&doc, Some(&baseline)).unwrap();
        assert_eq!(Occt.measure(rebuilt.output().unwrap()).unwrap(), expected);
        assert!((x_at(&anchor, &rebuilt) - 17.).abs() < 1e-7);
    }
}
