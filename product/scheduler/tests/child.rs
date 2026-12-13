#![forbid(unsafe_code)]
use opus_kernel::{
    FullOcct, Kernel, KernelError, Occt, Operation, WorkerContext, budget::Budget, with_cancel,
};
use opus_scheduler::Pool;
use std::sync::{atomic::AtomicBool, mpsc};
use std::time::Duration;

fn extrusion() -> Operation {
    Operation::Extrude {
        entities: Vec::new(),
        profile: vec![[0., 0.], [8., 0.], [8., 5.], [0., 5.]],
        height: 2.,
    }
}

fn rejected<T>(r: Result<T, KernelError>) {
    assert!(matches!(r, Err(KernelError::BudgetBusy)));
}

#[test]
fn raw_os_child_fails_promptly_and_the_parent_keeps_its_slot() {
    let budget = Budget::new(usize::MAX);
    let pool = Pool::<()>::new(1).unwrap();
    let shape = Occt.apply(None, &extrusion()).unwrap();
    let before = Occt.serialize(&shape).unwrap();
    let snapshot = shape.freeze().unwrap();

    // An unbound thread has no proof of parentage, even if the global budget
    // has free slots. Only an explicit scheduler admission is allowed to wait.
    let one = budget.admit(1).unwrap();
    rejected(shape.ports());
    rejected(shape.validate());
    rejected(shape.properties());
    rejected(shape.freeze());
    rejected(opus_kernel::Body::thaw(&snapshot));
    rejected(Occt.measure(&shape));
    rejected(FullOcct.serialize(&shape));
    rejected(FullOcct.apply(
        Some(&shape),
        &Operation::Holes {
            centers: vec![[3., 2.]],
            diameter: 1.,
            depth: None,
        },
    ));
    assert!(!Occt.distinct(&shape, &shape));
    drop(one);

    // All process capacity is reserved when the real worker spawns a thread.
    let others = if budget.limit() > 1 {
        budget.admit(budget.limit() - 1).unwrap()
    } else {
        Vec::new()
    };
    pool.run(1, |_, _| {
        let (tx, rx) = mpsc::channel();
        let child = std::thread::spawn(move || {
            // Merely installing a native worker lease or cancellation flag
            // must not masquerade as an inherited compute reservation.
            let _context = WorkerContext::enter().unwrap();
            rejected(Occt.box_brep([1., 2., 3.]));
            rejected(with_cancel(&AtomicBool::new(false), || {
                Occt.apply(None, &extrusion())
            }));
            tx.send(()).unwrap();
        });
        rx.recv_timeout(Duration::from_secs(10))
            .expect("child blocked");
        child.join().unwrap();
        assert!(!Occt.box_brep([1., 2., 3.]).unwrap().is_empty());
    })
    .unwrap();
    drop(others);
    let all = budget.admit(budget.limit()).unwrap();
    drop(all);
    assert_eq!(Occt.serialize(&shape).unwrap(), before);
}
