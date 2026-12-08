use opus_core::publication::{Outcome, Workspace};
use opus_features::{Steps, build_checked};
use opus_kernel::{Edge, Finish, Kernel, Occt, Operation, with_cancel};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::sync::atomic::{AtomicBool, Ordering};
type Result<T> = std::result::Result<T, Box<dyn Error>>;
type Parameters = BTreeMap<String, Value>;

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Feature {
    RectangularExtrusion {
        origin: [f64; 3],
        width_parameter: String,
        depth_mm: f64,
        height_mm: f64,
    },
    ThroughHole {
        x_parameter: String,
        y_mm: f64,
        radius_mm: f64,
    },
    EdgeFillet {
        edge: String,
        radius_parameter: String,
    },
    Bisect {
        plane: String,
        enabled_parameter: String,
    },
}
#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum Action {
    Apply,
    Cancel,
    Supersede,
}
#[derive(Deserialize)]
struct Edit {
    action: Action,
    parameters: Parameters,
}
#[derive(Deserialize)]
struct Case {
    parameters: Parameters,
    features: Vec<Feature>,
    tracked_references: Vec<String>,
    requests: Vec<Edit>,
}
struct Published {
    brep: Vec<u8>,
}
impl Case {
    fn candidate(&self, p: &Parameters, token: &AtomicBool) -> Result<Published> {
        let number = |key: &str| {
            p.get(key)
                .and_then(Value::as_f64)
                .ok_or("parameter.invalid")
        };
        let mut steps = Steps::new();
        let mut mid_x = None;
        for (i, f) in self.features.iter().enumerate() {
            let op = match f {
                Feature::RectangularExtrusion {
                    origin: [x, y, z],
                    width_parameter,
                    depth_mm,
                    height_mm,
                } => {
                    if *z != 0. {
                        return Err("feature.unsupported_plane".into());
                    }
                    let width = number(width_parameter)?;
                    mid_x = Some(x + width / 2.);
                    Operation::Extrude {
                        profile: vec![
                            [*x, *y],
                            [x + width, *y],
                            [x + width, y + depth_mm],
                            [*x, y + depth_mm],
                        ],
                        height: *height_mm,
                        entities: vec![],
                    }
                }
                Feature::ThroughHole {
                    x_parameter,
                    y_mm,
                    radius_mm,
                } => Operation::Holes {
                    centers: vec![[number(x_parameter)?, *y_mm]],
                    diameter: 2. * radius_mm,
                    depth: None,
                },
                Feature::EdgeFillet {
                    edge,
                    radius_parameter,
                } => Operation::Finish {
                    edge: match edge.as_str() {
                        "rear_top" => Edge::RearTop,
                        "front_bottom" => Edge::FrontBottom,
                        _ => return Err("feature.edge".into()),
                    },
                    kind: Finish::Fillet,
                    size: number(radius_parameter)?,
                },
                Feature::Bisect {
                    plane,
                    enabled_parameter,
                } => {
                    if !p
                        .get(enabled_parameter)
                        .and_then(Value::as_bool)
                        .ok_or("parameter.invalid")?
                    {
                        continue;
                    }
                    if plane != "mid_x" {
                        return Err("feature.plane".into());
                    }
                    Operation::Bisect {
                        x: mid_x.ok_or("feature.no_stock")?,
                    }
                }
            };
            steps.push((i.to_string(), op));
        }
        let checkpoint = || {
            if token.load(Ordering::Acquire) {
                Err("cancelled".into())
            } else {
                Ok(())
            }
        };
        let candidate = with_cancel(token, || build_checked(&Occt, steps, None, checkpoint))?;
        let body = candidate.output().ok_or("feature.empty")?;
        let m = Occt.measure(body)?;
        if !m.valid || m.solids == 0 {
            return Err("geometry_error".into());
        }
        let ports = body.ports()?;
        for name in &self.tracked_references {
            let key = match name.as_str() {
                "top_face" => "face",
                "front_bottom_edge" => "front_bottom",
                other => other,
            };
            match ports.get(key).map(|p| p.indices.len()) {
                Some(1) => (),
                Some(n) if n > 1 => return Err("ambiguous".into()),
                _ => return Err("unresolved".into()),
            }
        }
        checkpoint()?;
        Ok(Published {
            brep: Occt.serialize(body)?,
        })
    }
}
pub fn run(case: Value) -> Result<Value> {
    let c: Case = serde_json::from_value(case)?;
    let initial = c.candidate(&c.parameters, &AtomicBool::new(false))?;
    let w = Workspace::new(c.parameters.clone(), initial);
    let mut outcomes = vec![];
    let mut revisions = vec![];
    let mut widths = vec![];
    let mut trace = vec![];
    let width_key = c
        .features
        .iter()
        .find_map(|f| {
            if let Feature::RectangularExtrusion {
                width_parameter, ..
            } = f
            {
                Some(width_parameter)
            } else {
                None
            }
        })
        .ok_or("feature.no_stock")?;
    for edit in &c.requests {
        let old = w.current();
        let r = w.begin(edit.parameters.clone());
        let token = r.cancellation();
        let mut computed = None;
        let done = r.evaluate(|p, _, cancel| {
            let value = c.candidate(p, cancel)?;
            computed = Some(format!("{:x}", Sha256::digest(&value.brep)));
            Ok::<_, Box<dyn Error>>(value)
        });
        match edit.action {
            Action::Apply => (),
            Action::Cancel => token.store(true, Ordering::Release),
            Action::Supersede => {
                w.begin(old.parameters.clone());
            }
        }
        let status = match w.finish(done) {
            Outcome::Committed => "committed",
            Outcome::Cancelled => "cancelled",
            Outcome::Superseded => "superseded",
            Outcome::Rejected(e) => match e.to_string().as_str() {
                "ambiguous" => "ambiguous",
                "unresolved" => "unresolved",
                _ => "geometry_error",
            },
        };
        let current = w.current();
        trace.push(json!({"candidate_sha256":computed,"published_sha256":format!("{:x}",Sha256::digest(&current.value.brep)),
            "same_snapshot":std::sync::Arc::ptr_eq(&old,&current)}));
        outcomes.push(status);
        revisions.push(current.revision);
        widths.push(current.parameters[width_key].clone());
    }
    Ok(json!({"outcomes":outcomes,"revisions":revisions,"widths":widths,"trace":trace}))
}
