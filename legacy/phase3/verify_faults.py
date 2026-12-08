"""Exercise real drawing release and SQLite/ZIP failure boundaries on a small fixture."""

import argparse
from contextlib import closing, contextmanager
from errno import ENOSPC
from hashlib import sha256
import json
from math import ceil, isclose
from pathlib import Path
from random import Random
import sqlite3
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch
from zipfile import ZipFile

from phase1.model import new_document, update_parameter
from phase1.storage import load, save

from .drawing import Anchor, DimensionSpec, ViewSpec
from .vault import CHUNK_BYTES, Cancelled, ReleaseError, Vault
from .workbench import DrawingPlan, SheetPlan, release


_TABLES = ('chunk', 'object', 'revision', 'head', 'release', 'artifact')


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _expect(error_type, action):
    try:
        action()
    except error_type as error:
        return error
    raise AssertionError(f'{error_type.__name__} was expected')


def _database_signature(vault):
    with closing(sqlite3.connect(vault.path)) as db:
        rows = {}
        for table in _TABLES:
            rows[table] = tuple(db.execute(f'SELECT * FROM {table} ORDER BY rowid'))
        _require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)], 'Vault failed SQLite integrity check')
        _require(not db.execute('PRAGMA foreign_key_check').fetchall(), 'Vault has dangling catalogue references')
    return rows


def _unchanged(vault, expected, absent):
    _require(_database_signature(vault) == expected, 'A failed write changed catalogue rows or staged chunks')
    _require(vault.lookup(absent) is None, f'Partial release {absent} became visible')


def _plan():
    view = ViewSpec('boven', (0, 0, -1), (0, 1, 0), scope=('part',), origin=(41, 128), scale=.75)
    dimension = DimensionSpec('plaatbreedte', view.id, Anchor('part', 'min_x'), Anchor('part', 'max_x'))
    return DrawingPlan('Sledeplaat vrijgaveproef', (SheetPlan('A01', 'Sledeplaat', (view,), (dimension,)),))


def _archive(path, manifest):
    with ZipFile(path) as archive:
        _require(archive.testzip() is None, 'ZIP member CRC mismatch')
        _require(set(archive.namelist()) == {'manifest.json', *manifest['files']}, 'ZIP member names differ')
        _require(json.loads(archive.read('manifest.json')) == manifest, 'ZIP carries another release manifest')
        for name, entry in manifest['files'].items():
            payload = archive.read(name)
            _require(entry['source_revision'] == manifest['source']['revision'], 'ZIP mixed revisions')
            _require(len(payload) == entry['bytes'] and sha256(payload).hexdigest() == entry['sha256'],
                     f'ZIP payload does not match manifest for {name}')
        _require(archive.read('drawing.pdf').startswith(b'%PDF-'), 'ZIP did not carry a drawing PDF')
        _require(b'AC1021' in archive.read('dxf/A01.dxf'), 'ZIP did not carry the sheet DXF')


def _failed_publications(vault, revision, plan):
    signature = _database_signature(vault)
    failed_after = []

    def no_disk(name):
        failed_after.append(name)
        raise OSError(ENOSPC, 'injected unavailable storage')

    disk_error = _expect(ReleaseError, lambda: release(vault, 'write-fail', revision, plan, fault=no_disk))
    _require(isinstance(disk_error.__cause__, OSError) and disk_error.__cause__.errno == ENOSPC,
             'Injected ENOSPC did not reach the release writer')
    _require(len(failed_after) == 1, 'ENOSPC did not occur after staging a real artifact')
    _unchanged(vault, signature, 'write-fail')

    cancel_after = []
    _expect(Cancelled, lambda: release(vault, 'cancel-fail', revision, plan,
                                      cancel=lambda: bool(cancel_after), fault=cancel_after.append))
    _require(len(cancel_after) == 1, 'Cancellation did not occur inside the publication transaction')
    _unchanged(vault, signature, 'cancel-fail')

    original_connection = vault._connection
    limits = []

    @contextmanager
    def no_new_pages():
        with original_connection() as db:
            page_count = db.execute('PRAGMA page_count').fetchone()[0]
            cap = db.execute(f'PRAGMA max_page_count={page_count}').fetchone()[0]
            limits.append((page_count, cap))
            yield db

    payload = Random(1729).randbytes(3 * CHUNK_BYTES)
    with patch.object(vault, '_connection', no_new_pages):
        full = _expect(ReleaseError, lambda: vault.publish('sqlite-full', revision, {'large.bin': payload}))
    cause = full.__cause__
    _require(isinstance(cause, sqlite3.Error) and cause.sqlite_errorcode == sqlite3.SQLITE_FULL,
             f'Real SQLite SQLITE_FULL was not reproduced: {cause!r}')
    _require(limits and all(page_count == cap for page_count, cap in limits), 'Native page cap was not enforced')
    _unchanged(vault, signature, 'sqlite-full')

    for name, files in (('../outside', {'drawing.pdf': b'pdf'}),
                        ('unsafe-file', {'../outside': b'pdf'}),
                        ('reserved-file', {'manifest.json': b'{}'})):
        _expect(ReleaseError, lambda: vault.publish(name, revision, files))
        _unchanged(vault, signature, name)
    return {'injected_enospc': {'errno': ENOSPC, 'after_artifact': failed_after[0]},
            'midtransaction_cancel': {'after_artifact': cancel_after[0]},
            'native_sqlite_full': {'errorcode': cause.sqlite_errorcode, 'errorname': cause.sqlite_errorname,
                                   'page_count_and_max_page_count': limits},
            'unsafe_names_rejected': 3}


def _clone(vault, file):
    with closing(sqlite3.connect(vault.path)) as source, closing(sqlite3.connect(file)) as target:
        source.backup(target)
    return Vault(file)


def _block(vault, digest):
    with closing(sqlite3.connect(vault.path)) as db:
        inventory = db.execute('SELECT inventory FROM object WHERE digest=?', (digest,)).fetchone()
    return json.loads(inventory[0])[0]


def _break_source(vault, folder, revision, prior_manifest, plan):
    verdicts = []
    for remove in (True, False):
        test = 'missing-chunk' if remove else 'corrupt-chunk'
        damaged = _clone(vault, folder / f'{test}.sqlite')
        block = _block(damaged, revision.digest)
        with closing(sqlite3.connect(damaged.path)) as db, db:
            if remove:
                db.execute('DELETE FROM chunk WHERE digest=?', (block,))
            else:
                db.execute('UPDATE chunk SET payload=? WHERE digest=?', (b'changed', block))
        signature = _database_signature(damaged)
        failure = _expect(ReleaseError, lambda: release(damaged, test, revision, plan))
        _require('bestandsblok' in str(failure), 'Source failure did not come from chunk integrity checking')
        _unchanged(damaged, signature, test)
        _require(damaged.lookup('Oud') == prior_manifest and damaged.artifact('Oud', 'drawing.pdf').startswith(b'%PDF-'),
                 'Damage to a newer source broke the independent old release')
        verdicts.append(test)
    return verdicts


def _zip_failures(vault, folder, prior_manifest, new_manifest):
    target = vault.export_zip('Oud', folder / 'vrijgave.zip')
    _archive(target, prior_manifest)
    original = target.read_bytes()

    def no_disk(_name):
        raise OSError(ENOSPC, 'injected ZIP write failure')

    error = _expect(OSError, lambda: vault.export_zip('Nieuw', target, fault=no_disk))
    _require(error.errno == ENOSPC and target.read_bytes() == original, 'ZIP ENOSPC overwrote an existing package')
    observed = []
    _expect(Cancelled, lambda: vault.export_zip('Nieuw', target, cancel=lambda: bool(observed), fault=observed.append))
    _require(len(observed) == 1 and target.read_bytes() == original, 'ZIP cancellation overwrote an existing package')
    _expect(ReleaseError, lambda: vault.export_zip('Onbekend', target))
    _require(target.read_bytes() == original, 'Failed package lookup overwrote an existing package')
    missing = folder / 'nieuw.zip'
    _expect(OSError, lambda: vault.export_zip('Nieuw', missing, fault=no_disk))
    _require(not missing.exists(), 'Failed ZIP publication exposed a new partial file')

    damaged = _clone(vault, folder / 'corrupt-artifact.sqlite')
    artifact = new_manifest['files']['drawing.pdf']['sha256']
    with closing(sqlite3.connect(damaged.path)) as db, db:
        block = _block(damaged, artifact)
        db.execute('UPDATE chunk SET payload=? WHERE digest=?', (b'replaced', block))
    _expect(ReleaseError, lambda: damaged.export_zip('Nieuw', target))
    _require(target.read_bytes() == original, 'Corrupt artifact overwrote an existing package')
    _require(not list(folder.glob('.opus-release-*.tmp')), 'A failed ZIP publication left a temporary file')

    vault.export_zip('Nieuw', target)
    _archive(target, new_manifest)
    _require(target.read_bytes() != original, 'Successful new archive did not replace the old package')
    return {'injected_enospc': True, 'cancel_after_member': observed[0], 'unknown_release': True,
            'new_partial_never_visible': True, 'corrupt_artifact_preserves_previous_zip': True,
            'successful_atomic_replacement': True}


def _revision_storage(vault, document, revision_count):
    with closing(sqlite3.connect(vault.path)) as db:
        sources = db.execute('SELECT o.digest,o.bytes,o.inventory FROM revision AS r '
                             'JOIN object AS o ON r.object=o.digest WHERE r.document=? ORDER BY r.id',
                             (document,)).fetchall()
        chunks = dict(db.execute('SELECT digest,length(payload) FROM chunk'))
        _require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)], 'Revision catalogue failed SQLite integrity')
        _require(not db.execute('PRAGMA foreign_key_check').fetchall(), 'Revision graph has a dangling database reference')
    _require(len(sources) == revision_count and len({digest for digest, _, _ in sources}) == revision_count,
             'A revision is missing or collapsed into a whole-file duplicate')
    inventories = [tuple(json.loads(inventory)) for _, _, inventory in sources]
    _require({digest for inventory in inventories for digest in inventory} == set(chunks),
             'Revision manifests do not account for every stored block')
    for (_, size, _), inventory in zip(sources, inventories, strict=True):
        _require(sum(chunks[block] for block in inventory) == size, 'Block sizes do not reconstruct source length')
    logical = sum(size for _, size, _ in sources)
    stored = sum(chunks.values())
    references = sum(map(len, inventories))
    shared = min(len(set(before).intersection(after)) for before, after in zip(inventories, inventories[1:]))
    _require(stored < logical and shared > 0 and references > len(chunks), 'Successive revisions did not share blocks')
    return {'logical_snapshot_bytes': logical, 'unique_chunk_bytes': stored, 'unique_chunk_count': len(chunks),
            'logical_chunk_references': references, 'reused_chunk_references': references - len(chunks),
            'minimum_shared_chunks_per_adjacent_revision': shared,
            'on_disk_catalogue_bytes': vault.path.stat().st_size,
            'stored_to_logical_ratio': stored / logical, 'logical_to_unique_chunk_ratio': logical / stored}


def _elapsed_ms(started):
    return (perf_counter_ns() - started) / 1e6


def _history_probe(fixture, folder):
    from phase2.fixtures import FIRST_SLED
    from phase2.model import Assembly

    fixture = fixture.absolute()
    _require(fixture.is_file() and fixture.suffix.lower() == '.opusasm', 'History fixture must be an Opus assembly')
    source_hash = sha256(fixture.read_bytes()).hexdigest()
    work = folder / 'history-work.opusasm'
    with closing(sqlite3.connect(f'{fixture.as_uri()}?mode=ro', uri=True)) as original:
        with closing(sqlite3.connect(work)) as copy:
            original.backup(copy)
    vault = Vault(folder / 'history-vault.sqlite')
    document = 'Middelgrote revisieproef'
    revisions, samples = [], []
    with Assembly(work) as assembly:
        counts = len(assembly.occurrences), len(assembly.definitions)
        _require(counts == (5000, 500), 'History fixture must be the 5,000-occurrence / 500-definition model')
        _require(assembly.joint_for(FIRST_SLED).value == 5.0, 'History fixture must start at a 5 mm slide')
        initial_placement = assembly.occurrences[FIRST_SLED].pose
        initial_pose = initial_placement.translation
        _require(isclose(initial_pose[0], 45, rel_tol=0, abs_tol=1e-8), 'Fixture slide is not at the expected 45 mm x')
        baseline_ms = perf_counter_ns()
        first = vault.pin(work, document)
        revisions.append(first)
        samples.append({'id': first.id, 'parent': first.parent, 'joint_mm': 5, 'x_mm': initial_pose[0],
                        'native_revision': assembly.revision, 'edit_ms': None, 'save_ms': None,
                        'pin_ms': _elapsed_ms(baseline_ms), 'total_ms': _elapsed_ms(baseline_ms)})
        for index in range(1, 100):
            joint = 7 if index % 2 else 5
            started = perf_counter_ns()
            edit = assembly.edit_joint(FIRST_SLED, joint)
            edit_ms = _elapsed_ms(started)
            saving = perf_counter_ns()
            assembly.save()
            save_ms = _elapsed_ms(saving)
            pinning = perf_counter_ns()
            current = vault.pin(work, document, expected=revisions[-1].id)
            pin_ms = _elapsed_ms(pinning)
            total_ms = _elapsed_ms(started)

            x = assembly.occurrences[FIRST_SLED].pose.translation[0]
            _require(edit.revision == samples[-1]['native_revision'] + 1 and edit.revision == assembly.revision,
                     'Native assembly revision did not advance once')
            _require(tuple(item.id for item in edit.changed) == (FIRST_SLED,)
                     and isclose(x, 40 + joint, rel_tol=0, abs_tol=1e-8), 'Joint edit changed an unexpected pose')
            _require(current.parent == revisions[-1].id and current.id > current.parent,
                     'Expected-parent pin did not append to the revision chain')
            revisions.append(current)
            samples.append({'id': current.id, 'parent': current.parent, 'joint_mm': joint, 'x_mm': x,
                            'native_revision': edit.revision, 'edit_ms': edit_ms, 'save_ms': save_ms,
                            'pin_ms': pin_ms, 'total_ms': total_ms})

    reopened = Vault(vault.path)
    linked = reopened.history(document)
    _require(linked == tuple(revisions) and linked[0].parent is None and reopened.head(document) == linked[-1].id,
             'The reopened catalogue did not reproduce the complete revision DAG and head')
    verified = []
    for revision, expected in ((linked[0], samples[0]), (linked[-1], samples[-1])):
        started = perf_counter_ns()
        with reopened.materialize(revision.id) as snapshot:
            _require(sha256(snapshot.read_bytes()).hexdigest() == revision.digest, 'Reopened snapshot hash mismatch')
            with Assembly(snapshot) as assembly:
                occurrence = assembly.occurrences[FIRST_SLED]
                exact = assembly.measure(FIRST_SLED)
                expected_pose = (expected['x_mm'], *initial_pose[1:])
                _require(assembly.revision == expected['native_revision']
                         and assembly.joint_for(FIRST_SLED).value == expected['joint_mm']
                         and all(isclose(actual, value, rel_tol=0, abs_tol=1e-8) for actual, value in
                                 zip(occurrence.pose.translation, expected_pose, strict=True))
                         and occurrence.pose.rotation == initial_placement.rotation
                         and isclose(exact['world_bounds_mm'][0], expected['x_mm'], rel_tol=0, abs_tol=1e-6)
                         and exact['volume_mm3'] > 0, 'Reopened geometry, pose, or parameter differs')
                verified.append({'id': revision.id, 'native_revision': assembly.revision,
                                 'joint_mm': expected['joint_mm'], 'pose_mm': occurrence.pose.translation,
                                 'rotation': occurrence.pose.rotation,
                                 'world_bounds_mm': exact['world_bounds_mm'], 'volume_mm3': exact['volume_mm3'],
                                 'open_and_measure_ms': _elapsed_ms(started)})
    _require(isclose(verified[0]['volume_mm3'], verified[1]['volume_mm3'], rel_tol=0, abs_tol=1e-6),
             'A translation changed the exact part geometry')
    _require(sha256(fixture.read_bytes()).hexdigest() == source_hash, 'The original prepared fixture changed')
    durations = sorted(item['total_ms'] for item in samples[1:])
    return {'fixture': str(fixture), 'fixture_sha256': source_hash, 'occurrences': counts[0], 'definitions': counts[1],
            'revisions': len(linked), 'native_edits': len(durations), 'parent_chain_verified': True,
            'independent_native_reopen': verified, 'chunk_reuse': _revision_storage(reopened, document, len(linked)),
            'edit_save_pin_ms': {'p50': durations[ceil(len(durations)*.50)-1],
                                 'p95': durations[ceil(len(durations)*.95)-1], 'sum': sum(durations)},
            'samples': samples}


def verify(*, history_fixture=None):
    with TemporaryDirectory(prefix='opus-vault-faults-') as temporary:
        folder = Path(temporary)
        plan = _plan()
        source = folder / 'onderdeel.opus'
        initial = new_document()
        updated = update_parameter(initial, 'breedte', '126 mm')
        save(initial, source)
        vault = Vault(folder / 'catalogue.sqlite')
        old = vault.pin(source, 'Sledeplaat')
        old_manifest, old_release = release(vault, 'Oud', old, plan)
        save(updated, source)
        newer = vault.pin(source, 'Sledeplaat', expected=old.id)
        _expect(ReleaseError, lambda: vault.pin(source, 'Sledeplaat', expected=old.id))
        source.unlink()
        _expect(ReleaseError, lambda: vault.pin(source, 'Ontbrekend'))
        _require(vault.head('Ontbrekend') is None, 'Missing input changed the catalogue head')

        vault = Vault(vault.path)
        _require(vault.head('Sledeplaat') == newer.id and vault.history('Sledeplaat') == (old, newer),
                 'A freshly opened Vault did not preserve both work revisions')
        for revision, expected in ((old, initial), (newer, updated)):
            with vault.materialize(revision.id) as opened:
                _require(load(opened) == expected and sha256(opened.read_bytes()).hexdigest() == revision.digest,
                         'Reopened source revision differs from its content-addressed snapshot')

        publish_faults = _failed_publications(vault, newer, plan)
        new_manifest, new_release = release(vault, 'Nieuw', newer, plan)
        _require(old_release.drawing.dimensions['plaatbreedte'].value == 120
                 and new_release.drawing.dimensions['plaatbreedte'].value == 126,
                 'The actual drawing did not preserve the dimensions of both model revisions')
        _require(vault.lookup('Oud') == old_manifest and vault.artifact('Oud', 'drawing.pdf') == old_release.files['drawing.pdf'],
                 'A newer drawing release modified the previously released PDF')

        damage = _break_source(vault, folder, newer, old_manifest, plan)
        zip_faults = _zip_failures(vault, folder, old_manifest, new_manifest)
        result = {'fixture': 'Opus-parametrisch onderdeel, één A3-werkblad met exacte maat',
                  'reopened_revisions': {'old': old.id, 'new': newer.id, 'widths_mm': [120, 126],
                                         'working_file_removed': True, 'old_release_immutable': True},
                  'publication_rollback': publish_faults, 'source_integrity_failures': damage,
                  'atomic_zip': zip_faults}
        if history_fixture is not None:
            result['assembly_history'] = _history_probe(history_fixture, folder)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='Write the verification report as JSON')
    parser.add_argument('--history-fixture', type=Path, help='Also test 100 revisions of a prepared medium .opusasm')
    args = parser.parse_args()
    report = json.dumps(verify(history_fixture=args.history_fixture), indent=2, ensure_ascii=True)
    if args.output:
        args.output.write_text(report + '\n', encoding='utf-8')
    print(report)


if __name__ == '__main__':
    main()
