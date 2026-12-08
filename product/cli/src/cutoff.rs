use opus_features::{Evidence, Part, Stage, build};
use opus_graph::ports::{Graph, Mode, Rule};
use opus_kernel::{Kernel, Occt};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::error::Error;
type Result<T> = std::result::Result<T, Box<dyn Error>>;
type Ports = BTreeMap<String, Value>;
type NodeRow = (String, Vec<String>, String, Value);
#[derive(Deserialize)]
struct GraphCase {
    source_id: String,
    source_revisions: [Ports; 2],
    rules: BTreeMap<String, Ports>,
    nodes: Vec<NodeRow>,
}

fn expr(v: &Value, args: &[Value], parameter: &Value) -> Result<Value> {
    let Some(list) = v.as_array() else {
        return Ok(v.clone());
    };
    let (op, operands) = list.split_first().ok_or("graph.empty_expression")?;
    match (op.as_str(), operands) {
        (Some("arg"), [idx]) => Ok(args
            .get(idx.as_u64().ok_or("graph.index")? as usize)
            .ok_or("graph.index")?
            .clone()),
        (Some("parameter"), []) => Ok(parameter.clone()),
        (Some("list"), xs) => Ok(Value::Array(
            xs.iter()
                .map(|x| expr(x, args, parameter))
                .collect::<Result<_>>()?,
        )),
        (Some("append"), [a, b]) => {
            let mut items = expr(a, args, parameter)?
                .as_array()
                .ok_or("graph.list")?
                .clone();
            items.push(expr(b, args, parameter)?);
            Ok(Value::Array(items))
        }
        _ => Err("graph.unsupported_expression".into()),
    }
}
fn graph(c: GraphCase) -> Result<Value> {
    let mut nodes = vec![];
    for (id, ports, rule, parameter) in c.nodes {
        let mut reads = vec![];
        for path in ports {
            let (n, p) = path.rsplit_once('.').ok_or("graph.port")?;
            reads.push((n.to_owned(), p.to_owned()));
        }
        nodes.push(Rule {
            id,
            reads,
            rule: (c.rules.get(&rule).ok_or("graph.rule")?, parameter),
        });
    }
    let g = Graph::new(c.source_id, nodes)?;
    let compute = |(rule, p): &(&Ports, Value), args: &[Value]| {
        rule.iter()
            .map(|(k, v)| Ok((k.clone(), expr(v, args, p)?)))
            .collect()
    };
    let [old, new] = c.source_revisions;
    let (base, _) = g.run(Mode::Full, &BTreeMap::new(), old, compute)?;
    let (full, all) = g.run(Mode::Full, &BTreeMap::new(), new.clone(), compute)?;
    let mut parity = true;
    let mut result = json!({"executed":{"full":all}});
    for (name, mode) in [
        ("coarse", Mode::Coarse),
        ("fine", Mode::Fine),
        ("reverse", Mode::Reverse),
    ] {
        let (values, trace) = g.run(mode, &base, new.clone(), compute)?;
        parity &= values == full;
        result[name] = json!(trace.len());
        result["executed"][name] = json!(trace);
    }
    result["parity"] = json!(parity);
    Ok(result)
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Patch {
    CopyReference {
        from: String,
        to: String,
    },
    InvertHistoryFlag {
        reference: String,
        index: usize,
        flag: String,
    },
}
#[derive(Deserialize)]
struct Transitions {
    documents: Vec<Part>,
    stage_patches: Option<Vec<Patch>>,
}

fn differences(a: &Evidence, b: &Evidence) -> (bool, bool, bool) {
    // Use measured subshape properties instead of the topology indices used by the gate.
    let reference = a.names.keys().ne(b.names.keys())
        || a.names
            .iter()
            .any(|(k, v)| b.names.get(k).is_none_or(|p| p.witness != v.witness));
    let history = a
        .names
        .iter()
        .any(|(k, v)| b.names.get(k).is_none_or(|p| p.history != v.history));
    (reference, a.origin != b.origin, history)
}
fn witness_equal(a: &Stage, b: &Stage) -> Result<bool> {
    let k = Occt;
    let x = a.evidence(&k)?;
    let y = b.evidence(&k)?;
    Ok(k.measure(a)? == k.measure(b)? && differences(x, y) == (false, false, false))
}
fn patches(docs: &[Part], changes: Vec<Patch>) -> Result<Value> {
    let [a, b] = docs else {
        return Err("gate.requires_pair".into());
    };
    let a = build(&Occt, a.steps()?, None)?;
    let b = build(&Occt, b.steps()?, None)?;
    let old = a.output().ok_or("gate.empty")?.evidence(&Occt)?;
    let mut new = b.output().ok_or("gate.empty")?.evidence(&Occt)?.clone();
    for change in changes {
        match change {
            Patch::CopyReference { from, to } => {
                let source = new.names.get(&from).ok_or("gate.reference")?.clone();
                let target = new.names.get_mut(&to).ok_or("gate.reference")?;
                target.indices = source.indices;
                target.witness = source.witness;
            }
            Patch::InvertHistoryFlag {
                reference,
                index,
                flag,
            } => {
                let h = new
                    .names
                    .get_mut(&reference)
                    .and_then(|p| p.history.get_mut(index))
                    .ok_or("gate.history_record")?;
                match flag.as_str() {
                    "deleted" => h.deleted = !h.deleted,
                    "retained" => h.retained = !h.retained,
                    _ => return Err("gate.history_flag".into()),
                }
            }
        }
    }
    let (reference, origin, history) = differences(old, &new);
    Ok(
        json!({"equal":old.equivalent(&new),"independent_differences":{"reference":reference,"origin":origin,"history":history}}),
    )
}
pub fn run(case: Value) -> Result<Value> {
    if case.get("nodes").is_some() {
        return graph(serde_json::from_value(case)?);
    }
    let Transitions {
        documents,
        stage_patches,
    } = serde_json::from_value(case)?;
    if let Some(changes) = stage_patches {
        return patches(&documents, changes);
    }
    let (first, rest) = documents.split_first().ok_or("gate.empty")?;
    let mut old_full = build(&Occt, first.steps()?, None)?;
    let mut previous = build(&Occt, first.steps()?, None)?;
    let (mut gates, mut false_equal, mut missed) = (0, 0, 0);
    let mut parity = true;
    let mut transitions = vec![];
    for d in rest {
        let full = build(&Occt, d.fresh_steps()?, None)?;
        let inc = build(&Occt, d.steps()?, Some(&previous))?;
        let mut decisions = vec![];
        for (id, equal) in &inc.decisions {
            let oracle = witness_equal(
                old_full.stage(id).ok_or("gate.old_node")?,
                full.stage(id).ok_or("gate.new_node")?,
            )?;
            false_equal += usize::from(*equal && !oracle);
            missed += usize::from(!equal && oracle);
            gates += 1;
            decisions.push(json!({"node":id,"equal":equal,"oracle_equal":oracle}));
        }
        let a = inc.output().ok_or("gate.empty")?;
        let b = full.output().ok_or("gate.empty")?;
        let same = witness_equal(a, b)? && a.evidence(&Occt)?.equivalent(b.evidence(&Occt)?);
        parity &= same;
        transitions.push(json!({"steps":inc.order(),"rebuilt":inc.recomputed,"reused":inc.reused,"full":full.recomputed,"decisions":decisions,"parity":same}));
        old_full = full;
        previous = inc;
    }
    Ok(
        json!({"observed":gates>0 && parity,"false_equal":false_equal,"missed":missed,"transitions":transitions}),
    )
}
