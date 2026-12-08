"""Immutable source revisions and atomic release manifests in a local catalogue."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
from tempfile import NamedTemporaryFile, TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


class ReleaseError(ValueError):
    pass


class Cancelled(ReleaseError):
    pass


def checkpoint(cancel):
    if cancel is not None and cancel():
        raise Cancelled('Vrijgave geannuleerd')


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False,
                      allow_nan=False).encode('utf-8')


DDL = '''
CREATE TABLE IF NOT EXISTS chunk (digest TEXT PRIMARY KEY, payload BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS object (digest TEXT PRIMARY KEY, bytes INTEGER NOT NULL, inventory TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS revision (id INTEGER PRIMARY KEY, document TEXT NOT NULL,
    parent INTEGER REFERENCES revision(id), object TEXT NOT NULL REFERENCES object(digest), format TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS head (document TEXT PRIMARY KEY, revision INTEGER NOT NULL REFERENCES revision(id));
CREATE TABLE IF NOT EXISTS release (id TEXT PRIMARY KEY, source INTEGER NOT NULL REFERENCES revision(id),
    manifest BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS artifact (release TEXT NOT NULL REFERENCES release(id), name TEXT NOT NULL,
    object TEXT NOT NULL REFERENCES object(digest), PRIMARY KEY (release, name));
'''
CHUNK_BYTES = 256 * 1024
FORMATS = {'.opus', '.opusasm', '.step', '.stp'}


@dataclass(frozen=True)
class Revision:
    id: int
    document: str
    parent: int | None
    digest: str
    format: str


def _safe_name(name):
    if '\\' in name or '\0' in name or ':' in name:
        raise ReleaseError('Ongeldige pakketnaam')
    path = PurePosixPath(name)
    if not name or path.is_absolute() or '..' in path.parts or str(path) != name or name == '.':
        raise ReleaseError('Ongeldige pakketnaam')


def source_bytes(path):
    path = Path(path).resolve()
    suffix = path.suffix.lower()
    if suffix not in FORMATS:
        raise ReleaseError('Kies een .opus-, .opusasm- of STEP-bron')
    if suffix in ('.step', '.stp'):
        return path.read_bytes(), '.step'
    with TemporaryDirectory(prefix='opus-pin-') as folder:
        copy = Path(folder) / ('source' + suffix)
        try:
            with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)) as source:
                with closing(sqlite3.connect(copy)) as dest:
                    source.backup(dest)
                    table, format_ = ('part', 'opus.part.v1') if suffix == '.opus' else ('project', 'opus.assembly.v1')
                    if dest.execute(f'SELECT format FROM {table} LIMIT 2').fetchall() != [(format_,)]:
                        raise ReleaseError('Opus-bronformaat komt niet overeen met het bestandstype')
            return copy.read_bytes(), suffix
        except sqlite3.Error as error:
            raise ReleaseError(f'Bron vastleggen mislukt: {error}') from error


class Vault:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            db.executescript(DDL)

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=FULL')
            yield db

    @staticmethod
    def _write_object(db, payload, cancel=None):
        digest = sha256(payload).hexdigest()
        if db.execute('SELECT 1 FROM object WHERE digest=?', (digest,)).fetchone():
            return digest
        inventory = []
        for offset in range(0, len(payload), CHUNK_BYTES):
            checkpoint(cancel)
            block = payload[offset:offset + CHUNK_BYTES]
            name = sha256(block).hexdigest()
            db.execute('INSERT OR IGNORE INTO chunk VALUES (?, ?)', (name, block))
            inventory.append(name)
        db.execute('INSERT INTO object VALUES (?, ?, ?)', (digest, len(payload), json_bytes(inventory)))
        return digest

    @staticmethod
    def _read_object(db, digest, cancel=None):
        row = db.execute('SELECT bytes, inventory FROM object WHERE digest=?', (digest,)).fetchone()
        if row is None:
            raise ReleaseError(f'Vastgelegd object ontbreekt ({digest[:12]})')
        size, inventory = row
        data = bytearray()
        for name in json.loads(inventory):
            checkpoint(cancel)
            row = db.execute('SELECT payload FROM chunk WHERE digest=?', (name,)).fetchone()
            if row is None or sha256(row[0]).hexdigest() != name:
                raise ReleaseError(f'Vastgelegd bestandsblok ontbreekt of is beschadigd ({name[:12]})')
            data.extend(row[0])
        if len(data) != size or sha256(data).hexdigest() != digest:
            raise ReleaseError('De controlehash van het volledige object klopt niet')
        return bytes(data)

    def head(self, document):
        with self._connection() as db:
            row = db.execute('SELECT revision FROM head WHERE document=?', (document,)).fetchone()
        return None if row is None else row[0]

    def pin(self, path, document, *, expected=None, cancel=None):
        if not isinstance(document, str) or not document.strip():
            raise ReleaseError('Geef de bron een herkenbare documentnaam')
        checkpoint(cancel)
        payload, format_ = source_bytes(path)
        if format_ == '.step':
            from .step import read_step

            with TemporaryDirectory(prefix='opus-step-pin-') as folder:
                staged = Path(folder) / 'source.step'
                staged.write_bytes(payload)
                read_step(staged, cancel=cancel)
        try:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT revision FROM head WHERE document=?', (document,)).fetchone()
                head = row[0] if row else None
                if head != expected:
                    raise ReleaseError(f'Revisieconflict voor {document}: huidige versie {head}')
                digest = self._write_object(db, payload, cancel)
                if head is not None:
                    prior = db.execute('SELECT object,format,parent FROM revision WHERE id=?', (head,)).fetchone()
                    if prior[:2] == (digest, format_):
                        checkpoint(cancel)
                        return Revision(head, document, prior[2], digest, format_)
                revision = db.execute('INSERT INTO revision(document,parent,object,format) VALUES(?,?,?,?)',
                                      (document, head, digest, format_)).lastrowid
                db.execute('INSERT OR REPLACE INTO head VALUES(?,?)', (document, revision))
                checkpoint(cancel)
        except sqlite3.Error as error:
            raise ReleaseError(f'Bron vastleggen mislukt: {error}') from error
        return Revision(revision, document, head, digest, format_)

    def revision(self, revision):
        with self._connection() as db:
            row = db.execute('SELECT id, document, parent, object, format FROM revision WHERE id=?',
                             (revision,)).fetchone()
        if row is None:
            raise ReleaseError(f'Onbekende revisie {revision}')
        return Revision(*row)

    def history(self, document):
        with self._connection() as db:
            return tuple(Revision(*row) for row in db.execute(
                'SELECT id,document,parent,object,format FROM revision WHERE document=? ORDER BY id', (document,)))

    def revisions(self):
        with self._connection() as db:
            return tuple(Revision(*row) for row in db.execute(
                'SELECT id,document,parent,object,format FROM revision ORDER BY id'))

    @contextmanager
    def materialize(self, revision, cancel=None):
        revision = self.revision(revision) if isinstance(revision, int) else revision
        with self._connection() as db:
            data = self._read_object(db, revision.digest, cancel)
        with TemporaryDirectory(prefix='opus-source-') as folder:
            path = Path(folder) / ('source' + revision.format)
            path.write_bytes(data)
            checkpoint(cancel)
            yield path

    def publish(self, name, source, files, *, profile='drawing', cancel=None, fault=None):
        """Register artifacts and their common source together; return the manifest."""
        _safe_name(name)
        if '/' in name or not files or 'manifest.json' in files:
            raise ReleaseError('Gebruik een unieke vrijgavenaam en een compleet pakket')
        for filename in files:
            _safe_name(filename)
        source = self.revision(source.id)
        try:
            with self._connection() as db, db:
                db.execute('BEGIN IMMEDIATE')
                self._read_object(db, source.digest, cancel)
                inventory = {}
                for filename, data in sorted(files.items()):
                    checkpoint(cancel)
                    digest = self._write_object(db, data, cancel)
                    inventory[filename] = {'sha256': digest, 'bytes': len(data), 'source_revision': source.id}
                    if fault is not None:
                        fault(filename)
                manifest = {'release': name, 'source': {'document': source.document, 'revision': source.id,
                            'sha256': source.digest, 'format': source.format}, 'files': inventory, 'profile': profile}
                db.execute('INSERT INTO release VALUES(?,?,?)', (name, source.id, json_bytes(manifest)))
                db.executemany('INSERT INTO artifact VALUES(?,?,?)',
                               ((name, filename, info['sha256']) for filename, info in inventory.items()))
                checkpoint(cancel)
        except (sqlite3.Error, OSError) as error:
            raise ReleaseError(f'Vrijgave niet opgeslagen: {error}') from error
        return manifest

    def lookup(self, name):
        with self._connection() as db:
            row = db.execute('SELECT manifest FROM release WHERE id=?', (name,)).fetchone()
        return json.loads(row[0]) if row is not None else None

    def artifact(self, name, filename):
        with self._connection() as db:
            row = db.execute('SELECT object FROM artifact WHERE release=? AND name=?', (name, filename)).fetchone()
            if row is None:
                raise ReleaseError(f'Ontbrekend resultaat {filename}')
            return self._read_object(db, row[0])

    def export_zip(self, name, file, *, cancel=None, fault=None):
        manifest = self.lookup(name)
        if manifest is None:
            raise ReleaseError(f'Onbekende vrijgave {name}')
        target = Path(file).resolve()
        with NamedTemporaryFile(prefix='.opus-release-', suffix='.tmp', dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
        try:
            with ZipFile(temporary, 'w', compression=ZIP_DEFLATED, compresslevel=3) as output:
                for filename, info in sorted(manifest['files'].items()):
                    checkpoint(cancel)
                    data = self.artifact(name, filename)
                    if len(data) != info['bytes'] or sha256(data).hexdigest() != info['sha256']:
                        raise ReleaseError('Vrijgave bevat een beschadigd resultaat')
                    output.writestr(ZipInfo(filename), data, compress_type=ZIP_DEFLATED)
                    if fault is not None:
                        fault(filename)
                output.writestr(ZipInfo('manifest.json'), json_bytes(manifest), compress_type=ZIP_DEFLATED)
            with temporary.open('r+b') as stream:
                os.fsync(stream.fileno())
            checkpoint(cancel)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        return target
