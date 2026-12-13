#![forbid(unsafe_code)]
//! One shared extruded part, four feature chains in the product evaluator.
//! The caller does not parallelize requests. Only Evaluator::run owns the graph.
use opus_features::parallel::{BranchDocument, Evaluator};
use opus_kernel::{Operation, WorkerContext};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::error::Error;
use std::io::{self, BufRead, Write};
use std::sync::{Arc, atomic::AtomicBool};
use std::time::Instant;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

fn document(mut part: Value, id: usize) -> Result<BranchDocument> {
    let width = [128., 160., 192., 224.][id];
    let depth = 80.;
    part["title"] = json!(format!("D{id}"));
    part["parameters"] = json!([["breedte", width], ["diepte", depth], ["hoogte", 10]]);
    for p in part["sketch"]["points"].as_array_mut().ok_or("points")? {
        let name = p["id"].as_str().ok_or("point id")?;
        let x = if matches!(name, "B" | "C") { width } else { 0. };
        let y = if matches!(name, "C" | "D") { depth } else { 0. };
        p["x"] = json!(x);
        p["y"] = json!(y);
    }
    part["features"]
        .as_array_mut()
        .ok_or("features")?
        .truncate(1);

    // Non-overlapping rows, resolved from the dimensions of this document.
    // Every hole is a separate feature, never a compound or a pattern.
    let mut branches = Vec::new();
    for j in 0..4 {
        let mut steps = Vec::new();
        for x in 0..8 {
            for y in 0..2 {
                let center = [
                    width * (f64::from(x) + 0.5) / 8.,
                    depth * (0.5 + f64::from(j) + 4. * f64::from(y)) / 8.,
                ];
                steps.push((
                    format!("side-{j}-hole-{x}-{y}"),
                    Operation::Holes {
                        centers: vec![center],
                        diameter: 3. + 0.5 * f64::from(j),
                        depth: None,
                    },
                ));
            }
        }
        branches.push(steps);
    }
    Ok(BranchDocument {
        part: serde_json::from_value(part)?,
        branches,
    })
}

fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

fn main() -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    let path = args.next().ok_or("fixture")?;
    let workers = args
        .next()
        .ok_or("workers")?
        .to_string_lossy()
        .parse::<usize>()?;
    let flags: Vec<_> = args.collect();
    let smoke = flags.iter().any(|s| s == "--smoke");
    let worker_allocator = WorkerContext::stats().is_some();
    if worker_allocator != flags.iter().any(|s| s == "--worker-allocator") {
        return Err("wrong TKernel".into());
    }
    let template: Value = serde_json::from_slice(&std::fs::read(path)?)?;
    let mut eval = Evaluator::new(workers)?;
    let mut stdout = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let id = line?.trim().parse::<usize>()?;
        if id > 3 {
            return Err("document index".into());
        }
        let doc = document(template["batch8"][0].clone(), id)?;
        let cancel = Arc::new(AtomicBool::new(false));
        // D0 is used only for the single, untimed warmup. No clock in the CI replay.
        let start = (!smoke && id != 0).then(Instant::now);
        let outputs = eval.run(&doc, cancel)?;
        let elapsed_ms = start.map(|s| s.elapsed().as_secs_f64() * 1000.);
        let mut rows = Vec::new();
        for output in outputs {
            rows.push(json!({
                "lane": output.lane,
                "measure": output.measurement,
                "bytes": output.brep.len(),
                "port_bytes": output.ports.len(),
                "brep_sha256": digest(&output.brep),
                "ports_sha256": digest(&output.ports),
            }));
        }
        serde_json::to_writer(
            &mut stdout,
            &json!({
                "pid":std::process::id(), "worker_allocator":worker_allocator,
                "id":id, "workers":workers, "elapsed_ms":elapsed_ms, "branches":rows,
            }),
        )?;
        writeln!(stdout)?;
        stdout.flush()?;
    }
    Ok(())
}
