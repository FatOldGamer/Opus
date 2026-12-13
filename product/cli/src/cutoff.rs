use opus_features::{Evidence, Part, Stage, build};
use opus_graph::{Graph, Job, Mode, Port, Rule, Snapshot, dispatch};
use opus_kernel::{Kernel, Occt, budget::Budget};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::sync::Arc;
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

// A symbolic value is a number, string, or list in the portable C05 language.
// A named field is a dependency in its own right, even at a shared source.
#[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
struct Field(String);
impl Port<Value> for Field {
    fn accepts(&self, value: &Value) -> bool {
        !self.0.is_empty() && matches!(value, Value::Number(_) | Value::String(_) | Value::Array(_))
    }
}

#[derive(PartialEq)]
enum Program {
    Source(Ports),
    Compute(Arc<Ports>, Value),
}
type State = Snapshot<Program, Field, Value>;

fn arithmetic(a: &Value, b: &Value, product: bool) -> Result<Value> {
    if let (Some(x), Some(y)) = (a.as_i64(), b.as_i64()) {
        let n = if product {
            x.checked_mul(y)
        } else {
            x.checked_add(y)
        };
        return Ok(Value::from(n.ok_or("graph.overflow")?));
    }
    let x = a.as_f64().ok_or("graph.number")?;
    let y = b.as_f64().ok_or("graph.number")?;
    let n = if product { x * y } else { x + y };
    Ok(Value::Number(
        serde_json::Number::from_f64(n).ok_or("graph.overflow")?,
    ))
}

fn bounds(v: &Value) -> Result<(&Value, &Value)> {
    let [a, b] = v.as_array().ok_or("graph.interval")?.as_slice() else {
        return Err("graph.interval".into());
    };
    if a.as_f64().ok_or("graph.interval")? > b.as_f64().ok_or("graph.interval")? {
        return Err("graph.interval".into());
    }
    Ok((a, b))
}

fn expr(v: &Value, args: &[Arc<Value>], parameter: &Value) -> Result<Value> {
    let Some(list) = v.as_array() else {
        return Ok(v.clone());
    };
    let (op, operands) = list.split_first().ok_or("graph.empty_expression")?;
    let eval = |x: &Value| expr(x, args, parameter);
    match (op.as_str(), operands) {
        (Some("arg"), [idx]) => Ok(args
            .get(usize::try_from(idx.as_u64().ok_or("graph.index")?)?)
            .ok_or("graph.index")?
            .as_ref()
            .clone()),
        (Some("parameter"), []) => Ok(parameter.clone()),
        (Some("list"), xs) => Ok(Value::Array(xs.iter().map(eval).collect::<Result<_>>()?)),
        (Some("tail"), []) => Ok(Value::Array(
            args.iter().skip(1).map(|a| a.as_ref().clone()).collect(),
        )),
        (Some("append"), [a, b]) => {
            let Value::Array(mut items) = eval(a)? else {
                return Err("graph.list".into());
            };
            items.push(eval(b)?);
            Ok(Value::Array(items))
        }
        (Some("sum" | "product"), [a, b]) => arithmetic(&eval(a)?, &eval(b)?, op == "product"),
        (Some("translate_interval"), [a, b]) => {
            let interval = eval(a)?;
            let (lo, hi) = bounds(&interval)?;
            let shift = eval(b)?;
            Ok(Value::Array(vec![
                arithmetic(lo, &shift, false)?,
                arithmetic(hi, &shift, false)?,
            ]))
        }
        (Some("interval_hull"), []) => {
            let (mut lo, mut hi) = bounds(args.first().ok_or("graph.empty_hull")?)?;
            for arg in &args[1..] {
                let (a, b) = bounds(arg)?;
                if a.as_f64() < lo.as_f64() {
                    lo = a;
                }
                if b.as_f64() > hi.as_f64() {
                    hi = b;
                }
            }
            Ok(json!([lo, hi]))
        }
        _ => Err("graph.unsupported_expression".into()),
    }
}

fn compute(job: &Job<Program, Field, Value>) -> opus_graph::Result<Vec<Arc<Value>>> {
    // All output lists use the same BTreeMap order as the type declarations.
    match &job.rule.key {
        Program::Source(ports) => Ok(ports.values().cloned().map(Arc::new).collect()),
        Program::Compute(program, p) => program
            .values()
            .map(|code| {
                expr(code, &job.inputs, p)
                    .map(Arc::new)
                    .map_err(|e| e.to_string())
            })
            .collect(),
    }
}

impl GraphCase {
    fn plan(&self, version: usize) -> Result<Graph<Program, Field>> {
        let source = &self.source_revisions[version];
        let mut nodes = vec![Rule {
            id: self.source_id.clone(),
            reads: vec![],
            outputs: source.keys().cloned().map(Field).collect(),
            key: Program::Source(source.clone()),
        }];
        let rules: BTreeMap<_, _> = self
            .rules
            .iter()
            .map(|(name, ports)| (name, Arc::new(ports.clone())))
            .collect();
        for (id, inputs, rule, parameter) in &self.nodes {
            let mut reads = Vec::with_capacity(inputs.len());
            for path in inputs {
                let (n, p) = path.rsplit_once('.').ok_or("graph.port")?;
                reads.push((n.to_owned(), Field(p.to_owned())));
            }
            let program = rules.get(rule).ok_or("graph.rule")?;
            nodes.push(Rule {
                id: id.clone(),
                reads,
                outputs: program.keys().cloned().map(Field).collect(),
                key: Program::Compute(Arc::clone(program), parameter.clone()),
            });
        }
        Ok(Graph::new(nodes)?)
    }

    // Hash every output, including reused intermediate ports. The independently
    // computed Python snapshot uses the same canonical JSON field paths.
    fn digest(&self, state: &State) -> Result<String> {
        let mut map = BTreeMap::new();
        let mut add = |id: &str, ports: &Ports| -> Result<()> {
            for name in ports.keys() {
                let value = state
                    .get(id, &Field(name.clone()))
                    .ok_or("graph.missing_value")?;
                map.insert(format!("{id}.{name}"), value.as_ref());
            }
            Ok(())
        };
        add(&self.source_id, &self.source_revisions[1])?;
        for (id, _, rule, _) in &self.nodes {
            add(id, self.rules.get(rule).ok_or("graph.rule")?)?;
        }
        Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(&map)?)))
    }
}

fn graph(c: GraphCase) -> Result<Value> {
    let workers = Budget::new(c.nodes.len().max(1)).limit();
    let pool = Pool::<()>::new(workers)?;
    let execute = |jobs| dispatch(&pool, jobs, |_, _, job| compute(job));
    let before = c.plan(0)?.run(Mode::Full, None, || Ok(()), execute)?;
    let plan = c.plan(1)?;
    let full = plan.run(Mode::Full, None, || Ok(()), execute)?;
    let mut parity = true;
    let mut result = json!({"executed":{"full":full.executed},
                             "port_sha256":{"full":c.digest(&full)?}});
    for (name, mode) in [
        ("coarse", Mode::Coarse),
        ("fine", Mode::Fine),
        ("reverse", Mode::Reverse),
    ] {
        let values = plan.run(mode, Some(&before), || Ok(()), execute)?;
        parity &= values.same_outputs(&full);
        result[name] = json!(values.executed.len());
        result["executed"][name] = json!(values.executed);
        result["port_sha256"][name] = json!(c.digest(&values)?);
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
