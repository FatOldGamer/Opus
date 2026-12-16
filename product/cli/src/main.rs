#![forbid(unsafe_code)]
use opus_kernel::{Kernel, Occt};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
mod c06;
mod c08;
mod contracts;
mod cutoff;
mod parts;
mod publication;
mod sketch;
use serde_json::Value;
use std::error::Error;
use std::ffi::OsString;
use std::fs;
use std::io::{BufReader, Write};
use std::path::Path;
use std::process::ExitCode;
use std::time::Instant;

#[derive(Deserialize)]
struct Request {
    schema: u32,
    seed: u64,
    jobs: Vec<Job>,
}

#[derive(Deserialize)]
struct Job {
    id: String,
    #[serde(rename = "case")]
    input: Value,
}

#[derive(Serialize)]
struct Response {
    rows: Vec<Row>,
}

#[derive(Serialize)]
struct Row {
    id: String,
    seconds: f64,
    #[serde(flatten)]
    outcome: Outcome,
}

#[derive(Serialize)]
#[serde(rename_all = "lowercase")]
enum Outcome {
    Observed(Value),
    Error(Diagnostic),
}

#[derive(Serialize)]
struct Diagnostic {
    #[serde(rename = "type")]
    kind: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    message: Option<String>,
}

fn dispatch(job: Job) -> Row {
    let start = Instant::now();
    let result = match job.id.split_once('/').map(|(family, _)| family) {
        Some("C01") => Some(contracts::parameters(job.input)),
        Some("C02") => Some(sketch::run(job.input)),
        Some("C03" | "C04") => Some(parts::run(job.input)),
        Some("C05") => Some(cutoff::run(job.input)),
        Some("C06") => Some(c06::run(job.input)),
        Some("C07") => Some(publication::run(job.input)),
        Some("C08") => Some(contracts::storage(job.input)),
        _ => None,
    };
    let outcome = match result {
        Some(Ok(value)) => Outcome::Observed(value),
        Some(Err(e)) => Outcome::Error(Diagnostic {
            kind: "adapter.failure",
            message: Some(e.to_string()),
        }),
        None => Outcome::Error(Diagnostic {
            kind: "unsupported",
            message: None,
        }),
    };
    Row {
        id: job.id,
        seconds: start.elapsed().as_secs_f64(),
        outcome,
    }
}

fn run(args: &[OsString]) -> Result<(), Box<dyn Error>> {
    match args {
        [mode, input] if mode == "--inspect-part" => {
            serde_json::to_writer(std::io::stdout().lock(), &c08::inspect(Path::new(input))?)?;
        }
        [mode, input]
            if mode == "--migrate-part"
                || mode == "--inject-full"
                || mode == "--inject-interrupt" =>
        {
            let path = Path::new(input);
            let changed = if mode == "--inject-full" {
                opus_storage::migrate_checked(path, Some(1), || Ok(()))?
            } else if mode == "--inject-interrupt" {
                opus_storage::migrate_checked(path, None, || {
                    Err(std::io::ErrorKind::Interrupted.into())
                })?
            } else {
                opus_storage::migrate(path)?
            };
            println!("{changed}");
        }
        [mode, input] if mode == "--read-part" || mode == "--read-part-v1" => {
            let doc = if mode == "--read-part-v1" {
                opus_storage::load_v1(Path::new(input))?
            } else {
                opus_storage::load(Path::new(input))?
            };
            serde_json::to_writer(std::io::stdout().lock(), &doc)?;
        }
        [mode, input, output] if mode == "--write-part" || mode == "--write-part-v1" => {
            let doc = serde_json::from_reader(BufReader::new(fs::File::open(input)?))?;
            if mode == "--write-part-v1" {
                opus_storage::save_v1(Path::new(output), &doc)?;
            } else {
                opus_storage::save(Path::new(output), &doc)?;
            }
        }
        [input, output] => {
            let request: Request = serde_json::from_reader(BufReader::new(fs::File::open(input)?))?;
            if request.schema != 1 || request.seed != 1729 {
                return Err("unsupported protocol version or seed".into());
            }
            let response = Response {
                rows: request.jobs.into_iter().map(dispatch).collect(),
            };
            fs::File::create_new(output)?.write_all(&serde_json::to_vec(&response)?)?;
        }
        [mode, dx, dy, dz, output] if mode == "--box-brep" => {
            let dimension = |arg: &OsString| -> Result<f64, Box<dyn Error>> {
                Ok(arg.to_str().ok_or("invalid dimension encoding")?.parse()?)
            };
            let bytes = Occt
                .box_brep([dimension(dx)?, dimension(dy)?, dimension(dz)?])
                .map_err(|error| format!("box_brep: {error:?}"))?;
            fs::File::create_new(output)?.write_all(&bytes)?;
            println!("{:x}", Sha256::digest(&bytes));
        }
        _ => {
            return Err(
                "usage: opus-contract-adapter REQUEST RESPONSE | --box-brep DX DY DZ FILE | --read-part[-v1] FILE | --write-part[-v1] JSON FILE | --migrate-part FILE | --inspect-part FILE".into(),
            );
        }
    }
    Ok(())
}

fn main() -> ExitCode {
    match run(&std::env::args_os().skip(1).collect::<Vec<_>>()) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
    }
}
