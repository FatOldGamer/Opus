#![forbid(unsafe_code)]
//! Compile the production admission logic against Loom's tracked primitives.
use loom::sync;
use loom::thread;

#[path = "../src/budget/admission.rs"]
mod admission;
use admission::{Budget, Gate};

#[test]
fn detached_child_does_not_wait_for_its_parent() {
    loom::model(|| {
        let gate = sync::Arc::new(Gate::new(1));
        let parent = Budget::on(&gate, 1);
        let direct = Budget::on(&gate, 1);
        let active = parent.wave(parent.limit()).unwrap();
        let child = thread::spawn(move || {
            // M5.0 queued a blocking request here, also reproduced from the
            // original budget.rs by bench/loom_before.py.
            assert_eq!(
                direct.direct().err().map(|error| error.kind()),
                Some(std::io::ErrorKind::WouldBlock)
            );
        });
        child.join().unwrap();
        assert_eq!(gate.counts(), (1, 1, 0));
        drop(active);
        assert_eq!(*admission::lock(parent.local()), 0);
        drop(parent.direct().unwrap());
        assert_eq!(gate.counts(), (0, 0, 0));
    });
}

#[test]
fn helpers_and_waiting_waves_conserve_slots() {
    loom::model(|| {
        let gate = sync::Arc::new(Gate::new(2));
        let pool = Budget::on(&gate, 2);
        let other = Budget::on(&gate, 2);
        let first = pool.wave(1).unwrap();
        let child = thread::spawn(move || {
            let _wide = other.wave(2).unwrap();
            assert_eq!(*admission::lock(other.local()), 2);
        });
        let helpers = pool.helpers(1);
        assert_eq!(gate.counts().0, 1 + helpers.count);
        drop(helpers);
        drop(first);
        child.join().unwrap();
        assert_eq!(gate.counts(), (0, 0, 0));
    });
}
