#![forbid(unsafe_code)]
use opus_kernel::{Body, Kernel, KernelError, Occt, Operation, RefId, Status};

fn plate(width: f64, source: &str) -> Body {
    let mut body = Occt
        .apply(
            None,
            &Operation::Extrude {
                entities: ["A", "B", "C", "D"].map(String::from).to_vec(),
                profile: vec![[0., 0.], [width, 0.], [width, 52.], [0., 52.]],
                height: 7.,
            },
        )
        .unwrap();
    body.identify_source(source);
    body
}

fn notch(b: &Body, x: f64, r: f64) -> Body {
    Occt.apply(
        Some(b),
        &Operation::Holes {
            centers: vec![[x, 0.]],
            diameter: 2. * r,
            depth: None,
        },
    )
    .unwrap()
}

fn length(b: &Body, id: &RefId) -> f64 {
    assert_eq!(b.pin(id).unwrap(), *id);
    let binding = id.resolve(&b.ports().unwrap());
    assert_eq!(binding.status, Status::Resolved);
    let [member] = binding.indices.as_slice() else {
        panic!("ambiguous")
    };
    b.witness(*member).unwrap()[1]
}

#[test]
fn explicit_choice_tracks_the_named_corner_across_rebuild_and_additional_split() {
    let blank = plate(120., "origin");
    let edge = blank.pin(&RefId::from("top:A→B")).unwrap();
    let first = notch(&blank, 54., 5.);
    assert!(matches!(
        first.pin(&edge),
        Err(KernelError::Reference(Status::Ambiguous))
    ));
    let right = first.pin_fragment_at(&edge, "B").unwrap();
    let left = first.pin_fragment_at(&edge, "A").unwrap();
    assert!(first.pin_fragment_at(&edge, "C").is_err());
    assert!((length(&first, &right) - 61.).abs() < 1e-7);
    assert!((length(&first, &left) - 49.).abs() < 1e-7);
    let changed = notch(&plate(185., "origin"), 70., 6.);
    assert!((length(&changed, &right) - 109.).abs() < 1e-7);
    let split = notch(&changed, 160., 7.);
    assert!((length(&split, &right) - 18.).abs() < 1e-7);
    assert!((length(&split, &left) - 64.).abs() < 1e-7);
    let lost = notch(&split, 185., 3.);
    assert!(lost.pin(&right).is_err());
    let replaced = notch(&plate(120., "spare"), 54., 5.);
    assert!(matches!(
        replaced.pin(&right),
        Err(KernelError::Reference(Status::ProvenanceChanged))
    ));
    assert!(blank.pin(&right).is_err());
}
