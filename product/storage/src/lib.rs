#![forbid(unsafe_code)]
//! Single-file SQLite storage for opus.part.v1. Hash the stored bytes before decoding.

use rusqlite::{Connection, ErrorCode, OpenFlags, params};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::io;
use std::path::Path;

const FORMAT: &str = "opus.part.v1";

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

pub fn load(path: &Path) -> Result<Document, Error> {
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut statement = db.prepare("SELECT format, payload, sha256 FROM part LIMIT 2")?;
    let mut rows = statement.query([])?;
    let row = rows.next()?.ok_or(Error::Format)?;
    let format: String = row.get(0)?;
    if format != FORMAT {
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
    let dir = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let stage = tempfile::Builder::new()
        .prefix(".opus-")
        .suffix(".tmp")
        .tempfile_in(dir)?
        .into_temp_path();
    let payload = serde_json::to_vec(doc).map_err(|_| Error::Document)?;
    let checksum = format!("{:x}", Sha256::digest(&payload));
    {
        let mut db = Connection::open_with_flags(&stage, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        db.pragma_update(None, "synchronous", "FULL")?;
        if let Some(limit) = max_pages {
            db.pragma_update(None, "max_page_count", limit)?;
        }
        let tx = db.transaction()?;
        tx.execute(
            "CREATE TABLE part (format TEXT, payload BLOB, sha256 TEXT)",
            [],
        )?;
        tx.execute(
            "INSERT INTO part VALUES (?1, ?2, ?3)",
            params![FORMAT, payload, checksum],
        )?;
        tx.commit()?;
        db.close().map_err(|(_, e)| Error::from(e))?;
    }
    before_publish()?;
    stage.persist(path).map_err(|e| Error::from(e.error))?;
    Ok(())
}
