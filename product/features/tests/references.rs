#![forbid(unsafe_code)]
use opus_features::{Steps, build};
use opus_kernel::{Finish, Occt, Operation, RefId, Status};

fn part() -> Steps {
    vec![
        (
            "stock".into(),
            Operation::Extrude {
                entities: ["A", "B", "C", "D"].map(str::to_string).to_vec(),
                profile: vec![[0., 0.], [40., 0.], [40., 20.], [0., 20.]],
                height: 10.,
            },
        ),
        (
            "round".into(),
            Operation::Finish {
                edge: RefId::from("edge"),
                size: 1.,
                kind: Finish::Fillet,
            },
        ),
    ]
}

#[test]
fn edit_keeps_origin_even_when_a_legacy_role_moves_to_an_identical_edge() {
    let mut steps = part();
    let prev = build(&Occt, steps.clone(), None).unwrap();
    let ports = prev.stage("stock").unwrap().ports().unwrap();
    let id = RefId::capture("edge", &ports).unwrap();
    let data = serde_json::to_vec(&id).unwrap();
    let stored: RefId = serde_json::from_slice(&data).unwrap();
    // Exchange sources without moving any geometric point. An extrema-only
    // implementation would silently fillet a different design entity.
    let Operation::Extrude { entities, .. } = &mut steps[0].1 else {
        unreachable!()
    };
    entities.rotate_left(1);
    let error = build(&Occt, steps.clone(), Some(&prev)).err().unwrap();
    assert_eq!(error.to_string(), "kernel.Reference(ProvenanceChanged)");
    let new = build(&Occt, steps[..1].to_vec(), None).unwrap();
    let new_ports = new.output().unwrap().ports().unwrap();
    assert_eq!(ports["edge"].witness, new_ports["edge"].witness);
    assert_eq!(stored.resolve(&new_ports).status, Status::ProvenanceChanged);
    // Cold replay of a pinned operation must reject it too.
    let Operation::Finish { edge, .. } = &mut steps[1].1 else {
        unreachable!()
    };
    *edge = stored;
    assert_eq!(
        build(&Occt, steps, None).err().unwrap().to_string(),
        error.to_string()
    );
    assert_eq!(prev.stage("stock").unwrap().ports().unwrap(), ports);
}

#[test]
fn captured_segment_survives_cyclic_profile_reordering_but_not_a_stock_change() {
    let mut steps = part();
    let old = build(&Occt, steps.clone(), None).unwrap();
    let ports = old.stage("stock").unwrap().ports().unwrap();
    let id = RefId::capture("top:B→C", &ports).unwrap();
    let Operation::Finish { edge, .. } = &mut steps[1].1 else {
        unreachable!()
    };
    *edge = id;
    let Operation::Extrude {
        entities, profile, ..
    } = &mut steps[0].1
    else {
        unreachable!()
    };
    entities.rotate_left(2);
    profile.rotate_left(2);
    let next = build(&Occt, steps.clone(), Some(&old)).unwrap();
    assert!(next.output().unwrap().validate().unwrap());
    assert_eq!(
        next.stage("stock").unwrap().ports().unwrap()["top:B→C"].witness,
        ports["top:B→C"].witness
    );
    steps[0].0 = "other".into();
    assert_eq!(
        build(&Occt, steps, None).err().unwrap().to_string(),
        "kernel.Reference(ProvenanceChanged)"
    );
}
