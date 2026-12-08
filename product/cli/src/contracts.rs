use opus_core::{Expression, evaluate};
use opus_storage::{Document, load, save, save_checked};
use serde::Deserialize;
use serde_json::{Value, json};
use std::error::Error;
use std::{fs, io};

#[derive(Deserialize)]
struct ParameterCase {
    parameters: Vec<(String, Expression)>,
}

pub fn parameters(case: Value) -> Result<Value, Box<dyn Error>> {
    let case: ParameterCase = serde_json::from_value(case)?;
    Ok(match evaluate(&case.parameters) {
        Ok(values) => json!({"values": values}),
        Err(error) => json!({"error": error}),
    })
}

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
enum Action {
    Roundtrip,
    Corrupt,
    Enospc,
    Interrupt,
}

#[derive(Deserialize)]
struct StorageCase {
    document: Document,
    save_width: Value,
    action: Action,
}

pub fn storage(case: Value) -> Result<Value, Box<dyn Error>> {
    let StorageCase {
        document,
        save_width,
        action,
    } = serde_json::from_value(case)?;
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("part.opus");
    save(&path, &document)?;
    let original = fs::read(&path)?;
    let mut updated = document.clone();
    let width = updated
        .parameters
        .iter_mut()
        .find(|(k, _)| k == "breedte")
        .ok_or("missing width parameter")?;
    width.1 = save_width;
    let result = match action {
        Action::Roundtrip => save(&path, &updated),
        Action::Corrupt => {
            // Damage the stored payload without regenerating the independently stored checksum.
            let broken = dir.path().join("corrupt.opus");
            fs::copy(&path, &broken)?;
            let db = rusqlite::Connection::open(&broken)?;
            db.execute("UPDATE part SET payload = CAST(payload || ' ' AS BLOB)", [])?;
            drop(db);
            load(&broken).map(|_| ())
        }
        Action::Enospc => save_checked(&path, &updated, Some(1), || Ok(())),
        Action::Interrupt => save_checked(&path, &updated, None, || {
            Err(io::ErrorKind::Interrupted.into())
        }),
    };
    let code = result.err().map(|e| e.code());
    let expected = if action == Action::Roundtrip {
        &updated
    } else {
        &document
    };
    let bytes_preserved = action == Action::Roundtrip || original == fs::read(&path)?;
    Ok(json!({"preserved":load(&path)? == *expected && bytes_preserved, "error":code}))
}
