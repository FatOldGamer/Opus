#![forbid(unsafe_code)]
//! Original single-body C08 files, always operated on in a private directory.
use opus_features::{Part, build};
use opus_kernel::{Kernel, Occt};
use opus_storage::{load, migrate, save};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{error::Error, f64::consts::PI, fs, path::Path};

fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

// Read the stored bytes independently, but only the product interprets them.
fn payload(path: &Path) -> rusqlite::Result<Vec<u8>> {
    Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?.query_row(
        "SELECT payload FROM part",
        [],
        |row| row.get(0),
    )
}

fn rebuild(path: &Path, width: f64) -> Result<Value, Box<dyn Error>> {
    let before = fs::read(path)?;
    let doc = load(path)?;
    let part: Part = serde_json::from_value(serde_json::to_value(&doc)?)?;
    let history = build(&Occt, part.fresh_steps()?, None)?;
    let mut stages = Vec::new();
    for id in history.order() {
        let stage = history.stage(id).ok_or("missing stage")?;
        let proof = stage.evidence(&Occt)?;
        let ports = serde_json::to_vec(&(&proof.encoding, &proof.origin, &proof.names))?;
        stages.push(json!({
            "id": id, "brep_sha256": digest(&proof.brep), "ports_sha256": digest(&ports)
        }));
    }
    assert_eq!(stages.len(), 3);
    let body = history.output().ok_or("missing solid")?;
    let m = Occt.measure(body)?;
    // Through hole R8, full-width rear fillet R4.
    let volume = width * (72. * 12. - 16. + 4. * PI) - 12. * 64. * PI;
    assert!(m.valid && m.solids == 1 && (m.volume - volume).abs() < 1e-7);
    assert_eq!(fs::read(path)?, before);
    Ok(json!({"stages":stages,"volume_mm3":m.volume}))
}

fn check_plate(width: u32) -> Result<(), Box<dyn Error>> {
    let name = format!("plate-{width}.opus");
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/C08/sources");
    let original = fs::read(root.join(&name))?;
    let dir = tempfile::tempdir()?;
    let path = dir.path().join(&name);
    fs::write(&path, &original)?;
    let w = f64::from(width);
    let doc = load(&path)?;
    let data = payload(&path)?;
    let first = rebuild(&path, w)?;
    assert_eq!(original, fs::read(&path)?);

    assert!(migrate(&path)?);
    let migrated = fs::read(&path)?;
    assert_eq!(data, payload(&path)?);
    assert_eq!(doc, load(&path)?);
    assert_eq!(first, rebuild(&path, w)?);
    assert!(!migrate(&path)?);
    assert_eq!(migrated, fs::read(&path)?);

    let new = dir.path().join("saved.opus");
    save(&new, &doc)?;
    assert_eq!(doc, load(&new)?);
    assert_eq!(first, rebuild(&new, w)?);
    assert_eq!(original, fs::read(root.join(&name))?);
    let record = json!({
        "width":width, "geometry":first, "before":digest(&original),
        "after":digest(&migrated), "default":digest(&fs::read(&new)?),
        "original_data":digest(&data), "saved_data":digest(&payload(&new)?)
    });
    println!("OPUS_LEGACY {record}");
    Ok(())
}

#[test]
fn legacy_120_before_and_after_migration() -> Result<(), Box<dyn Error>> {
    check_plate(120)
}

#[test]
fn legacy_121_before_and_after_migration() -> Result<(), Box<dyn Error>> {
    check_plate(121)
}
