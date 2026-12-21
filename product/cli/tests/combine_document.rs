//! Regression checks for control 28. No direct calls to the binary evaluator.
use opus_features::{History, Part, bodies::Failure, build, build_checked};
use opus_kernel::{Kernel, Occt, RefId};
use serde_json::{Value, json};
use std::error::Error;
use std::sync::Arc;
type Result<T> = std::result::Result<T, Box<dyn Error>>;

fn part(keep: bool) -> Value {
    json!({
        "title":"Opus", "parameters":[["W","10 mm"]], "profile":[],
        "sketch":{"points":[],"lines":[],"circles":[],"constraints":[]},
        "bodies":[{"id":"base","box":[0,0,0,"W",10,10]},
                  {"id":"tool","box":[5,0,0,15,10,10]}],
        "features":[{"id":"join","kind":"opus.combine","operation_version":1,
            "command":{"id":"join","targets":["base"],"tools":["tool"],
                       "mode":"cut","keep_tools":keep,"split":[]}}]
    })
}
fn solve(v: &Value, prior: Option<&History>) -> Result<History> {
    let part: Part = serde_json::from_value(v.clone())?;
    build(&Occt, part.steps()?, prior)
}
fn after(v: &mut Value) {
    v["features"].as_array_mut().unwrap().push(json!({
        "kind":"hole","id":"after","values":[["x",2],["y",5],["diameter",1]]
    }));
}

#[test]
fn accepts_old_and_explicit_empty_values_and_never_drops_scope() -> Result<()> {
    let mut doc = part(false);
    let bare = solve(&doc, None)?;
    let source = bare.source_bodies().unwrap().get("base").unwrap();
    let result = bare.output().unwrap();
    assert!((Occt.measure(result)?.volume - 500.).abs() < 1e-7);
    assert_eq!(
        source.pin(&RefId::from("swept:D→A"))?,
        result.pin(&RefId::from("swept:D→A"))?
    );
    let tool = bare
        .source_bodies()
        .unwrap()
        .get("tool")
        .unwrap()
        .pin(&RefId::from("swept:D→A"))?;
    assert!(result.pin(&tool).is_err());
    doc["features"][0]["values"] = json!([]);
    let steps = serde_json::from_value::<Part>(doc.clone())?.fresh_steps()?;
    assert!(steps.clone().into_linear().is_err());
    let saved = build(&Occt, steps, Some(&bare))?;
    assert_eq!(saved.reused, [0]);
    assert!(Arc::ptr_eq(
        bare.body_set().unwrap().get("base").unwrap(),
        saved.body_set().unwrap().get("base").unwrap()
    ));
    after(&mut doc);
    let next = solve(&doc, Some(&saved))?;
    assert_eq!(next.reused, [0]);
    assert_eq!(next.recomputed, [1]);
    let volume = Occt.measure(next.output().unwrap())?.volume;
    assert!((volume - (500. - 2.5 * std::f64::consts::PI)).abs() < 1e-7);
    assert_eq!(
        Occt.serialize(next.body_at("join", "base").unwrap())?,
        Occt.serialize(result)?
    );
    Ok(())
}

#[test]
fn never_guesses_a_followup_target_or_reuses_a_consumed_tool() -> Result<()> {
    let mut v = part(true);
    let prev = solve(&v, None)?;
    assert!(prev.output().is_none());
    after(&mut v);
    let err = solve(&v, Some(&prev)).err().unwrap();
    assert!(matches!(
        err.downcast_ref::<Failure>(),
        Some(Failure::Ambiguous(_))
    ));
    v["features"][1]["body_id"] = json!("ghost");
    assert!(solve(&v, Some(&prev)).is_err());
    v["features"][1]["body_id"] = json!("base");
    let new = solve(&v, Some(&prev))?;
    assert!(Arc::ptr_eq(
        new.body_set().unwrap().get("tool").unwrap(),
        prev.body_set().unwrap().get("tool").unwrap()
    ));
    v["features"][0]["command"]["keep_tools"] = json!(false);
    v["features"][1]["body_id"] = json!("tool");
    assert!(solve(&v, Some(&new)).is_err());
    Ok(())
}
#[test]
fn rejects_broken_bindings_before_any_partial_result() {
    for (field, wrong) in [
        ("operation_version", json!(2)),
        ("body_id", json!("base")),
        ("command", Value::Null),
        ("kind", json!("opus.through-hole")),
        ("kind", json!("hole")),
        ("values", json!([["mode", 0]])),
        ("edges", json!([])),
        ("anchor", json!("swept:A→B")),
    ] {
        let mut v = part(false);
        v["features"][0][field] = wrong;
        assert!(solve(&v, None).is_err(), "{field}");
    }
    let mut v = part(false);
    v["features"][0]["command"]["id"] = json!("impostor");
    assert!(solve(&v, None).is_err());
    for coords in [json!([0, 0, 0, 0, 1, 1]), json!([0, 0, 0, "10 deg", 1, 1])] {
        let mut v = part(false);
        v["bodies"][0]["box"] = coords;
        assert!(solve(&v, None).is_err());
    }
    let mut v = part(false);
    v["bodies"][1]["id"] = json!("base");
    assert!(solve(&v, None).is_err());
    let mut invalid_sketch = part(true);
    invalid_sketch["sketch"]["points"] = json!([{"id":"a","x":1,"y":1},{"id":"a","x":2,"y":2}]);
    assert_eq!(
        solve(&invalid_sketch, None).err().unwrap().to_string(),
        "sketch.duplicate_id"
    );
}

fn pad() -> Value {
    let mut v = part(false);
    v["bodies"] = json!([]);
    let ids = ["A", "B", "C", "D"];
    v["profile"] = json!(ids);
    v["sketch"]["points"] = json!([{"id":"A","x":0,"y":0},{"id":"B","x":40,"y":0},
        {"id":"C","x":40,"y":20},{"id":"D","x":0,"y":20}]);
    v["sketch"]["constraints"] =
        json!(ids.map(|id| json!({"kind":"fix","refs":[id],"value":null})));
    v["features"] = json!([{"id":"base","kind":"extrude","values":[["height","W"]]}]);
    v
}

#[test]
fn change_of_route_does_not_forget_a_captured_edge() -> Result<()> {
    for initially_scoped in [true, false] {
        let mut v = pad();
        v["features"].as_array_mut().unwrap().push(json!({
            "id":"round","kind":"fillet","anchor":"edge","values":[["radius",1]]
        }));
        if initially_scoped {
            v["features"][0]["body_id"] = json!("base");
        }
        let old = solve(&v, None)?;
        v["features"][0]["body_id"] = if initially_scoped {
            Value::Null
        } else {
            json!("base")
        };
        v["profile"] = json!(["B", "C", "D", "A"]);
        for (i, key) in ["B", "C", "D", "A"].iter().enumerate() {
            v["sketch"]["points"][i]["id"] = json!(key);
        }
        let cause = solve(&v, Some(&old)).err().unwrap();
        assert_eq!(cause.to_string(), "kernel.Reference(ProvenanceChanged)");
    }
    Ok(())
}

#[test]
fn suppression_preserves_both_sources_and_unsuppression_consumes_the_tool() -> Result<()> {
    let mut v = pad();
    let mut op = part(false)["features"][0].clone();
    op["command"]["mode"] = json!("common");
    let list = v["features"].as_array_mut().unwrap();
    list.push(json!({"id":"tool","kind":"extrude","values":[["height",5]]}));
    list.push(op);
    let on = solve(&v, None)?;
    v["features"][2]["suppressed"] = json!(true);
    let off = solve(&v, Some(&on))?;
    let cold = solve(&v, None)?;
    for both in [&off, &cold] {
        assert_eq!(both.body_set().unwrap().iter().count(), 2);
        assert!(both.output().is_none());
    }
    v["features"][2]["suppressed"] = json!(false);
    let again = solve(&v, Some(&off))?;
    assert_eq!(again.recomputed, [2]);
    assert!((Occt.measure(again.output().unwrap())?.volume - 4000.).abs() < 1e-7);
    assert_eq!(
        Occt.serialize(on.output().unwrap())?,
        Occt.serialize(again.output().unwrap())?
    );
    Ok(())
}

#[test]
fn registry_command_and_checkpoint_are_real_graph_dependencies() -> Result<()> {
    let mut v = part(false);
    let before = solve(&v, None)?;
    let original = Occt.serialize(before.output().unwrap())?;
    v["features"][0]["command"]["mode"] = json!("union");
    let part: Part = serde_json::from_value(v.clone())?;
    let mut n = 0;
    let interrupted = build_checked(&Occt, part.steps()?, Some(&before), || {
        n += 1;
        if n == 3 {
            return Err("cancel".into());
        }
        Ok(())
    });
    assert_eq!(interrupted.err().unwrap().to_string(), "cancel");
    assert_eq!(Occt.serialize(before.output().unwrap())?, original);
    let merged = solve(&v, Some(&before))?;
    assert_eq!(merged.recomputed, [0]);
    assert!((Occt.measure(merged.output().unwrap())?.volume - 1500.).abs() < 1e-7);
    assert_eq!(Occt.serialize(before.output().unwrap())?, original);
    Ok(())
}

#[test]
fn regular_extrusion_and_box_share_one_part() -> Result<()> {
    let mut v = part(false);
    v["bodies"].as_array_mut().unwrap().remove(0);
    let ids = ["A", "B", "C", "D"];
    v["profile"] = json!(ids);
    v["sketch"]["points"] = json!([{"id":"A","x":0,"y":0},{"id":"B","x":10,"y":0},
        {"id":"C","x":10,"y":10},{"id":"D","x":0,"y":10}]);
    v["sketch"]["constraints"] =
        json!(ids.map(|id| json!({"kind":"fix","refs":[id],"value":null})));
    v["features"].as_array_mut().unwrap().insert(
        0,
        json!({
            "id":"pad","kind":"extrude","body_id":"base","values":[["height","W"]]
        }),
    );
    let built = solve(&v, None)?;
    assert!((Occt.measure(built.output().unwrap())?.volume - 500.).abs() < 1e-7);
    // Both producers name A→B. Different body IDs cannot make two identical
    // producer IDs safe to pin, even if the dimensions happen to differ.
    let mut conflicting = v.clone();
    conflicting["features"][0]["id"] = json!("tool");
    let cause = solve(&conflicting, Some(&built)).err().unwrap();
    assert!(matches!(
        cause.downcast_ref::<Failure>(),
        Some(Failure::InvalidSelection)
    ));
    v["parameters"][0][1] = json!("8 mm");
    let edited = solve(&v, Some(&built))?;
    assert!((Occt.measure(edited.output().unwrap())?.volume - 400.).abs() < 1e-7);
    assert!(
        edited
            .output()
            .unwrap()
            .evidence(&Occt)?
            .equivalent(solve(&v, None)?.output().unwrap().evidence(&Occt)?)
    );
    Ok(())
}
