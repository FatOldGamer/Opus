use super::*;

#[test]
fn arc_in_profile_and_island_uses_the_same_dimension_port() {
    let sketch: Sketch = serde_json::from_value(json!({
        "points":[{"id":"O","x":0,"y":0},{"id":"A","x":2,"y":0},{"id":"B","x":0,"y":3}],
        "lines":[], "circles":[],
        "arcs":[{"id":"quarter","center":"O","start":"A","end":"B"}],
        "constraints":[
            {"id":"pin","kind":"fix","refs":["O"]},
            {"id":"a","kind":"position_y","refs":["A"],"value":0},
            {"id":"b","kind":"position_x","refs":["B"],"value":0},
            {"id":"r","kind":"radius","refs":["quarter"],"value":"half_width"}
        ]
    }))
    .unwrap();
    let islands = sketch.islands().unwrap();
    assert_eq!(islands.len(), 1);
    let order = ["A", "O", "B"].map(str::to_owned);
    for value in [4., 7., 2.] {
        let values = BTreeMap::from([(
            "half_width".to_string(),
            Quantity {
                value,
                unit: Dimension::Length,
            },
        )]);
        let graph = islands[0].solve(&values).unwrap();
        let profile = sketch.profile(&order, &values).unwrap();
        for (i, p) in order.iter().enumerate() {
            assert_eq!(profile[i], graph[p]);
        }
        assert!((profile[0][0] - value).abs() < 1e-8);
        assert!((profile[2][1] - value).abs() < 1e-8);
        assert!(sketch.profile(&["A".into(), "A".into()], &values).is_err());
    }
}

#[test]
fn outside_arc_drag_does_not_replace_the_accepted_point() {
    let geometry: Geometry = serde_json::from_value(json!({
        "points":{"O":[0,0],"A":[0,-5],"B":[5,0],"P":[3,-4]},
        "arcs":{"K":{"center":"O","start":"A","end":"B"}},
        "constraints":[["center","fix",["O"]],["a","fix",["A"]],["b","fix",["B"]],
            ["track","point_on_arc",["P","K"]]]
    }))
    .unwrap();
    let mut session = Session::new(geometry).unwrap();
    let accepted = session.solve().unwrap();
    let Err(failure) = session.drag("P", [-3., -4.]) else {
        panic!("outside arc published")
    };
    assert_eq!(failure.code, "outside_arc");
    assert_eq!(failure.ids, ["track"]);
    assert_eq!(session.solve().unwrap().positions_mm, accepted.positions_mm);
    let valid = session.drag("P", [4., -3.]).unwrap();
    assert!((valid.positions_mm["P"][0] - 4.).abs() < 1e-6);
    assert!((valid.positions_mm["P"][1] + 3.).abs() < 1e-6);
}

#[test]
fn binding_rejects_bad_types_ids_and_degenerate_arcs() {
    let source = json!({"points":{"O":[0,0],"A":[5,0],"B":[0,5]},
        "lines":{"s":["O","B"]},"arcs":{"K":{"center":"O","start":"A","end":"B"}},"constraints":[]});
    let reject = |value: Value, code, ids: &[&str]| {
        let Err(failure) = Session::new(serde_json::from_value(value).unwrap()) else {
            panic!("accepted malformed geometry")
        };
        assert_eq!(failure.code, code);
        assert_eq!(failure.ids, ids);
    };
    for bad in [
        json!(["w", "parallel", ["A", "s"]]),
        json!(["w", "collinear", ["s"]]),
        json!(["w", "point_on_circle", ["A", "K"]]),
        json!(["w", "radius", ["K"], -1]),
        json!(["w", "point_on_arc", ["B", "K"], 2]),
    ] {
        let mut v = source.clone();
        v["constraints"] = json!([bad]);
        reject(v, "invalid", &["w"]);
    }
    let mut v = source.clone();
    v["points"]["K"] = json!([1., 2.]);
    reject(v, "duplicate_id", &["K"]);
    let mut v = source.clone();
    v["arcs"]["K"]["start"] = json!("B");
    reject(v, "degenerate_arc", &["K"]);
    let mut v = source.clone();
    v["arcs"]["K"]["start"] = json!("unknown");
    reject(v, "unknown_point", &["unknown"]);
    let mut v = source;
    v["points"][""] = json!([1., 2.]);
    reject(v, "empty_id", &[]);
}

#[test]
fn unrestricted_arc_joins_its_endpoints_without_a_user_constraint() {
    let geometry: Geometry = serde_json::from_value(json!({
        "points":{"O":[0,0],"A":[0,-5],"B":[5,0],"P":[3,-4]},
        "arcs":{"K":{"center":"O","start":"A","end":"B"}},
        "constraints":[]
    }))
    .unwrap();
    let mut session = Session::new(geometry).unwrap();
    let result = session.solve().unwrap();
    assert_eq!((result.rank, result.dof), (2, 7));
    assert_eq!(result.executed_islands, [vec!["A", "B", "O"], vec!["P"]]);
    assert_eq!(result.radii_mm["K"], 5.);
}

#[test]
fn invalid_edit_keeps_the_accepted_radius_and_skips_recompute() {
    let geometry: Geometry = serde_json::from_value(json!({
        "points":{"O":[0,0]},"circles":{"K":["O",5]},
        "constraints":[["r","radius",["K"],5]]
    }))
    .unwrap();
    let mut session = Session::new(geometry).unwrap();
    session.solve().unwrap();
    assert_eq!(
        session.edit("r", json!([1, 2])).unwrap_err().code,
        "invalid"
    );
    assert_eq!(session.edit("r", json!(0)).unwrap_err().code, "invalid");
    let result = session.solve().unwrap();
    assert_eq!(result.radii_mm["K"], 5.);
    assert!(result.executed_islands.is_empty());
}
