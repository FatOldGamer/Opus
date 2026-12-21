//! A series owns one Workspace on one worker. Only data crosses the worker
//! boundary. No reference outcome or expected geometry is input to a series.
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::{Body, Kernel, KernelError, NamedPorts, Occt, RefId, WorkerContext};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::fs;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;

#[path = "safety.rs"]
mod safety;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Deserialize)]
struct Batch {
    widths: Vec<usize>,
    directory: PathBuf,
    models: BTreeMap<String, Vec<State>>,
    safety: Option<Value>,
    #[serde(default)]
    safety_only: bool,
}

#[derive(Clone, Deserialize)]
struct State {
    profile: Vec<(String, f64, f64)>,
    origin: [f64; 2],
    height: f64,
    finish: String,
    size: f64,
    circles: Vec<(String, f64, f64, f64)>,
}

fn stock(state: &State) -> Value {
    let [tx, ty] = state.origin;
    let mut profile = vec![];
    let mut points = vec![];
    let mut constraints = vec![];
    for (id, x, y) in &state.profile {
        profile.push(id);
        points.push(json!({"id":id, "x":tx+x, "y":ty+y}));
        constraints.push(json!({"kind":"fix","refs":[id],"value":null}));
    }
    json!({"title":"Referenties", "parameters":[], "profile":profile,
        "sketch":{"points":points, "constraints":constraints, "lines":[], "circles":[]},
        "features":[{"id":"block","kind":"extrude","values":[["height",state.height]]}]})
}

fn drill(id: &str) -> String {
    if id == "datum" {
        "drill".into()
    } else {
        format!("drill.{id}")
    }
}

fn document(state: &State, support: &RefId) -> Value {
    let mut doc = stock(state);
    let features = doc["features"].as_array_mut().unwrap();
    let [tx, ty] = state.origin;
    // The stock-plane cutter needs the extrusion height. Profile cuts precede
    // the face-based drills. Keep insertion order within each group.
    for (id, x, _, d) in state.circles.iter().filter(|c| c.2 == 0.) {
        features.push(json!({"id":format!("notch.{id}"),"kind":"hole",
            "values":[["x",tx+x],["y",ty],["diameter",d]]}));
    }
    for (id, x, y, d) in state.circles.iter().filter(|c| c.2 != 0.) {
        features.push(
            json!({"id":drill(id),"kind":"opus.face-hole","operation_version":1,
            "support":support,"centres":[{"id":id,"at":[tx+x,ty+y,state.height]}],
            "values":[["diameter",d],["depth",0],["through",1]]}),
        );
    }
    doc
}

fn solve(doc: &Value, prior: Option<&History>) -> Result<History> {
    let part: Part = serde_json::from_value(doc.clone())?;
    let steps = if prior.is_some() {
        part.steps()?
    } else {
        part.fresh_steps()?
    };
    build(&Occt, steps, prior)
}

fn result(h: &History) -> Result<&Body> {
    Ok(&h.output().ok_or("missing output")?.body)
}

fn before_finish(h: &History) -> Result<&Body> {
    let [.., parent, finish] = h.order() else {
        return Err("missing finish dependency".into());
    };
    if finish != "finish" {
        return Err("unexpected last feature".into());
    }
    Ok(&h.stage(parent).ok_or("missing finish input")?.body)
}

fn sha(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn fingerprints(b: &Body) -> Result<(String, String)> {
    Ok((
        sha(Occt.serialize(b)?),
        sha(serde_json::to_vec(&b.ports()?)?),
    ))
}

fn snapshot(doc: &Value, h: &History) -> Result<Value> {
    let before = if h.order().last().is_some_and(|id| id == "finish") {
        Some(fingerprints(before_finish(h)?)?)
    } else {
        None
    };
    Ok(json!({"document":sha(serde_json::to_vec(doc)?),
        "before":before, "output":fingerprints(result(h)?)?}))
}

fn shape(b: &Body, dir: &Path, name: &str) -> Result<Value> {
    record_shape(b, dir, name, &b.ports()?)
}

fn record_shape(b: &Body, dir: &Path, name: &str, ports: &NamedPorts) -> Result<Value> {
    // Member = [1-based TopExp index including root, orientation]. Do not
    // reorder, heal, mesh or re-export the result before the independent read.
    let filename = format!("{name}.brep");
    let path = Path::new(&filename);
    if !path
        .components()
        .all(|c| matches!(c, std::path::Component::Normal(_)))
    {
        return Err("invalid evidence filename".into());
    }
    let bytes = Occt.serialize(b)?;
    let port_bytes = serde_json::to_string(ports)?;
    let m = Occt.measure(b)?;
    let path = dir.join(path);
    fs::create_dir_all(path.parent().ok_or("missing evidence directory")?)?;
    fs::File::create_new(path)?.write_all(&bytes)?;
    Ok(json!({"brep":filename,"brep_sha256":sha(&bytes),
        "metadata_sha256":sha(&port_bytes),"port_bytes":port_bytes,"ports":ports,
        "valid":m.valid,"solids":m.solids,"volume":m.volume,"faces":m.faces,"edges":m.edges}))
}

fn diagnosis(e: &(dyn Error + 'static), stage: &str) -> Value {
    let (kind, code, details) = match e.downcast_ref::<KernelError>() {
        Some(KernelError::Reference(status)) => ("reference", format!("{status:?}"), json!(status)),
        Some(KernelError::Refused(r)) => ("refusal", r.code.clone(), json!(r)),
        Some(KernelError::UnsupportedOperation) => ("unsupported", e.to_string(), Value::Null),
        Some(other) => ("kernel", format!("{other:?}"), Value::Null),
        None => ("error", e.to_string(), Value::Null),
    };
    json!({"kind":kind,"stage":stage,"code":code,"details":details})
}

// These are measurements on document pins, in the same evaluation as the
// actual edge feature. They do not model a drawing editor or a dialog.
fn selections(doc: &Value) -> Result<[RefId; 4]> {
    let [support, side, axis]: [RefId; 3] = serde_json::from_value(doc["pinned"].clone())?;
    let last = doc["features"]
        .as_array()
        .and_then(|v| v.last())
        .ok_or("missing finish")?;
    let [edge]: [RefId; 1] = serde_json::from_value(last["edges"].clone())?;
    Ok([support, side, axis, edge])
}

const ROLES: [&str; 4] = ["support", "side", "axis", "finish"];

fn measure_pins(b: &Body, doc: &Value, ports: &NamedPorts, obs: &mut Value) -> Result<()> {
    for (role, pin) in ROLES.into_iter().zip(selections(doc)?) {
        let binding = pin.resolve(ports);
        obs["bindings"][role] =
            json!({"pin":pin,"status":binding.status,"indices":binding.indices});
        if role == "finish" {
            // A split has ambiguous single-edge status. The actual collection
            // used by the registered finish is read from edge_transitions().
            continue;
        }
        obs["stage"] = json!(role);
        // Verify the stored identity against the live, unmeasured table.
        // A named candidate in the diagnostic output does not authorize use.
        let bound = b.pin(&pin)?;
        let [member] = binding.indices.as_slice() else {
            return Err("inconsistent product pin and binding".into());
        };
        let row = &mut obs["bindings"][role];
        row["used"] = json!(bound);
        row["witness"] = json!(b.witness(*member)?);
        if role == "axis" {
            row["curvature"] = json!(b.curvature(*member)?);
        } else {
            row["plane"] = json!(b.plane(&bound)?);
        }
    }
    Ok(())
}

fn evaluate(
    doc: &Value,
    prior: Option<&History>,
    dir: &Path,
    name: &str,
    obs: &mut Value,
) -> Result<History> {
    *obs = json!({"stage":"build", "bindings":{}});
    let built = (|| -> Result<History> {
        let h = solve(doc, prior)?;
        obs["recomputed"] = json!(h.recomputed);
        obs["reused"] = json!(h.reused);
        obs["decisions"] = json!(h.decisions);
        obs["order"] = json!(h.order());
        obs["stage"] = json!("before");
        let before = before_finish(&h)?;
        let ports = before.ports()?;
        let decision = measure_pins(before, doc, &ports, obs);
        // Keep evidence collection independent of the product decision.
        // Missing proof is a failed observation, never a reference refusal.
        let export = (|| -> Result<()> {
            obs["before"] = record_shape(before, dir, &format!("{name}.before"), &ports)?;
            let after = result(&h)?;
            obs["after"] = shape(after, dir, &format!("{name}.after"))?;
            obs["transitions"] = json!(after.edge_transitions()?);
            Ok(())
        })();
        if let Err(e) = export {
            obs["evidence_error"] = diagnosis(&*e, "export");
        }
        decision?;
        Ok(h)
    })();
    if let Err(e) = &built {
        obs["diagnosis"] = diagnosis(&**e, obs["stage"].as_str().unwrap_or("evaluate"));
        obs["status"] = json!("reject");
    } else {
        obs["stage"] = json!("complete");
        obs["status"] = json!("ok");
    }
    built
}

type Session = Workspace<Value, History>;

fn attempt(w: &Session, doc: &Value, dir: &Path, name: &str) -> Result<Value> {
    let last = w.current();
    let base = snapshot(&last.parameters, &last.value)?;
    let mut inc = Value::Null;
    let done = w.begin(doc.clone()).evaluate(|v, b, _| {
        evaluate(
            v,
            Some(&b.value),
            dir,
            &format!("{name}.incremental"),
            &mut inc,
        )
    });
    let (status, diag) = match w.finish(done) {
        Outcome::Committed => ("publish", Value::Null),
        Outcome::Rejected(_) => ("reject", inc["diagnosis"].clone()),
        Outcome::Cancelled => return Err("workspace cancelled".into()),
        Outcome::Superseded => return Err("workspace superseded".into()),
    };
    let current = w.current();
    // Independent graph and sketch, identical document, no history input.
    // A failure here remains visible without changing the primary decision.
    let mut full = Value::Null;
    drop(evaluate(doc, None, dir, &format!("{name}.full"), &mut full));
    let unchanged = base == snapshot(&last.parameters, &last.value)?;
    let mut row = json!({"status":status,"doc":doc,"base_revision":last.revision,
        "revision":current.revision,"base":base,"source_unchanged":unchanged,
        "previous_revision_unchanged":Arc::ptr_eq(&last, &current),
        "code":diag.get("code"),"diagnosis":diag});
    row["incremental"] = inc;
    row["full"] = full;
    Ok(row)
}

// Only an explicit re-selection of the *same* original source is admissible.
// Never select a candidate by ordinal or proximity. A diagnostic rebuild of a
// rejected input cannot count as a published revision.
fn repair(
    w: &Session,
    rejected: &Value,
    dir: &Path,
    name: &str,
    report: &mut Value,
) -> Result<bool> {
    let mut doc = rejected["doc"].clone();
    let pins = selections(&doc)?;
    let stage = rejected["diagnosis"]["stage"]
        .as_str()
        .ok_or("missing failed stage")?;
    let mut prefix = doc.clone();
    prefix["features"]
        .as_array_mut()
        .and_then(Vec::pop)
        .ok_or("missing finish")?;
    let prior = w.current();
    let h = solve(&prefix, Some(&prior.value))?;
    let body = result(&h)?;
    report["diagnostic_before"] = shape(body, dir, &format!("{name}.diagnostic"))?;
    // A build-time reference error with a successful prefix concerns the
    // single finish input. Other reference errors identify the measured pin.
    let role = if stage == "build" { "finish" } else { stage };
    let index = ROLES
        .iter()
        .position(|&r| r == role)
        .ok_or("unknown failed selection")?;
    let original = &pins[index];
    let selection = RefId::from(original.name());
    report["role"] = json!(role);
    report["requested"] = json!(selection);
    let choice = if role == "finish" {
        body.pin_fragments(&selection)?
    } else {
        body.pin(&selection)?
    };
    if &choice != original {
        return Err("different source, repair not permitted".into());
    }
    report["choice"] = json!(choice);
    if role == "finish" {
        let last = doc["features"]
            .as_array_mut()
            .and_then(|v| v.last_mut())
            .ok_or("missing finish")?;
        last["edges"] = json!([choice]);
    } else {
        doc["pinned"][index] = json!(choice);
    }
    let path = dir.join(format!("{name}.repair.opus"));
    opus_storage::save(&path, &serde_json::from_value(doc.clone())?)?;
    let loaded = serde_json::to_value(opus_storage::load(&path)?)?;
    report["reopened_equal"] = json!(doc == loaded);
    if doc != loaded {
        return Err("changed document on reopen".into());
    }
    let retry = attempt(w, &loaded, dir, &format!("{name}.repair"))?;
    let success = retry["status"] == "publish";
    report["attempt"] = retry;
    Ok(success)
}

fn initial(state: &State, doc: &mut Value) -> Result<(Session, RefId, [RefId; 4])> {
    *doc = stock(state);
    let block = solve(doc, None)?;
    let drill_support = result(&block)?.pin(&RefId::from("top"))?;
    *doc = document(state, &drill_support);
    let h = solve(doc, Some(&block))?;
    let body = result(&h)?;
    let pins = [
        body.pin(&RefId::from("top"))?,
        body.pin(&RefId::from("swept:B→C"))?,
        body.pin(&RefId::bore_wall("drill", "datum"))?,
        body.pin_fragments(&RefId::from("top:A→B"))?,
    ];
    Ok((Workspace::new(doc.clone(), h), drill_support, pins))
}

fn series(
    states: &[State],
    dir: &Path,
    key: &str,
    rows: &mut Vec<Value>,
    doc: &mut Value,
) -> Result<()> {
    let first = states.first().ok_or("empty series")?;
    let (w, support, pins) = initial(first, doc)?;
    for (i, state) in states.iter().enumerate() {
        let name = format!("{key}/r{i}");
        *doc = document(state, &support);
        doc["pinned"] = json!(&pins[..3]);
        let field = match state.finish.as_str() {
            "fillet" => "radius",
            "chamfer" => "distance",
            _ => return Err("unsupported finish".into()),
        };
        doc["features"].as_array_mut().unwrap().push(json!({
            "id":"finish","kind":format!("opus.{}",state.finish),"operation_version":1,
            "values":[[field,state.size]],"edges":[pins[3]]}));
        let mut row = attempt(&w, doc, dir, &name)?;
        let mut accepted = row["status"] == "publish";
        if !accepted && i > 0 && row["diagnosis"]["kind"] == "reference" {
            let mut report = json!({});
            match repair(&w, &row, dir, &name, &mut report) {
                Ok(ok) => accepted = ok,
                Err(e) => report["diagnosis"] = diagnosis(&*e, "repair"),
            }
            row["repair"] = report;
        }
        rows.push(row);
        if !accepted {
            break;
        }
    }
    Ok(())
}

fn lane(
    batch: &Batch,
    width: usize,
    index: usize,
) -> (BTreeMap<String, Vec<Value>>, Option<Value>) {
    let mut records = BTreeMap::new();
    let dir = &batch.directory;
    if !batch.safety_only {
        for (model, states) in batch.models.iter().skip(index).step_by(width) {
            let mut rows = vec![];
            let mut doc = Value::Null;
            // Do not use arbitrary input file names. Keep paths stable when
            // separate batches contain different subsets of the same models.
            let key = format!("w{width}/m{}", &sha(model)[..16]);
            if let Err(e) = series(states, dir, &key, &mut rows, &mut doc) {
                let stage = if rows.is_empty() { "initial" } else { "edit" };
                let diag = diagnosis(&*e, stage);
                rows.push(json!({"status":"error","code":diag["code"],"diagnosis":diag,"doc":doc}));
            }
            records.insert(model.clone(), rows);
        }
    }
    let mut controls = None;
    if index == 0
        && let Some(input) = &batch.safety
    {
        let path = dir.join(format!("w{width}/safety"));
        let observed = fs::create_dir_all(&path)
            .map_err(Box::<dyn Error>::from)
            .and_then(|()| safety::observe(input, &batch.models, &path));
        controls = Some(
            observed
                .unwrap_or_else(|e| json!({"status":"error","diagnosis":diagnosis(&*e,"safety")})),
        );
    }
    (records, controls)
}

pub(super) fn run() -> Result<()> {
    let batch: Arc<Batch> = Arc::new(serde_json::from_reader(io::stdin().lock())?);
    let mut out = io::BufWriter::new(io::stdout().lock());
    out.write_all(b"[")?;
    for (i, &width) in batch.widths.iter().enumerate() {
        if width == 0 || opus_kernel::budget::Budget::new(width).limit() != width {
            return Err("unsupported width".into());
        }
        let pool = Pool::<()>::new(width)?;
        let group = Arc::clone(&batch);
        let replies = pool.run(width, move |index, _| lane(&group, width, index))?;
        let mut records = BTreeMap::new();
        let mut controls = None;
        for (models, safety) in replies {
            records.extend(models);
            controls = controls.or(safety);
        }
        if i > 0 {
            out.write_all(b",")?;
        }
        // Stream per width so the port data need not all coexist in memory.
        #[derive(serde::Serialize)]
        struct Run {
            workers: usize,
            worker_allocator: bool,
            records: BTreeMap<String, Vec<Value>>,
            safety: Option<Value>,
        }
        serde_json::to_writer(
            &mut out,
            &Run {
                workers: pool.workers(),
                worker_allocator: WorkerContext::stats().is_some(),
                records,
                safety: controls,
            },
        )?;
    }
    out.write_all(b"]")?;
    out.flush()?;
    Ok(())
}
