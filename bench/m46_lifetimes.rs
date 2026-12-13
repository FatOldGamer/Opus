#![forbid(unsafe_code)]
//! Fail closed on accidental fallback. Objects may outlive the registering thread
//! through real OCCT references, but a pool's lease must never survive its join.
use opus_kernel::{Body, Kernel, Occt, Operation, WorkerContext, WorkerStats, with_cancel};
use opus_scheduler::Pool;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::io::{BufRead, Write};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

static DROPS: AtomicUsize = AtomicUsize::new(0);
static BAD_DROPS: AtomicUsize = AtomicUsize::new(0);
struct Local {
    id: u64,
    body: Option<Body>,
}
fn current() -> u64 {
    WorkerContext::stats().map_or(0, |s| s.current_id)
}
impl Default for Local {
    fn default() -> Self {
        Self {
            id: current(),
            body: None,
        }
    }
}
impl Drop for Local {
    fn drop(&mut self) {
        drop(self.body.take());
        if self.id != current() {
            BAD_DROPS.fetch_add(1, Ordering::SeqCst);
        }
        DROPS.fetch_add(1, Ordering::SeqCst);
    }
}
struct Fails;
impl Default for Fails {
    fn default() -> Self {
        assert_ne!(
            std::thread::current().name(),
            Some("opus-worker-1"),
            "injected state failure"
        );
        Self
    }
}
fn stats() -> WorkerStats {
    WorkerContext::stats().unwrap_or_default()
}
fn snapshot() -> Value {
    let s = stats();
    assert_eq!(s.current_id, 0);
    json!({"created":s.created,"released":s.released,"destroyed":s.destroyed,
        "retained":s.released.checked_sub(s.destroyed).unwrap()})
}
fn body() -> Body {
    Occt.apply(
        None,
        &Operation::Extrude {
            entities: vec!["a".into(), "b".into(), "c".into(), "d".into()],
            profile: vec![[0., 0.], [48., 0.], [48., 24.], [0., 24.]],
            height: 10.,
        },
    )
    .unwrap()
}
fn use_pool(pool: &Pool<Local>) -> Vec<u64> {
    pool.run(pool.workers(), |_, state| {
        assert_eq!(state.id, current());
        let b = state.body.get_or_insert_with(body);
        let m = Occt.measure(b).unwrap();
        assert!(m.valid && m.solids == 1 && m.faces == 6 && (m.volume - 11520.).abs() < 1e-6);
        state.id
    })
    .unwrap()
}
fn round(n: usize, k: usize, faults: bool, local: bool) -> Value {
    let before = stats();
    let dropped = DROPS.load(Ordering::SeqCst);
    let first = Pool::<Local>::new(n).unwrap();
    let a = use_pool(&first);
    let other = Pool::<Local>::new(k).unwrap();
    let b = use_pool(&other);
    let ids: BTreeSet<_> = a.iter().chain(&b).copied().collect();
    if local {
        assert!(!ids.contains(&0));
        assert_eq!(ids.len(), n + k);
        assert!(ids.first().unwrap() > &before.created);
    } else {
        assert_eq!(ids, BTreeSet::from([0]));
    }
    let mut failures = Vec::new();
    if faults {
        let result = first.run(1, |_, _| panic!("injected task failure"));
        failures.push(result.unwrap_err().to_string());
        assert_eq!(failures[0], "scheduler.worker_panic");
        let cancelled = first
            .run(1, |_, s| {
                let shape = s.body.as_ref().unwrap();
                let original = Occt.serialize(shape).unwrap();
                let op = Operation::Holes {
                    centers: vec![[10., 8.], [20., 8.]],
                    diameter: 4.,
                    depth: None,
                };
                let flag = AtomicBool::new(true);
                let result = with_cancel(&flag, || Occt.apply(Some(shape), &op));
                assert!(result.is_err());
                assert_eq!(original, Occt.serialize(shape).unwrap());
                assert!(
                    Occt.measure(&Occt.apply(Some(shape), &op).unwrap())
                        .unwrap()
                        .valid
                );
                result.is_err()
            })
            .unwrap();
        assert_eq!(cancelled, [true]);
        failures.push("cancelled".to_owned());
        let bad = Pool::<Fails>::new(3);
        let error = bad.err().expect("initialization must fail").to_string();
        assert_eq!(error, "scheduler.worker_init");
        failures.push(error);
    }
    assert_eq!(a, use_pool(&first));
    drop(first);
    let after_first = stats();
    assert_eq!(
        after_first.created - after_first.released,
        if local { k as u64 } else { 0 }
    );
    assert_eq!(b, use_pool(&other));
    drop(other);
    let after = stats();
    assert_eq!(after.released, after.created);
    assert_eq!(
        after.created - before.created,
        if local {
            (n + k + if faults { 3 } else { 0 }) as u64
        } else {
            0
        }
    );
    let drops = DROPS.load(Ordering::SeqCst) - dropped;
    assert_eq!(drops, n + k);
    assert_eq!(BAD_DROPS.load(Ordering::SeqCst), 0);
    json!({"pools":[n,k],"first":a,"second":b,"failures":failures,"drops":drops,
        "live_after_first":after_first.created-after_first.released,"after":snapshot()})
}
fn main() {
    let local = WorkerContext::stats().is_some();
    let opts: Vec<_> = std::env::args().collect();
    if opts.iter().any(|a| a == "--require-local") {
        assert!(local, "missing worker ABI");
    }
    if opts.iter().any(|a| a == "--smoke") {
        println!("{}", round(2, 9, false, local));
        return;
    }
    for line in std::io::stdin().lock().lines() {
        let (n, k, faults): (usize, usize, bool) = serde_json::from_str(&line.unwrap()).unwrap();
        println!("{}", round(n, k, faults, local));
        std::io::stdout().flush().unwrap();
    }
}
