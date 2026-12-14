#![forbid(unsafe_code)]
use opus_features::parallel::{BranchDocument, Evaluator};
use opus_features::placement::{PlacementError, Support};
use opus_kernel::{Body, Kernel, Occt, Operation, RefId, Status};
use opus_sketch::Sketch;
use serde_json::json;
use std::sync::{Arc, atomic::AtomicBool};

// These tests share the process budget. Avoid racing the graph worker lease against
// direct OCCT calls in a different test, especially on two-core CI machines.
static RUN: std::sync::Mutex<()> = std::sync::Mutex::new(());
fn support() -> Support {
    Support::Plane {
        origin_mm: [2., 4., 8.],
        normal: [0., -3., 4.],
        x_direction: [2., 0., 0.],
    }
}
fn polygon(version: u8) -> (Sketch, Vec<String>) {
    let mut pts = vec![("a", 0, 0), ("b", 10, 0), ("c", 10, 5), ("d", 0, 5)];
    if version > 0 {
        pts.insert(1, ("insert", 4, 0));
    }
    if version == 2 {
        pts.remove(2);
    }
    let ids = pts.iter().map(|p| p.0.to_owned()).collect();
    let points = pts
        .iter()
        .map(|&(id, x, y)| json!({"id":id,"x":x,"y":y}))
        .collect::<Vec<_>>();
    let lines = pts
        .iter()
        .zip(pts.iter().cycle().skip(1))
        .map(|(a, b)| json!({"id":format!("{}-{}",a.0,b.0),"start":a.0,"end":b.0}))
        .collect::<Vec<_>>();
    let constraints = pts
        .iter()
        .map(|p| json!({"id":format!("fix-{}",p.0),"kind":"fix","refs":[p.0],"value":null}))
        .collect::<Vec<_>>();
    let sketch = serde_json::from_value(
        json!({"points":points,"lines":lines,"circles":[],"constraints":constraints}),
    )
    .unwrap();
    (sketch, ids)
}
fn stock(i: u8) -> Body {
    let (s, ids) = polygon(i);
    support()
        .solve(None, &s, &ids, &Default::default())
        .unwrap()
        .extrude("base", 3.)
        .unwrap()
}
fn close(a: [f64; 3], b: [f64; 3]) {
    for (x, y) in a.into_iter().zip(b) {
        assert!((x - y).abs() < 1e-7, "{a:?} != {b:?}");
    }
}
#[test]
fn tilted_profile_is_solved_in_local_mm_and_swept_along_its_normal() {
    let _exclusive = RUN.lock().unwrap_or_else(|e| e.into_inner());
    let (s, ids) = polygon(0);
    let frame = support().frame(None).unwrap();
    close(frame.world([10., 5.]), [12., 8., 11.]);
    let uv = frame.project([12., 5., 15.]);
    assert!((uv[0] - 10.).abs() + (uv[1] - 5.).abs() < 1e-9);
    let profile = support()
        .solve(None, &s, &ids, &Default::default())
        .unwrap();
    assert_eq!(profile.vertices().map(|v| v.0).collect::<Vec<_>>(), ids);
    let body = profile.extrude("base", 3.).unwrap();
    let m = Occt.measure(&body).unwrap();
    assert!(m.valid && (m.volume - 150.).abs() < 1e-7);
    let ports = body.ports().unwrap();
    let [_, _, x, y, z] = ports["top"].witness[0];
    close([x, y, z], [7., 4.2, 11.9]);
    for (id, normal, origin) in [
        ("top", [0., -0.6, 0.8], [2., 2.2, 10.4]),
        ("bottom", [0., 0.6, -0.8], [2., 4., 8.]),
    ] {
        let face = Support::Face {
            reference: body.pin(&RefId::from(id)).unwrap(),
            datum_mm: [2., 4., 8.],
            x_direction: [1., 0., 0.],
        };
        let saved = serde_json::to_string(&face).unwrap();
        let recovered: Support = serde_json::from_str(&saved).unwrap();
        let f = recovered.frame(Some(&body)).unwrap();
        close(f.normal(), normal);
        close(f.world([0., 0.]), origin);
    }
}
#[test]
fn inserting_a_point_then_removing_a_segment_preserves_unaffected_origins() {
    let _exclusive = RUN.lock().unwrap_or_else(|e| e.into_inner());
    let original = stock(0);
    let ports = original.ports().unwrap();
    let keep = ["top:c→d", "bottom:d→a", "swept:c→d", "swept:d→a"]
        .map(|s| RefId::capture(s, &ports).unwrap());
    let removed = RefId::capture("swept:a→b", &ports).unwrap();
    let top = RefId::capture("top", &ports).unwrap();
    for version in [1, 2] {
        let new = stock(version);
        let fresh = new.ports().unwrap();
        for r in &keep {
            assert_eq!(r.resolve(&fresh).status, Status::Resolved)
        }
        assert!(
            fresh
                .values()
                .flat_map(|p| &p.provenance)
                .flat_map(|p| &p.entities)
                .all(|s| !s.starts_with('#'))
        );
        let (sketch, ids) = polygon(0);
        for (reference, status) in [
            (removed.clone(), Status::Missing),
            (top.clone(), Status::ProvenanceChanged),
        ] {
            let support = Support::Face {
                reference,
                datum_mm: [0.; 3],
                x_direction: [1., 0., 0.],
            };
            assert!(
                matches!(support.solve(Some(&new),&sketch,&ids,&Default::default()),Err(PlacementError::Reference(s)) if s==status)
            );
        }
    }
}
#[test]
fn a_resolved_cylindrical_wall_is_not_a_sketch_plane() {
    let _exclusive = RUN.lock().unwrap_or_else(|e| e.into_inner());
    let part = Occt
        .apply(
            None,
            &Operation::Revolve {
                entities: ["a", "b", "c", "d"].map(str::to_string).to_vec(),
                profile: vec![[2., 0.], [8., 0.], [8., 6.], [2., 6.]],
                degrees: 120.,
            },
        )
        .unwrap();
    let reference = part.pin(&RefId::from("swept:b→c")).unwrap();
    let face = Support::Face {
        reference,
        datum_mm: [0.; 3],
        x_direction: [1., 0., 0.],
    };
    assert!(matches!(
        face.frame(Some(&part)),
        Err(PlacementError::NonPlanar)
    ));
}
#[test]
fn a_split_face_never_falls_back_to_a_kernel_index() {
    let _exclusive = RUN.lock().unwrap_or_else(|e| e.into_inner());
    let base = Occt
        .apply(
            None,
            &Operation::Extrude {
                entities: ["a", "b", "c", "d"].map(str::to_string).to_vec(),
                profile: vec![[0., 0.], [10., 0.], [10., 5.], [0., 5.]],
                height: 3.,
            },
        )
        .unwrap();
    let split = Occt
        .apply(Some(&base), &Operation::Bisect { x: 5. })
        .unwrap();
    let reference = base.pin(&RefId::from("top")).unwrap();
    let face = Support::Face {
        reference,
        datum_mm: [0.; 3],
        x_direction: [1., 0., 0.],
    };
    let (s, ids) = polygon(0);
    assert!(matches!(
        face.solve(Some(&split), &s, &ids, &Default::default()),
        Err(PlacementError::Reference(Status::Ambiguous))
    ));
    assert!(matches!(
        face.frame(None),
        Err(PlacementError::Reference(Status::Missing))
    ));
    let raw = Support::Face {
        reference: RefId::from("top"),
        datum_mm: [0.; 3],
        x_direction: [1., 0., 0.],
    };
    assert!(raw.frame(Some(&base)).is_err());
    let parallel = Support::Plane {
        origin_mm: [0.; 3],
        normal: [0., 0., 1.],
        x_direction: [0., 0., 2.],
    };
    assert!(matches!(
        parallel.frame(None),
        Err(PlacementError::InvalidFrame)
    ));
}
#[test]
fn graph_recomputes_only_edited_midpoint_island() {
    let _exclusive = RUN.lock().unwrap_or_else(|e| e.into_inner());
    let doc = |seed: f64| {
        BranchDocument{
        part:serde_json::from_value(json!({
          "parameters":[], "profile":["a","m","b","c","d"],
          "sketch":{"points":[{"id":"a","x":0,"y":0},{"id":"m","x":seed,"y":0},{"id":"b","x":10,"y":0},{"id":"c","x":10,"y":5},{"id":"d","x":0,"y":5}],
          "lines":[{"id":"ab","start":"a","end":"b"}],"circles":[],
          "constraints":[{"id":"first","kind":"fix","refs":["a"],"value":null},{"id":"second","kind":"fix","refs":["b"],"value":null},
          {"id":"half","kind":"midpoint","refs":["m","ab"],"value":null}]},
          "features":[{"id":"stock","kind":"extrude","values":[["height",3]]}]
        })).unwrap(),branches:vec![]}
    };
    let mut e = Evaluator::new(2).unwrap();
    let a = e.run(&doc(3.), Arc::new(AtomicBool::new(false))).unwrap();
    assert_eq!(
        e.executed()
            .iter()
            .filter(|n| n.starts_with("island/"))
            .count(),
        3
    );
    let b = e.edit(&doc(7.), Arc::new(AtomicBool::new(false))).unwrap();
    assert_eq!(a, b);
    assert_eq!(e.executed(), ["island/0"]);
}
