#![forbid(unsafe_code)]
//! Functional mirror probe. The client captures observations only. The Python
//! harness supplies ordinary Part inputs and checks independent expectations.
use opus_core::Expression;
use opus_features::{History, Part, build};
use opus_kernel::{Kernel, Occt, Operation, RefId, WorkerContext};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::error::Error;
use std::io;
use std::sync::Arc;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Deserialize)]
struct Batch {
    widths: Vec<usize>,
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    part: Value,
    edits: Vec<(String, Expression)>,
}

fn digest(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn observe(hist: &History) -> Result<Value> {
    let stage = hist.output().ok_or("missing output")?;
    let measure = Occt.measure(stage)?;
    let e = stage.evidence(&Occt)?;
    let metadata = serde_json::to_vec(&(&e.encoding, &e.origin, &e.names))?;
    let anchor = |reference: RefId| {
        let binding = reference.resolve(&e.names);
        json!({"status":binding.status,"indices":binding.indices,"witness":binding.witness})
    };
    let mut anchors = serde_json::Map::new();
    for key in ["bottom:A→B", "swept:A→B", "top"] {
        anchors.insert(
            key.to_owned(),
            json!({
                "source":anchor(RefId::from(key)),
                "image":anchor(RefId::derived("mirror",key))
            }),
        );
    }
    Ok(json!({
        "measure":measure,"recomputed":hist.recomputed,"reused":hist.reused,
        "brep_sha256":digest(&e.brep),"bytes":e.brep.len(),
        "metadata_sha256":digest(&metadata),"anchors":anchors
    }))
}

fn evaluate(case: &Case, index: usize, lane: usize) -> Result<Value> {
    let mut part: Part = serde_json::from_value(case.part.clone())?;
    let steps = part.fresh_steps()?;
    let Some((_, Operation::Registered(call))) = steps.last() else {
        return Err("unregistered operation".into());
    };
    let binding = json!({"owner":call.owner(),"name":call.name(),"version":call.version()});
    let mut current = build(&Occt, steps, None)?;
    let initial = observe(&current)?;
    let mut edits = Vec::new();
    for (name, value) in &case.edits {
        part.edit(name, value.clone())?;
        let next = build(&Occt, part.steps()?, Some(&current))?;
        let fresh = build(&Occt, part.fresh_steps()?, None)?;
        edits
            .push(json!({"parameter":name,"incremental":observe(&next)?,"fresh":observe(&fresh)?}));
        current = next;
    }
    Ok(json!({"index":index,"lane":lane,"binding":binding,"initial":initial,"edits":edits}))
}

fn main() -> Result<()> {
    let batch: Batch = serde_json::from_reader(io::stdin().lock())?;
    let cases = Arc::new(batch.cases);
    let mut results = Vec::new();
    for width in batch.widths {
        if width == 0 || opus_kernel::budget::Budget::new(width).limit() != width {
            return Err("unsupported width on this host".into());
        }
        let group = Arc::clone(&cases);
        let pool = Pool::<()>::new(width)?;
        let responses = pool.run(width, move |lane, _| {
            (lane..group.len())
                .step_by(width)
                .map(|index| evaluate(&group[index], index, lane).map_err(|e| e.to_string()))
                .collect::<std::result::Result<Vec<_>, _>>()
        })?;
        let mut records = Vec::new();
        for lane in responses {
            records.extend(lane?);
        }
        records.sort_by_key(|r| r["index"].as_u64());
        results.push(json!({"workers":pool.workers(),"records":records,
                            "worker_allocator":WorkerContext::stats().is_some()}));
    }
    serde_json::to_writer(io::stdout().lock(), &results)?;
    Ok(())
}
