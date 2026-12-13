#![forbid(unsafe_code)]
//! One 40 × 20 × 5 prism. The two branches drill alternative through holes.
use opus_features::parallel::{BranchDocument, BranchOutput, Evaluator};
use opus_kernel::{Operation, budget::Budget};
use serde_json::json;
use std::f64::consts::PI;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use std::time::{Duration, Instant};

fn hole(x: f64, diameter: f64) -> Operation {
    Operation::Holes {
        centers: vec![[x, 10.]],
        diameter,
        depth: None,
    }
}

fn plate() -> BranchDocument {
    BranchDocument {
        part: serde_json::from_value(json!({
            "parameters": [["thickness", 5]],
            "profile": ["A", "B", "C", "D"],
            "sketch": {
                "points": [
                    {"id":"A", "x":0, "y":0}, {"id":"B", "x":40, "y":0},
                    {"id":"C", "x":40, "y":20}, {"id":"D", "x":0, "y":20}
                ],
                "lines": [], "circles": [],
                "constraints": [
                    {"kind":"fix", "refs":["A"], "value":null},
                    {"kind":"fix", "refs":["B"], "value":null},
                    {"kind":"fix", "refs":["C"], "value":null},
                    {"kind":"fix", "refs":["D"], "value":null}
                ]
            },
            "features": [{"id":"stock", "kind":"extrude", "values":[["height","thickness"]]}]
        }))
        .unwrap(),
        branches: vec![
            vec![("left".into(), hole(10., 4.))],
            vec![("right".into(), hole(30., 6.))],
        ],
    }
}

fn active() -> Arc<AtomicBool> {
    Arc::new(AtomicBool::new(false))
}

fn check_hole(output: &BranchOutput, x: f64, radius: f64) {
    let m = &output.measurement;
    assert!(m.valid && !output.brep.is_empty() && !output.ports.is_empty());
    assert_eq!((m.solids, m.faces, m.edges), (1, 7, 15));
    assert_eq!(m.holes, [[x, 10., radius]]);
    let volume = (40. * 20. - PI * radius * radius) * 5.;
    assert!((m.volume - volume).abs() < 1e-7, "{} != {volume}", m.volume);
}

#[test]
fn unchanged_edit_runs_nothing_and_a_diameter_edit_only_runs_its_branch() {
    let mut doc = plate();
    let mut eval = Evaluator::new(2).unwrap();
    let initial = eval.run(&doc, active()).unwrap();
    assert_eq!(initial.len(), 2);
    assert_eq!((initial[0].lane, initial[1].lane), (0, 1));
    check_hole(&initial[0], 10., 2.);
    check_hole(&initial[1], 30., 3.);
    assert_eq!(eval.recomputed, [0]);
    assert_eq!(eval.edit(&doc, active()).unwrap(), initial);
    assert!(eval.executed().is_empty());
    assert!(eval.recomputed.is_empty());
    assert_eq!(eval.reused, [0]);

    doc.branches[1][0].1 = hole(30., 8.);
    let edited = eval.edit(&doc, active()).unwrap();
    assert_eq!(
        eval.executed(),
        ["branch/1/right", "properties/1", "validate/1", "output/1"]
    );
    assert_eq!(eval.reused, [0]);
    assert_eq!(edited[0], initial[0]);
    assert_ne!(edited[1].brep, initial[1].brep);
    check_hole(&edited[1], 30., 4.);
    // A cold single-lane run never serializes the shared parent for transport.
    let serial = Evaluator::new(1).unwrap().run(&doc, active()).unwrap();
    assert_eq!(serial[0], edited[0]);
    assert_eq!(serial[1].lane, 0);
    assert_eq!(edited[1].lane, 1);
    assert_eq!(serial[1].measurement, edited[1].measurement);
    assert_eq!(serial[1].brep, edited[1].brep);
    assert_eq!(serial[1].ports, edited[1].ports);
}

#[test]
fn deleting_and_reinstating_branches_preserves_the_parent_and_its_references() {
    let mut doc = plate();
    let fork = std::mem::take(&mut doc.branches);
    let mut eval = Evaluator::new(2).unwrap();
    // Start without exported bytes, then force a transition to a shared stock.
    let stock = eval.run(&doc, active()).unwrap();
    assert_eq!(stock.len(), 1);
    let m = &stock[0].measurement;
    assert!(m.valid && m.holes.is_empty());
    assert!((m.volume - 4000.).abs() < 1e-7);
    doc.branches = fork;
    let initial = eval.edit(&doc, active()).unwrap();
    assert_eq!(initial.len(), 2);
    check_hole(&initial[0], 10., 2.);
    check_hole(&initial[1], 30., 3.);
    let left = doc.branches.remove(0);
    let remaining = eval.edit(&doc, active()).unwrap();
    assert_eq!(remaining.len(), 1);
    assert_eq!(remaining[0].lane, 0);
    assert_eq!(remaining[0].brep, initial[1].brep);
    assert_eq!(remaining[0].ports, initial[1].ports);
    check_hole(&remaining[0], 30., 3.);
    let right = doc.branches.pop().unwrap();
    assert_eq!(eval.edit(&doc, active()).unwrap(), stock);
    doc.branches = vec![left, right];
    assert_eq!(eval.edit(&doc, active()).unwrap(), initial);
    assert_eq!(eval.edit(&doc, active()).unwrap(), initial);
    assert!(eval.executed().is_empty());
}

#[test]
fn cancellation_at_dispatch_and_a_failed_sibling_both_preserve_the_snapshot() {
    let mut eval = Evaluator::new(2).unwrap();
    let original = plate();
    let accepted = eval.run(&original, active()).unwrap();
    let executed = eval.executed().to_vec();
    let mut edit = plate();
    edit.branches[0][0].1 = hole(12., 4.);
    edit.branches[1][0].1 = hole(28., 6.);

    // Hold admission until the dispatch closure owns its cancellation token.
    // The watchdog bounds a broken handshake, never the geometry operation.
    let gate = Budget::new(usize::MAX);
    let held = gate.admit(gate.limit()).unwrap();
    let flag = active();
    let watcher = flag.clone();
    let cancel = std::thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(10);
        while Arc::strong_count(&watcher) == 2 {
            assert!(Instant::now() < deadline, "dispatch watchdog");
            std::thread::yield_now();
        }
        assert!(Arc::strong_count(&watcher) >= 3);
        watcher.store(true, Ordering::Release);
        drop(held);
    });
    let result = eval.edit(&edit, flag);
    cancel.join().unwrap();
    assert_eq!(result.unwrap_err(), "cancelled");
    assert_eq!(eval.executed(), executed);
    assert_eq!(eval.recomputed, [0]);

    // The left lane can finish a new solid while the right lane rejects its input.
    edit.branches[1][0].1 = hole(28., 0.);
    assert_eq!(
        eval.edit(&edit, active()).unwrap_err(),
        "kernel.InvalidDimensions"
    );
    assert_eq!(eval.executed(), executed);
    assert_eq!(eval.edit(&original, active()).unwrap(), accepted);
    assert!(eval.executed().is_empty());
    edit.branches[1][0].1 = hole(28., 6.);
    let restored = eval.edit(&edit, active()).unwrap();
    check_hole(&restored[0], 12., 2.);
    check_hole(&restored[1], 28., 3.);
}
