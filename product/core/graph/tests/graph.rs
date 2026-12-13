#![forbid(unsafe_code)]
use opus_graph::{Graph, Job, Mode, Outputs, Port, Result, Rule, Snapshot, dispatch_on};
use opus_scheduler::Pool;
use std::sync::Arc;

#[derive(Clone, Copy, PartialOrd, Ord, PartialEq, Eq)]
enum Field {
    Length,
    Even,
}
use Field::{Even, Length};

#[derive(Debug, PartialEq)]
enum Value {
    Millimetres(i32),
    Flag(bool),
}

impl Port<Value> for Field {
    fn accepts(&self, v: &Value) -> bool {
        matches!(
            (self, v),
            (Length, Value::Millimetres(_)) | (Even, Value::Flag(_))
        )
    }
}

// A source publishes two independent ports. Its revision is part of the
// computation identity, even when both resulting values happen to be equal.
type Key = (i32, u32);
type Node = Rule<Key, Field>;
type Plan = Graph<Key, Field>;
type State = Snapshot<Key, Field, Value>;
type Work = Job<Key, Field, Value>;

fn source(id: &str, mm: i32) -> Node {
    Node {
        id: id.into(),
        reads: vec![],
        outputs: vec![Length, Even],
        key: (mm, 1),
    }
}

fn reader(id: &str, from: &str, field: Field) -> Node {
    Node {
        id: id.into(),
        reads: vec![(from.into(), field)],
        outputs: vec![field],
        key: (0, 1),
    }
}

fn branch(mm: i32) -> Plan {
    Plan::new(vec![
        source("stock", mm),
        reader("dimension", "stock", Length),
        reader("visible", "stock", Even),
    ])
    .unwrap()
}

fn compute(job: &Work) -> Result<Outputs<Value>> {
    match job.inputs.as_slice() {
        [] => {
            let mm = job.rule.key.0;
            Ok(job
                .rule
                .outputs
                .iter()
                .map(|p| {
                    Arc::new(match p {
                        Length => Value::Millimetres(mm),
                        Even => Value::Flag(mm & 1 == 0),
                    })
                })
                .collect())
        }
        [v] => Ok(vec![v.clone()]),
        [a, b] => match (&**a, &**b) {
            (Value::Millimetres(a), Value::Millimetres(b)) => {
                Ok(vec![Arc::new(Value::Millimetres(a - b))])
            }
            _ => Err("fixture.type".into()),
        },
        _ => Err("fixture.arity".into()),
    }
}

fn execute(jobs: Vec<Work>) -> Result<Vec<Outputs<Value>>> {
    jobs.iter().map(compute).collect()
}

fn evaluate(plan: &Plan, mode: Mode, prior: Option<&State>) -> State {
    plan.run(mode, prior, || Ok(()), execute).unwrap()
}

#[test]
fn malformed_dependencies_are_rejected_before_execution() {
    let reject = |rules, code| assert_eq!(Plan::new(rules).err().as_deref(), Some(code));
    reject(vec![reader("a", "a", Length)], "graph.missing_predecessor");
    reject(
        vec![reader("a", "b", Length), reader("b", "a", Length)],
        "graph.missing_predecessor",
    );
    reject(vec![source("a", 1), source("a", 2)], "graph.duplicate_node");
    let mut broken = source("a", 1);
    broken.outputs.clear();
    reject(vec![broken], "graph.invalid_outputs");
    let mut dup = source("a", 1);
    dup.outputs.push(Length);
    reject(vec![dup], "graph.invalid_outputs");
    let mut only_length = source("a", 1);
    only_length.outputs.pop();
    reject(
        vec![only_length, reader("b", "a", Even)],
        "graph.missing_port",
    );
}

#[test]
fn replies_must_cover_the_level_with_declared_port_types() {
    let plan = Plan::new(vec![source("a", 5)]).unwrap();
    let reject = |replies: Vec<Outputs<Value>>, code| {
        let result = plan.run(Mode::Full, None, || Ok(()), |_| Ok(replies.clone()));
        assert_eq!(result.err().as_deref(), Some(code));
    };
    reject(vec![], "graph.incomplete_level");
    reject(vec![vec![]], "graph.arity");
    reject(
        vec![vec![
            Arc::new(Value::Flag(false)),
            Arc::new(Value::Millimetres(5)),
        ]],
        "graph.port_type",
    );
}

#[test]
fn equal_ports_retain_their_arc_and_only_dependent_nodes_run() {
    let old = evaluate(&branch(2), Mode::Full, None);
    let plan = branch(4);
    let next = evaluate(&plan, Mode::Fine, Some(&old));
    assert_eq!(next.executed, ["stock", "dimension"]);
    assert_eq!(
        **next.get("dimension", &Length).unwrap(),
        Value::Millimetres(4)
    );
    assert_eq!(**next.get("visible", &Even).unwrap(), Value::Flag(true));
    for (id, field, shared) in [
        ("stock", Even, true),
        ("stock", Length, false),
        ("visible", Even, true),
    ] {
        assert_eq!(
            Arc::ptr_eq(old.get(id, &field).unwrap(), next.get(id, &field).unwrap()),
            shared
        );
    }
    let full = evaluate(&plan, Mode::Full, None);
    assert_eq!(full.executed, ["stock", "dimension", "visible"]);
    assert!(full.same_outputs(&next));
    assert!(evaluate(&plan, Mode::Fine, Some(&next)).executed.is_empty());
    assert_eq!(
        evaluate(&plan, Mode::Coarse, Some(&old)).executed,
        full.executed
    );
}

#[test]
fn changed_rule_identity_and_input_order_cannot_reuse_stale_values() {
    let difference = |left: &str, right: &str| {
        let mut r = reader("delta", left, Length);
        r.reads.push((right.into(), Length));
        r
    };
    let plan = Plan::new(vec![source("a", 10), source("b", 4), difference("a", "b")]).unwrap();
    let pool = Pool::<()>::new(2).unwrap();
    let old = plan
        .run(
            Mode::Reverse,
            None,
            || Ok(()),
            |jobs| {
                // Return two same-typed replies from different lanes, in a different
                // lane order from the requested jobs. Their association must survive.
                dispatch_on(&pool, jobs, |i, _| 1 - i % 2, |_, _, job| compute(job))
            },
        )
        .unwrap();
    assert_eq!(old.executed, ["b", "a", "delta"]);
    assert_eq!(**old.get("delta", &Length).unwrap(), Value::Millimetres(6));
    let mut a = source("a", 10);
    a.key.1 += 1;
    let changed = Plan::new(vec![source("b", 4), a, difference("b", "a")]).unwrap();
    let next = evaluate(&changed, Mode::Fine, Some(&old));
    assert_eq!(next.executed, ["a", "delta"]);
    assert_eq!(
        **next.get("delta", &Length).unwrap(),
        Value::Millimetres(-6)
    );
    assert!(next.same_outputs(&evaluate(&changed, Mode::Full, None)));
    let mut b = source("b", 4);
    b.outputs.reverse();
    let reordered = Plan::new(vec![source("a", 10), b, difference("a", "b")]).unwrap();
    let revised = evaluate(&reordered, Mode::Fine, Some(&old));
    assert_eq!(revised.executed, ["b"]);
    assert_eq!(**revised.get("b", &Length).unwrap(), Value::Millimetres(4));
    assert_eq!(**revised.get("b", &Even).unwrap(), Value::Flag(true));
}

#[test]
fn cancellation_and_failed_siblings_leave_the_accepted_snapshot_intact() {
    let old = evaluate(&branch(2), Mode::Full, None);
    let original = old.get("dimension", &Length).unwrap().clone();
    let changed = branch(3);
    let intact = || {
        assert!(Arc::ptr_eq(
            old.get("dimension", &Length).unwrap(),
            &original
        ));
        assert!(old.same_outputs(&evaluate(&branch(2), Mode::Full, None)));
        assert!(
            evaluate(&branch(2), Mode::Fine, Some(&old))
                .executed
                .is_empty()
        );
    };
    // Cancel before either level, and finally after all replies are ready.
    for fail_at in 1..=3 {
        let mut calls = 0;
        let mut completed = 0;
        let result = changed.run(
            Mode::Fine,
            Some(&old),
            || {
                calls += 1;
                if calls == fail_at {
                    Err("cancelled".into())
                } else {
                    Ok(())
                }
            },
            |jobs| {
                completed += 1;
                execute(jobs)
            },
        );
        assert_eq!(result.err().as_deref(), Some("cancelled"));
        assert_eq!(completed, fail_at - 1);
        intact();
    }
    let result = changed.run(
        Mode::Fine,
        Some(&old),
        || Ok(()),
        |jobs| {
            if jobs.len() == 2 {
                return Err("fixture.failed".into());
            }
            execute(jobs)
        },
    );
    assert_eq!(result.err().as_deref(), Some("fixture.failed"));
    intact();
    let result = changed.run(
        Mode::Fine,
        Some(&old),
        || Ok(()),
        |jobs| {
            let mut values = execute(jobs)?;
            if values.len() == 2 {
                values[1].clear();
            }
            Ok(values)
        },
    );
    assert_eq!(result.err().as_deref(), Some("graph.arity"));
    intact();
    assert!(
        evaluate(&changed, Mode::Fine, Some(&old)).same_outputs(&evaluate(
            &changed,
            Mode::Full,
            None
        ))
    );
}
