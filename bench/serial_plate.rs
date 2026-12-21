#![forbid(unsafe_code)]
//! One owner lane, independent real edits of the same immutable snapshot.
//! --verify is untimed. It checks every stage, including live, uncached shapes.
use opus_core::Expression;
use opus_features::{History, Part, build};
use opus_kernel::{
    Body, FullOcct, Kernel, KernelError, Measurement, Occt, Operation, WorkerContext,
};
use opus_scheduler::Pool;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::cell::Cell;
use std::error::Error;
use std::io::{self, BufRead, Write};
use std::sync::Arc;
use std::time::Instant;

type Result<T> = std::result::Result<T, Box<dyn Error>>;
struct Probe<K> {
    kernel: K,
    serializations: Cell<usize>,
    shortcuts: Cell<usize>,
    cuts: Cell<usize>,
}
impl<K> Probe<K> {
    fn new(kernel: K) -> Self {
        Self {
            kernel,
            serializations: Cell::new(0),
            shortcuts: Cell::new(0),
            cuts: Cell::new(0),
        }
    }
}
impl<K: Kernel<Body = Body>> Kernel for Probe<K> {
    type Body = Body;
    fn identity(&self) -> opus_kernel::KernelIdentity {
        self.kernel.identity()
    }
    fn try_distinct(&self, a: &Body, b: &Body) -> std::result::Result<bool, KernelError> {
        let different = self.kernel.try_distinct(a, b)?;
        self.shortcuts
            .set(self.shortcuts.get() + usize::from(different));
        Ok(different)
    }
    fn box_brep(&self, d: [f64; 3]) -> std::result::Result<Vec<u8>, KernelError> {
        self.kernel.box_brep(d)
    }
    fn apply(
        &self,
        parent: Option<&Body>,
        op: &Operation,
    ) -> std::result::Result<Body, KernelError> {
        let body = self.kernel.apply(parent, op)?;
        self.cuts
            .set(self.cuts.get() + usize::from(body.localized_cut()));
        Ok(body)
    }
    fn apply_plan(
        &self,
        parent: Option<&Body>,
        steps: &[(&str, &Operation, Option<&Body>)],
    ) -> std::result::Result<Option<Vec<Body>>, KernelError> {
        let result = self.kernel.apply_plan(parent, steps)?;
        if let Some(bodies) = &result {
            self.cuts
                .set(self.cuts.get() + bodies.iter().filter(|b| b.localized_cut()).count());
        }
        Ok(result)
    }
    fn measure(&self, body: &Body) -> std::result::Result<Measurement, KernelError> {
        self.kernel.measure(body)
    }
    fn serialize(&self, body: &Body) -> std::result::Result<Vec<u8>, KernelError> {
        self.serializations.set(self.serializations.get() + 1);
        self.kernel.serialize(body)
    }
}
fn digest(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}
fn edit(doc: &mut Part, name: &str) -> Result<()> {
    let (param, value) = match name {
        "cold" => return Ok(()),
        "early" => ("radius_eerste", "2 mm"),
        "late" => ("radius_laatste", "2 mm"),
        "height" => ("hoogte", "14 mm"),
        "width" => ("breedte", "1210 mm"),
        _ => return Err("unknown edit".into()),
    };
    doc.edit(param, Expression::Text(value.to_owned()))
}
fn prior(doc: &Value, k: &impl Kernel<Body = Body>) -> Result<History> {
    let base: Part = serde_json::from_value(doc.clone())?;
    let old = build(k, base.fresh_steps()?, None)?;
    // Give BOTH arms even the intermediate cached evidence, including the control.
    for id in old.order() {
        old.stage(id).unwrap().evidence(k)?;
    }
    Ok(old)
}
fn run(
    doc: &Value,
    case: &str,
    old: &mut Option<History>,
    kernel: impl Kernel<Body = Body>,
) -> Result<Value> {
    let mut model: Part = serde_json::from_value(doc.clone())?;
    let previous = if case == "cold" {
        None
    } else {
        if old.is_none() {
            *old = Some(prior(doc, &kernel)?);
        }
        old.as_ref()
    };
    let k = Probe::new(kernel);
    let start = Instant::now();
    edit(&mut model, case)?;
    let steps = if previous.is_none() {
        model.fresh_steps()?
    } else {
        model.steps()?
    };
    let stages = build(&k, steps, previous)?;
    let built = Instant::now();
    let at_gate = k.serializations.get();
    let output = stages.output().ok_or("missing output")?;
    let measure = k.measure(output)?;
    let measured = Instant::now();
    let e = output.evidence(&k)?;
    let brep = digest(&e.brep);
    let names = digest(&serde_json::to_vec(&(&e.encoding, &e.origin, &e.names))?);
    let ready = Instant::now();
    let ms = |a: Instant, b: Instant| (b - a).as_secs_f64() * 1000.;
    Ok(
        json!({"elapsed_ms":ms(start,ready),"build_ms":ms(start,built),"measure_ms":ms(built,measured),
        "evidence_ms":ms(measured,ready),"brep_sha256":brep,"metadata_sha256":names,
        "features":stages.recomputed.len(),"reused":stages.reused.len(),"bytes":e.brep.len(),
        "measure":measure,"decisions":stages.decisions.len(),"local_cuts":k.cuts.get(),
        "early_negative":k.shortcuts.get(),"gate_serializations":at_gate,"serializations":k.serializations.get()}),
    )
}

fn verify(doc: &Value) -> Result<Value> {
    let old = prior(doc, &Occt)?;
    let baseline = prior(doc, &FullOcct)?;
    let mut cases = Vec::new();
    for case in ["cold", "early", "late", "height", "width", "middle"] {
        let mut input = doc.clone();
        let part: Part = if case == "middle" {
            // Relocate a middle cut without changing volume, face count or stock dimensions.
            let port = &mut input["features"][75]["values"][0];
            assert_eq!(port[0], "x");
            port[1] = json!("(24.5 * breedte) / 50 + 2 mm");
            serde_json::from_value(input)?
        } else {
            let mut p: Part = serde_json::from_value(input)?;
            edit(&mut p, case)?;
            p
        };
        let request = part.steps()?;
        let current = build(&Occt, request.clone(), (case != "cold").then_some(&old))?;
        let reference = build(&FullOcct, part.fresh_steps()?, None)?;
        assert_eq!(current.order(), reference.order());
        let mut stages = Vec::new();
        for (id, op) in request.into_linear()? {
            let shape = current.stage(&id).ok_or("missing stage")?;
            let a = shape.evidence(&Occt)?;
            let b = reference
                .stage(&id)
                .ok_or("missing reference stage")?
                .evidence(&FullOcct)?;
            let live = Occt.serialize(shape)?;
            if !a.equivalent(b) || live != b.brep || shape.ports()? != b.names || a.names != b.names
            {
                return Err(format!("stage mismatch {case} {id}").into());
            }
            let previous = old.stage(&id).ok_or("missing previous stage")?;
            let original = baseline
                .stage(&id)
                .ok_or("missing initial stage")?
                .evidence(&FullOcct)?;
            if Occt.serialize(previous)? != original.brep || previous.ports()? != original.names {
                return Err(format!("prior changed {case} {id}").into());
            }
            let meta = |p: &opus_features::Evidence| -> Result<String> {
                Ok(digest(&serde_json::to_vec(&(
                    &p.encoding,
                    &p.origin,
                    &p.names,
                ))?))
            };
            stages.push(json!({"id":id,"operation":format!("{op:?}"),"localized":shape.localized_cut(),
                "live":digest(&live),"fresh":digest(&b.brep),"ports":meta(a)?,"fresh_ports":meta(b)?}));
        }
        let output = current.output().unwrap();
        let measure = Occt.measure(output)?;
        if !measure.valid || measure != FullOcct.measure(reference.output().unwrap())? {
            return Err(format!("validation {case}").into());
        }
        cases.push(json!({"case":case,"recomputed":current.recomputed,"reused":current.reused,
            "decisions":current.decisions,"stages":stages,"measure":measure,"references":output.ports()?}));
    }
    Ok(json!(cases))
}

#[derive(Deserialize)]
struct Request {
    case: String,
    arm: String,
}
fn main() -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    let data: Value = serde_json::from_slice(&std::fs::read(args.next().ok_or("fixture")?)?)?;
    let doc = Arc::new(data["plate150"][0].clone());
    let pool = Pool::<[Option<History>; 2]>::new(1)?;
    let options: Vec<_> = args.collect();
    if options.iter().any(|flag| flag == "--require-local") && WorkerContext::stats().is_none() {
        return Err("missing worker allocator".into());
    }
    if options.iter().any(|flag| flag == "--verify") {
        let report = pool
            .run(1, move |_, _| verify(&doc).map_err(|e| e.to_string()))?
            .remove(0)?;
        serde_json::to_writer(io::stdout().lock(), &report)?;
        return Ok(());
    }
    for line in io::stdin().lock().lines() {
        let req: Request = serde_json::from_str(&line?)?;
        let src = Arc::clone(&doc);
        let result = pool
            .run(1, move |_, state| {
                match req.arm.as_str() {
                    "before" => run(&src, &req.case, &mut state[0], FullOcct),
                    "product" => run(&src, &req.case, &mut state[1], Occt),
                    _ => Err("arm".into()),
                }
                .map_err(|e| e.to_string())
            })?
            .remove(0)?;
        let mut out = io::stdout().lock();
        serde_json::to_writer(&mut out, &result)?;
        writeln!(out)?;
        out.flush()?;
    }
    Ok(())
}
