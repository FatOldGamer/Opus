#![forbid(unsafe_code)]
use opus_kernel::{Kernel, Occt};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::error::Error;
use std::ffi::OsString;
use std::fs;
use std::io::{BufReader, Write};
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
    _input: BTreeMap<String, serde::de::IgnoredAny>,
}

#[derive(Serialize)]
struct Response {
    rows: Vec<Row>,
}

#[derive(Serialize)]
struct Row {
    id: String,
    seconds: f64,
    error: Diagnostic,
}

#[derive(Serialize)]
struct Diagnostic {
    #[serde(rename = "type")]
    kind: &'static str,
}

fn dispatch(job: Job) -> Row {
    let start = Instant::now();
    let error = Diagnostic {
        kind: "unsupported",
    };
    Row {
        id: job.id,
        seconds: start.elapsed().as_secs_f64(),
        error,
    }
}

fn run(args: &[OsString]) -> Result<(), Box<dyn Error>> {
    match args {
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
                "usage: opus-contract-adapter REQUEST RESPONSE | --box-brep DX DY DZ FILE".into(),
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
