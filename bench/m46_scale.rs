#![forbid(unsafe_code)]
//! Keep OCCT shapes on their owner thread. A barrier separates build + validation
//! of the entire workload from serialization, witness collection and destruction.
use opus_features::{History, Part, build};
use opus_kernel::{Kernel, Measurement, Occt};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Instant;

type Result<T> = std::result::Result<T, Box<dyn Error>>;
type Pending = Vec<(usize, History, Measurement)>;
#[derive(Deserialize)]
struct Request {
    fixture: String,
    workers: usize,
    save: bool,
}
fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn evaluate(docs: &[Part], active: usize, lane: usize, state: &mut Pending) -> Result<()> {
    if !state.is_empty() {
        return Err("unconsumed output".into());
    }
    for i in (lane..docs.len()).step_by(active) {
        let stages = build(&Occt, docs[i].fresh_steps()?, None)?;
        let measure = Occt.measure(stages.output().ok_or("empty model")?)?;
        state.push((i, stages, measure));
    }
    Ok(())
}
fn witnesses(
    state: &mut Pending,
    save: bool,
    root: &Path,
    name: &str,
    lane: usize,
) -> Result<Vec<Value>> {
    let mut records = vec![];
    for (i, hist, measure) in state.drain(..) {
        let stage = hist.output().ok_or("empty model")?;
        let e = stage.evidence(&Occt)?;
        let ports = digest(&serde_json::to_vec(&(&e.encoding, &e.origin, &e.names))?);
        if save {
            fs::File::create_new(root.join(format!("{name}-{i}.brep")))?.write_all(&e.brep)?;
        }
        records.push(json!({"index":i,"lane":lane,"features":hist.recomputed.len(),"reused":hist.reused.len(),
            "brep_sha256":digest(&e.brep),"bytes":e.brep.len(),"metadata_sha256":ports,"measure":measure}));
    }
    Ok(records)
}
fn main() -> Result<()> {
    let root = PathBuf::from(std::env::args_os().nth(1).ok_or("expected run directory")?);
    let fixtures: BTreeMap<String, Vec<Part>> =
        serde_json::from_slice(&fs::read(root.join("fixtures.json"))?)?;
    let fixtures: BTreeMap<_, _> = fixtures
        .into_iter()
        .map(|(k, v)| (k, Arc::new(v)))
        .collect();
    let mut pools = BTreeMap::new();
    for line in io::stdin().lock().lines() {
        let req: Request = serde_json::from_str(&line?)?;
        let docs = Arc::clone(fixtures.get(&req.fixture).ok_or("unknown fixture")?);
        let pool = match pools.entry(req.workers) {
            std::collections::btree_map::Entry::Vacant(e) => {
                e.insert(Pool::<Pending>::new(req.workers)?)
            }
            std::collections::btree_map::Entry::Occupied(e) => e.into_mut(),
        };
        let active = pool.workers().min(docs.len());
        let start = Instant::now();
        let results = pool.run(active, move |lane, state| {
            evaluate(&docs, active, lane, state).map_err(|e| e.to_string())
        })?;
        for r in results {
            r?
        }
        let elapsed = start.elapsed().as_secs_f64() * 1000.;
        let dir = root.clone();
        let outputs = pool.run(active, move |lane, state| {
            witnesses(state, req.save, &dir, &req.fixture, lane).map_err(|e| e.to_string())
        })?;
        let mut records = vec![];
        for r in outputs {
            records.extend(r?)
        }
        records.sort_by_key(|r| r["index"].as_u64());
        let allocators = opus_kernel::WorkerContext::stats()
            .map(|s| json!({"created":s.created, "released":s.released, "destroyed":s.destroyed}));
        let mut out = io::stdout().lock();
        serde_json::to_writer(
            &mut out,
            &json!({"workers":pool.workers(),"active_lanes":active,
            "elapsed_ms":elapsed,"records":records,"allocators":allocators}),
        )?;
        writeln!(out)?;
        out.flush()?;
    }
    Ok(())
}
