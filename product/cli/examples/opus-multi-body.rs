#![forbid(unsafe_code)]
//! Observe the product's body collection and replay the persisted command.
//! The observer never receives the expected geometry or decision.
use opus_core::publication::{Outcome, Workspace};
use opus_features::bodies::{BodySet, Combine, Mode, TargetPiece};
use opus_kernel::{Body, Kernel, Occt, RefId, WorkerContext};
use opus_scheduler::Pool;
use serde::{Deserialize, Serialize};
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

#[derive(Serialize, Deserialize, PartialEq)]
struct Block {
    id: String,
    #[serde(rename = "box")]
    bounds: [f64; 6],
}

#[derive(Deserialize)]
struct Choice {
    target: String,
    id: String,
    face: String,
}

#[derive(Deserialize)]
struct Case {
    id: String,
    bodies: Vec<Block>,
    targets: Vec<String>,
    tools: Vec<String>,
    mode: Mode,
    keep_tools: bool,
    split: Vec<Choice>,
    previous: Option<String>,
}

fn prism(block: &Block) -> Result<Arc<Body>> {
    let [x, y, z, end_x, end_y, end_z] = block.bounds;
    let (a, b) = (end_x - x, end_y - y);
    let mut body = Occt::prism(
        &[[0., 0.], [a, 0.], [a, b], [0., b]],
        &["A", "B", "C", "D"].map(String::from),
        end_z - z,
        &[x, y, z, 1., 0., 0., 0., 1., 0.],
    )?;
    body.identify_source(&block.id);
    Ok(Arc::new(body))
}

fn find<'a>(set: &'a BodySet, id: &str) -> Option<&'a Arc<Body>> {
    set.iter().find(|(k, _)| k.as_str() == id).map(|(_, b)| b)
}

// An edited source is rebuilt, all others keep their original identity.
// A cold replay explicitly bypasses this cache.
fn inputs(blocks: &[Block], prior: Option<(&[Block], &BodySet)>) -> Result<BodySet> {
    let mut map = BTreeMap::new();
    for block in blocks {
        let body = match prior {
            Some((old, set)) if old.contains(block) => {
                Arc::clone(find(set, &block.id).ok_or("lost input")?)
            }
            _ => prism(block)?,
        };
        if map.insert(block.id.clone(), body).is_some() {
            return Err("duplicate input".into());
        }
    }
    Ok(BodySet::new(map)?)
}

fn command(case: &Case, sources: &BodySet, previous: Option<&Combine>) -> Result<Combine> {
    let mut split = Vec::new();
    for pick in &case.split {
        let side = match pick.face.as_str() {
            "left" => "swept:D→A",
            "right" => "swept:B→C",
            _ => return Err("unknown face".into()),
        };
        // Reuse a saved pin across edits and permutations. Only a new
        // explicit choice captures provenance again on the input prism.
        let old = previous.and_then(|c| {
            c.split
                .iter()
                .find(|p| p.target == pick.target && p.id == pick.id && p.face.name() == side)
        });
        let face = match old {
            Some(p) => p.face.clone(),
            None => find(sources, &pick.target)
                .ok_or("unknown pin target")?
                .pin(&RefId::from(side))?,
        };
        split.push(TargetPiece {
            target: pick.target.clone(),
            id: pick.id.clone(),
            face,
        });
    }
    Ok(Combine {
        id: "combine".into(),
        targets: case.targets.clone(),
        tools: case.tools.clone(),
        mode: case.mode,
        keep_tools: case.keep_tools,
        split,
    })
}

fn document(blocks: &[Block], op: Option<&Combine>) -> Value {
    let features: Vec<_> = op.into_iter().map(|command| {
        json!({"kind":"opus.combine","operation_version":1,"id":command.id,"command":command})
    }).collect();
    json!({"title":"Bodies","parameters":[],"profile":[],"bodies":blocks,
        "sketch":{"points":[],"lines":[],"circles":[],"constraints":[]},"features":features})
}

fn sha(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}

fn snapshot(set: &BodySet) -> Result<BTreeMap<String, (String, String)>> {
    set.iter()
        .map(|(id, body)| {
            Ok((
                id.clone(),
                (
                    sha(Occt.serialize(body)?),
                    sha(serde_json::to_vec(&body.ports()?)?),
                ),
            ))
        })
        .collect()
}

fn compare(actual: &BodySet, cold: &BodySet) -> Result<(Value, bool)> {
    let now = snapshot(actual)?;
    let full = snapshot(cold)?;
    let mut equal = now == full;
    let mut bodies = BTreeMap::new();
    for (id, body) in actual.iter() {
        let origin = actual.origin(id).ok_or("missing origin")?;
        equal &= cold.origin(id) == Some(origin);
        let fresh = find(cold, id).ok_or("missing body after reopening")?;
        let (brep, metadata) = &now[id];
        let (full_brep, full_metadata) = &full[id];
        let m = Occt.measure(body)?;
        let bounds = body.mass_bounds()?;
        let mut lineage = body.ports()?;
        for port in lineage.values_mut() {
            port.witness.clear();
        }
        bodies.insert(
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
    Ok((serde_json::to_value(bodies)?, equal))
}

fn observe(batch: &Batch, name: &str, case: &Case) -> Result<Value> {
    let mut sequence = vec![case];
    while let Some(previous) = sequence.last().and_then(|c| c.previous.as_ref()) {
        if sequence.len() >= batch.cases.len() {
            return Err("cycle in edit chain".into());
        }
        sequence.push(batch.cases.get(previous).ok_or("missing predecessor")?);
    }
    let mut old = sequence.last().ok_or("empty edit chain")?.bodies.as_slice();
    let mut source = inputs(old, None)?;
    let workspace = Workspace::new(document(old, None), source.clone());
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("bodies.opus");
    let mut previous = None;
    for edit in sequence.into_iter().rev() {
        source = inputs(&edit.bodies, Some((old, &source)))?;
        old = &edit.bodies;
        let op = command(edit, &source, previous.as_ref())?;
        let last = workspace.current();
        let before = snapshot(&last.value)?;
        let original = snapshot(&source)?;
        let request = workspace.begin(document(old, Some(&op)));
        let outcome =
            workspace.finish(request.evaluate(|_, prior, _| {
                source.evaluate(&op, previous.as_ref().map(|_| &prior.value))
            }));
        let current = workspace.current();
        let unchanged = before == snapshot(&last.value)? && original == snapshot(&source)?;
        match outcome {
            Outcome::Committed => {}
            Outcome::Rejected(error) if edit.id == name => {
                let fresh = inputs(old, None)?;
                let Err(again) = fresh.evaluate(&op, None) else {
                    return Err("full evaluation did not reject".into());
                };
                if error.code() != again.code() {
                    return Err("refusal changed on full rebuild".into());
                }
                return Ok(json!({
                    "status":"reject","bodies":{},"code":error.code(),
                    "source_unchanged":unchanged,
                    "previous_revision_unchanged":Arc::ptr_eq(&last, &current)
                }));
            }
            _ => return Err("unexpected edit outcome".into()),
        }

        let retained = source.iter().all(|(id, body)| {
            op.targets.contains(id)
                || (!op.keep_tools && op.tools.contains(id))
                || find(&current.value, id).is_some_and(|b| Arc::ptr_eq(b, body))
        });
        opus_storage::save(&path, &serde_json::from_value(current.parameters.clone())?)?;
        let loaded = serde_json::to_value(opus_storage::load(&path)?)?;
        let saved = loaded == current.parameters;
        let blocks: Vec<Block> = serde_json::from_value(loaded["bodies"].clone())?;
        let restored: Combine = serde_json::from_value(loaded["features"][0]["command"].clone())?;
        let cold = inputs(&blocks, None)?.evaluate(&restored, None)?;
        let (bodies, equal) = compare(&current.value, &cold)?;
        if edit.id == name {
            return Ok(json!({
                "status":"publish","source_unchanged":unchanged && retained,
                "saved":saved,"incremental_equal":equal,"bodies":bodies
            }));
        }
        if !(unchanged && retained && saved && equal) {
            return Err(format!("prior {} changed", edit.id).into());
        }
        previous = Some(restored);
    }
    Err("missing requested edit".into())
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
