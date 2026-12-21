#![forbid(unsafe_code)]
//! Read ordered document states from stdin, report actual product observations
//! on stdout and write the corresponding, unmodified B-reps to the batch directory.
#[path = "references/observer.rs"]
mod observer;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    observer::run()
}
