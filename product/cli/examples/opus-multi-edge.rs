#![forbid(unsafe_code)]
//! Observe the persisted part and actual worker results. No expected geometry is read here.
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::{Body, Kernel, KernelError, Occt, Primitive, RefId, Role, Status, WorkerContext};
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
    block_mm: [f64; 3],
    notch_diameter_mm: f64,
    command: String,
    cases: BTreeMap<String, Case>,
}
#[derive(Deserialize)]
struct Pick {
    edge: String,
    support: Option<String>,
}
#[derive(Deserialize)]
struct Case {
    kind: String,
    edges: Vec<Pick>,
    first_mm: f64,
    second_mm: Option<f64>,
    prior: Option<String>,
    #[serde(default)]
    notch: bool,
    #[serde(default)]
    replaced: bool,
}

fn block([x, y, h]: [f64; 3]) -> Value {
    let ids = ["A", "B", "C", "D"];
    let fixed = ids.map(|id| json!({"kind":"fix","refs":[id],"value":null}));
    json!({"title":"Randgroep","profile":ids,"parameters":[],
        "sketch":{"points":[{"id":"A","x":0,"y":0},{"id":"B","x":x,"y":0},
          {"id":"C","x":x,"y":y},{"id":"D","x":0,"y":y}],
          "lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":"block","kind":"extrude","values":[["height",h]]}]})
}

fn solve(doc: &Value, prior: Option<&History>) -> Result<History> {
    let p: Part = serde_json::from_value(doc.clone())?;
    build(
        &Occt,
        if prior.is_some() {
            p.steps()?
        } else {
            p.fresh_steps()?
        },
        prior,
    )
}

fn result(h: &History) -> Result<&Body> {
    Ok(&h.output().ok_or("missing output")?.body)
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

fn edit_document(batch: &Batch, case: &Case, doc: &Value, original: &Body) -> Result<Value> {
    let mut next = doc.clone();
    let features = next["features"].as_array_mut().ok_or("no features")?;
    if case.replaced {
        features[0]["id"] = json!("replacement");
    }
    if case.notch {
        features.push(json!({"id":"notch","kind":"hole","values":[["x",batch.block_mm[0]/2.],["y",0],["diameter",batch.notch_diameter_mm]]}));
    }
    let mut values = match case.kind.as_str() {
        "fillet" => vec![json!(["radius", case.first_mm])],
        "chamfer" => vec![json!(["distance", case.first_mm])],
        _ => return Err("unknown command".into()),
    };
    if let Some(d) = case.second_mm {
        values.push(json!(["second", d]));
    }
    // Capture on the intact source before inserting a notch or replacing the extrusion.
    let mut edges = Vec::new();
    let mut supports = Vec::new();
    for pick in &case.edges {
        edges.push(original.pin(&RefId::from(pick.edge.as_str()))?);
        if let Some(key) = &pick.support {
            supports.push(original.pin(&RefId::from(key.as_str()))?);
        }
    }
    let mut feature = json!({"id":batch.command,"kind":format!("opus.{}",case.kind),
        "operation_version":1,"values":values,"edges":edges});
    if !supports.is_empty() {
        feature["supports"] = json!(supports);
    }
    features.push(feature);
    Ok(next)
}

type Pins = BTreeMap<String, RefId>;
fn observe_faces(b: &Body, doc: &Value) -> Result<(Value, Pins)> {
    let feat = doc["features"]
        .as_array()
        .and_then(|v| v.last())
        .ok_or("no finish")?;
    let id = feat["id"].as_str().ok_or("no id")?;
    let edges: Vec<RefId> = serde_json::from_value(feat["edges"].clone())?;
    let supports: Vec<RefId> = feat
        .get("supports")
        .cloned()
        .map(serde_json::from_value)
        .transpose()?
        .unwrap_or_default();
    let ports = b.ports()?;
    let transitions = b.edge_transitions()?;
    let mut out = BTreeMap::new();
    let mut pins = Pins::new();
    let mut seen = 0;
    for (i, source) in edges.iter().enumerate() {
        let edge = source.name();
        let selection = RefId::transition(id, edge);
        let port = ports.get(selection.name()).ok_or("missing transition")?;
        let p = port.provenance.first().ok_or("missing origin")?;
        if p.role != Role::Transition
            || p.operation != Primitive::EdgeFinish
            || port.provenance.iter().any(|other| other != p)
        {
            return Err("wrong origin".into());
        }
        let origin = json!([p.feature, p.entities.first(), p.role]);
        let mut fragments = Vec::new();
        for t in transitions.iter().filter(|t| t.edge == edge) {
            if !port.indices.contains(&t.face) {
                return Err("unrelated face".into());
            }
            let [k, area, x, y, z] = b.witness(t.face)?;
            if k != 4. {
                return Err("not a face".into());
            }
            let mut lines = Vec::new();
            for member in t.contacts {
                let [kind, l, a, c, d] = b.witness(member)?;
                if kind != 6. {
                    return Err("not an edge".into());
                }
                lines.push(json!({"length_mm":l,"centre_mm":[a,c,d]}));
            }
            let radius = if feat["kind"] == "opus.fillet" {
                Some(b.curvature(t.face)?[0])
            } else {
                None
            };
            fragments.push(
                json!({"area_mm2":area,"centre_mm":[x,y,z],"lines":lines,"radius_mm":radius}),
            );
            seen += 1;
        }
        if port.indices.len() != fragments.len() || fragments.is_empty() {
            return Err("missing fragment".into());
        }
        let pin = match selection.resolve(&ports).status {
            Status::Resolved => Some(pins.entry(edge.to_string()).or_insert(b.pin(&selection)?)),
            Status::Ambiguous if fragments.len() > 1 => None,
            _ => return Err("lost transition".into()),
        };
        let row = json!({"origin":origin, "source_id":serde_json::to_string(source)?,
            "ref_id":pin.map(|r|serde_json::to_string(&*r)).transpose()?,
            "support_id":supports.get(i).map(serde_json::to_string).transpose()?,
            "fragments":fragments});
        if out.insert(edge, row).is_some() {
            return Err("duplicate edge".into());
        }
    }
    if seen != transitions.len() {
        return Err("unexpected transition".into());
    }
    Ok((serde_json::to_value(out)?, pins))
}
fn refusal(error: Box<dyn Error>) -> Result<(String, Value)> {
    match error.downcast_ref::<KernelError>() {
        Some(KernelError::Refused(r)) => Ok((r.code.clone(), r.parameters["failed_edge"].clone())),
        Some(KernelError::Reference(status)) => Ok((format!("{status:?}"), Value::Null)),
        _ => Err(error),
    }
}

fn observe(batch: &Batch, name: &str, case: &Case) -> Result<Value> {
    let doc = block(batch.block_mm);
    let stock = solve(&doc, None)?;
    let snapshot = fingerprints(result(&stock)?)?;
    let w = Workspace::new(doc.clone(), stock);
    let initial = w.current();
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("part.opus");
    let mut previous = Pins::new();
    let mut sequence = vec![(name, case)];
    while let Some(key) = sequence.last().and_then(|(_, c)| c.prior.as_deref()) {
        if sequence.len() >= batch.cases.len() {
            return Err("cycle in edit chain".into());
        }
        sequence.push((key, &batch.cases[key]));
    }
    for (key, edit) in sequence.into_iter().rev() {
        let next = edit_document(batch, edit, &doc, result(&initial.value)?)?;
        let last = w.current();
        let before = fingerprints(result(&last.value)?)?;
        let done = w.begin(next).evaluate(|v, b, _| solve(v, Some(&b.value)));
        let outcome = w.finish(done);
        let current = w.current();
        let unchanged = snapshot == fingerprints(result(&initial.value)?)?
            && before == fingerprints(result(&last.value)?)?;
        match outcome {
            Outcome::Committed => {}
            Outcome::Rejected(e) if key == name => {
                let (code, edge) = refusal(e)?;
                return Ok(
                    json!({"status":"reject","finishes":{},"code":code,"edge":edge,
                "previous_revision_unchanged":Arc::ptr_eq(&last,&current),
                "source_unchanged":unchanged}),
                );
            }
            _ => return Err("unexpected edit outcome".into()),
        }
        let b = result(&current.value)?;

        let (observed, pins) = observe_faces(b, &current.parameters)?;
        let ports = b.ports()?;
        for (edge, old) in &previous {
            let resolved = old.resolve(&ports);
            if let Some(new) = pins.get(edge) {
                if old != new || resolved.status != Status::Resolved {
                    return Err("pin changed".into());
                }
            } else if resolved.status != Status::Ambiguous || resolved.indices.len() < 2 {
                return Err("unexplained loss of pin".into());
            }
        }
        let mut saved_doc = current.parameters.clone();
        saved_doc["pinned"] = serde_json::to_value(pins.values().collect::<Vec<_>>())?;
        opus_storage::save(&path, &serde_json::from_value(saved_doc.clone())?)?;
        let loaded = serde_json::to_value(opus_storage::load(&path)?)?;
        let full = solve(&loaded, None)?;
        let fresh = result(&full)?;
        let (again, reloaded) = observe_faces(fresh, &loaded)?;
        let saved = loaded == saved_doc && pins == reloaded && observed == again;
        previous = pins;
        let (brep, metadata) = fingerprints(b)?;
        let (fresh_brep, fresh_metadata) = fingerprints(fresh)?;
        let equal = brep == fresh_brep && metadata == fresh_metadata;
        if key != name {
            if !(equal && saved && unchanged) {
                return Err(format!("prior {key} mismatch").into());
            }
            continue;
        }
        let m = Occt.measure(b)?;
        let mut lineage = b.ports()?;
        for p in lineage.values_mut() {
            p.witness.clear();
        }
        return Ok(
            json!({"status":"publish","finishes":observed,"final_mm3":m.volume,
            "valid":m.valid&&m.solids==1&&fresh.validate()?,"faces":m.faces,"edges":m.edges,
            "source_unchanged":unchanged,"incremental_equal":equal,"saved":saved,
            "lineage_sha256":sha(serde_json::to_vec(&lineage)?),
            "brep_sha256":brep,"metadata_sha256":metadata,
            "full_sha256":fresh_brep,"full_metadata_sha256":fresh_metadata}),
        );
    }
    Err("empty edit sequence".into())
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
            group
                .cases
                .iter()
                .skip(lane)
                .step_by(width)
                .map(|(name, case)| {
                    observe(&group, name, case)
                        .map(|row| (name.clone(), row))
                        .map_err(|e| format!("{name}: {e:?}"))
                })
                .collect::<std::result::Result<Vec<_>, _>>()
        })?;
        let mut records = BTreeMap::new();
        for reply in replies {
            records.extend(reply?);
        }
        runs.push(json!({"workers":pool.workers(),"records":records,"worker_allocator":WorkerContext::stats().is_some()}));
    }
    serde_json::to_writer(io::stdout().lock(), &runs)?;
    Ok(())
}
