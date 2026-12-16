#![forbid(unsafe_code)]
//! Single-file SQLite storage. Read both generations, publish v2 by default.
//! See docs/opus-part-v2.md for the on-disk contract.

use rusqlite::{Connection, ErrorCode, OpenFlags, params};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::io;
use std::path::Path;

const V1: &str = "opus.part.v1";
const V2: &str = "opus.part.v2";

// Preserve the complete model including feature payloads, provenance and extension fields.
// Interpretation of geometry is the responsibility of the feature and sketch domains.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
pub struct Document {
    pub title: String,
    pub parameters: Vec<(String, Value)>,
    pub sketch: SketchData,
    pub profile: Vec<String>,
    pub features: Vec<Map<String, Value>>,
    #[serde(flatten)]
    extensions: Map<String, Value>,
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
pub struct SketchData {
    pub points: Vec<Map<String, Value>>,
    pub lines: Vec<Map<String, Value>>,
    pub circles: Vec<Map<String, Value>>,
    pub constraints: Vec<Map<String, Value>>,
    #[serde(flatten)]
    extensions: Map<String, Value>,
}

#[derive(Debug)]
pub enum Error {
    Format,
    Checksum,
    Document,
    Full,
    Interrupted,
    Changed,
    Io(io::Error),
    Database(rusqlite::Error),
}

impl Error {
    pub fn code(&self) -> &'static str {
        match self {
            Self::Format => "storage.format",
            Self::Checksum => "storage.checksum",
            Self::Document => "storage.document",
            Self::Full => "storage.full",
            Self::Interrupted => "storage.interrupted",
            Self::Changed => "storage.changed",
            Self::Io(_) => "storage.io",
            Self::Database(_) => "storage.database",
        }
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} ({self:?})", self.code())
    }
}
impl std::error::Error for Error {}

impl From<io::Error> for Error {
    fn from(error: io::Error) -> Self {
        match error.kind() {
            io::ErrorKind::StorageFull => Self::Full,
            io::ErrorKind::Interrupted => Self::Interrupted,
            _ => Self::Io(error),
        }
    }
}

impl From<rusqlite::Error> for Error {
    fn from(error: rusqlite::Error) -> Self {
        match error.sqlite_error_code() {
            Some(ErrorCode::DiskFull) => Self::Full,
            Some(ErrorCode::OperationInterrupted) => Self::Interrupted,
            _ => Self::Database(error),
        }
    }
}

/// The original v1 reader. It checks the marker before decoding and knows
/// nothing about the v2 schema. Kept for explicit compatibility checks.
pub fn load_v1(path: &Path) -> Result<Document, Error> {
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut statement = db.prepare("SELECT format, payload, sha256 FROM part LIMIT 2")?;
    let mut rows = statement.query([])?;
    let row = rows.next()?.ok_or(Error::Format)?;
    let format: String = row.get(0)?;
    if format != V1 {
        return Err(Error::Format);
    }
    let payload: Vec<u8> = row.get(1)?;
    let checksum: String = row.get(2)?;
    if rows.next()?.is_some() {
        return Err(Error::Format);
    }
    if format!("{:x}", Sha256::digest(&payload)) != checksum {
        return Err(Error::Checksum);
    }
    serde_json::from_slice(&payload).map_err(|_| Error::Document)
}

#[derive(Clone, Copy, PartialEq)]
enum Schema {
    V1,
    V2,
}

struct CheckedPart {
    schema: Schema,
    bytes: Vec<u8>,
    document: Document,
}

/// Read the schema and the payload from one SQLite snapshot. Refuse unknown
/// tables/columns instead of silently dropping them in a staged migration.
fn read(path: &Path) -> Result<CheckedPart, Error> {
    let mut db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let tx = db.transaction()?;
    let schema = {
        let mut objects = tx.prepare(
            "SELECT CASE WHEN type = 'table' THEN name ELSE '' END
             FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY name LIMIT 3",
        )?;
        let names = objects
            .query_map([], |row| row.get::<_, String>(0))?
            .collect::<Result<Vec<_>, _>>()?;
        match names.as_slice() {
            [part] if part == "part" => Schema::V1,
            [part, version] if part == "part" && version == "schema_version" => Schema::V2,
            _ => return Err(Error::Format),
        }
    };
    if schema == Schema::V2 {
        let mut statement = tx.prepare("SELECT * FROM schema_version LIMIT 2")?;
        if !statement.column_names().eq(["component", "version"]) {
            return Err(Error::Format);
        }
        let mut rows = statement.query([])?;
        let row = rows.next()?.ok_or(Error::Format)?;
        if row.get_ref(0)?.as_str() != Ok("opus.part")
            || row.get_ref(1)?.as_i64() != Ok(2)
            || rows.next()?.is_some()
        {
            return Err(Error::Format);
        }
    }
    let mut statement = tx.prepare("SELECT * FROM part LIMIT 2")?;
    if !statement.column_names().eq(["format", "payload", "sha256"]) {
        return Err(Error::Format);
    }
    let mut rows = statement.query([])?;
    let row = rows.next()?.ok_or(Error::Format)?;
    let marker = if schema == Schema::V1 { V1 } else { V2 };
    if row.get_ref(0)?.as_str() != Ok(marker) {
        return Err(Error::Format);
    }
    let bytes = row
        .get_ref(1)?
        .as_blob()
        .map_err(|_| Error::Format)?
        .to_vec();
    let checksum = row
        .get_ref(2)?
        .as_str()
        .map_err(|_| Error::Format)?
        .to_owned();
    if rows.next()?.is_some() {
        return Err(Error::Format);
    }
    if format!("{:x}", Sha256::digest(&bytes)) != checksum {
        return Err(Error::Checksum);
    }
    let document = serde_json::from_slice(&bytes).map_err(|_| Error::Document)?;
    Ok(CheckedPart {
        schema,
        bytes,
        document,
    })
}

/// Reading never upgrades the file.
pub fn load(path: &Path) -> Result<Document, Error> {
    Ok(read(path)?.document)
}

/// Upgrade a validated v1 file in place. A validated v2 file is a no-op.
pub fn migrate(path: &Path) -> Result<bool, Error> {
    migrate_checked(path, None, || Ok(()))
}

/// Keep the exact v1 bytes. Decoding validates the model but is not a
/// serialization step, even for an old file with unknown extension fields.
pub fn migrate_checked(
    path: &Path,
    max_pages: Option<u32>,
    before_publish: impl FnOnce() -> io::Result<()>,
) -> Result<bool, Error> {
    let part = read(path)?;
    if part.schema == Schema::V2 {
        return Ok(false);
    }
    stage_payload(path, Schema::V2, &part.bytes, max_pages, || {
        before_publish()?;
        // An intervening save must not be overwritten by this older snapshot.
        // As with save(), the caller serializes writers at the final rename.
        let current = read(path)?;
        if current.schema != Schema::V1 || current.bytes != part.bytes {
            return Err(Error::Changed);
        }
        Ok(())
    })?;
    Ok(true)
}

/// Export for a reader that only understands v1.
pub fn save_v1(path: &Path, doc: &Document) -> Result<(), Error> {
    let bytes = serde_json::to_vec(doc).map_err(|_| Error::Document)?;
    stage_payload(path, Schema::V1, &bytes, None, || Ok(()))
}

pub fn save(path: &Path, doc: &Document) -> Result<(), Error> {
    save_checked(path, doc, None, || Ok(()))
}

/// The page limit bounds the staging database. The checkpoint runs after close and before publication.
pub fn save_checked(
    path: &Path,
    doc: &Document,
    max_pages: Option<u32>,
    before_publish: impl FnOnce() -> io::Result<()>,
) -> Result<(), Error> {
    let bytes = serde_json::to_vec(doc).map_err(|_| Error::Document)?;
    stage_payload(
        path,
        Schema::V2,
        &bytes,
        max_pages,
        || Ok(before_publish()?),
    )
}

fn stage_payload(
    path: &Path,
    schema: Schema,
    payload: &[u8],
    max_pages: Option<u32>,
    before_publish: impl FnOnce() -> Result<(), Error>,
) -> Result<(), Error> {
    let dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let stage = tempfile::Builder::new()
        .prefix(".opus-")
        .suffix(".tmp")
        .tempfile_in(dir)?
        .into_temp_path();
    let checksum = format!("{:x}", Sha256::digest(payload));
    {
        let mut db = Connection::open_with_flags(&stage, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        db.pragma_update(None, "synchronous", "FULL")?;
        if let Some(limit) = max_pages {
            db.pragma_update(None, "max_page_count", limit)?;
        }
        let tx = db.transaction()?;
        let format = match schema {
            Schema::V1 => {
                tx.execute(
                    "CREATE TABLE part (format TEXT, payload BLOB, sha256 TEXT)",
                    [],
                )?;
                V1
            }
            Schema::V2 => {
                tx.execute_batch(
                    "CREATE TABLE schema_version(component TEXT PRIMARY KEY NOT NULL, version INTEGER NOT NULL);
                     INSERT INTO schema_version VALUES ('opus.part', 2);
                     CREATE TABLE part(format TEXT NOT NULL, payload BLOB NOT NULL, sha256 TEXT NOT NULL);",
                )?;
                V2
            }
        };
        tx.execute(
            "INSERT INTO part VALUES (?1, ?2, ?3)",
            params![format, payload, checksum],
        )?;
        tx.commit()?;
        db.close().map_err(|(_, e)| Error::from(e))?;
    }
    before_publish()?;
    stage.persist(path).map_err(|e| Error::from(e.error))?;
    Ok(())
}
