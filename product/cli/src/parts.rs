use opus_core::Expression;
use opus_features::{History, Part, build, profile_steps};
use opus_kernel::{Kernel, Measurement, Occt};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::error::Error;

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
        mut document,
        parameter,
        value,
    } = serde_json::from_value(case)?;
    let initial = build(&Occt, document.steps()?, None)?;
    let (base, trace) = observe(&initial)?;
    match (parameter, value) {
        (Some(name), Some(expr)) => {
            document.edit(&name, expr)?;
            let incremental = build(&Occt, document.steps()?, Some(&initial))?;
            let full = build(&Occt, document.fresh_steps()?, None)?;
            let (inc, inc_trace) = observe(&incremental)?;
            let (fresh, full_trace) = observe(&full)?;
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
