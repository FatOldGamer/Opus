//! M5.5 step 1. The STEP replay is deliberately isolated from production
//! geometry. Both use the product supervisor; no native handles cross a pipe.
#![forbid(unsafe_code)]
use opus_core::publication::{Outcome, Workspace};
use opus_kernel::{
    Body, FrozenBody, Kernel, KernelError, Occt, Operation, WorkerContext, budget::Budget,
    supervision::Process,
};
use opus_scheduler::Pool;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::io::{self, BufRead, BufReader, Write};
use std::path::Path;
use std::process::{ChildStdin, ChildStdout, Command};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::time::{Duration, Instant};

type Replay = Process<Value, Value>;
type K<T> = Result<T, KernelError>;
const PING: Duration = Duration::from_secs(10);

// The two-lane test runs one and only one replay at a time (always lane 0).
// The supervisor's I/O thread reports evidence even when the child dies
// before emitting a terminal reply. Product worker traffic is separate.
static EVENTS: Mutex<Vec<Value>> = Mutex::new(Vec::new());
static ACTIVE: AtomicBool = AtomicBool::new(false);
static PEER: AtomicBool = AtomicBool::new(false);
static READY: AtomicBool = AtomicBool::new(false);

fn exchange(
    writer: &mut ChildStdin,
    reader: &mut BufReader<ChildStdout>,
    payload: Value,
) -> io::Result<Value> {
    if let Some(raw) = payload.as_str() {
        // Forward the original recipe bytes verbatim, including numeric tokens.
        writer.write_all(raw.as_bytes())?;
    } else {
        serde_json::to_writer(&mut *writer, &payload)?;
    }
    writer.write_all(b"\n")?;
    writer.flush()?;
    loop {
        let mut line = String::new();
        if reader.read_line(&mut line)? == 0 {
            return Err(io::Error::from(io::ErrorKind::UnexpectedEof));
        }
        let event: Value = serde_json::from_str(&line)?;
        if event["phase"] == "result" {
            return Ok(event);
        }
        let ready = event["phase"] == "ready";
        EVENTS.lock().unwrap().push(event);
        ACTIVE.store(true, Ordering::Release);
        if ready {
            READY.store(true, Ordering::Release);
        }
    }
}

fn blocker() -> io::Result<()> {
    let mut line = String::new();
    if io::stdin().read_line(&mut line)? == 0
        || serde_json::from_str::<Value>(&line)?["block"] != true
    {
        return Err(io::Error::from(io::ErrorKind::InvalidInput));
    }
    println!("{}", json!({"phase":"ready","pid":std::process::id()}));
    io::stdout().flush()?;
    loop {
        std::thread::park();
    }
}

fn replay(path: &Path) -> K<Replay> {
    Replay::spawn(Command::new(path), exchange)
}

fn ping(child: &mut Replay) -> K<Value> {
    let hello = child.call(json!({"ping":true}), PING, || false)?;
    if hello["ok"] != true || hello["version"] != "8.0.1" {
        return Err(KernelError::WorkerProtocol);
    }
    Ok(json!({"pid":child.pid(),"hello":hello}))
}

fn plate(width: f64) -> K<FrozenBody> {
    let mut b = Occt.apply(
        None,
        &Operation::Extrude {
            entities: ["ab", "bc", "cd", "da"].map(str::to_owned).into(),
            profile: vec![[0., 0.], [width, 0.], [width, 30.], [0., 30.]],
            height: 40.,
        },
    )?;
    b.identify_source("base");
    b.freeze()
}

fn witness(frozen: &FrozenBody) -> K<Value> {
    let b = Body::thaw(frozen)?;
    let bytes = Occt.serialize(&b)?;
    let ports = b.ports()?;
    Ok(
        json!({"identity":Occt.identity(),"measurement":Occt.measure(&b)?,
        "brep_sha256":format!("{:x}", Sha256::digest(&bytes)), "bytes":bytes.len(),
        "ports_sha256":format!("{:x}",Sha256::digest(serde_json::to_vec(&ports).unwrap())),
        "ports":ports}),
    )
}

fn drill(previous: &FrozenBody) -> K<FrozenBody> {
    let base = Body::thaw(previous)?;
    let b = Occt.apply(
        Some(&base),
        &Operation::Holes {
            centers: vec![[10., 15.]],
            diameter: 4.,
            depth: None,
        },
    )?;
    b.freeze()
}

fn independent(start: Instant) -> K<Value> {
    while !ACTIVE.load(Ordering::Acquire) && start.elapsed() < PING {
        std::thread::sleep(Duration::from_micros(100));
    }
    let signalled = ACTIVE.load(Ordering::Acquire);
    let begun = start.elapsed().as_micros();
    PEER.store(true, Ordering::Release);
    let body = plate(35.)?;
    let result = witness(&body)?;
    Ok(
        json!({"begun_us":begun,"end_us":start.elapsed().as_micros(),
        "after_first_event":signalled,"body":result}),
    )
}

#[derive(Default)]
struct Lane {
    next: Option<Replay>,
}

enum Refusal {
    Operation(String),
    Supervisor(KernelError),
    NoBodyOnReplaySuccess,
}

fn exercise(lane: &mut Lane, exe: &Path, job: &Value, start: Instant) -> K<Value> {
    let kind = job["kind"].as_str().unwrap();
    let space = Workspace::new("base".to_owned(), plate(20.)?);
    let prior = space.current();
    let before = witness(&prior.value)?;
    let request = space.begin(job["id"].as_str().unwrap().to_owned());
    let token = request.cancellation();
    let (mut child, payload, limit, initial) = if kind == "case" {
        let mut child = match lane.next.take() {
            Some(p) => p,
            None => replay(exe)?,
        };
        let hello = ping(&mut child)?;
        (child, job["raw"].clone(), Duration::from_secs(180), hello)
    } else {
        // This is the same guard binary, parked indefinitely after a flushed ACK.
        drop(lane.next.take());
        let mut cmd = Command::new(std::env::current_exe().map_err(|_| KernelError::WorkerStart)?);
        cmd.arg("--block");
        let d = if kind == "cancel" {
            PING
        } else {
            Duration::from_secs(2)
        };
        (
            Replay::spawn(cmd, exchange)?,
            json!({"block":true}),
            d,
            Value::Null,
        )
    };
    let pid = child.pid();
    let mut terminal = Value::Null;
    let mut problem = Value::Null;
    let begun = start.elapsed().as_micros();
    let completed = request.evaluate(|_, _, flag| {
        let reply = child.call(payload, limit, || {
            if kind == "cancel" && READY.load(Ordering::Acquire) && PEER.load(Ordering::Acquire) {
                token.store(true, Ordering::Release);
            }
            flag.load(Ordering::Acquire)
        });
        match reply {
            Ok(raw) => {
                terminal = raw;
                if terminal["ok"] == true {
                    // The forensic helper returns no FrozenBody. Never publish a
                    // substitute, and never count this as an expected refusal.
                    Err(Refusal::NoBodyOnReplaySuccess)
                } else if let Some(code) = terminal["code"].as_str() {
                    Err(Refusal::Operation(code.to_owned()))
                } else {
                    Err(Refusal::Supervisor(KernelError::WorkerProtocol))
                }
            }
            Err(e) => {
                problem = json!({"error":format!("{e:?}"),"exit":match e {
                    KernelError::WorkerExited(code)=>code,_=>None
                }});
                Err(Refusal::Supervisor(e))
            }
        }
    });
    let end = start.elapsed().as_micros();
    let (status, publication) = match space.finish(completed) {
        Outcome::Committed => ("unexpected_commit", "committed"),
        Outcome::Superseded => ("unexpected_supersession", "superseded"),
        Outcome::Cancelled => ("cancelled", "cancelled"),
        Outcome::Rejected(Refusal::NoBodyOnReplaySuccess) => ("success", "no_replay_body"),
        Outcome::Rejected(Refusal::Operation(code)) if code != "ok" && !code.is_empty() => {
            ("operation_refused", "rejected")
        }
        Outcome::Rejected(Refusal::Supervisor(KernelError::WorkerExited(_))) => {
            ("process_exit", "rejected")
        }
        Outcome::Rejected(Refusal::Supervisor(KernelError::TimedOut)) => ("timeout", "rejected"),
        Outcome::Rejected(_) => ("other_error", "rejected"),
    };
    drop(child); // reap/join before reading final trace or replacing the child
    let events = std::mem::take(&mut *EVENTS.lock().unwrap());
    let current = space.current();
    let after = witness(&current.value)?;

    let mut replacement = replay(exe)?;
    let new_hello = ping(&mut replacement)?;
    lane.next = Some(replacement);
    let follow = space
        .begin("hole".to_owned())
        .evaluate(|_, v, _| drill(&v.value));
    let committed = matches!(space.finish(follow), Outcome::Committed);
    let last = space.current();
    let edited = witness(&last.value)?;
    Ok(json!({
        "pid":pid,"initial":initial,"events":events,"terminal":terminal,"supervisor":problem,
        "begun_us":begun,"end_us":end,"deadline_ms":limit.as_millis(),
        "status":status,"publication":publication,"token":token.load(Ordering::Acquire),
        "previous":{"revision":prior.revision,"parameters":prior.parameters,"body":before},
        "retained":{"revision":current.revision,"parameters":current.parameters,
            "same_arc":Arc::ptr_eq(&prior,&current),"body":after},
        "replacement":new_hello,
        "next":{"committed":committed,"revision":last.revision,"parameters":last.parameters,"body":edited}
    }))
}

fn run() -> io::Result<()> {
    let arg = std::env::args_os()
        .nth(1)
        .ok_or(io::ErrorKind::InvalidInput)?;
    if arg == "--block" {
        return blocker();
    }
    let exe = Arc::new(std::path::PathBuf::from(arg));
    let budget = Budget::new(2);
    if budget.limit() != 2 {
        return Err(io::Error::other("need two concurrent slots"));
    }
    let pool = Pool::<Lane>::new(2)?;
    let startup = Arc::clone(&exe);
    let hello = pool
        .run(2, move |lane, local| -> K<Value> {
            let custom = WorkerContext::stats().is_some();
            let geometry = witness(&plate(20.)?)?;
            let initial = if lane == 0 {
                let mut p = replay(&startup)?;
                let info = ping(&mut p)?;
                local.next = Some(p);
                info
            } else {
                Value::Null
            };
            Ok(json!({"worker_allocator":custom,"initial":initial,"geometry":geometry}))
        })?
        .into_iter()
        .collect::<K<Vec<_>>>()
        .map_err(io::Error::other)?;
    println!("{}", json!({"lanes":hello,"pid":std::process::id()}));
    io::stdout().flush()?;
    for line in io::stdin().lock().lines() {
        let job: Value = serde_json::from_str(&line?)?;
        if !matches!(job["kind"].as_str(), Some("case" | "cancel" | "deadline"))
            || !job["id"].is_string()
            || (job["kind"] == "case" && !job["raw"].is_string())
        {
            return Err(io::Error::from(io::ErrorKind::InvalidInput));
        }
        let id = job["id"].clone();
        let path = Arc::clone(&exe);
        let start = Instant::now();
        READY.store(false, Ordering::Release);
        ACTIVE.store(false, Ordering::Release);
        PEER.store(false, Ordering::Release);
        EVENTS.lock().unwrap().clear();
        let results = pool.run(2, move |lane, state| {
            let r = if lane == 0 {
                exercise(state, &path, &job, start)
            } else {
                independent(start)
            };
            r.unwrap_or_else(|e| json!({"probe_error":format!("{e:?}")}))
        })?;
        // Acquiring two new slots on the same global gate must succeed. The
        // Python coordinator has a separate watchdog for a stuck supervisor.
        let slots = budget.admit(2)?;
        println!(
            "{}",
            json!({"id":id,"slots_reacquired":slots.len(),
            "worker":results[0],"independent":results[1],"elapsed_us":start.elapsed().as_micros()})
        );
        io::stdout().flush()?;
    }
    Ok(())
}

fn main() -> io::Result<()> {
    run()
}
