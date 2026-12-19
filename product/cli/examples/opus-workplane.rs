#![forbid(unsafe_code)]
//! Observe the document, its placement and an independent probe body. The
//! analytical geometry and the expected decisions live in the contract.
use opus_core::{Expression, evaluate};
use opus_features::placement::{PlacementError, Support};
use opus_features::{History, Part, build};
use opus_kernel::{Body, Kernel, NamedPorts, Occt, RefId, Status, WorkerContext};
use opus_scheduler::Pool;
use opus_sketch::Sketch;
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
    cases: BTreeMap<String, Case>,
}

#[derive(Deserialize)]
struct Case {
    source: Source,
    parameters: Vec<(String, Expression)>,
    plane: Plane,
    profile: Probe,
    edits: Vec<Edit>,
}

#[derive(Deserialize)]
struct Source {
    id: String,
    size_mm: [f64; 3],
}

#[derive(Deserialize)]
struct Plane {
    id: String,
    kind: String,
    version: u32,
    face: String,
    datum_mm: [f64; 3],
    x_direction: [f64; 3],
    distance: Expression,
    reverse: bool,
}

#[derive(Deserialize)]
struct Probe {
    entities: Vec<String>,
    points_mm: Vec<[f64; 2]>,
    height_mm: f64,
}

#[derive(Deserialize)]
#[serde(untagged, deny_unknown_fields)]
enum Edit {
    Resize {
        size_mm: [f64; 3],
    },
    Parameter {
        #[serde(rename = "D")]
        value: Expression,
    },
    Remove {
        remove: bool,
    },
    Replace {
        id: String,
    },
}

fn stock(doc: &Value) -> Result<Option<History>> {
    if doc["features"].as_array().ok_or("features")?.is_empty() {
        return Ok(None);
    }
    let part: Part = serde_json::from_value(doc.clone())?;
    Ok(Some(build(&Occt, part.fresh_steps()?, None)?))
}

fn block_sketch([x, y, _]: [f64; 3]) -> Value {
    let ids = ["A", "B", "C", "D"];
    let points = ids
        .into_iter()
        .zip([[0., 0.], [x, 0.], [x, y], [0., y]])
        .map(|(id, [x, y])| json!({"id":id,"x":x,"y":y}))
        .collect::<Vec<_>>();
    let fixed = ids.map(|id| json!({"kind":"fix","refs":[id],"value":null}));
    json!({"points":points,"lines":[],"circles":[],"constraints":fixed})
}

fn document(case: &Case) -> Result<Value> {
    // Capture once, before the first edit. Subsequent versions only have the
    // persisted pin. Never select by the current face name after a replacement.
    let p = &case.plane;
    let mut doc = json!({
        "title":"Werkvlak","parameters":case.parameters,
        "sketch":block_sketch(case.source.size_mm),"profile":["A","B","C","D"],
        "features":[{"id":case.source.id,"kind":"extrude","values":[["height",case.source.size_mm[2]]]}]
    });
    let source = stock(&doc)?.ok_or("missing initial stock")?;
    let base = source.output().ok_or("missing initial shape")?;
    let pin = base.pin(&RefId::from(p.face.as_str()))?;
    let support: Support = serde_json::from_value(json!({
        "kind":"registered","name":p.kind,"version":p.version,"id":p.id,
        "reference":pin,"datum_mm":p.datum_mm,"x_direction":p.x_direction,
        "distance":p.distance,"reverse":p.reverse
    }))?;
    let profile = &case.profile;
    if profile.points_mm.len() != profile.entities.len() {
        return Err("unmatched sketch point and identity".into());
    }
    let mut points = Vec::new();
    let mut constraints = Vec::new();
    for (id, [x, y]) in profile.entities.iter().zip(&profile.points_mm) {
        points.push(json!({"id":id,"x":x,"y":y}));
        constraints.push(json!({"kind":"fix","refs":[id],"value":null}));
    }
    doc["pinned"] = json!([pin]);
    doc["placed"] = json!({
        "id":"probe","support":support,"height_mm":profile.height_mm,
        "sketch":{"points":points,"lines":[],"circles":[],"constraints":constraints},
        "profile":profile.entities
    });
    Ok(doc)
}

fn apply_edit(doc: &mut Value, edit: &Edit) -> Result<()> {
    match edit {
        Edit::Resize { size_mm } => {
            doc["sketch"] = block_sketch(*size_mm);
            doc["features"][0]["values"][0][1] = json!(size_mm[2]);
        }
        Edit::Remove { remove: true } => doc["features"] = json!([]),
        Edit::Remove { remove: false } => return Err("unsupported restoration".into()),
        Edit::Replace { id } => doc["features"][0]["id"] = json!(id),
        Edit::Parameter { value } => {
            let pair = doc["parameters"]
                .as_array_mut()
                .ok_or("parameter table")?
                .iter_mut()
                .find(|pair| pair[0] == "D")
                .ok_or("missing parameter")?;
            pair[1] = json!(value);
        }
    }
    Ok(())
}

fn refusal(error: PlacementError) -> Result<&'static str> {
    match error {
        PlacementError::Reference(Status::Missing) => Ok("Missing"),
        PlacementError::Reference(Status::ProvenanceChanged) => Ok("ProvenanceChanged"),
        PlacementError::InvalidFrame => Ok("InvalidFrame"),
        PlacementError::Parameter(e) if e.code == "parameter.dimension" => Ok("InvalidDimension"),
        other => Err(other.into()),
    }
}

fn evidence(parent: Option<&Body>) -> Result<Option<(Vec<u8>, NamedPorts)>> {
    parent
        .map(|body| Ok((Occt.serialize(body)?, body.ports()?)))
        .transpose()
}

fn observe(doc: &Value) -> Result<Value> {
    let source = stock(doc)?;
    let parent = source.as_ref().and_then(|h| h.output()).map(|s| &s.body);
    let before = evidence(parent)?;
    let parameters: Vec<(String, Expression)> = serde_json::from_value(doc["parameters"].clone())?;
    let values = evaluate(&parameters)?;
    let placed = &doc["placed"];
    if placed["support"]["reference"] != doc["pinned"][0] {
        return Err("the support lost its saved identity".into());
    }
    let support: Support = serde_json::from_value(placed["support"].clone())?;
    let sketch: Sketch = serde_json::from_value(placed["sketch"].clone())?;
    let ids: Vec<String> = serde_json::from_value(placed["profile"].clone())?;
    let frame = support.frame_with_values(parent, &values);
    let solved = support.solve(parent, &sketch, &ids, &values);
    let (frame, profile) = match (frame, solved) {
        (Ok(frame), Ok(profile)) => (frame, profile),
        (Err(a), Err(b)) => {
            let status = refusal(a)?;
            if status != refusal(b)? || evidence(parent)? != before {
                return Err("inconsistent refusal or modified support".into());
            }
            return Ok(json!({"status":status}));
        }
        _ => return Err("frame and dependent sketch disagree".into()),
    };
    let stock = Occt.measure(parent.ok_or("successful placement on an absent body")?)?;
    let origin = frame.world([0., 0.]);
    let axis = |uv| {
        let tip = frame.world(uv);
        std::array::from_fn::<_, 3, _>(|i| tip[i] - origin[i])
    };
    let mut world = Vec::new();
    let mut local = Vec::new();
    for (i, (name, point)) in profile.vertices().enumerate() {
        if ids.get(i).map(String::as_str) != Some(name) {
            return Err("changed sketch identity".into());
        }
        world.push(point);
        local.push(frame.project(point));
    }
    let id = placed["id"].as_str().ok_or("probe id")?;
    let h = placed["height_mm"].as_f64().ok_or("probe height")?;
    let probe = profile.extrude(id, h)?;
    let measure = Occt.measure(&probe)?;
    let ports = probe.ports()?;
    let cap = probe.pin(&RefId::from("top"))?.resolve(&ports);
    let [[_, _, x, y, z]] = cap.witness.as_slice() else {
        return Err("probe end face is not unique".into());
    };
    let shape = Sha256::digest(Occt.serialize(&probe)?);
    let metadata = Sha256::digest(serde_json::to_vec(&(Occt.identity(), id, &ids, &ports))?);
    Ok(json!({
        "status":"ok","origin_mm":origin,"normal":frame.normal(),
        "x_axis":axis([1.,0.]),"y_axis":axis([0.,1.]),
        "vertices_mm":world,"local_mm":local,"cap_mm":[x,y,z],
        "stock_mm3":stock.volume,"probe_mm3":measure.volume,
        "valid":stock.valid && measure.valid && cap.status==Status::Resolved,
        "source_unchanged":evidence(parent)?==before,
        "brep_sha256":format!("{shape:x}"),"metadata_sha256":format!("{metadata:x}")
    }))
}

fn series(case: &Case) -> Result<Vec<Value>> {
    let folder = tempfile::tempdir()?;
    let path = folder.path().join("plane.opus");
    let mut doc = document(case)?;
    let mut rows = Vec::new();
    let mut previous = None;
    for edit in std::iter::once(None).chain(case.edits.iter().map(Some)) {
        if let Some(edit) = edit {
            apply_edit(&mut doc, edit)?;
        }
        let mut row = observe(&doc)?;
        if row["status"] == "ok" {
            opus_storage::save(&path, &serde_json::from_value(doc.clone())?)?;
            let reopened = serde_json::to_value(opus_storage::load(&path)?)?;
            let saved = reopened == doc && observe(&reopened)? == row;
            row["saved"] = json!(saved);
            previous = Some(reopened.clone());
            doc = reopened;
        } else if let Some(prior) = previous.as_ref()
            && &serde_json::to_value(opus_storage::load(&path)?)? != prior
        {
            return Err("rejection changed the persisted document".into());
        }
        rows.push(row);
    }
    Ok(rows)
}

fn main() -> Result<()> {
    let batch: Batch = serde_json::from_reader(io::stdin().lock())?;
    let cases = Arc::new(batch.cases);
    let mut runs = Vec::new();
    for width in batch.widths {
        if width == 0 || opus_kernel::budget::Budget::new(width).limit() != width {
            return Err("unsupported pool width".into());
        }
        let group = Arc::clone(&cases);
        let pool = Pool::<()>::new(width)?;
        let replies = pool.run(width, move |lane, _| {
            group
                .iter()
                .skip(lane)
                .step_by(width)
                .map(|(name, case)| {
                    series(case)
                        .map(|rows| (name.clone(), rows))
                        .map_err(|e| format!("{name}: {e}"))
                })
                .collect::<std::result::Result<Vec<_>, _>>()
        })?;
        let mut records = BTreeMap::new();
        for reply in replies {
            records.extend(reply?);
        }
        runs.push(json!({
            "workers":pool.workers(),"records":records,
            "worker_allocator":WorkerContext::stats().is_some()
        }));
    }
    serde_json::to_writer(io::stdout().lock(), &runs)?;
    Ok(())
}
