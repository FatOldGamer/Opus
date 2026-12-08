"""Store the authoritative parameterized source in a single atomic SQLite file."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .model import Document, ModelError


FORMAT = 'opus.part.v1'


def save(document, path):
    target = Path(path).resolve()
    data = json.dumps(document.data(), ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(',', ':')).encode('utf-8')
    digest = sha256(data).hexdigest()
    try:
        with NamedTemporaryFile(prefix='.opus-', suffix='.tmp', dir=target.parent, delete=False) as file:
            temporary = Path(file.name)
        try:
            with closing(sqlite3.connect(temporary)) as db, db:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('CREATE TABLE part (format TEXT, payload BLOB, sha256 TEXT)')
                db.execute('INSERT INTO part VALUES (?, ?, ?)', (FORMAT, data, digest))
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, sqlite3.Error) as error:
        raise ModelError(f'Opslaan mislukt: {error}') from error
    return target


def load(path):
    target = Path(path).resolve()
    try:
        with closing(sqlite3.connect(f'{target.as_uri()}?mode=ro', uri=True)) as db:
            rows = db.execute('SELECT format, payload, sha256 FROM part LIMIT 2').fetchall()
        if len(rows) != 1 or rows[0][0] != FORMAT:
            raise ModelError('Onbekende Opus-bestandsindeling')
        _, data, digest = rows[0]
        if not isinstance(data, bytes) or sha256(data).hexdigest() != digest:
            raise ModelError('De opgeslagen onderdeelgegevens zijn beschadigd')
        return Document.from_data(json.loads(data))
    except (OSError, sqlite3.Error, UnicodeError, ValueError) as error:
        if isinstance(error, ModelError):
            raise
        raise ModelError(f'Openen mislukt: {error}') from error
