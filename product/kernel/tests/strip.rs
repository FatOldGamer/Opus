#![forbid(unsafe_code)]
use opus_kernel::{
    Kernel, KernelError, Occt, Operation, RefId, Status,
    registry::{EdgeSelection, available},
};

#[test]
fn strip_keeps_both_solids_and_rounds_only_the_explicit_side() {
    let registry = available().unwrap();
    let strip = |left, right| {
        registry
            .bind_feature(
                "slot",
                "opus.remove-strip-x",
                1,
                [("left".into(), left), ("right".into(), right)].into(),
            )
            .unwrap()
    };
    let finish = |edge| {
        registry
            .bind_edges(
                "round",
                "opus.fillet",
                1,
                [("radius".into(), 1.)].into(),
                EdgeSelection {
                    edges: vec![edge],
                    supports: vec![],
                },
            )
            .unwrap()
    };
    let mut plate = Occt
        .apply(
            None,
            &Operation::Extrude {
                profile: vec![[-10., -3.], [50., -3.], [50., 27.], [-10., 27.]],
                height: 8.,
                entities: ["p", "q", "r", "s"].map(String::from).to_vec(),
            },
        )
        .unwrap();
    plate.identify_source("base");
    let origin = plate.pin(&RefId::from("top:p→q")).unwrap();
    let image = Occt.serialize(&plate).unwrap();
    for invalid in [
        strip(3., 3.),
        strip(6., 4.),
        strip(-12., 2.),
        strip(60., 70.),
    ] {
        assert!(Occt.apply(Some(&plate), &invalid).is_err());
    }
    let split = Occt.apply(Some(&plate), &strip(7., 11.)).unwrap();
    assert_eq!(Occt.serialize(&plate).unwrap(), image);
    let measure = Occt.measure(&split).unwrap();
    assert_eq!(measure.solids, 2);
    assert!(measure.valid && (measure.volume - 56. * 30. * 8.).abs() < 1e-7);
    let rejected = Occt.apply(Some(&split), &finish(origin.clone()));
    assert!(matches!(
        rejected,
        Err(KernelError::Reference(Status::Ambiguous))
    ));
    for (point, length) in [("p", 17.), ("q", 39.)] {
        let selection = split.pin_fragment_at(&origin, point).unwrap();
        let other = split
            .pin_fragment_at(&origin, if point == "q" { "p" } else { "q" })
            .unwrap();
        let result = Occt
            .apply(Some(&split), &finish(selection.clone()))
            .unwrap();
        let actual = Occt.measure(&result).unwrap();
        assert_eq!(actual.solids, 2);
        let removed = (1. - std::f64::consts::FRAC_PI_4) * length;
        assert!(actual.valid && (actual.volume - (measure.volume - removed)).abs() < 1e-7);
        let ports = result.ports().unwrap();
        assert_eq!(selection.resolve(&ports).status, Status::Missing);
        assert_eq!(other.resolve(&ports).status, Status::Resolved);
        let transitions = result.edge_transitions().unwrap();
        assert_eq!(transitions.len(), 1);
        assert_eq!(transitions[0].edge, selection.name());
    }
}
