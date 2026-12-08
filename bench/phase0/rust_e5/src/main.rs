#![forbid(unsafe_code)]

#[path = "../../rust_e3/src/owner.rs"]
mod owner;

use opus_e5_ffi::{Body, Control, Fault, PHASES, Spec, Witness, counts, lifetimes, tick, trim};
use owner::{Owner, Ticket};
use std::{
    env, f64::consts::PI, fs, path::{Path, PathBuf}, process::ExitCode,
    sync::{Arc, mpsc}, thread, time::Duration,
};

const WORKERS: usize = 4;
const SEED: u64 = 0x4f50_5553_4534_2026;
const TIMEOUT: Duration = Duration::from_secs(30);
const MS: u64 = 1_000_000;

struct Job {
    id: usize,
    ticket: Ticket,
    spec: Spec,
    control: Arc<Control>,
}

struct Finished {
    job: Job,
    worker: usize,
    result: Result<Body, Fault>,
    returned: u64,
}

struct Pool {
    senders: Vec<mpsc::Sender<Job>>,
    results: mpsc::Receiver<Finished>,
    threads: Vec<thread::JoinHandle<()>>,
}

impl Pool {
    fn new() -> Self {
        let (sender, results) = mpsc::channel();
        let mut senders = Vec::new();
        let mut threads = Vec::new();
        for worker in 0..WORKERS {
            let (send, receive) = mpsc::channel::<Job>();
            senders.push(send);
            let sender = sender.clone();
            threads.push(thread::spawn(move || {
                for job in receive {
                    let result = Body::build(job.spec, &job.control);
                    let returned = tick();
                    if sender.send(Finished { job, worker, result, returned }).is_err() { break; }
                }
            }));
        }
        Self { senders, results, threads }
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        self.senders.clear();
        for worker in self.threads.drain(..) { worker.join().expect("E5 worker exited unexpectedly"); }
    }
}

#[derive(Clone, Copy, Default)]
struct Offer {
    delay: Option<u64>,
    target: Option<usize>,
    small: bool,
    repeat: bool,
}

struct Pending {
    control: Arc<Control>,
    offer: Offer,
    attempted: u64,
    accepted: u64,
}

fn spec(id: usize, small: bool, repeat: bool) -> Spec {
    let id = if repeat { 1 } else { id };
    let width = if small { 120. + 2. * (id % 4) as f64 } else { 1200. + (id % 4) as f64 };
    Spec { width, first: if id & 4 == 0 { 1.5 } else { 1.65 },
           last: if id & 8 == 0 { 1.5 } else { 1.65 }, small }
}

fn check_shape(witness: &Witness, input: Spec) {
    let holes = if input.small { 1 } else { 150 };
    assert_eq!(witness.counts, [1, 7 + holes, holes, 20]);
    let bounds = [0., 0., 0., input.width, 80., 12.];
    assert!(bounds.iter().zip(witness.bounds).all(|(a, b)| (a - b).abs() < 1e-8));
    let squares = if input.small { 64. } else { 148. * 1.5f64.powi(2) + input.first.powi(2) + input.last.powi(2) };
    let volume = 12. * (80. * input.width - PI * squares) - input.width * (4. - PI);
    assert!((volume - witness.volume).abs() < 1e-6);
    if input.small {
        let expected = [input.width / 3., 40., 8., 0., 12.];
        assert!(expected.iter().zip(witness.bores[149]).all(|(a, b)| (a - b).abs() < 1e-7));
    } else {
        for (index, actual) in witness.bores.iter().enumerate() {
            let radius = if index == 0 { input.first } else if index == 149 { input.last } else { 1.5 };
            let expected = [((index / 3) as f64 + 0.5) * input.width / 50., ((index % 3 + 1) * 20) as f64, radius, 0., 12.];
            assert!(expected.iter().zip(actual).all(|(a, b)| (a - b).abs() < 1e-7));
        }
    }
    assert_eq!(witness.cut[0][0], 1);
    assert!(witness.cut.iter().all(|row| row[5] == 1));
    assert_eq!(witness.fillet[14][5], 0);
    assert_eq!(witness.fillet[11][5], 1);
}

fn generation(owner: &Owner<Body>, worker: usize) -> u64 {
    owner.current(worker).map_or(0, |row| row.0.generation)
}

fn optional(value: Option<u64>) -> String {
    value.map_or_else(|| "null".into(), |number| number.to_string())
}

fn finish(owner: &mut Owner<Body>, complete: Finished, pending: Pending, cohort: &str) -> bool {
    let received = tick();
    let state = complete.job.control.state();
    let worker = complete.worker;
    let previous = generation(owner, worker);
    let ticket = complete.job.ticket;
    let status = match complete.result {
        Ok(body) => {
            assert_eq!(state[2], 0);
            check_shape(&body.witness(), complete.job.spec);
            assert!(owner.publish(ticket, body));
            "ok"
        }
        Err(Fault::Cancelled) => {
            assert!(state[2] > 0 && state[1] >= state[2] && state[3] < PHASES as u64);
            assert!(owner.cancel(ticket));
            "cancelled"
        }
        Err(Fault::Kernel) => panic!("Unexpected E5 kernel fault {}", complete.job.id),
    };
    let committed = generation(owner, worker);
    assert_eq!(committed, if status == "ok" { ticket.generation } else { previous });
    println!("{{\"kind\":\"job\",\"cohort\":\"{cohort}\",\"id\":{},\"worker\":{worker},\"status\":\"{status}\",\"requested_delay_ns\":{},\"target\":{},\"attempted\":{},\"accepted\":{},\"returned\":{},\"received\":{received},\"generation\":{},\"previous\":{previous},\"committed\":{committed},\"state\":{state:?}}}",
        complete.job.id, optional(pending.offer.delay), optional(pending.offer.target.map(|target| target as u64)),
        pending.attempted, pending.accepted, complete.returned, ticket.generation);
    status == "cancelled"
}

fn wave(pool: &Pool, owner: &mut Owner<Body>, first: usize, work: &[(usize, Offer)], cohort: &str) -> usize {
    let mut pending: [Option<Pending>; WORKERS] = std::array::from_fn(|_| None);
    for &(worker, offer) in work {
        let id = first + worker;
        let control = Arc::new(Control::new(offer.target));
        let job = Job { id, ticket: owner.begin(worker), spec: spec(id, offer.small, offer.repeat), control: Arc::clone(&control) };
        pending[worker] = Some(Pending { control, offer, attempted: 0, accepted: 0 });
        assert!(pool.senders[worker].send(job).is_ok());
    }
    let deadline = tick() + TIMEOUT.as_nanos() as u64;
    let mut finished = 0;
    let mut cancelled = 0;
    while finished < work.len() {
        let current = tick();
        assert!(current < deadline, "E5 work timed out");
        let mut wait = Duration::from_millis(100);
        for item in pending.iter_mut().flatten() {
            let Some(delay) = item.offer.delay else { continue };
            if item.attempted != 0 { continue; }
            let start = item.control.started();
            if start == 0 {
                wait = wait.min(Duration::from_micros(100));
            } else if current >= start + delay {
                item.attempted = current;
                item.accepted = item.control.cancel();
            } else {
                wait = wait.min(Duration::from_nanos(start + delay - current));
            }
        }
        match pool.results.recv_timeout(wait) {
            Ok(result) => {
                let observed = pending[result.worker].take().expect("Unexpected worker completion");
                cancelled += usize::from(finish(owner, result, observed, cohort));
                finished += 1;
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {}
            Err(mpsc::RecvTimeoutError::Disconnected) => panic!("E5 workers all exited"),
        }
    }
    cancelled
}

fn next(random: &mut u64) -> u64 {
    *random ^= *random << 13;
    *random ^= *random >> 7;
    *random ^= *random << 17;
    *random
}

fn offsets(random: &mut u64, wave: usize) -> [(usize, Offer); WORKERS] {
    std::array::from_fn(|worker| {
        let delay = if worker == wave % WORKERS { None } else {
            Some(next(random) % (700 * MS + 1))
        };
        (worker, Offer { delay, ..Offer::default() })
    })
}

fn checkpoint(owner: &Owner<Body>, measured: usize) {
    let sample = trim();
    let counts = counts();
    let lives = lifetimes();
    assert!(sample[0] != 0 && sample[1] > 0 && sample[2] == 0 && sample[3] != 0, "Heap compaction failed {sample:?}");
    assert_eq!(counts[0] - counts[1], owner.live());
    assert_eq!(lives[0], lives[1]);
    for item in lives[3..].chunks_exact(2) { assert_eq!(item[0], item[1]); }
    println!("{{\"kind\":\"memory\",\"evaluations\":{measured},\"bytes\":{},\"before_trim_bytes\":{},\"heaps_trimmed\":{},\"wrapper_counts\":{counts:?},\"native_counts\":{lives:?},\"current\":{}}}",
        sample[3], sample[0], sample[1], owner.live());
}

fn cancellation(pool: &Pool, owner: &mut Owner<Body>, measured: usize) {
    let mut random = SEED;
    let regular: [_; WORKERS] = std::array::from_fn(|worker| (worker, Offer::default()));
    let mut first = 0;
    for _ in 0..4 {
        wave(pool, owner, first, &regular, "warmup");
        first += WORKERS;
    }
    let mut random_cancels = 0;
    for index in 0..measured {
        random_cancels += wave(pool, owner, first, &offsets(&mut random, index), "measured");
        first += WORKERS;
    }
    if measured >= 125 {
        for index in measured..measured + 128 {
            if random_cancels >= 200 { break; }
            random_cancels += wave(pool, owner, first, &offsets(&mut random, index), "random_extra");
            first += WORKERS;
        }
        assert!(random_cancels >= 200, "Too few admitted randomly timed requests");
    }
    for repetition in 0..4 {
        for start in (0..PHASES).step_by(WORKERS) {
            let work: Vec<_> = (start..(start + WORKERS).min(PHASES))
                .map(|phase| (phase % WORKERS, Offer { target: Some(phase), ..Offer::default() })).collect();
            let n = wave(pool, owner, first + repetition % 2, &work, "phase_entry");
            assert_eq!(n, work.len());
            first += WORKERS * 2;
        }
    }
}

fn memory(pool: &Pool, owner: &mut Owner<Body>, waves: usize) {
    const WARMUP: usize = 32;
    for index in 0..WARMUP + waves {
        if index == WARMUP { checkpoint(owner, 0); }
        let work: [_; WORKERS] = std::array::from_fn(|worker| {
            let target = (worker == index % WORKERS).then_some(3);
            (worker, Offer { small: true, target, ..Offer::default() })
        });
        assert_eq!(wave(pool, owner, index * WORKERS, &work, if index < WARMUP { "warmup" } else { "memory" }), 1);
        if index >= WARMUP { checkpoint(owner, (index + 1 - WARMUP) * WORKERS); }
    }
}

fn parity(pool: &Pool, owner: &mut Owner<Body>, output: &Path, waves: usize) {
    let work: [_; WORKERS] = std::array::from_fn(|worker| (worker, Offer { repeat: true, ..Offer::default() }));
    for index in 0..waves {
        assert_eq!(wave(pool, owner, index * WORKERS, &work, "parity"), 0);
        for worker in 0..WORKERS {
            let (_, body) = owner.current(worker).expect("Missing parity result");
            let id = index * WORKERS + worker;
            body.export(&output.join(format!("body-{id}.brep")));
            let value = body.witness();
            println!("{{\"kind\":\"parity\",\"worker\":{worker},\"id\":{id},\"members\":{:?},\"cut\":{:?},\"fillet\":{:?}}}",
                     value.members, value.cut, value.fillet);
        }
    }
    for small in [true, false] {
        let work: [_; WORKERS] = std::array::from_fn(|worker| (worker, Offer { small, ..Offer::default() }));
        assert_eq!(wave(pool, owner, (waves + usize::from(small)) * WORKERS, &work, "oracle"), 0);
        for worker in 0..WORKERS {
            let (_, body) = owner.current(worker).expect("Missing independent validation witness");
            assert!(body.stock_validates());
            for defect in 0..3 {
                let (stock, derived) = body.validation_verdicts(defect);
                assert_eq!(stock, derived);
                assert_eq!(stock, defect == 0, "The fixture failed to introduce defect {defect}");
                println!("{{\"kind\":\"validation_oracle\",\"small\":{small},\"worker\":{worker},\"defect\":{defect},\"stock\":{stock},\"derived\":{derived}}}");
            }
        }
    }
}

fn main() -> ExitCode {
    let args: Vec<_> = env::args().skip(1).collect();
    let output = PathBuf::from(args.first().expect("Provide an evidence directory"));
    let mode = args.get(1).expect("Choose cancellation, memory or parity");
    let waves = |default| args.get(2).map_or(default, |n| n.parse().expect("Positive waves"));
    fs::create_dir_all(&output).expect("Create evidence directory");
    let pool = Pool::new();
    let mut owner = Owner::new(WORKERS);
    match mode.as_str() {
        "cancellation" => cancellation(&pool, &mut owner, waves(128)),
        "memory" => memory(&pool, &mut owner, waves(1250)),
        "parity" => parity(&pool, &mut owner, &output, waves(13)),
        _ => panic!("Unknown E5 mode"),
    }
    drop(owner);
    drop(pool);
    let counts = counts();
    let lives = lifetimes();
    assert_eq!(counts[0], counts[1]);
    assert_eq!(lives[0], lives[1]);
    for item in lives[3..].chunks_exact(2) { assert_eq!(item[0], item[1]); }
    println!("{{\"kind\":\"final\",\"wrapper_counts\":{counts:?},\"native_counts\":{lives:?}}}");
    ExitCode::SUCCESS
}
