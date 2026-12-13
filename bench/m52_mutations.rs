#![forbid(unsafe_code)]
//! Real OCCT bodies and product bindings. No expected status or geometric
//! oracle enters this executable. Each line is a separate mutation request.

use opus_kernel::{Body, Finish, Kernel, NamedPorts, Occt, Operation, RefId, WorkerContext};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::error::Error;
use std::io::{self, BufRead, Write};

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Step {
    Extrude {
        entities: Vec<String>,
        profile: Vec<[f64; 2]>,
        height: f64,
    },
    Revolve {
        entities: Vec<String>,
        profile: Vec<[f64; 2]>,
        degrees: f64,
    },
    Holes {
        centers: Vec<[f64; 2]>,
        diameter: f64,
    },
    Bisect {
        x: f64,
    },
    Fillet {
        reference: String,
        radius: f64,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    id: String,
    base: Step,
    edit: Vec<Step>,
    references: Vec<String>,
    injection: Option<[String; 2]>,
}

fn capture(name: &str, ports: &NamedPorts) -> Result<RefId> {
    RefId::capture(name, ports).ok_or_else(|| format!("unresolved source {name}").into())
}

fn apply(step: Step, parent: Option<&Body>, base: &NamedPorts) -> Result<Body> {
    let (parent, operation) = match step {
        Step::Extrude {
            entities,
            profile,
            height,
        } => (
            None,
            Operation::Extrude {
                entities,
                profile,
                height,
            },
        ),
        Step::Revolve {
            entities,
            profile,
            degrees,
        } => (
            None,
            Operation::Revolve {
                entities,
                profile,
                degrees,
            },
        ),
        Step::Holes { centers, diameter } => (
            parent,
            Operation::Holes {
                centers,
                diameter,
                depth: None,
            },
        ),
        Step::Bisect { x } => (parent, Operation::Bisect { x }),
        // The second fillet consumes the ID as captured *before* the first.
        Step::Fillet { reference, radius } => (
            parent,
            Operation::Finish {
                edge: capture(&reference, base)?,
                size: radius,
                kind: Finish::Fillet,
            },
        ),
    };
    Ok(Occt.apply(parent, &operation)?)
}

fn inspect(refs: &BTreeMap<String, RefId>, ports: &NamedPorts, body: &Body) -> Result<Value> {
    let mut observations = json!({});
    for (name, id) in refs {
        let binding = id.resolve(ports);
        let physical = binding
            .indices
            .iter()
            .map(|&index| body.witness(index))
            .collect::<std::result::Result<Vec<_>, _>>()?;
        observations[name.as_str()] = json!({
            "physical": physical,
            "status": format!("{:?}", binding.status),
            "indices": binding.indices,
            "witness": binding.witness,
        });
    }
    Ok(observations)
}

fn evaluate(req: Request) -> Result<Value> {
    let stock = apply(req.base, None, &NamedPorts::default())?;
    let initial = stock.ports()?;
    let mut ids = BTreeMap::new();
    for name in req.references {
        ids.insert(name.clone(), capture(&name, &initial)?);
    }
    let mut next = None;
    for op in req.edit {
        next = Some(apply(op, Some(next.as_ref().unwrap_or(&stock)), &initial)?);
    }
    let changed = next.ok_or("empty edit")?;
    let measure = Occt.measure(&changed)?;
    let mut ports = changed.ports()?;
    let result = inspect(&ids, &ports, &changed)?;
    // Swap only the physical index, keeping the cached witness, history and
    // provenance. A check based solely on the cached evidence must miss it.
    let injected = if let Some([source, target]) = req.injection {
        let from = ports.get(&source).ok_or("injection source")?.clone();
        let to = ports.get_mut(&target).ok_or("injection target")?;
        to.indices = from.indices;
        Some(inspect(&ids, &ports, &changed)?)
    } else {
        None
    };
    Ok(json!({
        "id": req.id,
        "before": inspect(&ids, &initial, &stock)?,
        "after": result,
        "injected": injected,
        "valid": measure.valid,
        "volume": measure.volume,
        "solids": measure.solids,
        "stock_unchanged": initial==stock.ports()?,
        "worker_allocator": WorkerContext::stats().is_some(),
    }))
}

fn main() -> Result<()> {
    let _worker = WorkerContext::enter()?;
    let mut output = io::stdout().lock();
    for line in io::stdin().lock().lines() {
        let req: Request = serde_json::from_str(&line?)?;
        let id = req.id.clone();
        let observation = evaluate(req).unwrap_or_else(|e| json!({"id":id, "error":e.to_string()}));
        serde_json::to_writer(&mut output, &observation)?;
        writeln!(output)?;
    }
    Ok(())
}
