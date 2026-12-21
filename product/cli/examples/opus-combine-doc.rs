#![forbid(unsafe_code)]
//! Observe ordinary .opus documents. Only input construction and inspection live here.
//! In particular an opened file goes straight to Part, with no second command reader.
use opus_core::publication::{Outcome, Version, Workspace};
use opus_features::bodies::{BodySet, Failure};
use opus_features::{History, Part, build};
use opus_kernel::{Kernel, Occt, RefId, WorkerContext};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::io;
use std::sync::Arc;

type Result<T> = std::result::Result<T, Box<dyn Error>>;
type Session = Workspace<Value, History>;
type Revision = Version<Value, History>;
type Fingerprints = BTreeMap<String, (String, String)>;

#[derive(Deserialize)]
struct Batch {
    widths: Vec<usize>,
    cases: BTreeMap<String, Case>,
    scenario: Value,
}

#[derive(Deserialize)]
struct Choice {
    target: String,
    id: String,
    face: String,
}

#[derive(Deserialize)]
struct Case {
    bodies: Value,
    targets: Vec<String>,
    tools: Vec<String>,
    mode: String,
    keep_tools: bool,
    split: Vec<Choice>,
    previous: Option<String>,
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

fn begin(doc: Value) -> Result<Session> {
    let initial = solve(&doc, None)?;
    Ok(Session::new(doc, initial))
}

fn bodies(h: &History) -> Result<&BodySet> {
    h.body_set().ok_or("no part bodies".into())
}

fn sources(h: &History) -> Result<&BodySet> {
    h.source_bodies().ok_or("no source bodies".into())
}

fn sha(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn fingerprint(set: &BodySet) -> Result<Fingerprints> {
    set.iter()
        .map(|(key, body)| {
            Ok((
                key.clone(),
                (
                    sha(Occt.serialize(body)?),
                    sha(serde_json::to_vec(&body.ports()?)?),
                ),
            ))
        })
        .collect()
}

fn snapshot(h: &History) -> Result<(Fingerprints, Fingerprints)> {
    Ok((fingerprint(sources(h)?)?, fingerprint(bodies(h)?)?))
}

fn shared(left: &BodySet, right: &BodySet) -> Vec<String> {
    left.iter()
        .filter(|(k, v)| right.get(k).is_some_and(|b| Arc::ptr_eq(v, b)))
        .map(|(k, _)| k.clone())
        .collect()
}

fn compare(actual: &BodySet, cold: &BodySet) -> Result<(Value, bool)> {
    let now = fingerprint(actual)?;
    let full = fingerprint(cold)?;
    let mut equal = now == full;
    let mut results = BTreeMap::new();
    for (id, body) in actual.iter() {
        let origin = actual.origin(id).ok_or("missing origin")?;
        equal &= cold.origin(id) == Some(origin);
        let fresh = cold.get(id).ok_or("missing body after reopening")?;
        let (brep, metadata) = &now[id];
        let (full_brep, full_metadata) = &full[id];
        let m = Occt.measure(body)?;
        let bounds = body.mass_bounds()?;
        let mut lineage = body.ports()?;
        for port in lineage.values_mut() {
            port.witness.clear();
        }
        results.insert(
            id,
            json!({
                "volume_mm3":m.volume,"bounds_mm":bounds[..6],"centroid_mm":bounds[6..],
                "faces":m.faces,"edges":m.edges,"solids":m.solids,
                "valid":m.valid && fresh.validate()?,"origin":origin,
                "brep_sha256":brep,"metadata_sha256":metadata,
                "full_sha256":full_brep,"full_metadata_sha256":full_metadata,
                "lineage_sha256":sha(serde_json::to_vec(&lineage)?)
            }),
        );
    }
    Ok((serde_json::to_value(results)?, equal))
}

fn code(error: Box<dyn Error>) -> Result<String> {
    if let Some(reason) = error.downcast_ref::<Failure>() {
        return Ok(reason.code().to_owned());
    }
    Err(error)
}

struct Reading {
    row: Value,
    disk: Value,
}

fn edit(session: &Session, doc: Value) -> Result<Reading> {
    let prior = session.current();
    let before = snapshot(&prior.value)?;
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("part.opus");
    opus_storage::save(&path, &serde_json::from_value(doc.clone())?)?;
    let bytes = std::fs::read(&path)?;
    let opened = serde_json::to_value(opus_storage::load(&path)?)?;
    let saved = opened == doc;
    let req = session.begin(doc);
    let outcome = session.finish(req.evaluate(|v, b, _| solve(v, Some(&b.value))));
    let current = session.current();
    let full = solve(&opened, None);
    let mut disk = json!({
        "reopened":opened,"saved":saved,"sha256":sha(&bytes),"file_unchanged":bytes==std::fs::read(&path)?,
        "previous":prior.revision,"revision":current.revision
    });
    let intact = before == snapshot(&prior.value)?;
    let row = match (outcome, full) {
        (Outcome::Committed, Ok(fresh)) => {
            let h = &current.value;
            let (outputs, equal) = compare(bodies(h)?, bodies(&fresh)?)?;
            disk["same_document"] = json!(current.parameters == opened);
            disk["reused_sources"] = json!(shared(sources(h)?, sources(&prior.value)?));
            disk["retained"] = json!(shared(sources(h)?, bodies(h)?));
            disk["recomputed"] = json!(h.recomputed);
            disk["reused"] = json!(h.reused);
            disk["full_recomputed"] = json!(fresh.recomputed);
            disk["full_reused"] = json!(fresh.reused);
            json!({
                "status":"publish","bodies":outputs,"saved":saved,
                "source_unchanged":intact,"incremental_equal":equal
            })
        }
        (Outcome::Rejected(err), Err(cold)) => {
            disk["full_code"] = json!(code(cold)?);
            json!({
                "status":"reject","code":code(err)?,"bodies":{},
                "source_unchanged":intact,"previous_revision_unchanged":Arc::ptr_eq(&prior,&current)
            })
        }
        (Outcome::Rejected(err), Ok(_)) => {
            return Err(format!("only incremental refused: {err}").into());
        }
        (_, Err(err)) => return Err(format!("full build failed: {err}").into()),
        _ => return Err("unpublished edit".into()),
    };
    Ok(Reading { row, disk })
}

fn stock(case: &Case) -> Value {
    json!({"title":"Bodies","parameters":[],"profile":[],"bodies":case.bodies,
        "sketch":{"points":[],"lines":[],"circles":[],"constraints":[]},"features":[]})
}

fn observe(batch: &Batch, name: &str) -> Result<Reading> {
    let mut sequence = vec![name];
    while let Some(previous) = &batch.cases[*sequence.last().ok_or("empty chain")?].previous {
        if sequence.len() >= batch.cases.len() {
            return Err("cycle in edit chain".into());
        }
        sequence.push(previous);
    }
    let initial = stock(&batch.cases[*sequence.last().ok_or("missing predecessor")?]);
    let session = begin(initial)?;
    let mut pins = BTreeMap::new();
    for key in sequence.into_iter().rev() {
        let case = &batch.cases[key];
        let mut split = Vec::new();
        for choice in &case.split {
            let side = match choice.face.as_str() {
                "left" => "swept:D→A",
                "right" => "swept:B→C",
                _ => return Err("unknown side".into()),
            };
            let selection = (choice.target.clone(), choice.id.clone(), side);
            // Capture only a new choice, from a product-built source.
            if let std::collections::btree_map::Entry::Vacant(slot) = pins.entry(selection.clone())
            {
                let current = session.current();
                let target = sources(&current.value)?
                    .get(&choice.target)
                    .ok_or("pin source")?;
                slot.insert(target.pin(&RefId::from(side))?);
            }
            split.push(json!({"target":choice.target,"id":choice.id,"face":pins[&selection]}));
        }
        let mut doc = stock(case);
        doc["features"] = json!([{
            "kind":"opus.combine","operation_version":1,"id":"combine",
            "command":{"id":"combine","targets":case.targets,"tools":case.tools,
                "mode":case.mode,"keep_tools":case.keep_tools,"split":split}
        }]);
        let result = edit(&session, doc)?;
        if key == name {
            return Ok(result);
        }
        if result.row["status"] != "publish"
            || ["saved", "incremental_equal", "source_unchanged"]
                .iter()
                .any(|k| result.row[*k] != true)
            || result.disk["file_unchanged"] != true
        {
            return Err(format!("broken predecessor {key}").into());
        }
    }
    Err("missing requested edit".into())
}

fn selected(v: &Revision) -> Result<&opus_kernel::Body> {
    Ok(bodies(&v.value)?.get("base").ok_or("base lost")?)
}

fn links(v: &Revision, pins: &BTreeMap<&str, RefId>) -> Result<Value> {
    let body = selected(v)?;
    let ports = body.ports()?;
    let mut faces = BTreeMap::new();
    for (name, pin) in pins {
        let binding = pin.resolve(&ports);
        faces.insert(name,json!({
            "pin":pin,"status":binding.status,"witness":binding.witness,"indices":binding.indices
        }));
    }
    Ok(json!({"faces":faces,"bores":body.bores()?}))
}

fn restored(
    expected: &Revision,
    actual: &Revision,
    prior: &(Fingerprints, Fingerprints),
) -> Result<Value> {
    Ok(json!({
        "revision":actual.revision,"original_revision":expected.revision,
        "same_snapshot":actual.same_snapshot(expected),
        "same_document":actual.parameters==expected.parameters,
        "same_bodies":&snapshot(&actual.value)?==prior
    }))
}

fn sequence(input: &Value) -> Result<Value> {
    let mut doc = input["source"].clone();
    let session = begin(doc.clone())?;
    doc["features"] = json!([input["combine"]]);
    let cut = edit(&session, doc.clone())?;
    let support = selected(&session.current())?
        .pin(&RefId::from(input["support"].as_str().ok_or("support")?))?;
    let mut hole = input["hole"].clone();
    hole["support"] = json!(support);
    doc["features"]
        .as_array_mut()
        .ok_or("no features")?
        .push(hole);
    let mut pins = BTreeMap::from([("support", support)]);
    let mut rows = vec![json!({"row":cut.row,"disk":cut.disk})];
    let mut snapshots = Vec::new();
    for change in input["parameters"].as_array().ok_or("no edits")? {
        doc["parameters"] = change.clone();
        let reading = edit(&session, doc.clone())?;
        let current = session.current();
        if snapshots.is_empty() {
            let body = selected(&current)?;
            pins.insert("wall", body.pin(&RefId::bore_wall("bore", "p"))?);
            pins.insert("floor", body.pin(&RefId::bore_floor("bore", "p"))?);
        }
        rows.push(
            json!({"row":reading.row,"disk":reading.disk,"references":links(&current,&pins)?}),
        );
        snapshots.push((current.clone(), snapshot(&current.value)?));
    }
    let [_, (second, prior), (third, latest)] = snapshots.as_slice() else {
        return Err("three drill states required".into());
    };
    let undo = session.undo().ok_or("undo refused")?;
    let undo_row = restored(second, &undo, prior)?;
    let redo = session.redo().ok_or("redo refused")?;
    let redo_row = restored(third, &redo, latest)?;
    // Persist the original external bookmarks separately, after both dimensions
    // have changed. The edits themselves differ only in one parameter each.
    let mut bookmarked = redo.parameters.clone();
    bookmarked["pinned"] = json!(pins);
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("pins.opus");
    opus_storage::save(&path, &serde_json::from_value(bookmarked.clone())?)?;
    let loaded = serde_json::to_value(opus_storage::load(&path)?)?;
    let reopened = begin(loaded.clone())?;
    let saved: BTreeMap<String, RefId> = serde_json::from_value(loaded["pinned"].clone())?;
    let saved_pins = saved.iter().map(|(k, v)| (k.as_str(), v.clone())).collect();
    let bookmarks = json!({"same_document":loaded==bookmarked,"sha256":sha(std::fs::read(path)?),
        "same_bodies":&snapshot(&reopened.current().value)?==latest,
        "references":links(&reopened.current(),&saved_pins)?});
    doc["features"][0]["command"]["targets"] = json!([input["unknown_target"]]);
    let bad = edit(&session, doc)?;
    let after = session.current();
    Ok(
        json!({"states":rows,"bookmarks":bookmarks,"undo":undo_row,"redo":redo_row,
        "refusal":{"row":bad.row,"disk":bad.disk,"restored":restored(third,&after,latest)?}}),
    )
}

fn main() -> Result<()> {
    let batch: Arc<Batch> = Arc::new(serde_json::from_reader(io::stdin().lock())?);
    let mut runs = Vec::new();
    for &width in &batch.widths {
        if width == 0 || opus_kernel::budget::Budget::new(width).limit() != width {
            return Err("unsupported width".into());
        }
        let group = Arc::clone(&batch);
        let pool = Pool::<()>::new(width)?;
        let replies = pool.run(width, move |lane, _| {
            let collect = || -> Result<_> {
                let mut records = Vec::new();
                for name in group.cases.keys().skip(lane).step_by(width) {
                    let result = observe(&group, name).map_err(|e| format!("{name}: {e:?}"))?;
                    records.push((name.clone(), result));
                }
                let scenario = (lane == 0).then(|| sequence(&group.scenario)).transpose()?;
                Ok((records, scenario))
            };
            collect().map_err(|e| format!("{e:?}"))
        })?;
        let mut records = BTreeMap::new();
        let mut documents = BTreeMap::new();
        let mut scenario = None;
        for reply in replies {
            let (observed, series) = reply?;
            for (name, result) in observed {
                documents.insert(name.clone(), result.disk);
                records.insert(name, result.row);
            }
            if series.is_some() {
                scenario = series;
            }
        }
        runs.push(
            json!({"workers":pool.workers(),"records":records,"documents":documents,
            "scenario":scenario,"worker_allocator":WorkerContext::stats().is_some()}),
        );
    }
    serde_json::to_writer(io::stdout().lock(), &runs)?;
    Ok(())
}
