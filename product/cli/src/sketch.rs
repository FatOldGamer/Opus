use opus_sketch::solver::{Failure, Geometry, Session};
use serde::Deserialize;
use serde_json::{Value, json};
use std::error::Error;
#[derive(Deserialize)]
struct Pointer {
    point: String,
    target_mm: [f64; 2],
    tolerance_mm: f64,
}
#[derive(Deserialize)]
struct Request {
    #[serde(flatten)]
    geometry: Geometry,
    edit: Option<(String, Value)>,
    pointer: Option<Pointer>,
    measure_distance: Option<[String; 2]>,
}

fn observed(req: Request) -> Result<Value, Failure> {
    let mut session = Session::new(req.geometry)?;
    let mut answer = session.solve()?;
    let initial = answer.executed_islands.clone();
    if let Some((id, v)) = req.edit {
        session.edit(&id, v)?;
        answer = session.solve()?;
    }
    if let Some(p) = req.pointer {
        let a = session.drag(&p.point, p.target_mm)?;
        return Ok(
            json!({"point":a.positions_mm[&p.point],"anchor_ok":a.max_residual<=p.tolerance_mm,"residual":a.max_residual}),
        );
    }
    let distance = if let Some([a, b]) = req.measure_distance {
        let point = |k: &String| {
            answer.positions_mm.get(k).ok_or_else(|| Failure {
                code: "unknown_point",
                ids: vec![k.clone()],
            })
        };
        let (p, q) = (point(&a)?, point(&b)?);
        Some((p[0] - q[0]).hypot(p[1] - q[1]))
    } else {
        None
    };
    let count = answer.executed_islands.len();
    let mut out = json!(answer);
    out["initial_islands"] = json!(initial);
    out["recomputed_islands"] = json!(count);
    out["publish"] = json!(true);
    out["status"] = json!("satisfied");
    if let Some(d) = distance {
        out["distance_mm"] = json!(d)
    }
    Ok(out)
}
pub fn run(input: Value) -> Result<Value, Box<dyn Error>> {
    Ok(match observed(serde_json::from_value(input)?) {
        Ok(v) => v,
        Err(f) => {
            json!({"status":f.code,"diagnostic_ids":f.ids,"conflict_ids":if f.code=="inconsistent"{&f.ids[..]}else{&[]}, "publish":false})
        }
    })
}
