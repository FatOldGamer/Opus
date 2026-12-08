"""Transactional SQLite assemblies. Preview manifests and exact bodies have separate tables."""

from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from io import BytesIO
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from zlib import compress, decompress, error as CompressionError

from OCP.BRep import BRep_Builder
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.BRepTools import BRepTools
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
from OCP.TopoDS import TopoDS_Shape
from OCP.TopTools import TopTools_FormatVersion

from phase0.geometry import _bounds

from .model import AssemblyError, Coupling, Definition, Design, IDENTITY, Joint, Occurrence, Pose, checkpoint


SCHEMA = 'opus.assembly.v1'
DDL = '''
CREATE TABLE project (format TEXT NOT NULL, title TEXT NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE definition (id TEXT PRIMARY KEY, kind TEXT NOT NULL, bounds TEXT NOT NULL, bore REAL NOT NULL);
CREATE TABLE body (def_id TEXT PRIMARY KEY, payload BLOB NOT NULL, checksum TEXT NOT NULL,
                  FOREIGN KEY (def_id) REFERENCES definition(id));
CREATE TABLE ground (id TEXT PRIMARY KEY, x REAL NOT NULL, y REAL NOT NULL, z REAL NOT NULL, rotation TEXT);
CREATE TABLE occurrence (id TEXT PRIMARY KEY, def_id TEXT NOT NULL, module TEXT NOT NULL,
                         x REAL NOT NULL, y REAL NOT NULL, z REAL NOT NULL, rotation TEXT,
                         FOREIGN KEY (def_id) REFERENCES definition(id), FOREIGN KEY (module) REFERENCES ground(id));
CREATE TABLE joint (id TEXT PRIMARY KEY, child TEXT NOT NULL, module TEXT NOT NULL, spec TEXT NOT NULL,
                    FOREIGN KEY (child) REFERENCES occurrence(id), FOREIGN KEY (module) REFERENCES ground(id));
CREATE INDEX joints_by_module ON joint(module);
CREATE INDEX joints_by_child ON joint(child);
CREATE TABLE coupling (id TEXT PRIMARY KEY, spec TEXT NOT NULL);
'''


def _json(value):
    return json.dumps(value, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def _restore_joint(spec):
    values = json.loads(spec)
    for key in ('offset', 'axis', 'limits', 'rotation'):
        if values.get(key) is not None:
            values[key] = tuple(values[key])
    return Joint(**values)


def _pose_fields(pose):
    rotation = None if pose.rotation == IDENTITY else _json(pose.rotation)
    return (*pose.translation, rotation)


def _definition_row(definition):
    return definition.id, definition.kind, _json(definition.bounds), definition.bore_radius


def _occurrence_row(occurrence):
    return occurrence.id, occurrence.definition_id, occurrence.module, *_pose_fields(occurrence.pose)


def exact_bounds(shape):
    return tuple(round(value, 9) for value in _bounds(shape))


def encode_body(shape):
    stream = BytesIO()
    BRepTools.Write_s(shape, stream, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    data = stream.getvalue()
    if not data:
        raise AssemblyError('OCCT leverde geen opslaanbare body')
    return compress(data, 3), sha256(data).hexdigest()


def decode_body(payload, digest):
    try:
        data = decompress(payload)
        if sha256(data).hexdigest() != digest:
            raise AssemblyError('Checksum van exacte body klopt niet')
        shape = TopoDS_Shape()
        BRepTools.Read_s(shape, BytesIO(data), BRep_Builder())
        if shape.IsNull() or not BRepCheck_Analyzer(shape).IsValid():
            raise AssemblyError('Ongeldige exacte body')
        # A deliberately conservative accounting estimate, independent of WDDM metrics.
        return shape, len(data) * 8
    except (CompressionError, TypeError, RuntimeError) as error:
        raise AssemblyError(f'Exacte body kon niet worden geladen: {error}') from error


def primitive(definition):
    """Create the plan's exact stock part including its variant bore."""
    low = definition.bounds[:3]
    high = definition.bounds[3:]
    sizes = tuple(end - begin for begin, end in zip(low, high, strict=True))
    if len(sizes) != 3 or any(not isfinite(size) or size <= 0 for size in sizes):
        raise AssemblyError(f'Ongeldige maten voor {definition.id}')
    center_x, center_y = (low[0] + high[0]) / 2, (low[1] + high[1]) / 2
    if definition.kind == 'block':
        shape = BRepPrimAPI_MakeBox(gp_Pnt(*low), *sizes).Shape()
    elif definition.kind == 'cylinder' and abs(sizes[0] - sizes[1]) <= 1e-9:
        axis = gp_Ax2(gp_Pnt(center_x, center_y, low[2]), gp_Dir(0, 0, 1))
        shape = BRepPrimAPI_MakeCylinder(axis, sizes[0] / 2, sizes[2]).Shape()
    else:
        raise AssemblyError(f'Onbekende standaarddefinitie {definition.kind}')
    if definition.bore_radius:
        radius = definition.bore_radius
        if not 0 < radius < min(sizes[0], sizes[1]) / 2:
            raise AssemblyError(f'Ongeldige boring voor {definition.id}')
        axis = gp_Ax2(gp_Pnt(center_x, center_y, low[2] - 1), gp_Dir(0, 0, 1))
        tool = BRepPrimAPI_MakeCylinder(axis, radius, sizes[2] + 2).Shape()
        cut = BRepAlgoAPI_Cut(shape, tool)
        if not cut.IsDone():
            raise AssemblyError(f'OCCT kon de boring van {definition.id} niet maken')
        shape = cut.Shape()
    if shape.IsNull() or not BRepCheck_Analyzer(shape).IsValid():
        raise AssemblyError(f'OCCT-body van {definition.id} is ongeldig')
    return shape


def create(path, design: Design, *, cancel=None, missing=()):
    """Prepare a portable assembly. Missing exact bodies are only for fault fixtures."""
    target = Path(path).resolve()
    absent = set(missing)
    try:
        with NamedTemporaryFile(prefix='.opusasm-', suffix='.tmp', dir=target.parent, delete=False) as file:
            temporary = Path(file.name)
        try:
            with closing(sqlite3.connect(temporary)) as db, db:
                db.execute('PRAGMA foreign_keys=ON')
                db.execute('PRAGMA synchronous=FULL')
                db.executescript(DDL)
                db.execute('INSERT INTO project VALUES(?, ?, 0)', (SCHEMA, design.title))
                db.executemany('INSERT INTO definition VALUES(?, ?, ?, ?)', map(_definition_row, design.definitions))
                db.executemany('INSERT INTO ground VALUES(?, ?, ?, ?, ?)',
                               ((name, *_pose_fields(pose)) for name, pose in design.grounded.items()))
                db.executemany('INSERT INTO occurrence VALUES(?, ?, ?, ?, ?, ?, ?)', map(_occurrence_row, design.occurrences))
                db.executemany('INSERT INTO joint VALUES(?, ?, ?, ?)', _joint_rows(db, design.joints))
                db.executemany('INSERT INTO coupling VALUES(?, ?)', ((c.id, _json(asdict(c))) for c in design.couplings))
                for definition in design.definitions:
                    checkpoint(cancel)
                    if definition.id not in absent:
                        db.execute('INSERT INTO body VALUES(?, ?, ?)', (definition.id, *encode_body(primitive(definition))))
                checkpoint(cancel)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, sqlite3.Error) as error:
        raise AssemblyError(f'Samenstelling maken mislukt: {error}') from error
    return target


def _joint_rows(db, joints):
    for joint in joints:
        row = db.execute('SELECT module FROM occurrence WHERE id=?', (joint.child,)).fetchone()
        if row is None:
            raise AssemblyError(f'Joint {joint.id} mist zijn occurrence')
        yield joint.id, joint.child, row[0], _json(asdict(joint))


def commit_edits(path, expected, revision, bodies, occurrences, joints, poses):
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            matched = db.execute('UPDATE project SET revision=? WHERE format=? AND revision=?',
                                 (revision, SCHEMA, expected)).rowcount
            if matched != 1:
                raise AssemblyError('Versieconflict: heropen de inmiddels gewijzigde samenstelling')
            for definition, payload, digest in bodies:
                db.execute('INSERT INTO definition VALUES(?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET '
                           'kind=excluded.kind,bounds=excluded.bounds,bore=excluded.bore', _definition_row(definition))
                db.execute('INSERT OR REPLACE INTO body VALUES(?, ?, ?)', (definition.id, payload, digest))
            db.executemany('INSERT INTO occurrence VALUES(?, ?, ?, ?, ?, ?, ?)', map(_occurrence_row, occurrences))
            db.executemany('UPDATE occurrence SET x=?,y=?,z=?,rotation=? WHERE id=?',
                           ((*_pose_fields(pose), name) for name, pose in poses.items()))
            db.executemany('INSERT OR REPLACE INTO joint VALUES(?, ?, ?, ?)', _joint_rows(db, joints))
    except (OSError, sqlite3.Error) as error:
        raise AssemblyError(f'Samenstelling opslaan mislukt: {error}') from error


class Reader:
    def __init__(self, path):
        try:
            self.db = sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)
        except sqlite3.Error as error:
            raise AssemblyError(f'Samenstelling openen mislukt: {error}') from error

    def close(self):
        self.db.close()

    @staticmethod
    def _pose(x, y, z, rotation):
        matrix = IDENTITY if rotation is None else tuple(json.loads(rotation))
        if len(matrix) != 9 or not all(map(isfinite, (*matrix, x, y, z))):
            raise AssemblyError('Ongeldige opgeslagen plaatsing')
        return Pose((x, y, z), matrix)

    def manifest(self):
        try:
            info = self.db.execute('SELECT format,title,revision FROM project LIMIT 2').fetchall()
            if len(info) != 1 or info[0][0] != SCHEMA:
                raise AssemblyError('Onbekende Opus-samenstellingsindeling')
            title, revision = info[0][1:]
            definitions = {}
            for name, kind, bounds, bore in self.db.execute('SELECT id,kind,bounds,bore FROM definition ORDER BY id'):
                box = tuple(json.loads(bounds))
                if len(box) != 6 or not all(map(isfinite, box)) or any(box[i] > box[i + 3] for i in range(3)):
                    raise AssemblyError(f'Ongeldige weergavegegevens voor {name}')
                definitions[name] = Definition(name, kind, box, bore)
            grounds = {name: self._pose(x, y, z, rotation) for name, x, y, z, rotation in
                       self.db.execute('SELECT id,x,y,z,rotation FROM ground ORDER BY id')}
            occurrences = {}
            for name, definition, module, x, y, z, rotation in self.db.execute(
                    'SELECT id,def_id,module,x,y,z,rotation FROM occurrence ORDER BY id'):
                if definition not in definitions or module not in grounds:
                    raise AssemblyError(f'Onvolledige manifestverwijzing voor {name}')
                occurrences[name] = Occurrence(name, definition, module, self._pose(x, y, z, rotation))
            coupled = self.db.execute('SELECT EXISTS(SELECT 1 FROM coupling)').fetchone()[0]
            return title, revision, definitions, occurrences, grounds, coupled
        except (sqlite3.Error, TypeError, json.JSONDecodeError) as error:
            raise AssemblyError(f'Manifest openen mislukt: {error}') from error

    def body(self, definition_id):
        row = self.db.execute('SELECT payload,checksum FROM body WHERE def_id=?', (definition_id,)).fetchone()
        if row is None:
            raise AssemblyError(f'Exacte body ontbreekt voor {definition_id}')
        return row

    def joint_for(self, occurrence_id):
        joints = tuple(_restore_joint(spec) for spec, in
                       self.db.execute('SELECT spec FROM joint WHERE child=? ORDER BY id', (occurrence_id,)))
        movable = tuple(joint for joint in joints if joint.kind != 'fixed')
        if len(movable) > 1:
            raise AssemblyError('Meerdere beweegbare joints op deze occurrence')
        return movable[0] if movable else next(iter(joints), None)

    def joints(self, module=None):
        if module is None:
            rows = self.db.execute('SELECT spec FROM joint ORDER BY id')
        else:
            rows = self.db.execute('SELECT spec FROM joint WHERE module=? ORDER BY id', (module,))
        return tuple(_restore_joint(row[0]) for row in rows)

    def couplings(self):
        return tuple(Coupling(**json.loads(spec)) for spec, in self.db.execute('SELECT spec FROM coupling ORDER BY id'))
