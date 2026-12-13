use super::*;

fn sample(ids: [&str; 4]) -> Table {
    let entities = ids.map(str::to_string);
    let ends = (1..=5)
        .map(|i| [Some([i * 2, 0]), Some([i * 2 + 1, 0])])
        .collect::<Vec<_>>();
    Table::from_sweep(Sweep {
        operation: Primitive::Extrude,
        entities: &entities,
        profile: &[[0., 0.], [8., 0.], [8., 4.], [0., 4.]],
        ends: &ends,
        walls: &[vec![[12, 0]], vec![[13, 0]], vec![[14, 0]], vec![[15, 0]]],
        tolerance: 1e-7,
    })
    .unwrap()
}

#[test]
fn pin_survives_index_renumbering_and_rejects_another_owner() {
    let mut t = sample(["A", "B", "C", "D"]);
    t.set_source("plate-one");
    let id = t.pin(&RefId::from("edge")).unwrap();
    let mut moved = t
        .advance(
            |i| {
                Some(Change {
                    deleted: false,
                    retained: Some([10 + i, 1]),
                    modified: &[],
                    generated: &[],
                })
            },
            |_, _| true,
        )
        .unwrap();
    assert_eq!(moved.edge(&id), Ok([14, 0]));
    moved.set_source("plate-two");
    assert_eq!(moved.edge(&id), Err(Status::ProvenanceChanged));
    assert_eq!(moved.edge(&RefId::from("face")), Err(Status::Missing));
}

#[test]
fn split_does_not_silently_resolve_when_a_fragment_disappears() {
    let before = sample(["A", "B", "C", "D"]);
    let id = before.pin(&RefId::from("bottom:A→B")).unwrap();
    let split = before
        .advance(
            |i| {
                Some(Change {
                    deleted: false,
                    retained: (i != 4).then_some([i, 0]),
                    modified: if i == 4 { &[[21, 0], [24, 1]] } else { &[] },
                    generated: if i == 4 { &[[45, 0]] } else { &[] },
                })
            },
            |i, edge| i != 45 || !edge,
        )
        .unwrap();
    let ports = split.measure(|_| Ok::<_, ()>([0.; 5])).unwrap();
    let port = &ports["bottom:A→B"];
    assert_eq!(port.indices, [[21, 0], [24, 1]]);
    assert_eq!(port.history[0].generated, [[45, 0]]);
    assert_eq!(split.edge(&id), Err(Status::Ambiguous));
    let remove = |input: &Table, idx| {
        input
            .advance(
                |i| {
                    Some(Change {
                        deleted: i == idx,
                        retained: (i != idx).then_some([i, 1]),
                        modified: &[],
                        generated: &[],
                    })
                },
                |_, _| true,
            )
            .unwrap()
    };
    let single = remove(&split, 21);
    assert_eq!(single.edge(&id), Err(Status::Ambiguous));
    let empty = remove(&single, 24);
    assert_eq!(empty.edge(&id), Err(Status::Missing));
}

#[test]
fn segment_ids_with_delimiters_are_distinct() {
    let t = sample(["A→B", "C", "A", "B→C"]);
    assert_ne!(
        t.edge(&RefId::from("bottom:A%E2%86%92B→C")).unwrap(),
        t.edge(&RefId::from("bottom:A→B%E2%86%92C")).unwrap()
    );
}
