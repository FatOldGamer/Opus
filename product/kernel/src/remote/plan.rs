//! OPW2.1 plan v1. One supervised exchange, a linear prefix of exact results.
//! No native objects leave the worker. The replay graph still contains one
//! ordinary recipe per shape and never depends on a comparison target.
use super::*;
use crate::{KernelError::WorkerProtocol, Operation};
use opus_occt_sys::Error;

const LIMIT_STEPS: usize = 8;

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Step {
    id: u64,
    against: Option<u64>,
    op: Task,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Item {
    id: u64,
    against: Option<u64>,
    distinct: bool,
    local: bool,
    bytes: usize,
}

#[derive(Serialize, Deserialize)]
pub(super) enum Fault {
    Invalid,
    Failed,
    Allocation,
}

impl From<Error> for Fault {
    fn from(e: Error) -> Self {
        match e {
            Error::InvalidArgument => Self::Invalid,
            // Plan v1 does not accept registered operations.
            Error::KernelFailure
            | Error::CopyFailed(_)
            | Error::EdgeFailed(_)
            | Error::EdgeAmbiguous(_) => Self::Failed,
            Error::AllocationFailure => Self::Allocation,
        }
    }
}

impl Step {
    pub(super) fn finite(&self) -> bool {
        matches!(
            self.op,
            Task::Cut(..) | Task::Bisect(_) | Task::Sweep(_, _, false)
        ) && self.op.finite()
    }

    fn execute(&self, previous: Option<&part::Shape>) -> Result<part::Shape, Error> {
        match (&self.op, previous) {
            (Task::Cut(p, d, h, l), Some(base)) => base.cut(p, *d, *h, *l),
            (Task::Bisect(x), Some(base)) => base.bisect(*x),
            (Task::Sweep(p, h, false), None) => part::Shape::sweep(p, *h, false),
            _ => Err(Error::InvalidArgument),
        }
    }
}

impl Capabilities {
    pub(super) fn allows_plan(&self, steps: &[Step]) -> bool {
        self.plans.contains(&1)
            && self.deltas.contains(&1)
            && (1..=LIMIT_STEPS).contains(&steps.len())
            && steps.iter().all(|s| {
                s.finite()
                    && self.allows(&s.op)
                    && (s.against.is_none() || self.allows(&Task::Distinct))
            })
    }
}

fn valid(seq: u64, parent: Option<u64>, steps: &[Step]) -> bool {
    seq != 0
        && parent != Some(0)
        && (1..=LIMIT_STEPS).contains(&steps.len())
        && (parent.is_some() || steps.len() >= 2)
        && steps.iter().enumerate().all(|(i, s)| {
            seq.checked_add(i as u64) == Some(s.id)
                && s.against != Some(0)
                && (parent.is_some() || s.against.is_none())
                && matches!(s.op, Task::Sweep(..)) == (i == 0 && parent.is_none())
                && s.finite()
        })
}

fn payload(previous: Option<u64>, shape: &part::Shape) -> Result<Vec<u8>, Error> {
    let words = shape.topology_bytes()?;
    match previous {
        Some(id) => delta::encode(id, &words).ok_or(Error::KernelFailure),
        None => Ok(pack(words)),
    }
}

impl Engine {
    pub(super) fn execute_plan(
        &mut self,
        seq: u64,
        parent: Option<u64>,
        steps: Vec<Step>,
        out: &mut Output,
    ) -> Result<Answer, Error> {
        if !valid(seq, parent, &steps)
            || parent.is_some_and(|p| !self.live.contains_key(&p))
            || steps.iter().any(|s| {
                self.live.contains_key(&s.id)
                    || s.against.is_some_and(|id| !self.live.contains_key(&id))
            })
        {
            return Err(Error::InvalidArgument);
        }
        let mut staged: Vec<(u64, part::Shape)> = Vec::with_capacity(steps.len());
        let mut items = Vec::with_capacity(steps.len());
        let mut payloads = Vec::new();
        for step in steps {
            let previous = staged
                .last()
                .map(|(id, shape)| (*id, shape))
                .or_else(|| parent.map(|p| (p, &self.live[&p])));
            let shape = match step.execute(previous.map(|(_, shape)| shape)) {
                Ok(s) => s,
                Err(e) => return Ok(Answer::PlanError(step.id, e.into())),
            };
            let distinct = step
                .against
                .is_some_and(|id| shape.distinct(&self.live[&id]));
            // PLAN_ENCODE_BEGIN
            let bytes = match payload(previous.map(|(id, _)| id), &shape) {
                Ok(bytes) => bytes,
                Err(e) => return Ok(Answer::PlanError(step.id, e.into())),
            };
            if bytes.len() > IMAGE - payloads.len() || payloads.try_reserve(bytes.len()).is_err() {
                return Ok(Answer::PlanError(step.id, Fault::Allocation));
            }
            payloads.extend_from_slice(&bytes);
            items.push(Item {
                id: step.id,
                against: step.against,
                distinct,
                local: shape.localized_cut(),
                bytes: bytes.len(),
            });
            // PLAN_ENCODE_END
            staged.push((step.id, shape));
            // No proof of inequality means the owner must run exact evidence
            // before deciding whether any descendant still needs evaluation.
            if step.against.is_some() && !distinct {
                break;
            }
        }
        self.live.extend(staged);
        out.topo = payloads;
        Ok(Answer::Plan1(items))
    }
}

impl Shape {
    pub(crate) fn plan(
        parent: Option<&Self>,
        ops: &[(&Operation, Option<&Self>)],
    ) -> Result<Option<Vec<Self>>, KernelError> {
        if !(1..=LIMIT_STEPS).contains(&ops.len()) {
            return Ok(None);
        }
        let start = Instant::now();
        let seq = NEXT
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |n| {
                n.checked_add(ops.len() as u64)
            })
            .map_err(|_| WorkerProtocol)?;
        let base = parent.map(|p| p.node.id);
        let mut steps = Vec::with_capacity(ops.len());
        for (i, (op, old)) in ops.iter().enumerate() {
            let op = match op {
                Operation::Holes {
                    centers,
                    diameter,
                    depth,
                } => Task::Cut(
                    centers.clone(),
                    *diameter,
                    *depth,
                    Occt::local_cut_enabled(),
                ),
                Operation::Bisect { x } => Task::Bisect(*x),
                Operation::Extrude {
                    profile, height, ..
                } => Task::Sweep(profile.clone(), *height, false),
                _ => return Ok(None),
            };
            steps.push(Step {
                id: seq + i as u64,
                against: old.map(|o| o.node.id),
                op,
            });
        }
        if !valid(seq, base, &steps) {
            return Ok(None);
        }
        let mut slot = lane(base, steps[0].against)?;
        // Never reconstruct a missing comparison target merely to speculate
        // about a later step. The ordinary route may need no such step.
        if !slot.catalogue.allows_plan(&steps)
            || base.is_some_and(|b| !slot.cache.known.contains(&b))
            || steps
                .iter()
                .any(|s| s.against.is_some_and(|id| !slot.cache.known.contains(&id)))
        {
            IDLE.lock().unwrap_or_else(|e| e.into_inner()).push(slot);
            return Ok(None);
        }
        #[cfg(test)]
        if KILL_ON_SEND.replace(false) {
            slot.child.terminate_test();
        }
        let reply = slot.call(
            start,
            seq,
            base,
            None,
            Task::Plan1(steps.clone()),
            Arc::default(),
        )?;
        // A corrupt response drops the supervised process and the entire
        // staged prefix. Only validated, replayable nodes enter the mirror.
        // PLAN_DECODE_BEGIN
        let shapes = decode(parent, steps, reply)?;
        // PLAN_DECODE_END
        if part::cancel_requested() {
            return Err(KernelError::Cancelled);
        }
        if start.elapsed() >= LIMIT {
            return Err(KernelError::TimedOut);
        }
        for shape in &shapes {
            slot.cache.insert(&shape.node, None);
        }
        IDLE.lock().unwrap_or_else(|e| e.into_inner()).push(slot);
        Ok(Some(shapes))
    }
}

fn decode(
    parent: Option<&Shape>,
    steps: Vec<Step>,
    reply: Output,
) -> Result<Vec<Shape>, KernelError> {
    if !reply.image.is_empty() {
        return Err(WorkerProtocol);
    }
    let items = match reply.result {
        Answer::Plan1(items) if !items.is_empty() && items.len() <= steps.len() => items,
        Answer::PlanError(id, fault)
            if reply.topo.is_empty() && steps.iter().any(|s| s.id == id) =>
        {
            return Err(match fault {
                Fault::Allocation => KernelError::AllocationFailed,
                Fault::Invalid => KernelError::InvalidDimensions,
                Fault::Failed => KernelError::OperationFailed,
            });
        }
        _ => return Err(WorkerProtocol),
    };
    let count = items.len();
    let mut total = 0;
    for (i, (item, step)) in items.iter().zip(&steps).enumerate() {
        let stopped = item.against.is_some() && !item.distinct;
        if item.id != step.id
            || item.against != step.against
            || (item.distinct && item.against.is_none())
            || (item.local && !matches!(step.op, Task::Cut(_, _, _, true)))
            || item.bytes == 0
            || item.bytes > reply.topo.len() - total
            || (stopped && i + 1 != count)
            || (!stopped && i + 1 == count && count < steps.len())
        {
            return Err(WorkerProtocol);
        }
        total += item.bytes;
    }
    if total != reply.topo.len() {
        return Err(WorkerProtocol);
    }
    let mut shapes: Vec<Shape> = Vec::with_capacity(count);
    let mut data = &reply.topo[..];
    for (step, item) in steps.into_iter().zip(items) {
        let (bytes, rest) = data.split_at(item.bytes);
        data = rest;
        let prior = shapes.last().or(parent);
        let topology = match prior {
            Some(s) => delta::decode(s.node.id, &s.topology()?.kinds, bytes)?,
            None => {
                let t = part::decode_topology(&unpack(bytes)?).map_err(|_| WorkerProtocol)?;
                let Task::Sweep(ref points, _, false) = step.op else {
                    return Err(WorkerProtocol);
                };
                // Sweep history tracks the original profile, unlike a root
                // recipe which has no preceding *solid* in the graph.
                if t.ends.len() != points.len() + 1 || t.history.len() < 2 {
                    return Err(WorkerProtocol);
                }
                t
            }
        };
        let node = Arc::new(Recipe {
            id: item.id,
            task: step.op,
            parent: prior.map(|s| s.node.clone()),
            tool: None,
            local: item.local,
            topo: bytes.into(),
            checkpoint: OnceLock::new(),
        });
        shapes.push(Shape {
            node,
            topology: Some(Arc::new(topology)),
            different_from: item.against.filter(|_| item.distinct),
        });
    }
    Ok(shapes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicBool;

    fn root() -> Operation {
        Operation::Extrude {
            profile: vec![[0., 0.], [48., 0.], [48., 24.], [0., 24.]],
            height: 10.,
            entities: ["a", "b", "c", "d"].map(String::from).to_vec(),
        }
    }

    fn hole(x: f64, diameter: f64) -> Operation {
        Operation::Holes {
            centers: vec![[x, 12.]],
            diameter,
            depth: None,
        }
    }

    #[test]
    fn live_prefix_stop_proof_cancellation_and_replay() {
        // Do not share the process pool or failure hooks with sibling tests.
        if std::env::var_os("OPUS_PREFIX_TEST").is_none() {
            let status = Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "remote::plan::tests::live_prefix_stop_proof_cancellation_and_replay",
                ])
                .env("OPUS_PREFIX_TEST", "1")
                .status()
                .unwrap();
            assert!(status.success());
            return;
        }
        let base = root();
        let a = hole(7., 2.);
        let b = hole(14., 2.);
        let alt = hole(7., 4.);
        let invalid = hole(17., -2.);
        let old = Shape::plan(None, &[(&base, None), (&a, None), (&b, None)])
            .unwrap()
            .unwrap();
        assert_eq!(old.len(), 3);
        let expected = old.iter().map(|s| s.brep().unwrap()).collect::<Vec<_>>();
        let Operation::Extrude {
            profile, height, ..
        } = &base
        else {
            unreachable!()
        };
        let plain = Shape::sweep(profile, *height, false).unwrap();
        let cut = plain
            .cut(&[[7., 12.]], 2., None, Occt::local_cut_enabled())
            .unwrap();
        assert_eq!(plain.brep().unwrap(), expected[0]);
        assert_eq!(cut.brep().unwrap(), expected[1]);
        assert_eq!(old[1].topology().unwrap(), cut.topology().unwrap());
        // Must return only step 1. Evaluating the successor would fail.
        let prefix = Shape::plan(Some(&old[0]), &[(&a, Some(&old[1])), (&invalid, None)])
            .unwrap()
            .unwrap();
        assert_eq!(prefix.len(), 1);
        assert!(prefix[0].different_from.is_none());
        assert_eq!(prefix[0].brep().unwrap(), expected[1]);
        let changed = Shape::plan(Some(&old[0]), &[(&alt, Some(&old[1])), (&b, Some(&old[2]))])
            .unwrap()
            .unwrap();
        assert_eq!(changed.len(), 2);
        // Positive proofs must be tied to the exact prior ID.
        for (i, s) in changed.iter().enumerate() {
            assert_eq!(s.different_from, Some(old[i + 1].node.id));
            assert!(s.distinct(&old[i + 1]).unwrap());
            assert!(!s.distinct(s).unwrap());
        }
        let ops = [(&base, None), (&a, None), (&invalid, None)];
        assert!(matches!(
            Shape::plan(None, &ops),
            Err(KernelError::InvalidDimensions)
        ));
        assert!(IDLE.lock().unwrap().is_empty());
        // Missing comparison target is an eligibility miss before submission.
        assert!(
            Shape::plan(Some(&old[0]), &[(&alt, Some(&old[1]))])
                .unwrap()
                .is_none()
        );
        assert_eq!(old[2].brep().unwrap(), expected[2]);
        let cancelled = AtomicBool::new(true);
        assert!(matches!(
            crate::with_cancel(&cancelled, || Shape::plan(None, &ops[..2])),
            Err(KernelError::Cancelled)
        ));
        assert!(IDLE.lock().unwrap().is_empty());
        KILL_ON_SEND.set(true);
        assert!(matches!(
            Shape::plan(None, &ops[..2]),
            Err(KernelError::WorkerExited(_))
        ));
        assert!(IDLE.lock().unwrap().is_empty());
        // Replay each individual stage, even when its plan was longer.
        for (s, bytes) in old.iter().zip(&expected) {
            assert_eq!(s.brep().unwrap(), *bytes);
        }
        changed[0].checkpoint().unwrap();
        let final_bytes = changed[1].brep().unwrap();
        IDLE.lock().unwrap().clear();
        assert_eq!(changed[1].brep().unwrap(), final_bytes);
    }

    #[test]
    fn shape_ids_capabilities_and_replies_are_checked() {
        let step = Step {
            id: 9,
            against: Some(4),
            op: Task::Bisect(1.),
        };
        let steps = vec![
            step.clone(),
            Step {
                id: 10,
                against: None,
                op: Task::Bisect(2.),
            },
        ];
        let cap = Capabilities::local();
        assert!(cap.allows_plan(&steps));
        assert!(valid(9, Some(3), &steps));
        assert!(!valid(9, None, &steps));
        assert!(!valid(9, Some(3), &[step.clone(), step.clone()]));
        assert!(!valid(9, Some(3), &[]));
        assert!(!cap.allows_plan(&vec![step.clone(); 9]));
        for missing in ["Distinct", "Bisect"] {
            let mut older = cap.clone();
            older.operations.remove(missing);
            assert!(!older.allows_plan(&steps));
        }
        let mut older = cap.clone();
        older.plans.clear();
        assert!(!older.allows_plan(&steps));
        let mut engine = Engine::default();
        let mut out = Output {
            result: Answer::Failed,
            image: vec![],
            topo: vec![],
        };
        // Reject unknown predecessors before applying anything.
        assert!(matches!(
            engine.execute_plan(9, Some(3), steps, &mut out),
            Err(Error::InvalidArgument)
        ));
        assert!(engine.live.is_empty());
    }

    #[test]
    fn corrupt_frames_and_truncation_cannot_publish_a_prefix() {
        let Operation::Extrude {
            profile, height, ..
        } = root()
        else {
            unreachable!()
        };
        let steps = vec![
            Step {
                id: 7,
                against: None,
                op: Task::Sweep(profile, height, false),
            },
            Step {
                id: 8,
                against: None,
                op: Task::Cut(vec![[8., 9.]], 2., None, false),
            },
        ];
        let reply = || {
            let mut out = Output {
                result: Answer::Failed,
                image: vec![],
                topo: vec![],
            };
            out.result = Engine::default()
                .execute_plan(7, None, steps.clone(), &mut out)
                .unwrap();
            out
        };
        let good = reply();
        assert_eq!(decode(None, steps.clone(), good).unwrap().len(), 2);
        for case in 0..7 {
            let mut bad = reply();
            let Answer::Plan1(ref mut items) = bad.result else {
                panic!()
            };
            match case {
                0 => items[0].id += 1,
                1 => items[1].bytes = usize::MAX,
                2 => items[0].against = Some(3),
                3 => {
                    bad.topo.truncate(items[0].bytes);
                    items.pop();
                }
                4 => bad.topo[items[0].bytes + 1] ^= 1,
                5 => bad.topo.push(3),
                _ => items[1].distinct = true,
            }
            assert!(matches!(
                decode(None, steps.clone(), bad),
                Err(WorkerProtocol)
            ));
        }
        let mut bad = steps;
        bad[1].op = Task::Cut(vec![[8., 9.]], -2., None, false);
        let mut engine = Engine::default();
        let mut out = Output {
            result: Answer::Failed,
            image: vec![],
            topo: vec![],
        };
        assert!(matches!(
            engine.execute_plan(7, None, bad, &mut out),
            Ok(Answer::PlanError(8, Fault::Invalid))
        ));
        assert!(engine.live.is_empty() && out.topo.is_empty());
    }
}
