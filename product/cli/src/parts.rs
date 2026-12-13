use opus_core::Expression;
use opus_features::{
    History, Part, build,
    parallel::{BranchDocument, Evaluator},
    profile_steps,
};
use opus_kernel::{Kernel, Measurement, Occt};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::error::Error;
use std::sync::{Arc, atomic::AtomicBool};

type Result<T> = std::result::Result<T, Box<dyn Error>>;
fn observe(s: &History) -> Result<(Measurement, Value)> {
    let shape = s.output().ok_or("feature.empty_part")?;
    let measurement = Occt.measure(shape)?;
    let bytes = Occt.serialize(shape)?;
    Ok((
        measurement,
        json!({"sha256":format!("{:x}",Sha256::digest(&bytes)), "bytes":bytes.len(),
                           "reused":s.reused,"recomputed":s.recomputed}),
    ))
}
#[derive(Deserialize)]
struct ProfileCase {
    profile: Vec<[f64; 2]>,
    height: f64,
    operation: String,
    arguments: Vec<f64>,
}
#[derive(Deserialize)]
struct DocumentCase {
    document: Part,
    parameter: Option<String>,
    value: Option<Expression>,
}
pub fn run(case: Value) -> Result<Value> {
    if case.get("profile").is_some() {
        let c: ProfileCase = serde_json::from_value(case)?;
        let steps = profile_steps(&c.profile, c.height, &c.operation, &c.arguments)?;
        let (measure, trace) = observe(&build(&Occt, steps, None)?)?;
        let mut result = serde_json::to_value(measure)?;
        result["diagnostic"] = trace;
        return Ok(result);
    }
    let DocumentCase {
        document,
        parameter,
        value,
    } = serde_json::from_value(case)?;
    let mut doc = BranchDocument {
        part: document,
        branches: vec![],
    };
    let mut evaluator = Evaluator::new(doc.part.parallel_width()?)?;
    let mut calculate = |doc: &BranchDocument, incremental: bool| -> Result<(Measurement, Value)> {
        let token = Arc::new(AtomicBool::new(false));
        let mut results = if incremental {
            evaluator.edit(doc, token)?
        } else {
            evaluator.run(doc, token)?
        };
        let reply = results.pop().ok_or("graph.missing_output")?;
        let trace = json!({"sha256":format!("{:x}",Sha256::digest(&reply.brep)), "bytes":reply.brep.len(),
            "reused":evaluator.reused,"recomputed":evaluator.recomputed,"executed":evaluator.executed()});
        Ok((reply.measurement, trace))
    };
    let (base, trace) = calculate(&doc, false)?;
    match (parameter, value) {
        (Some(name), Some(expr)) => {
            doc.part.edit(&name, expr)?;
            let (inc, inc_trace) = calculate(&doc, true)?;
            let (fresh, full_trace) = calculate(&doc, false)?;
            Ok(
                json!({"same_measure":inc==fresh,"incremental":inc,"full":fresh,
                      "diagnostic":{"initial":trace,"incremental":inc_trace,"full":full_trace}}),
            )
        }
        (None, None) => {
            let mut result = serde_json::to_value(base)?;
            result["diagnostic"] = trace;
            Ok(result)
        }
        _ => Err("feature.incomplete_edit".into()),
    }
}
