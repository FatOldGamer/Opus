//! Observations across the file boundary. Expected statuses and geometric
//! witnesses stay in the language-independent corpus.
use opus_features::{Part, build, placement::Support};
use opus_kernel::{Kernel, Occt, RefId};
use opus_sketch::Sketch;
use serde::Deserialize;
use serde_json::{Value, json};
use std::error::Error;
use std::path::Path;

#[derive(Deserialize)]
struct Child {
    id: String,
    support: Support,
    sketch: Sketch,
    profile: Vec<String>,
    height_mm: f64,
}
#[derive(Deserialize)]
struct Attachments {
    pinned: Vec<RefId>,
    placed: Option<Child>,
}

pub fn inspect(path: &Path) -> Result<Value, Box<dyn Error>> {
    let model = serde_json::to_value(opus_storage::load(path)?)?;
    let Attachments { pinned, placed } = serde_json::from_value(model.clone())?;
    let part: Part = serde_json::from_value(model)?;
    let history = build(&Occt, part.fresh_steps()?, None)?;
    let base = history
        .order()
        .first()
        .and_then(|k| history.stage(k))
        .ok_or("c08.empty")?;
    let source = base.ports()?;
    let body = &history.output().ok_or("c08.empty")?.body;
    let m = Occt.measure(body)?;
    let ports = body.ports()?;
    let mut observation = json!({
        "source_status": pinned.iter().map(|id| id.resolve(&source).status).collect::<Vec<_>>(),
        "volume_mm3":m.volume,"valid":m.valid,
    });
    let mut status = vec![];
    let mut counts = vec![];
    let mut lengths = vec![];
    for id in &pinned {
        let binding = id.resolve(&ports);
        status.push(binding.status);
        counts.push(binding.indices.len());
        let mut edges = vec![];
        for member in binding.indices {
            let [kind, mass, ..] = body.witness(member)?;
            if kind == 6. {
                edges.push(mass);
            }
        }
        edges.sort_by(f64::total_cmp);
        lengths.push(edges)
    }
    observation["status"] = json!(status);
    observation["candidates"] = json!(counts);
    observation["edge_lengths_mm"] = json!(lengths);
    if let Some(child) = placed {
        let values = opus_core::evaluate(&part.parameters)?;
        let frame = child.support.frame_with_values(Some(body), &values)?;
        let profile = child
            .support
            .solve(Some(body), &child.sketch, &child.profile, &values)?;
        let pad = profile.extrude(&child.id, child.height_mm)?;
        let props = Occt.measure(&pad)?;
        let links = pad.ports()?;
        let cap = links.get("top").ok_or("c08.missing_cap")?;
        let [w] = cap.witness.as_slice() else {
            return Err("c08.cap_count".into());
        };
        let (ids, xyz): (Vec<_>, Vec<_>) = profile.vertices().unzip();
        observation["placed"] = json!({
            "vertices_mm":xyz,"ids":ids,"normal":frame.normal(),
            "top_center_mm":&w[2..],"volume_mm3":props.volume,"valid":props.valid
        });
    }
    Ok(observation)
}
