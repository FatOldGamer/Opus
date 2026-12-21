use opus_core::publication::{Outcome, Workspace};
use opus_features::bodies::{BodySet, Combine, Mode};
use opus_kernel::Occt;
use std::sync::{Arc, atomic::Ordering};

fn model() -> (BodySet, Combine) {
    let body = |x| {
        Arc::new(
            Occt::prism(
                &[[0., 0.], [10., 0.], [10., 10.], [0., 10.]],
                &["A", "B", "C", "D"].map(String::from),
                10.,
                &[x, 0., 0., 1., 0., 0., 0., 1., 0.],
            )
            .unwrap(),
        )
    };
    let src = BodySet::new(
        [
            ("a".into(), body(0.)),
            ("b".into(), body(9.)),
            ("t".into(), body(5.)),
        ]
        .into(),
    )
    .unwrap();
    let combine = Combine {
        id: "trim".into(),
        targets: vec!["a".into(), "b".into()],
        tools: vec!["t".into()],
        mode: Mode::Cut,
        keep_tools: false,
        split: vec![],
    };
    (src, combine)
}

#[test]
fn unchanged_operands_are_reused_but_replacing_a_source_invalidates_only_its_target() {
    let (src, mut command) = model();
    let first = src.evaluate(&command, None).unwrap();
    assert!(first.get("t").is_none());
    command.targets.reverse();
    let new = model().0;
    let input = BodySet::new(
        src.iter()
            .map(|(id, b)| {
                (
                    id.clone(),
                    if id == "a" {
                        new.get(id).unwrap().clone()
                    } else {
                        b.clone()
                    },
                )
            })
            .collect(),
    )
    .unwrap();
    let edit = input.evaluate(&command, Some(&first)).unwrap();
    assert!(!Arc::ptr_eq(
        first.get("a").unwrap(),
        edit.get("a").unwrap()
    ));
    assert!(Arc::ptr_eq(first.get("b").unwrap(), edit.get("b").unwrap()));
    assert_eq!(
        first.get("b").unwrap().ports().unwrap(),
        edit.get("b").unwrap().ports().unwrap()
    );
    let replacement = BodySet::new(
        src.iter()
            .map(|(id, b)| {
                (
                    id.clone(),
                    if id == "t" {
                        new.get(id).unwrap().clone()
                    } else {
                        b.clone()
                    },
                )
            })
            .collect(),
    )
    .unwrap();
    let next = replacement.evaluate(&command, Some(&first)).unwrap();
    for id in ["a", "b"] {
        assert!(!Arc::ptr_eq(first.get(id).unwrap(), next.get(id).unwrap()));
    }
}

#[test]
fn publish_only_a_complete_current_collection() {
    let (src, command) = model();
    let ws = Workspace::new(command.clone(), src.clone());
    let original = ws.current();
    let req = ws.begin(command.clone());
    let token = req.cancellation();
    let done = req.evaluate(|op, v, _| v.value.evaluate(op, None));
    token.store(true, Ordering::Release);
    assert!(matches!(ws.finish(done), Outcome::Cancelled));
    assert!(ws.current().same_snapshot(&original));
    let late = ws
        .begin(command.clone())
        .evaluate(|op, v, _| v.value.evaluate(op, None));
    let mut keep = command.clone();
    keep.keep_tools = true;
    let current = ws
        .begin(keep)
        .evaluate(|op, v, _| v.value.evaluate(op, None));
    assert!(matches!(ws.finish(current), Outcome::Committed));
    assert!(matches!(ws.finish(late), Outcome::Superseded));
    assert!(Arc::ptr_eq(
        ws.current().value.get("t").unwrap(),
        src.get("t").unwrap()
    ));
    let saved = ws.current();
    assert!(ws.undo().unwrap().same_snapshot(&original));
    assert!(ws.redo().unwrap().same_snapshot(&saved));
}
