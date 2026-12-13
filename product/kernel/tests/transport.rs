#![forbid(unsafe_code)]
use opus_kernel::{
    Body, Finish, FrozenBody, Kernel, Measurement, NamedPorts, Occt, Operation, RefId,
    WorkerContext, with_cancel,
};
use std::sync::atomic::AtomicBool;

fn blank() -> Body {
    Occt.apply(
        None,
        &Operation::Extrude {
            profile: vec![[0., 0.], [80., 0.], [80., 40.], [0., 40.]],
            height: 12.,
            entities: vec!["a".into(), "b".into(), "c".into(), "d".into()],
        },
    )
    .unwrap()
}

fn hole(x: f64) -> Operation {
    Operation::Holes {
        centers: vec![[x, 20.]],
        diameter: 4.,
        depth: None,
    }
}

fn proof(body: &Body) -> (Vec<u8>, NamedPorts, Measurement, bool) {
    let properties = body.properties().unwrap();
    let valid = body.validate().unwrap();
    let combined = properties.validated(valid);
    assert_eq!(combined, Occt.measure(body).unwrap());
    (
        Occt.serialize(body).unwrap(),
        body.ports().unwrap(),
        combined,
        body.localized_cut(),
    )
}

#[test]
fn separate_lanes_rebuild_identical_shapes_and_keep_trim_support_and_history() {
    fn transferable<T: Clone + Send + Sync + std::fmt::Debug>() {}
    transferable::<FrozenBody>();
    let original = blank();
    let first = Occt.apply(Some(&original), &hole(10.)).unwrap();
    let second = Occt.apply(Some(&first), &hole(30.)).unwrap();
    assert_eq!(second.localized_cut(), Occt::local_cut_enabled());
    let operations = [
        hole(50.),
        Operation::Bisect { x: 45. },
        Operation::Finish {
            edge: RefId::from("rear_top"),
            kind: Finish::Fillet,
            size: 2.,
        },
    ];
    let initial = proof(&second);
    let frozen = second.freeze().unwrap();
    let consumers = operations
        .iter()
        .cloned()
        .map(|op| {
            let input = frozen.clone();
            std::thread::spawn(move || {
                let _worker = WorkerContext::enter().unwrap();
                let local = Body::thaw(&input).unwrap();
                let before = proof(&local);
                let child = Occt.apply(Some(&local), &op).unwrap();
                let output = proof(&child);
                assert!(output.2.valid);
                assert_eq!(before, proof(&local));
                let next = child.freeze().unwrap();
                (before, output, next)
            })
        })
        .collect::<Vec<_>>();
    drop(frozen);
    for (consumer, op) in consumers.into_iter().zip(&operations) {
        let (source, output, next) = consumer.join().unwrap();
        assert_eq!(source, initial);
        assert_eq!(output, proof(&Occt.apply(Some(&second), op).unwrap()));
        assert_eq!(output, proof(&Body::thaw(&next).unwrap()));
    }
    assert_eq!(initial, proof(&second));
}

#[test]
fn capsule_survives_creator_and_cancelled_requests() {
    let (capsule, expected) = std::thread::spawn(|| {
        let _worker = WorkerContext::enter().unwrap();
        let body = blank();
        let expected = proof(&body);
        let cancelled = AtomicBool::new(true);
        assert!(with_cancel(&cancelled, || body.freeze()).is_err());
        (body.freeze().unwrap(), expected)
    })
    .join()
    .unwrap();
    let cancelled = AtomicBool::new(true);
    assert!(with_cancel(&cancelled, || Body::thaw(&capsule)).is_err());
    let copy = Body::thaw(&capsule).unwrap();
    assert_eq!(proof(&copy), expected);
    let first = Occt.apply(Some(&copy), &hole(10.)).unwrap();
    assert!(!first.localized_cut());
    assert_eq!(
        proof(&first),
        proof(&Occt.apply(Some(&blank()), &hole(10.)).unwrap())
    );
}
