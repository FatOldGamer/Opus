#![forbid(unsafe_code)]
//! Create the original file directly, without calling either Opus writer.
use opus_storage::{load, load_v1, migrate, migrate_checked, save, save_v1};
use rusqlite::{Connection, params};
use sha2::{Digest, Sha256};
use std::{fs, io, path::Path};

const INPUT: &str = r#"{
  "title": "Δ", "parameters":[["breedte","120 mm"]],
  "sketch": {
    "points": [{"id":"p.13","x":1.2345678901234567,"y":1.00e-25}],
    "constraints":[],"lines":[],"circles":[],
    "arcs":[{"id":"arc.42"}],"opaque":true
  },
  "profile":["p.13"], "features":[{"id":"feature.17","source":{"name":"top","expected":{"entities":["p.13"]}}}],
  "extra":{"integer":9007199254740993}
}
"#;

fn original(path: &Path, text: &str) {
    let db = Connection::open(path).unwrap();
    db.execute(
        "CREATE TABLE part (format TEXT, payload BLOB, sha256 TEXT)",
        [],
    )
    .unwrap();
    let data = text.as_bytes();
    db.execute(
        "INSERT INTO part VALUES ('opus.part.v1',?1,?2)",
        params![data, format!("{:x}", Sha256::digest(data))],
    )
    .unwrap();
}

#[test]
fn migration_preserves_bytes_and_extensions_and_does_not_repeat() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("migratie.opus");
    original(&path, INPUT);
    let first = fs::read(&path).unwrap();
    let doc = load_v1(&path).unwrap();
    assert_eq!(doc, load(&path).unwrap());
    assert_eq!(first, fs::read(&path).unwrap());
    assert!(migrate(&path).unwrap());
    let second = fs::read(&path).unwrap();
    assert_ne!(first, second);
    assert_eq!(load_v1(&path).unwrap_err().code(), "storage.format");
    assert_eq!(load(&path).unwrap(), doc);
    {
        let db = Connection::open(&path).unwrap();
        let (bytes,format,version):(Vec<u8>,String,i64)=db.query_row(
            "SELECT p.payload,p.format,v.version FROM part p CROSS JOIN schema_version v WHERE component='opus.part'",
            [],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))
        ).unwrap();
        assert_eq!(bytes, INPUT.as_bytes());
        assert_eq!(format, "opus.part.v2");
        assert_eq!(version, 2);
    }
    assert!(!migrate_checked(&path, Some(1), || panic!("must not publish")).unwrap());
    assert_eq!(second, fs::read(&path).unwrap());
    let saved = dir.path().join("saved.opus");
    save(&saved, &doc).unwrap();
    assert_eq!(load_v1(&saved).unwrap_err().code(), "storage.format");
    assert_eq!(
        serde_json::to_value(load(&saved).unwrap()).unwrap(),
        serde_json::from_str::<serde_json::Value>(INPUT).unwrap()
    );
    let export = dir.path().join("v1.opus");
    save_v1(&export, &doc).unwrap();
    assert_eq!(load_v1(&export).unwrap(), doc);
}

#[test]
fn interrupted_or_full_staging_does_not_publish() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("original.opus");
    original(&path, INPUT);
    let first = fs::read(&path).unwrap();
    let full =
        migrate_checked(&path, Some(1), || panic!("full disk must prevent commit")).unwrap_err();
    assert_eq!(full.code(), "storage.full");
    assert_eq!(first, fs::read(&path).unwrap());
    let stop = migrate_checked(&path, None, || {
        assert_eq!(first, fs::read(&path)?);
        Err(io::ErrorKind::Interrupted.into())
    })
    .unwrap_err();
    assert_eq!(stop.code(), "storage.interrupted");
    assert_eq!(first, fs::read(&path).unwrap());
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
fn migration_does_not_replace_an_intervening_edit() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("original.opus");
    original(&path, INPUT);
    let mut edit = load(&path).unwrap();
    edit.title = "nieuwer".into();
    let changed = migrate_checked(&path, None, || {
        save_v1(&path, &edit).unwrap();
        Ok(())
    })
    .unwrap_err();
    assert_eq!(changed.code(), "storage.changed");
    assert_eq!(load_v1(&path).unwrap(), edit);
}

#[test]
fn faulty_or_unrecognized_files_are_not_rewritten() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("invalid.opus");
    original(&path, "{}");
    let before = fs::read(&path).unwrap();
    assert_eq!(migrate(&path).unwrap_err().code(), "storage.document");
    assert_eq!(before, fs::read(&path).unwrap());
    for (i, (v2, sql, code)) in [
        (false, "UPDATE part SET payload=X'00'", "storage.checksum"),
        (
            false,
            "UPDATE part SET format='opus.part.v2'",
            "storage.format",
        ),
        (
            false,
            "ALTER TABLE part ADD COLUMN newer BLOB",
            "storage.format",
        ),
        (false, "CREATE TABLE unknown (data BLOB)", "storage.format"),
        (
            true,
            "UPDATE schema_version SET version=3",
            "storage.format",
        ),
        (true, "DELETE FROM schema_version", "storage.format"),
        (true, "DROP TABLE schema_version", "storage.format"),
        (
            true,
            "INSERT INTO schema_version VALUES ('extra',2)",
            "storage.format",
        ),
        (
            true,
            "UPDATE part SET format='opus.part.v1'",
            "storage.format",
        ),
        (
            true,
            "INSERT INTO part SELECT * FROM part",
            "storage.format",
        ),
        (true, "UPDATE part SET sha256='wrong'", "storage.checksum"),
    ]
    .into_iter()
    .enumerate()
    {
        let path = dir.path().join(format!("case-{i}.opus"));
        original(&path, INPUT);
        if v2 {
            assert!(migrate(&path).unwrap());
        }
        Connection::open(&path).unwrap().execute_batch(sql).unwrap();
        let before = fs::read(&path).unwrap();
        assert_eq!(load(&path).unwrap_err().code(), code, "{sql}");
        assert_eq!(migrate(&path).unwrap_err().code(), code, "{sql}");
        assert_eq!(before, fs::read(&path).unwrap(), "{sql}");
    }
}
