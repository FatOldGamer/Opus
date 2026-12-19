#![forbid(unsafe_code)]
//! Functional probe for registered profiles and patterns. The client captures observations only. The Python
//! harness supplies ordinary Part inputs and checks independent expectations.
use opus_core::Expression;
use opus_features::{History, Part, build};
use opus_kernel::{Kernel, Occt, Operation, RefId, WorkerContext};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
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

type Anchors = BTreeMap<&'static str, Vec<RefId>>;

// Select once on the initial part, never by a current index or coordinates.
// Every later solve, including a full rebuild, must resolve these same pins.
fn select(
    hist: &History,
    profile: bool,
    call: &opus_kernel::registry::Invocation,
) -> Result<Anchors> {
    let stage = hist.output().ok_or("missing output")?;
    let mut pins = BTreeMap::new();
    if call.name() == "opus.offset" {
        for key in ["bottom", "top", "swept:A→B", "swept:B→C"] {
            pins.insert(key, vec![stage.pin(&RefId::from(key))?]);
        }
        return Ok(pins);
    }
    if call.selection().is_some() {
        for key in ["swept:A→B", "front_bottom", "top:A→B", "top"] {
            pins.insert(key, vec![stage.pin(&RefId::from(key))?]);
        }
        return Ok(pins);
    }
    if !call.openings().is_empty() {
        for key in ["bottom", "swept:A→B"] {
            pins.insert(
                key,
                vec![
                    stage.pin(&RefId::from(key))?,
                    stage.pin(&RefId::derived("wall", key))?,
                ],
            );
        }
        return Ok(pins);
    }
    if profile {
        for key in ["start", "end", "start:A→B", "end:C→D"] {
            pins.insert(key, vec![stage.pin(&RefId::from(key))?]);
        }
        return Ok(pins);
    }
    let feature = hist.order().last().ok_or("missing pattern id")?;
    for key in ["bottom:A→B", "swept:A→B", "top"] {
        let mut row = vec![stage.pin(&RefId::from(key))?];
        for position in 1..4 {
            row.push(stage.pin(&RefId::pattern(feature, position, key))?);
        }
        pins.insert(key, row);
    }
    Ok(pins)
}

fn observe(hist: &History, pins: &Anchors) -> Result<Value> {
    let stage = hist.output().ok_or("missing output")?;
    let measure = Occt.measure(stage)?;
    let e = stage.evidence(&Occt)?;
    let metadata = serde_json::to_vec(&(&e.encoding, &e.origin, &e.names))?;
    let anchor = |reference: &RefId| {
        let binding = reference.resolve(&e.names);
        json!({"status":binding.status,"indices":binding.indices,"witness":binding.witness})
    };
    let mut anchors = serde_json::Map::new();
    for (key, references) in pins {
        anchors.insert(
            (*key).to_owned(),
            Value::Array(references.iter().map(anchor).collect()),
        );
    }
    Ok(json!({
        "measure":measure,"recomputed":hist.recomputed,"reused":hist.reused,
        "brep_sha256":digest(&e.brep),"bytes":e.brep.len(),
        "metadata_sha256":digest(&metadata),"port_bytes":std::str::from_utf8(&metadata)?,"anchors":anchors
    }))
}

fn evaluate(case: &Case, index: usize, lane: usize) -> Result<Value> {
    let mut part: Part = serde_json::from_value(case.part.clone())?;
    let steps = part.fresh_steps()?;
    let Some((_, Operation::Registered(call))) = steps.last() else {
        return Err("unregistered operation".into());
    };
    let binding = json!({"owner":call.owner(),"name":call.name(),"version":call.version()});
    let profile = steps.last().unwrap().1.source_entities().is_some();
    let call = call.clone();
    let mut current = build(&Occt, steps, None)?;
    let pins = select(&current, profile, &call)?;
    let initial = observe(&current, &pins)?;
    let mut edits = Vec::new();
    for (name, value) in &case.edits {
        part.edit(name, value.clone())?;
        let next = build(&Occt, part.steps()?, Some(&current))?;
        let fresh = build(&Occt, part.fresh_steps()?, None)?;
        edits.push(json!({
            "parameter":name,
            "incremental":observe(&next, &pins)?,
            "fresh":observe(&fresh, &pins)?
        }));
        current = next;
    }
    Ok(json!({
        "index":index,"lane":lane,"binding":binding,
        "pins":pins,"initial":initial,"edits":edits
    }))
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
