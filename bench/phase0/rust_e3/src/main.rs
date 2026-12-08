#![forbid(unsafe_code)]

mod owner;

use opus_e3_ffi::{Body, Control, Fault, Progress, Spec, Witness, counts, opus_e3_test_panic_feature, panic_count, private_bytes, tick};
use owner::{Owner, Ticket};
use std::{env, f64::consts::PI, fs, path::{Path, PathBuf}, sync::{Arc, mpsc}, thread,
          time::{Duration, Instant}};

const WORKERS: usize = 4;
const MEM_LIMIT: u64 = 2 * 1024 * 1024;
const LIMIT: Duration = Duration::from_secs(30);

struct Work {
    id: usize,
    ticket: Ticket,
    spec: Spec,
    control: Arc<Control>,
}

struct Result {
    job: Work,
    worker: usize,
    body: std::result::Result<Body, Fault>,
    start: u64,
    returned: u64,
    received: u64,
}

struct Pool {
    inlets: Vec<mpsc::Sender<Work>>,
    outlet: mpsc::Receiver<Result>,
    workers: Vec<thread::JoinHandle<()>>,
}

impl Pool {
    fn new() -> Self {
        let (sender, outlet) = mpsc::channel();
        let (mut inlets, mut workers) = (Vec::new(), Vec::new());
        for worker in 0..WORKERS {
            let (send, receive) = mpsc::channel::<Work>();
            inlets.push(send);
            let sender = sender.clone();
            workers.push(thread::spawn(move || {
                for job in receive {
                    let start = tick();
                    let body = Body::build(job.spec, &job.control);
                    let returned = tick();
                    if sender.send(Result { job, worker, body, start, returned, received: 0 }).is_err() { break; }
                }
            }));
        }
        Self { inlets, outlet, workers }
    }

    fn send(&self, worker: usize, job: Work) -> Arc<Control> {
        let observer = Arc::clone(&job.control);
        assert!(self.inlets[worker].send(job).is_ok(), "Native worker unavailable");
        observer
    }

    fn receive(&self) -> Result {
        let mut result = self.outlet.recv_timeout(LIMIT).expect("Native worker timed out");
        result.received = tick();
        result
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        self.inlets.clear();
        for worker in self.workers.drain(..) {
            if worker.join().is_err() { eprintln!("E3 worker terminated unexpectedly"); }
        }
    }
}

fn spec(id: usize) -> Spec {
    Spec { width: 1200. + (id % 4) as f64, first: if id & 4 == 0 { 1.5 } else { 1.65 },
           last: if id & 8 == 0 { 1.5 } else { 1.65 } }
}

fn require_shape(value: &Witness, input: Spec) {
    assert_eq!(value.counts, [1, 157, 150, 20]);
    let bounds = [0., 0., 0., input.width, 80., 12.];
    assert!(bounds.iter().zip(value.bounds).all(|(a, b)| (a - b).abs() < 1e-8));
    let squares = 148. * 1.5f64.powi(2) + input.first.powi(2) + input.last.powi(2);
    let volume = 12. * (80. * input.width - PI * squares) - input.width * (4. - PI);
    assert!((volume - value.volume).abs() < 1e-6, "Independent volume {volume} != {}", value.volume);
    for (index, actual) in value.bores.iter().enumerate() {
        let radius = if index == 0 { input.first } else if index == 149 { input.last } else { 1.5 };
        let expected = [((index / 3) as f64 + 0.5) * input.width / 50., ((index % 3 + 1) * 20) as f64, radius, 0., 12.];
        assert!(expected.iter().zip(actual).all(|(a, b)| (a - b).abs() < 1e-7), "Hole {index} differs");
    }
    assert_eq!(value.cut[0][0], 1, "Hole cut must modify the support face once");
    assert!(value.cut.iter().all(|row| row[5] == 1), "Hole cut must keep all named members");
    assert_eq!(value.fillet[14][5], 0, "Consumed fillet edge must not bind to generated topology");
    assert_eq!(value.fillet[11][5], 1, "Unrelated lower edge must resolve");
}

fn job_row(result: &Result) {
    let job = &result.job;
    let state = job.control.state().0;
    let label = match result.body { Ok(_) => "ok", Err(Fault::Cancelled) => "cancelled", Err(_) => "fault" };
    println!("{{\"kind\":\"job\",\"id\":{},\"worker\":{},\"slot\":{},\"generation\":{},\"spec\":[{},{},{}],\"status\":\"{}\",\"start\":{},\"returned\":{},\"received\":{},\"cut\":{:?}}}",
              job.id, result.worker, job.ticket.slot, job.ticket.generation, job.spec.width, job.spec.first, job.spec.last,
              label, result.start, result.returned, result.received, state);
}

struct Completed { id: usize, ticket: Ticket, payload: Body, native_ns: u64 }

fn finish(result: Result, output: &Path) -> Completed {
    job_row(&result);
    let body = result.body.expect("Full native geometry failed");
    let value = body.witness();
    require_shape(&value, result.job.spec);
    println!("{{\"kind\":\"geometry\",\"id\":{},\"bounds\":{:?},\"volume\":{},\"counts\":{:?},\"bores\":{:?},\"cut_history\":{:?},\"fillet_history\":{:?},\"members\":{:?}}}",
              result.job.id, value.bounds, value.volume, value.counts, value.bores, value.cut, value.fillet, value.members);
    if result.job.id < 4 {
        body.export(&output.join(format!("worker-{}.brep", result.job.id))).expect("Cannot export native result");
    }
    Completed { id: result.job.id, ticket: result.job.ticket, payload: body, native_ns: result.returned - result.start }
}

fn publish(owner: &mut Owner<Body>, result: Completed, expected: bool, active: &[usize]) -> (u64, u64) {
    let before = owner.current(result.ticket.slot).map(|p| p.0);
    let start = tick();
    let accepted = owner.publish(result.ticket, result.payload);
    let end = tick();
    let afterward = owner.current(result.ticket.slot).map(|p| p.0);
    println!("{{\"kind\":\"publish\",\"id\":{},\"slot\":{},\"generation\":{},\"accepted\":{},\"expected\":{},\"start\":{},\"end\":{},\"native_ns\":{},\"active\":{:?},\"previous\":{},\"committed\":{}}}",
              result.id, result.ticket.slot, result.ticket.generation, accepted, expected, start, end, result.native_ns, active,
              before.map_or(0, |t| t.generation), afterward.map_or(0, |t| t.generation));
    assert_eq!(accepted, expected);
    assert_eq!(afterward, if expected { Some(result.ticket) } else { before });
    (start, end)
}

fn work(id: usize, ticket: Ticket) -> Work {
    Work { id, ticket, spec: spec(id), control: Arc::new(Control::new().expect("Cannot allocate cancellation token")) }
}

fn conduct(pool: &Pool, owner: &mut Owner<Body>, waves: usize, output: &Path) {
    let mut held = None;
    for wave in 0..waves {
        let base = wave % 2 * WORKERS;
        let first = wave * WORKERS;
        let controls = [base, base, base + 2, base + 3].into_iter().enumerate()
            .map(|(i, slot)| pool.send(i, work(first + i, owner.begin(slot)))).collect::<Vec<_>>();
        let started = Instant::now();
        loop {
            let status = controls.iter().map(|c| c.state()).collect::<Vec<_>>();
            if status.iter().all(|sample| sample.active()) { break; }
            assert!(started.elapsed() < LIMIT && status.iter().all(|r| r.0[1] == 0), "No four concurrent OCCT booleans");
            thread::sleep(Duration::from_micros(100));
        }
        let overlay = held.take().map(|result| {
            let before = controls.iter().map(|control| control.thread_cycles()).collect::<Vec<_>>();
            let (start, end) = publish(owner, result, true, &(first..first + WORKERS).collect::<Vec<_>>());
            thread::sleep(Duration::from_millis(3));
            let after = controls.iter().map(|control| control.thread_cycles()).collect::<Vec<_>>();
            let observed = tick();
            assert!(controls.iter().all(|c| c.state().active()));
            println!("{{\"kind\":\"overlap_cycles\",\"first_job\":{},\"observed\":{},\"before\":{:?},\"after\":{:?}}}",
                     first, observed, before, after);
            (start, end)
        });
        let mut completed = (0..WORKERS).map(|_| finish(pool.receive(), output)).collect::<Vec<_>>();
        if let Some((start, end)) = overlay {
            assert!(controls.iter().all(|c| { let Progress([a, b, _, _, _, _]) = c.state(); a <= start && end <= b }),
                    "Published interval fell outside a live boolean");
        }
        completed.sort_by_key(|r| r.id);
        held = completed.pop();
        let independent = completed.pop().unwrap();
        let newer = completed.pop().unwrap();
        let older = completed.pop().unwrap();
        publish(owner, newer, true, &[]);
        publish(owner, older, false, &[]);
        publish(owner, independent, true, &[]);
    }
    if let Some(result) = held { publish(owner, result, true, &[]); }
}

fn cancel_during_build(pool: &Pool, owner: &mut Owner<Body>, start_at: usize, waves: usize) {
    let delays = [2, 5, 9, 13, 21, 34];
    for wave in 0..waves {
        let work = (0..WORKERS).map(|lane| {
            let ticket = owner.begin(lane);
            let old = owner.current(lane).map(|p| p.0);
            let id = start_at + wave * WORKERS + lane;
            let status = pool.send(lane, work(id, ticket));
            (ticket, old, id, status)
        }).collect::<Vec<_>>();
        let mut offered = [false; WORKERS];
        let mut returned = 0;
        let started = Instant::now();
        while returned < WORKERS {
            assert!(started.elapsed() < LIMIT, "Native cancellation timed out");
            for (lane, (ticket, _, id, token)) in work.iter().enumerate() {
                let state = token.state();
                let delay = delays[(id - start_at) % delays.len()];
                if !offered[lane] && state.active() && tick() - state.0[0] >= delay * 1_000_000 {
                    let offered_at = token.cancel();
                    if offered_at != 0 {
                        assert!(owner.cancel(*ticket));
                        offered[lane] = true;
                        println!("{{\"kind\":\"cancel_offer\",\"id\":{},\"at\":{},\"delay_ms\":{}}}", id, offered_at, delay);
                    }
                }
            }
            while let Ok(mut result) = pool.outlet.try_recv() {
                result.received = tick();
                job_row(&result);
                let lane = result.worker;
                let Progress([entered, cut_return, checks, request, seen, alert]) = result.job.control.state();
                assert!(offered[lane] && matches!(result.body, Err(Fault::Cancelled))
                        && entered < request && request <= seen && seen <= cut_return && checks > 1 && alert == 1,
                        "Kernel abort evidence missing for job {}", result.job.id);
                let afterward = owner.current(lane).map(|p| p.0);
                assert_eq!(afterward, work[lane].1);
                println!("{{\"kind\":\"cancel_outcome\",\"id\":{},\"previous\":{},\"committed\":{}}}",
                         result.job.id, work[lane].1.map_or(0, |t| t.generation), afterward.map_or(0, |t| t.generation));
                returned += 1;
            }
            if returned < WORKERS { thread::sleep(Duration::from_micros(100)); }
        }
    }
}

fn test_panics(owner: &mut Owner<Body>) {
    for sample in 0..8 {
        let before = owner.current(0).expect("Panic test needs a committed input").0;
        let pending = owner.begin(0);
        let response = opus_e3_test_panic_feature();
        assert_eq!(response, Fault::Panic as u32);
        assert!(owner.cancel(pending));
        assert_eq!(owner.current(0).map(|p| p.0), Some(before));
        println!("{{\"kind\":\"panic\",\"sample\":{},\"status\":{},\"generation\":{},\"committed\":{}}}",
                 sample, response, pending.generation, before.generation);
    }
}

fn check_live(owner: &Owner<Body>, extra: u64) {
    let c = counts();
    assert_eq!(c[0] - c[1], owner.live() + extra, "Detached native Body owner count is inconsistent");
    assert_eq!(c[5], c[6], "Native cancellation token survived all work");
}

fn memory(owner: &mut Owner<Body>, cycles: usize, output: &Path) {
    let source = owner.current(0).unwrap().1.copy(false).expect("Cannot create fixture snapshot");
    source.export(&output.join("lifecycle-input.brep")).expect("Cannot export lifecycle input");
    let beforehand = counts();
    let mut last_half = Vec::with_capacity(cycles / 1_000 + 1);
    let mut classified = [0; 3];
    let memory_begin = private_bytes();
    assert!(memory_begin > 0);
    for index in 1..=cycles {
        let ticket = owner.begin(0);
        let result = source.copy(index % 100 == 0).expect("Native snapshot failed");
        let before = owner.current(0).map(|p| p.0);
        match index % 4 {
            0 | 1 => {
                assert!(owner.publish(ticket, result));
                classified[0] += 1;
            }
            2 => {
                let newer = owner.begin(0);
                assert!(!owner.publish(ticket, result));
                assert!(owner.cancel(newer));
                assert_eq!(owner.current(0).map(|p| p.0), before);
                classified[1] += 1;
            }
            _ => {
                assert!(owner.cancel(ticket));
                assert!(!owner.publish(ticket, result));
                assert_eq!(owner.current(0).map(|p| p.0), before);
                classified[2] += 1;
            }
        }
        if index % 1_000 == 0 || index == cycles {
            check_live(owner, 1);
            let private = private_bytes();
            assert!(private > 0);
            if index >= cycles / 2 { last_half.push(private); }
            println!("{{\"kind\":\"memory\",\"cycle\":{},\"process_private_bytes\":{},\"body_counters\":{:?},\"owner_live\":{}}}",
                     index, private, counts(), owner.live());
        }
    }
    let max = last_half.iter().max().unwrap();
    let min = last_half.iter().min().unwrap();
    let afterward = counts();
    owner.current(0).unwrap().1.export(&output.join("lifecycle-final.brep")).expect("Cannot export lifecycle output");
    println!("{{\"kind\":\"memory_summary\",\"cycles\":{},\"shared_clones\":{},\"deep_clones\":{},\"native_full_builds_in_cycles\":{},\"start_private_bytes\":{},\"second_half_min\":{},\"second_half_max\":{},\"second_half_range\":{},\"predeclared_range_limit\":{},\"flat\":{},\"classified\":{:?}}}",
             cycles, afterward[3] - beforehand[3], afterward[4] - beforehand[4], afterward[2] - beforehand[2], memory_begin,
             min, max, max - min, MEM_LIMIT, max - min <= MEM_LIMIT, classified);
}

fn main() {
    let args: Vec<_> = env::args().skip(1).collect();
    assert_eq!(args.len(), 4, "Usage: opus-e3 <new-output-dir> <full-waves> <cancel-waves> <lifecycle-cycles>");
    let output = PathBuf::from(&args[0]);
    let waves = args[1].parse::<usize>().unwrap();
    let cancellation = args[2].parse::<usize>().unwrap();
    let cycles = args[3].parse::<usize>().unwrap();
    assert!(waves >= 2 && cancellation >= 1 && cycles >= 100);
    fs::create_dir(&output).expect("Choose a new output directory");
    let mut owner = Owner::new(8);
    {
        let pool = Pool::new();
        conduct(&pool, &mut owner, waves, &output);
        cancel_during_build(&pool, &mut owner, waves * WORKERS, cancellation);
    }
    test_panics(&mut owner);
    for id in 0..4 {
        let control = Control::new().unwrap();
        let baseline = Body::build(spec(id), &control).expect("Serial native comparison failed");
        require_shape(&baseline.witness(), spec(id));
        baseline.export(&output.join(format!("serial-{id}.brep"))).expect("Cannot export serial result");
    }
    check_live(&owner, 0);
    memory(&mut owner, cycles, &output);
    check_live(&owner, 0);
    drop(owner);
    let final_counts = counts();
    assert_eq!(final_counts[0], final_counts[1]);
    assert_eq!(final_counts[5], final_counts[6]);
    assert_eq!(panic_count(), 8);
    println!("{{\"kind\":\"final\",\"counters\":{:?},\"caught_panics\":{},\"workers\":{}}}", final_counts, panic_count(), WORKERS);
}
