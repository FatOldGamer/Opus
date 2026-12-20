#![forbid(unsafe_code)]
//! Observe the persisted part and actual worker results. No expected geometry is read here.
use opus_core::publication::{Outcome, Workspace};
use opus_features::{History, Part, build};
use opus_kernel::{
    Body, Kernel, KernelError, NamedPorts, Occt, Primitive, RefId, Role, Status, WorkerContext,
};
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
    bodies: BTreeMap<String, Value>,
    command: String,
    cases: BTreeMap<String, Case>,
}
#[derive(Deserialize)]
struct Case {
    body: String,
    support: String,
    centres_mm: Vec<Value>,
    diameter_mm: f64,
    end: Value,
}

fn source(spec: &Value) -> Result<Value> {
    let ids = ["A", "B", "C", "D"];
    let h = &spec["height_mm"];
    let (xy, features) = match spec["operation"].as_str() {
        Some("extrude") => (
            ids.map(|id| spec["profile"][id].clone()),
            json!([{"id":"block","kind":"extrude","values":[["height",h]]}]),
        ),
        Some("revolve") if spec["axis"] == "Z" => {
            // The profile is drawn in XY. Revolve around Y, then exchange Y and Z
            // by the registered reflection, preserving the real swept-face origin.
            let r = &spec["radius_mm"];
            (
                [json!([0, 0]), json!([r, 0]), json!([r, h]), json!([0, h])],
                json!([{"id":"shaft","kind":"revolve","values":[["angle_degrees",360]]},
                   {"id":"axis-z","kind":"opus.mirror-body","operation_version":1,
                    "values":[["x",0],["y",0],["z",0],["nx",0],["ny",1],["nz",-1],["keep",0]]}]),
            )
        }
        _ => return Err("unknown input body".into()),
    };
    let points = ids
        .into_iter()
        .zip(xy)
        .map(|(id, p)| json!({"id":id,"x":p[0],"y":p[1]}))
        .collect::<Vec<_>>();
    let fixed = ids.map(|id| json!({"kind":"fix","refs":[id],"value":null}));
    Ok(
        json!({"title":"Boring","profile":ids,"parameters":[],"features":features,
        "sketch":{"points":points,"lines":[],"circles":[],"constraints":fixed}}),
    )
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

fn command(id: &str, case: &Case, support: &RefId) -> Result<Value> {
    let (depth, through) = match case.end["kind"].as_str() {
        Some("blind") => (case.end["depth_mm"].clone(), 0),
        Some("through") => (json!(0), 1),
        _ => return Err("unknown end condition".into()),
    };
    Ok(
        json!({"id":id,"kind":"opus.face-hole","operation_version":1,
        "support":support,"centres":case.centres_mm,
        "values":[["diameter",case.diameter_mm],["depth",depth],["through",through]]}),
    )
}

fn capture(body: &Body, name: &str) -> Result<RefId> {
    let selection = match name {
        "mantle" => RefId::derived("axis-z", "swept:B→C"),
        "front" | "removed" => RefId::from("swept:A→B"),
        "right" => RefId::from("swept:B→C"),
        "back" => RefId::from("swept:C→D"),
        "left" => RefId::from("swept:D→A"),
        "top" | "bottom" => RefId::from(name),
        _ => return Err("unknown selection".into()),
    };
    Ok(body.pin(&selection)?)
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
fn face(ports: &NamedPorts, pin: &RefId) -> Result<Value> {
    let binding = pin.resolve(ports);
    let [[kind, area, x, y, z]] = binding.witness.as_slice() else {
        return Err("missing or split bore face".into());
    };
    let [p] = ports[pin.name()].provenance.as_slice() else {
        return Err("non-unique origin".into());
    };
    let [centre] = p.entities.as_slice() else {
        return Err("missing centre identity".into());
    };
    let role = match p.role {
        Role::BoreWall => "wall",
        Role::BoreFloor => "floor",
        _ => return Err("wrong role".into()),
    };
    Ok(
        json!({"identity":[p.feature,centre,role],"area_mm2":area,"centre_mm":[x,y,z],
        "ref_id":serde_json::to_string(pin)?,
        "resolved":binding.status==Status::Resolved && p.operation==Primitive::FaceHole && *kind==4.}),
    )
}

fn pin_all(b: &Body) -> Result<BTreeMap<String, RefId>> {
    let ports = b.ports()?;
    ports
        .iter()
        .filter(|(_, p)| {
            p.provenance
                .iter()
                .any(|v| v.operation == Primitive::FaceHole)
        })
        .map(|(name, _)| {
            Ok((
                name.clone(),
                RefId::from(name.as_str())
                    .pin(&ports)
                    .map_err(KernelError::Reference)?,
            ))
        })
        .collect()
}

fn holes(b: &Body, id: &str, case: &Case, pins: &BTreeMap<String, RefId>) -> Result<Value> {
    let ports = b.ports()?;
    let data = b.bores()?;
    if data.len() != case.centres_mm.len() || &pin_all(b)? != pins {
        return Err("bore history changed".into());
    }
    let mut holes = BTreeMap::new();
    let mut seen = 0;
    for (centre, m) in data {
        let key = centre.as_str();
        let wall = pins
            .get(RefId::bore_wall(id, key).name())
            .ok_or("no wall pin")?;
        let floor = pins
            .get(RefId::bore_floor(id, key).name())
            .map(|r| face(&ports, r))
            .transpose()?;
        seen += 1 + usize::from(floor.is_some());
        if holes
            .insert(
                centre,
                json!({"entry_mm":m.entry,"end_mm":m.end,"inward":m.axis,
            "removed_mm3":m.removed,"wall":face(&ports,wall)?,"floor":floor}),
            )
            .is_some()
        {
            return Err("duplicate centre".into());
        }
    }
    if seen != pins.len() {
        return Err("unexpected bore pins".into());
    }
    Ok(serde_json::to_value(holes)?)
}

fn refusal(error: Box<dyn Error>) -> Result<String> {
    match error.downcast_ref::<KernelError>() {
        Some(KernelError::Refused(r)) => Ok(r.code.to_string()),
        Some(KernelError::Reference(status)) => Ok(format!("{status:?}")),
        Some(KernelError::InvalidDimensions) => Ok("InvalidDimensions".into()),
        _ => Err(error),
    }
}

fn observe(batch: &Batch, name: &str, case: &Case) -> Result<Value> {
    let doc = source(&batch.bodies[&case.body])?;
    let stock = solve(&doc, None)?;
    let support = capture(result(&stock)?, &case.support)?;
    let snapshot = fingerprints(result(&stock)?)?;
    let w = Workspace::new(doc.clone(), stock);
    let initial = w.current();
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("part.opus");
    let mut original = None;
    // Keep the initial pins across the actual edit sequence, including the
    // old ID of b when it becomes the first centre and later moves.
    let prefix: &[&str] = match name {
        "two-front-reordered" => &["two-front"],
        "two-front-moved" => &["two-front", "two-front-reordered"],
        _ => &[],
    };
    for key in prefix.iter().copied().chain(std::iter::once(name)) {
        let edit = &batch.cases[key];
        let mut next = doc.clone();
        if edit.support == "removed" {
            // The replacement has identical geometry. A fresh lookup by side
            // would silently accept it; only the previously pinned origin counts.
            next["features"][0]["id"] = json!("replacement");
        }
        next["features"]
            .as_array_mut()
            .ok_or("features")?
            .push(command(&batch.command, edit, &support)?);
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
                return Ok(json!({"status":"reject","holes":{},"code":refusal(e)?,
                "previous_revision_unchanged":Arc::ptr_eq(&last,&current),
                "source_unchanged":unchanged}));
            }
            _ => return Err("unexpected edit outcome".into()),
        }
        let b = result(&current.value)?;
        let pins = match &original {
            None => original.insert(pin_all(b)?),
            Some(stored) => stored,
        };
        let observed = holes(b, &batch.command, edit, pins)?;
        let mut saved_doc = current.parameters.clone();
        saved_doc["pinned"] = serde_json::to_value(pins.values().collect::<Vec<_>>())?;
        opus_storage::save(&path, &serde_json::from_value(saved_doc.clone())?)?;
        let loaded = serde_json::to_value(opus_storage::load(&path)?)?;
        let saved_pins: Vec<RefId> = serde_json::from_value(loaded["pinned"].clone())?;
        let from_disk = saved_pins
            .into_iter()
            .map(|p| (p.name().to_owned(), p))
            .collect();
        let full = solve(&loaded, None)?;
        let fresh = result(&full)?;
        let saved = loaded == saved_doc
            && pins == &from_disk
            && holes(fresh, &batch.command, edit, &from_disk)? == observed;
        let (brep, metadata) = fingerprints(b)?;
        let (fresh_brep, fresh_metadata) = fingerprints(fresh)?;
        let equal = brep == fresh_brep && metadata == fresh_metadata;
        if key != name {
            if !(equal && saved && unchanged) {
                return Err(format!(
                    "{key}: source={unchanged}, disk={saved}, pins={}, doc={}, shape={}, ports={}",
                    pins == &from_disk,
                    loaded == saved_doc,
                    brep == fresh_brep,
                    metadata == fresh_metadata
                )
                .into());
            }
            continue;
        }
        let m = Occt.measure(b)?;
        let mut lineage = b.ports()?;
        for p in lineage.values_mut() {
            p.witness.clear();
        }
        return Ok(
            json!({"status":"publish","holes":observed,"final_mm3":m.volume,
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
