#![forbid(unsafe_code)]
//! Differential checks of all intermediate snapshots, plus independent prism oracles.
use opus_features::{History, Steps, build, build_checked};
use opus_kernel::{Finish, FullOcct, Kernel, Occt, Operation, RefId};
use std::f64::consts::PI;

fn stock() -> Steps {
    vec![(
        "stock".into(),
        Operation::Extrude {
            entities: vec!["a".into(), "b".into(), "c".into(), "d".into()],
            profile: vec![[0., 0.], [100., 0.], [100., 70.], [0., 70.]],
            height: 10.,
        },
    )]
}

fn hole(x: f64, y: f64, radius: f64) -> Operation {
    Operation::Holes {
        centers: vec![[x, y]],
        diameter: 2. * radius,
        depth: None,
    }
}

fn drilled() -> Steps {
    let mut steps = stock();
    steps.push(("first".into(), hole(20., 20., 3.)));
    steps.push(("second".into(), hole(44., 32., 2.5)));
    steps
}

fn compare(actual: &History, reference: &History) {
    assert_eq!(actual.order(), reference.order());
    for id in reference.order() {
        let stage = actual.stage(id).unwrap();
        let expected = reference.stage(id).unwrap();
        let a = stage.evidence(&Occt).unwrap();
        let b = expected.evidence(&FullOcct).unwrap();
        assert_eq!(a.encoding, b.encoding, "{id}");
        assert_eq!(a.origin, b.origin, "{id}");
        assert_eq!(a.names, b.names, "{id}");
        assert!(a.brep == b.brep, "different B-rep at {id}");
        // Read the live shape too. Cached evidence could hide an in-place mutation.
        assert!(Occt.serialize(stage).unwrap() == b.brep, "mutated {id}");
        assert_eq!(stage.ports().unwrap(), b.names, "mutated ports at {id}");
        assert_eq!(
            Occt.measure(stage).unwrap(),
            FullOcct.measure(expected).unwrap()
        );
    }
}

fn check(steps: &Steps, previous: Option<&(History, History)>) -> (History, History) {
    let current = build(&Occt, steps.clone(), previous.map(|p| &p.0)).unwrap();
    let full = build(&FullOcct, steps.clone(), previous.map(|p| &p.1)).unwrap();
    assert_eq!(current.decisions, full.decisions);
    assert_eq!(current.recomputed, full.recomputed);
    assert_eq!(current.reused, full.reused);
    compare(&current, &full);
    if let Some((old, original)) = previous {
        compare(&current, &build(&FullOcct, steps.clone(), None).unwrap());
        compare(old, original);
    }
    (current, full)
}

fn near(value: f64, target: f64) {
    assert!((value - target).abs() < 1e-7, "{value} != {target}");
}

#[test]
fn local_cut_switch() {
    // Each child reads its own configuration once. Never modify process-wide
    // environment variables while other tests are running.
    const EXPECT: &str = "OPUS_TEST_EXPECT_LOCAL_CUT";
    if let Ok(expected) = std::env::var(EXPECT) {
        let enabled = expected.parse::<bool>().unwrap();
        let (actual, full) = check(&drilled(), None);
        assert_eq!(Occt::local_cut_enabled(), enabled);
        assert_eq!(actual.output().unwrap().localized_cut(), enabled);
        assert!(!full.output().unwrap().localized_cut());
        return;
    }
    for (setting, expected) in [(None, true), (Some("1"), true), (Some("0"), false)] {
        let mut command = std::process::Command::new(std::env::current_exe().unwrap());
        command
            .args(["--exact", "local_cut_switch"])
            .env(EXPECT, expected.to_string());
        if let Some(value) = setting {
            command.env("OPUS_LOCAL_CUT", value);
        } else {
            command.env_remove("OPUS_LOCAL_CUT");
        }
        assert!(command.status().unwrap().success(), "setting {setting:?}");
    }
}

#[test]
fn changed_writer_invalidates_even_unchanged_inputs_and_cached_evidence() {
    use opus_kernel::{Body, KernelError, KernelIdentity, Measurement};
    struct NextWriter;
    impl Kernel for NextWriter {
        type Body = Body;
        fn identity(&self) -> KernelIdentity {
            let mut id = Occt.identity();
            id.1 = "test/other-writer";
            id
        }
        fn box_brep(&self, dimensions: [f64; 3]) -> Result<Vec<u8>, KernelError> {
            Occt.box_brep(dimensions)
        }
        fn apply(&self, body: Option<&Body>, op: &Operation) -> Result<Body, KernelError> {
            Occt.apply(body, op)
        }
        fn measure(&self, body: &Body) -> Result<Measurement, KernelError> {
            Occt.measure(body)
        }
        fn serialize(&self, body: &Body) -> Result<Vec<u8>, KernelError> {
            Occt.serialize(body)
        }
    }
    let old = build(&Occt, stock(), None).unwrap();
    let stage = old.output().unwrap();
    assert_eq!(stage.evidence(&Occt).unwrap().encoding, Occt.identity());
    assert!(stage.evidence(&NextWriter).is_err());
    let new = build(&NextWriter, stock(), Some(&old)).unwrap();
    assert_eq!(new.recomputed, [0]);
    let e = new.output().unwrap().evidence(&NextWriter).unwrap();
    assert_eq!(e.encoding, NextWriter.identity());
    assert!(!e.equivalent(stage.evidence(&Occt).unwrap()));
}

#[test]
fn irregular_prism_preserves_every_prefix_and_named_support() {
    let mut steps = stock();
    if let Operation::Extrude {
        entities, profile, ..
    } = &mut steps[0].1
    {
        // A 20 by 20 right triangle is removed from the upper right corner.
        profile.insert(2, [100., 50.]);
        profile[3] = [80., 70.];
        entities.push("e".into());
    }
    let bores = [
        [37., 11., 2.25],
        [13., 26., 3.5],
        [72., 58., 4.],
        [23., 58., 2.],
        [88., 33., 1.],
        [51., 29., 1.75],
        [66., 16., 3.25],
        [41., 49., 4.5],
        [71., 36., 2.5],
    ];
    for (i, [x, y, r]) in bores.iter().copied().enumerate() {
        steps.push((format!("bore-{i}"), hole(x, y, r)));
    }
    let (model, _) = check(&steps, None);
    assert_eq!(
        model.output().unwrap().localized_cut(),
        Occt::local_cut_enabled()
    );
    for (n, id) in model.order().iter().enumerate() {
        let stage = model.stage(id).unwrap();
        let m = Occt.measure(stage).unwrap();
        let mut holes = bores[..n].to_vec();
        holes.sort_by(|a, b| a[0].total_cmp(&b[0]));
        assert_eq!(m.holes, holes);
        assert!(m.valid);
        assert_eq!((m.solids, m.faces, m.edges), (1, 7 + n, 15 + 3 * n));
        let area = 6800. - holes.iter().map(|p| PI * p[2].powi(2)).sum::<f64>();
        near(m.volume, 10. * area);
        let ports = stage.ports().unwrap();
        let face = &ports["face"].witness;
        assert_eq!(face.len(), 1);
        near(face[0][1], area);
        near(face[0][4], 10.);
        for (name, length, y, z) in [
            ("front_bottom", 100., 0., 0.),
            ("front_top", 100., 0., 10.),
            ("rear_top", 80., 70., 10.),
        ] {
            let edge = &ports[name].witness;
            assert_eq!(edge.len(), 1);
            near(edge[0][1], length);
            near(edge[0][2], length / 2.);
            near(edge[0][3], y);
            near(edge[0][4], z);
        }
    }
}

#[test]
fn nonlocal_changes_and_following_cuts_match_whole_body_booleans() {
    let initial = drilled();
    let old = check(&initial, None);
    assert_eq!(
        old.0.stage("second").unwrap().localized_cut(),
        Occt::local_cut_enabled()
    );
    for (name, operation) in [
        ("overlap", hole(23., 20., 3.)),
        ("tangent", hole(26., 20., 3.)),
        ("coincident", hole(20., 20., 3.)),
        ("outside", hole(120., 25., 3.)),
        ("open_side", hole(1., 51., 3.)),
        ("split", Operation::Bisect { x: 60. }),
        (
            "blind",
            Operation::Holes {
                centers: vec![[70., 30.]],
                diameter: 6.,
                depth: Some(5.),
            },
        ),
        (
            "pattern",
            Operation::Holes {
                centers: vec![[66., 30.], [76., 30.]],
                diameter: 5.,
                depth: None,
            },
        ),
        (
            "fillet",
            Operation::Finish {
                kind: Finish::Fillet,
                edge: RefId::from("rear_top"),
                size: 2.,
            },
        ),
        (
            "chamfer",
            Operation::Finish {
                kind: Finish::Chamfer,
                edge: RefId::from("front_bottom"),
                size: 1.,
            },
        ),
    ] {
        let mut steps = initial.clone();
        steps.push((name.into(), operation));
        steps.push(("after".into(), hole(85., 56., 2.)));
        let with_tail = check(&steps, Some(&old));
        assert!(!with_tail.0.stage(name).unwrap().localized_cut(), "{name}");
        steps[1].1 = hole(19., 20., 2.);
        check(&steps, Some(&with_tail));
    }
}

#[test]
fn a_split_front_edge_never_rebinds_to_one_of_its_fragments() {
    let mut steps = drilled();
    steps.push(("notch".into(), hole(52., 0., 4.)));
    let old = check(&steps, None);
    let names = old.0.output().unwrap().ports().unwrap();
    assert_eq!(names["front_bottom"].indices.len(), 2);
    steps.push((
        "chamfer".into(),
        Operation::Finish {
            kind: Finish::Chamfer,
            edge: RefId::from("front_bottom"),
            size: 1.,
        },
    ));
    let actual = build(&Occt, steps.clone(), Some(&old.0)).err().unwrap();
    let expected = build(&FullOcct, steps, Some(&old.1)).err().unwrap();
    assert_eq!(actual.to_string(), expected.to_string());
    compare(&old.0, &old.1);
}

#[test]
fn cutoff_suppression_restoration_and_renaming_keep_design_intent() {
    let mut steps = drilled();
    steps.push(("outside".into(), hole(120., 24., 3.)));
    steps.push(("last".into(), hole(72., 42., 5.)));
    let original = check(&steps, None);
    steps[3].1 = hole(140., 24., 3.);
    let equal = check(&steps, Some(&original));
    assert_eq!(equal.0.decisions, [("outside".to_string(), true)]);
    assert_eq!(equal.0.reused, [0, 1, 2, 4]);
    let suppressed = steps.remove(1);
    let short = check(&steps, Some(&equal));
    assert!(short.0.stage("first").is_none());
    steps.insert(1, suppressed);
    let restored = check(&steps, Some(&short));
    compare(&restored.0, &original.1);
    steps[0].0 = "new-stock".into();
    let renamed = check(&steps, Some(&restored));
    assert_eq!(renamed.0.output().unwrap().origin.0, "new-stock");
    assert!(renamed.0.reused.is_empty());
}

#[test]
fn cancelled_edit_leaves_live_snapshot_unchanged() {
    let mut steps = drilled();
    steps.push(("third".into(), hole(73., 49., 1.)));
    let old = check(&steps, None);
    steps[1].1 = hole(19., 20., 4.);
    // Cancel at the checkpoint immediately before publication.
    let mut checkpoints = 0;
    let result = build_checked(&Occt, steps.clone(), Some(&old.0), || {
        checkpoints += 1;
        if checkpoints > steps.len() {
            return Err("cancelled".into());
        }
        Ok(())
    });
    assert_eq!(result.err().unwrap().to_string(), "cancelled");
    compare(&old.0, &old.1);
    let retry = check(&steps, Some(&old));
    near(
        Occt.measure(retry.0.output().unwrap()).unwrap().volume,
        10. * (7000. - PI * (16. + 6.25 + 1.)),
    );
}

#[test]
fn independent_through_bores_in_a_long_row_have_identical_prefixes() {
    let mut steps = stock();
    if let Operation::Extrude {
        profile, height, ..
    } = &mut steps[0].1
    {
        *profile = vec![[0., 0.], [1200., 0.], [1200., 80.], [0., 80.]];
        *height = 12.;
    }
    for i in 0..150 {
        steps.push((
            format!("cut{i}"),
            hole(
                12. + 24. * f64::from(i / 3),
                20. * f64::from(1 + i % 3),
                1.5,
            ),
        ));
    }
    let current = build(&Occt, steps.clone(), None).unwrap();
    let reference = build(&FullOcct, steps, None).unwrap();
    for id in current.order() {
        let a = current.stage(id).unwrap().evidence(&Occt).unwrap();
        let b = reference.stage(id).unwrap().evidence(&FullOcct).unwrap();
        assert_eq!(a.origin, b.origin);
        assert!(a.brep == b.brep, "{id}");
        assert_eq!(a.names, b.names, "{id}");
    }
    assert_eq!(
        current.output().unwrap().localized_cut(),
        Occt::local_cut_enabled()
    );
}

#[test]
fn cancel_during_plan_consumption_discards_all_staged_results() {
    let steps = drilled();
    let original = check(&steps, None);
    let mut changed = steps.clone();
    changed[1].1 = hole(18., 20., 4.);
    let mut visited = 0;
    let interrupted = build_checked(&Occt, changed.clone(), Some(&original.0), || {
        visited += 1;
        if visited == 3 {
            Err("cancelled".into())
        } else {
            Ok(())
        }
    });
    assert_eq!(interrupted.err().unwrap().to_string(), "cancelled");
    assert_eq!(visited, 3);
    compare(&original.0, &original.1);
    let after = check(&changed, Some(&original));
    assert_eq!(after.0.recomputed, [1, 2]);
}

#[test]
fn failed_later_cut_never_replaces_the_prior_version() {
    let mut steps = drilled();
    let before = check(&steps, None);
    steps[1].1 = hole(18., 20., 4.);
    steps[2].1 = hole(44., 32., -1.);
    let candidate = build(&Occt, steps.clone(), Some(&before.0));
    let full = build(&FullOcct, steps, Some(&before.1));
    assert_eq!(
        candidate.err().unwrap().to_string(),
        full.err().unwrap().to_string()
    );
    compare(&before.0, &before.1);
    let retry = check(&drilled(), Some(&before));
    assert!(retry.0.recomputed.is_empty());
}
