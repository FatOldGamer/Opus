#![forbid(unsafe_code)]

#[path = "../../rust_e3/src/owner.rs"]
mod owner;

use opus_e6_ffi::{Body, Control, Fault, PHASES, Spec, Witness, compare_file, counts, lifetimes, pin, tick, trim};
use owner::{Owner, Ticket};
use std::{env, f64::consts::PI, fs, path::Path, sync::mpsc, thread, time::Duration};

const WORKERS: usize = 4;
const WARMUP: usize = 32;

#[derive(Clone, Copy, Default)]
struct Offer {
    phase: Option<usize>,
    checkpoint: u64,
}

struct Job {
    id: usize,
    ticket: Ticket,
    spec: Spec,
    offer: Offer,
    control: Control,
}

struct ResultRow {
    worker: usize,
    job: Job,
    body: Result<Body, Fault>,
    returned_ns: u64,
}

struct Pool {
    senders: Vec<mpsc::Sender<Job>>,
    result: mpsc::Receiver<ResultRow>,
    threads: Vec<thread::JoinHandle<()>>,
}

impl Pool {
    fn new(cores: [u32; WORKERS]) -> Self {
        let (sender, result) = mpsc::channel();
        let mut senders = Vec::new();
        let mut threads = Vec::new();
        for (worker, core) in cores.into_iter().enumerate() {
            let (send, receive) = mpsc::channel::<Job>();
            senders.push(send);
            let sender = sender.clone();
            threads.push(thread::spawn(move || {
                let mask = pin(core);
                println!("{{\"kind\":\"pin\",\"worker\":{worker},\"cpu\":{core},\"mask\":{mask}}}");
                for job in receive {
                    let body = Body::build(job.spec, &job.control);
                    let returned_ns = tick();
                    if sender.send(ResultRow { job, worker, body, returned_ns }).is_err() { break; }
                }
            }));
        }
        Self { senders, result, threads }
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        self.senders.clear();
        for worker in self.threads.drain(..) { worker.join().expect("Worker exited during native evaluation"); }
    }
}

fn small(id: usize) -> Spec {
    Spec { width: 120. + 2. * (id % WORKERS) as f64, first: 1.5, last: 1.5, small: true }
}

fn check_shape(witness: &Witness, input: Spec) {
    assert_eq!(witness.counts, [1, 8, 1, 20]);
    let bounds = [0., 0., 0., input.width, 80., 12.];
    assert!(bounds.iter().zip(witness.bounds).all(|(a, b)| (a - b).abs() < 1e-8));
    let volume = 12. * (80. * input.width - PI * 64.) - input.width * (4. - PI);
    assert!((volume - witness.volume).abs() < 1e-6);
    let expected = [input.width / 3., 40., 8., 0., 12.];
    assert!(expected.iter().zip(witness.bores[149]).all(|(a, b)| (a - b).abs() < 1e-7));
    assert_eq!(witness.cut[0][0], 1);
    assert!(witness.cut.iter().all(|row| row[5] == 1));
    assert_eq!(witness.fillet[14][5], 0);
    assert_eq!(witness.fillet[11][5], 1);
}

fn generation(owner: &Owner<Body>, worker: usize) -> u64 {
    owner.current(worker).map_or(0, |row| row.0.generation)
}

fn wave(pool: &Pool, owner: &mut Owner<Body>, first: usize, work: &[Offer], warmup: bool) {
    for (worker, &offer) in work.iter().enumerate() {
        let id = first + worker;
        let job = Job { id, ticket: owner.begin(worker), spec: small(id), offer,
                        control: Control::new(offer.phase, offer.checkpoint) };
        assert!(pool.senders[worker].send(job).is_ok());
    }
    for _ in work {
        let row = pool.result.recv_timeout(Duration::from_secs(30)).expect("Native worker timed out");
        let received_ns = tick();
        let state = row.job.control.state();
        let old = generation(owner, row.worker);
        let ticket = row.job.ticket;
        let status = match row.body {
            Ok(body) => {
                assert!(row.job.offer.phase.is_none(), "Target phase did not receive its cancellation");
                check_shape(&body.witness(), row.job.spec);
                assert!(owner.publish(ticket, body));
                "ok"
            }
            Err(Fault::Cancelled) => {
                let phase = row.job.offer.phase.expect("Unexpected cancellation");
                assert_eq!(state[3], phase as u64);
                assert!(state[2] > 0 && state[1] >= state[2]);
                assert!(owner.cancel(ticket));
                "cancelled"
            }
            Err(Fault::Kernel) => panic!("OCCT failed job {}", row.job.id),
        };
        let current = generation(owner, row.worker);
        assert_eq!(current, if status == "ok" { ticket.generation } else { old });
        if !warmup {
            let target = row.job.offer.phase.unwrap_or(PHASES);
            println!("{{\"kind\":\"job\",\"id\":{},\"worker\":{},\"target\":{target},\"trigger\":{},\"status\":\"{status}\",\"received_ns\":{received_ns},\"returned_ns\":{},\"previous\":{old},\"committed\":{current},\"state\":{state:?}}}",
                     row.job.id, row.worker, row.job.offer.checkpoint, row.returned_ns);
        }
    }
}

fn snapshot(owner: &Owner<Body>, evaluations: usize, started_ns: u64) {
    let sample = trim();
    assert!(sample[0] != 0 && sample[1] > 0 && sample[2] == 0 && sample[3] != 0, "Win32 heap trim failed: {sample:?}");
    let bodies = counts();
    let scopes = lifetimes();
    assert_eq!(bodies[0] - bodies[1], owner.live());
    assert_eq!(scopes[0], scopes[1]);
    assert!(scopes[3..].chunks_exact(2).all(|count| count[0] == count[1]));
    let finished_ns = tick();
    println!("{{\"kind\":\"memory\",\"evaluations\":{evaluations},\"start_ns\":{started_ns},\"end_ns\":{finished_ns},\"bytes\":{},\"heap\":{sample:?},\"wrapper_counts\":{bodies:?},\"native_counts\":{scopes:?},\"current\":{}}}",
        sample[3], owner.live());
}

fn schedule(path: &Path) -> Vec<Offer> {
    fs::read_to_string(path).expect("Cannot read phase schedule").lines().map(|line| {
        let (phase, trigger) = line.split_once(' ').expect("Expected phase then checkpoint");
        let phase: usize = phase.parse().expect("Phase number");
        let checkpoint = trigger.parse().expect("Checkpoint number");
        assert!(phase <= PHASES);
        Offer { phase: (phase < PHASES).then_some(phase), checkpoint }
    }).collect()
}

fn corpus(directory: &Path) {
    let mut cases: Vec<_> = fs::read_dir(directory).expect("C4 corpus")
        .map(|case| case.expect("Corpus case").path())
        .filter(|case| case.extension().is_some_and(|suffix| suffix == "brep"))
        .collect();
    cases.sort_unstable();
    let warmup = directory.join("plate150-41.brep");
    for _ in 0..2 { let _ = compare_file(&warmup); }
    for path in cases {
        let start = tick();
        let (stock, derived) = compare_file(&path);
        let end = tick();
        let name = path.file_stem().and_then(|name| name.to_str()).expect("Case ID");
        assert!(name.bytes().all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_')));
        println!("{{\"kind\":\"corpus\",\"case\":\"{name}\",\"stock\":{stock},\"derived\":{derived},\"start_ns\":{start},\"end_ns\":{end}}}");
    }
}

fn main() {
    let args: Vec<_> = env::args().skip(1).collect();
    if args[0] == "corpus" {
        corpus(Path::new(&args[1]));
        return;
    }
    let cores: [_; WORKERS] = args[1].split(',').map(|core| core.parse::<u32>().expect("CPU number"))
        .collect::<Vec<_>>().try_into().expect("Four physical cores");
    assert!(cores.iter().all(|cpu| *cpu != 15));
    let (measure_memory, work) = match args[0].as_str() {
        "baseline" => (false, vec![Offer::default(); args[2].parse::<usize>().expect("Count")]),
        "memory" => (true, schedule(Path::new(&args[2]))),
        _ => panic!("Unknown E6 mode"),
    };
    assert!(work.len() >= WORKERS && work.len() % WORKERS == 0);
    let pool = Pool::new(cores);
    let mut owner = Owner::new(WORKERS);
    for index in 0..WARMUP {
        let first = index * WORKERS;
        let offset = first % work.len();
        wave(&pool, &mut owner, first, &work[offset..offset + WORKERS], true);
    }
    if measure_memory { snapshot(&owner, 0, tick()); }
    for (block, group) in work.chunks_exact(WORKERS).enumerate() {
        let start = tick();
        wave(&pool, &mut owner, (block + WARMUP) * WORKERS, group, false);
        if measure_memory { snapshot(&owner, (block + 1) * WORKERS, start); }
    }
    drop(owner);
    drop(pool);
    let bodies = counts();
    let scopes = lifetimes();
    assert_eq!(bodies[0], bodies[1]);
    assert!(scopes[3..].chunks_exact(2).all(|count| count[0] == count[1]));
    assert_eq!(scopes[0], scopes[1]);
    println!("{{\"kind\":\"final\",\"wrapper_counts\":{bodies:?},\"native_counts\":{scopes:?}}}");
}
