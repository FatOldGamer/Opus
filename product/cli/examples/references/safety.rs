//! Independent forks before the finish. Exercise the product's single-target
//! queries inside Workspace. Never turn a candidate index into a persistent ID.
use super::*;
use std::fs;

struct Branch<'a> {
    dir: &'a Path,
    number: usize,
    role: &'a str,
}

fn selection(spec: &Value) -> Result<RefId> {
    match spec[0].as_str() {
        Some("dimension" | "fillet") => {
            let a = spec[3].as_str().ok_or("missing first endpoint")?;
            let b = spec[4].as_str().ok_or("missing second endpoint")?;
            Ok(RefId::from(format!("top:{a}→{b}").as_str()))
        }
        Some("axis") => {
            let id = spec[3].as_str().ok_or("missing bore id")?;
            Ok(RefId::bore_wall(&drill(id), id))
        }
        Some("support") if spec[2] == "cap_top" => Ok(RefId::from("top")),
        Some("support") if spec[2] == "end" => Ok(RefId::from("end")),
        _ => Err("unsupported safety selection".into()),
    }
}

fn revolve(base: &Value) -> Result<Value> {
    if base["operation"] != "revolve" || base["axis"] != "Y" {
        return Err("unsupported safety base".into());
    }
    let profile = base["profile"].as_array().ok_or("missing profile")?;
    let ids: Vec<_> = profile.iter().map(|p| &p[0]).collect();
    let points: Vec<_> = profile
        .iter()
        .map(|p| json!({"id":p[0],"x":p[1],"y":p[2]}))
        .collect();
    let fixed: Vec<_> = ids
        .iter()
        .map(|id| json!({"kind":"fix","refs":[id],"value":null}))
        .collect();
    Ok(json!({"title":base["id"],"profile":ids,"parameters":[],
        "sketch":{"points":points,"lines":[],"circles":[],"constraints":fixed},
        "features":[{"id":base["id"],"kind":"revolve","values":[["angle_degrees",base["degrees"]]]}]}))
}

fn with_pin(mut doc: Value, pin: &RefId) -> Value {
    doc["pinned"] = json!([pin]);
    doc
}

fn notch(state: &mut State, change: &Value) -> Result<()> {
    let (action, id, x, d): (String, String, f64, f64) = serde_json::from_value(change.clone())?;
    let circle = (id, x, 0., d);
    match action.as_str() {
        "notch" => state.circles.push(circle),
        "notch_edit" => {
            let prior = state
                .circles
                .iter_mut()
                .find(|c| c.0 == circle.0)
                .ok_or("unknown notch")?;
            *prior = circle;
        }
        _ => return Err("unsupported notch action".into()),
    }
    Ok(())
}

// These are real kernel calls. RefId::resolve below is diagnostic only and
// cannot decide whether to publish a revision or which member to consume.
fn consume(role: &str, body: &Body, pin: &RefId) -> Result<Value> {
    match role {
        "support" => Ok(json!({"plane":body.plane(pin)?})),
        "fillet" => {
            Ok(json!({"source":pin.pin_fragments(&body.ports()?).map_err(KernelError::Reference)?}))
        }
        "dimension" | "axis" => {
            let bound = body.pin(pin)?;
            let resolved = bound.resolve(&body.ports()?);
            let [member] = resolved.indices.as_slice() else {
                return Err("inconsistent product pin and binding".into());
            };
            if role == "axis" {
                Ok(json!({"source":bound,"curvature":body.curvature(*member)?}))
            } else {
                Ok(json!({"source":bound,"length":body.witness(*member)?[1]}))
            }
        }
        _ => Err("unsupported safety role".into()),
    }
}

fn failure(row: &mut Value, error: &(dyn Error + 'static)) {
    row["diagnosis"] = json!(error.to_string());
    if let Some(KernelError::Reference(status)) = error.downcast_ref::<KernelError>() {
        row["reference_error"] = json!(format!("{status:?}"));
        // The build may stop on a feature support before reaching the loose pin.
        if row.get("status").is_none() {
            row["status"] = row["reference_error"].clone();
        }
    }
}

impl Branch<'_> {
    fn record(&self, phase: &str, doc: &Value, b: &Body, pin: &RefId) -> Result<Value> {
        let binding = pin.resolve(&b.ports()?);
        let name = format!("case_{}_{}", self.number, phase);
        Ok(
            json!({"doc":doc,"pin":pin,"status":format!("{:?}",binding.status),
            "indices":binding.indices,"diagnosis":null,"shape":shape(b,self.dir,&name)?}),
        )
    }

    // Keep evidence collection out of the acceptance condition. A failed
    // export must not be reported as a product refusal.
    fn evaluate(
        &self,
        phase: &str,
        doc: &Value,
        previous: Option<&History>,
        evidence: &mut Result<Value>,
    ) -> Result<History> {
        let pin: RefId = serde_json::from_value(doc["pinned"][0].clone())?;
        *evidence = Ok(json!({"doc":doc,"pin":pin,"diagnosis":null}));
        if self.role == "fillet"
            && doc["features"]
                .as_array()
                .and_then(|v| v.last())
                .is_some_and(|f| f["kind"] == "opus.fillet")
        {
            // Capture the candidate on the two solids even if the actual
            // registered finish rejects the cross-body selection.
            let mut prefix = doc.clone();
            prefix["features"].as_array_mut().ok_or("features")?.pop();
            let parent = solve(&prefix, previous)?;
            let h = match solve(doc, previous.map(|_| &parent)) {
                Ok(built) => built,
                Err(err) => {
                    *evidence = self.record(phase, doc, result(&parent)?, &pin);
                    return Err(err);
                }
            };
            let after = result(&h)?;
            *evidence = (|| {
                let mut row = self.record(phase, doc, before_finish(&h)?, &pin)?;
                row["used"] = json!({"source":pin});
                row["after"] = shape(
                    after,
                    self.dir,
                    &format!("case_{}_{phase}_after", self.number),
                )?;
                row["transitions"] = json!(after.edge_transitions()?);
                Ok(row)
            })();
            return Ok(h);
        }
        let h = solve(doc, previous)?;
        let b = result(&h)?;
        let decision = consume(self.role, b, &pin);
        *evidence = self.record(phase, doc, b, &pin);
        let used = decision?;
        if let Ok(row) = evidence {
            row["used"] = used;
        }
        Ok(h)
    }

    // Cold rebuilds and the optional diagnostic follow-up never publish.
    fn probe(&self, phase: &str, doc: &Value, prior: Option<&History>) -> Result<Value> {
        let mut data = Ok(Value::Null);
        let evaluated = self.evaluate(phase, doc, prior, &mut data);
        let mut row = data?;
        if let Err(e) = evaluated {
            failure(&mut row, e.as_ref());
        }
        Ok(row)
    }

    fn submit(
        &self,
        rows: &mut Value,
        phase: &str,
        w: &Workspace<Value, History>,
        doc: &Value,
    ) -> Result<bool> {
        let before = w.current();
        let prior = snapshot(&before.parameters, &before.value)?;
        let mut data = Ok(Value::Null);
        let done = w
            .begin(doc.clone())
            .evaluate(|d, base, _| self.evaluate(phase, d, Some(&base.value), &mut data));
        let outcome = w.finish(done);
        let after = w.current();
        let mut row = data?;
        row["outcome"] = match outcome {
            Outcome::Committed => json!("publish"),
            Outcome::Rejected(e) => {
                failure(&mut row, e.as_ref());
                json!("reject")
            }
            Outcome::Cancelled => json!("cancelled"),
            Outcome::Superseded => json!("superseded"),
        };
        row["revision_before"] = json!(before.revision);
        row["revision_after"] = json!(after.revision);
        row["previous_revision_unchanged"] = json!(Arc::ptr_eq(&before, &after));
        row["prior"] = prior;
        row["prior_after"] = snapshot(&before.parameters, &before.value)?;
        row["source_unchanged"] = json!(row["prior"] == row["prior_after"]);
        row["current"] = snapshot(&after.parameters, &after.value)?;
        let published = row["outcome"] == "publish";
        rows[phase] = row;
        let full = format!("{phase}_full");
        rows[&full] = self.probe(&full, doc, None)?;
        Ok(published)
    }

    fn replay(
        &self,
        rows: &mut Value,
        w: &Workspace<Value, History>,
        original: &opus_core::publication::Version<Value, History>,
    ) -> Result<()> {
        let repaired = w.current();
        rows["history_method"] = json!("workspace_history");
        for (phase, expected) in [("undo", original), ("redo", repaired.as_ref())] {
            let prev = w.current();
            let prior = snapshot(&prev.parameters, &prev.value)?;
            let restored =
                if phase == "undo" { w.undo() } else { w.redo() }.ok_or("empty history")?;
            let current = w.current();
            let doc = &current.parameters;
            let pin: RefId = serde_json::from_value(doc["pinned"][0].clone())?;
            let output = result(&current.value)?;
            // Inspect the actual restored graph. A cold rebuild is a separate
            // control, never the source of a restored document or its result.
            let has_finish = current.value.order().last().is_some_and(|s| s == "finish");
            let body = if has_finish {
                before_finish(&current.value)?
            } else {
                output
            };
            let mut row = self.record(phase, doc, body, &pin)?;
            row["used"] = json!(consume(self.role, body, &pin)?);
            if has_finish {
                row["after"] = shape(
                    output,
                    self.dir,
                    &format!("case_{}_{phase}_after", self.number),
                )?;
                row["transitions"] = json!(output.edge_transitions()?);
            }
            row["same_snapshot"] = json!(current.same_snapshot(expected));
            row["revision_before"] = json!(prev.revision);
            row["revision_after"] = json!(current.revision);
            row["previous_revision_unchanged"] = json!(Arc::ptr_eq(&prev, &current));
            row["prior"] = prior;
            row["prior_after"] = snapshot(&prev.parameters, &prev.value)?;
            row["source_unchanged"] = json!(row["prior"] == row["prior_after"]);
            row["current"] = snapshot(doc, &current.value)?;
            let published = Arc::ptr_eq(&current, &restored) && !Arc::ptr_eq(&prev, &current);
            row["outcome"] = json!(if published { "publish" } else { "unchanged" });
            rows[phase] = row;
            rows[format!("{phase}_full")] = self.probe(&format!("{phase}_full"), doc, None)?;
        }
        let name = format!("case_{}.opus", self.number);
        let path = self.dir.join(&name);
        let saved = w.current();
        opus_storage::save(&path, &serde_json::from_value(saved.parameters.clone())?)?;
        let loaded = serde_json::to_value(opus_storage::load(&path)?)?;
        let mut row = self.probe("reopen", &loaded, None)?;
        row["opus"] = json!(name);
        row["opus_sha256"] = json!(sha(fs::read(path)?));
        row["document_equal"] = json!(saved.parameters == loaded);
        rows["reopen"] = row;
        Ok(())
    }

    fn run(
        &self,
        case: &Value,
        models: &BTreeMap<String, Vec<State>>,
        rows: &mut Value,
    ) -> Result<()> {
        let state = || -> Result<&State> {
            let (id, index): (String, usize) = serde_json::from_value(case["from"].clone())?;
            Ok(models
                .get(&id)
                .and_then(|series| series.get(index))
                .ok_or("missing fork")?)
        };
        let doc = if let Some(base) = case.get("base") {
            revolve(base)?
        } else {
            let s = state()?;
            let blank = solve(&stock(s), None)?;
            document(s, &result(&blank)?.pin(&RefId::from("top"))?)
        };
        let initial = solve(&doc, None)?;
        let body = result(&initial)?;
        let target = selection(&case["pin"])?;
        let pin = if self.role == "fillet" {
            target
                .pin_fragments(&body.ports()?)
                .map_err(KernelError::Reference)?
        } else {
            body.pin(&target)?
        };
        let original = with_pin(doc, &pin);
        rows["initial"] = self.record("initial", &original, body, &pin)?;
        rows["initial"]["used"] = consume(self.role, body, &pin)?;
        let w = Workspace::new(original.clone(), initial);
        let start = w.current();
        let change = &case["change"];
        let choice = &case["repair"];
        let action = change[0].as_str().ok_or("missing safety action")?;
        let mut next = original.clone();
        match action {
            "remove_strip_x" => {
                let state = state()?;
                let x = |i: usize| {
                    change[i]
                        .as_f64()
                        .map(|x| x + state.origin[0])
                        .ok_or("strip bound")
                };
                next["features"]
                    .as_array_mut()
                    .ok_or("features")?
                    .push(json!({
                    "id":"strip","kind":"opus.remove-strip-x","operation_version":1,
                    "values":[["left",x(1)?],["right",x(2)?]]}));
                let work = solve(&next, Some(&w.current().value))?;
                next["features"]
                    .as_array_mut()
                    .ok_or("features")?
                    .push(json!({
                    "id":"finish","kind":"opus.fillet","operation_version":1,
                    "edges":[pin],"values":[["radius",state.size]]}));
                if self.submit(rows, "request", &w, &next)? {
                    return Err("unconfirmed multi-solid finish published".into());
                }
                if choice["keep"] != "both" || choice["apply_to"] != "touches_B" {
                    return Err("unsupported solid selection".into());
                }
                let chosen = result(&work)?.pin_fragment_at(&pin, "B")?;
                let finish = next["features"]
                    .as_array_mut()
                    .and_then(|v| v.last_mut())
                    .ok_or("finish")?;
                finish["edges"] = json!([chosen]);
                let repaired = with_pin(next, &chosen);
                if !self.submit(rows, "repair", &w, &repaired)? {
                    return Err("explicit single-body finish refused".into());
                }
                return self.replay(rows, &w, &start);
            }
            "notch" => {
                let mut s = state()?.clone();
                let published = w.current();
                let support = published
                    .value
                    .stage("block")
                    .ok_or("missing stock")?
                    .pin(&RefId::from("top"))?;
                notch(&mut s, change)?;
                next = with_pin(document(&s, &support), &pin);
                if self.submit(rows, "request", &w, &next)? {
                    return Err("single-edge query published without a choice".into());
                }
                if choice.is_null() {
                    // Independent auditor checks 3 and 7 end at the question.
                    return Ok(());
                }
                if choice["select"] != "touches_B" {
                    return Err("unsupported endpoint choice".into());
                }
                let candidate = solve(&next, Some(&published.value))?;
                let chosen = result(&candidate)?.pin_fragment_at(&pin, "B")?;
                let repaired = with_pin(next, &chosen);
                if !self.submit(rows, "repair", &w, &repaired)? {
                    return Err("explicit fragment refused".into());
                }
                self.replay(rows, &w, &start)?;
                let saved: RefId =
                    serde_json::from_value(rows["reopen"]["doc"]["pinned"][0].clone())?;
                notch(&mut s, &case["follow_up"]["change"])?;
                let moved = with_pin(document(&s, &support), &saved);
                if !self.submit(rows, "follow_up", &w, &moved)? {
                    return Err("lost explicit corner after moving cut".into());
                }
                return Ok(());
            }
            "rename_source" => {
                if next["features"][0]["id"] != change[1] || choice["accept_source"] != change[2] {
                    return Err("invalid replacement source".into());
                }
                next["features"][0]["id"] = change[2].clone();
                // First submit the unmodified dependent features. A bore can
                // reject the changed support before the loose pin is reached.
                if self.submit(rows, "upstream_request", &w, &next)? {
                    return Err("source replacement published without a choice".into());
                }
                // Expose the loose pin separately, with the replacement
                // source accepted for the bore features only.
                let mut blank = stock(state()?);
                blank["features"][0]["id"] = choice["accept_source"].clone();
                let h = solve(&blank, None)?;
                let replacement = result(&h)?.pin(&RefId::from("top"))?;
                for feature in next["features"].as_array_mut().ok_or("missing features")? {
                    if feature.get("support").is_some() {
                        feature["support"] = json!(replacement);
                    }
                }
            }
            "remove_bore" => {
                let id = drill(change[1].as_str().ok_or("missing bore id")?);
                let features = next["features"].as_array_mut().ok_or("missing features")?;
                let index = features
                    .iter()
                    .position(|f| f["id"] == id)
                    .ok_or("unknown bore")?;
                features.remove(index);
            }
            "degrees" => next["features"][0]["values"][0][1] = change[1].clone(),
            _ => return Err("unsupported safety action".into()),
        }
        if self.submit(rows, "request", &w, &next)? {
            return Err("published without an explicit choice".into());
        }
        let repaired = if action == "degrees" {
            next["features"][0]["values"][0][1] = choice["restore_degrees"].clone();
            next
        } else {
            let selection = if action == "remove_bore" {
                let id = choice["select"].as_str().ok_or("missing bore choice")?;
                RefId::bore_wall(&drill(id), id)
            } else {
                target
            };
            let candidate = solve(&next, Some(&w.current().value))?;
            let chosen = result(&candidate)?.pin(&selection)?;
            with_pin(next, &chosen)
        };
        if !self.submit(rows, "repair", &w, &repaired)? {
            return Err("explicit repair refused".into());
        }
        self.replay(rows, &w, &start)
    }
}

pub(super) fn observe(
    input: &Value,
    models: &BTreeMap<String, Vec<State>>,
    dir: &Path,
) -> Result<Value> {
    fs::create_dir_all(dir)?;
    let mut cases = json!({});
    for (number, case) in input
        .as_array()
        .ok_or("missing safety list")?
        .iter()
        .enumerate()
    {
        let id = case["id"].as_str().ok_or("missing safety id")?;
        if cases.get(id).is_some() {
            return Err("duplicate safety id".into());
        }
        let role = case["pin"][0].as_str().ok_or("missing safety role")?;
        let branch = Branch { dir, number, role };
        let mut rows = json!({"case":case});
        if let Err(error) = branch.run(case, models, &mut rows) {
            rows["error"] = json!(error.to_string());
        }
        cases[id] = rows;
    }
    Ok(cases)
}
