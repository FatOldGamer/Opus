"""Measure an exact large collision scan or a fresh drawing release process tree."""

from argparse import ArgumentParser
from collections import defaultdict, deque
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
from math import isclose
from multiprocessing import freeze_support, get_context
from pathlib import Path
from platform import platform, processor
from shutil import copyfile
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from traceback import format_exc
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
LARGE_FIXTURE = ROOT / 'phase2' / '.fixtures' / 'large.opusasm'
MEMORY_INTERVAL_NS = 50_000_000
EXPECTED_COUNTS = (50_000, 5_000)


class _ProcessEntry(C.Structure):
    _fields_ = [('size', W.DWORD), ('usage', W.DWORD), ('pid', W.DWORD), ('heap', C.c_size_t),
                ('module', W.DWORD), ('threads', W.DWORD), ('parent', W.DWORD),
                ('priority', W.LONG), ('flags', W.DWORD), ('exe', W.WCHAR * 260)]


class _TreeMemory:
    """Sample summed private commit at the same time across the measured process tree."""

    def __init__(self, root):
        from phase2.metrics import _Memory

        self.root = root
        self.memory_type = _Memory
        self.handles = {}
        self.samples = 0
        self.missed_process_samples = 0
        self.peak = {'private_bytes': 0, 'pids': [], 'at_ns': None}
        self.individual_peaks = {}
        api = C.WinDLL('kernel32', use_last_error=True)
        signatures = (
            ('CreateToolhelp32Snapshot', W.HANDLE, (W.DWORD, W.DWORD)),
            ('Process32FirstW', W.BOOL, (W.HANDLE, C.POINTER(_ProcessEntry))),
            ('Process32NextW', W.BOOL, (W.HANDLE, C.POINTER(_ProcessEntry))),
            ('OpenProcess', W.HANDLE, (W.DWORD, W.BOOL, W.DWORD)),
            ('CloseHandle', W.BOOL, (W.HANDLE,)),
            ('WaitForSingleObject', W.DWORD, (W.HANDLE, W.DWORD)),
            ('K32GetProcessMemoryInfo', W.BOOL, (W.HANDLE, C.POINTER(_Memory), W.DWORD)),
        )
        for name, result, arguments in signatures:
            function = getattr(api, name)
            function.argtypes, function.restype = arguments, result
        self.api = api

    def _descendants(self):
        snapshot = self.api.CreateToolhelp32Snapshot(0x2, 0)
        if snapshot == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        children = defaultdict(list)
        try:
            entry = _ProcessEntry(size=C.sizeof(_ProcessEntry))
            valid = self.api.Process32FirstW(snapshot, C.byref(entry))
            if not valid:
                raise C.WinError(C.get_last_error())
            while valid:
                children[entry.parent].append(entry.pid)
                valid = self.api.Process32NextW(snapshot, C.byref(entry))
        finally:
            self.api.CloseHandle(snapshot)
        pending, observed = deque([self.root]), set()
        while pending:
            pid = pending.popleft()
            if pid not in observed:
                observed.add(pid)
                pending.extend(children[pid])
        return sorted(observed)

    def sample(self):
        at_ns = perf_counter_ns()
        private_bytes, reported = 0, []
        for pid in self._descendants():
            handle = self.handles.get(pid)
            if handle and self.api.WaitForSingleObject(handle, 0) == 0:
                self.api.CloseHandle(self.handles.pop(pid))
                handle = None
            if not handle:
                # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE.
                handle = self.api.OpenProcess(0x101000, False, pid)
                if not handle:
                    self.missed_process_samples += 1
                    continue
                self.handles[pid] = handle
            counters = self.memory_type(size=C.sizeof(self.memory_type))
            if not self.api.K32GetProcessMemoryInfo(handle, C.byref(counters), counters.size):
                self.missed_process_samples += 1
                continue
            private_bytes += counters.private_usage
            reported.append(pid)
            self.individual_peaks[pid] = max(self.individual_peaks.get(pid, 0), counters.peak_commit,
                                             counters.private_usage)
        if reported:
            self.samples += 1
            if private_bytes > self.peak['private_bytes']:
                self.peak = {'private_bytes': private_bytes, 'pids': reported, 'at_ns': at_ns}
            return {'private_bytes': private_bytes, 'pids': reported, 'at_ns': at_ns}
        return None

    def report(self):
        return {'scope': 'whole action process tree, simultaneous sampled Windows private commit',
                'sample_interval_ms': MEMORY_INTERVAL_NS / 1e6, 'valid_samples': self.samples,
                'missed_process_samples': self.missed_process_samples, 'peak_sample': self.peak,
                'processes_observed': len(self.individual_peaks),
                'sum_of_individual_peaks_upper_bound_bytes': sum(self.individual_peaks.values()),
                'individual_peak_bytes': self.individual_peaks}

    def close(self):
        for handle in self.handles.values():
            self.api.CloseHandle(handle)


def _hash(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _ms(start, end):
    return (end - start) / 1e6


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _scan(source, serial, cancel, milestone, *, progress_stride=10_000, unique=False):
    from phase2.model import Assembly
    from phase2.verify import expected_contacts, near_pair, require_exact_contact

    started = perf_counter_ns()
    with Assembly(source, parallel=not serial) as assembly:
        _require(assembly.exact_resident == 0, 'The scan must start with an empty exact-body cache')
        opened = perf_counter_ns()
        configurations = {}
        if unique:
            from . import unique_collision_fixture as fixture

            expected = fixture.expected_pairs()
            configurations = fixture.verify_configurations(assembly, expected)
            clearance = fixture.CLEARANCE
        else:
            _require((len(assembly.occurrences), len(assembly.definitions)) == EXPECTED_COUNTS,
                     'The historical CI collision fixture must have 50,000 occurrences and 5,000 definitions')
            expected = {pair for module in assembly.grounded for pair in expected_contacts(module)}
            clearance = 0.0
        _require(len(expected) == 50_000, 'The analytical oracle must describe 50,000 pairs')
        scan_options = dict(batch_size=256, clearance=clearance, cancel=cancel)
        index_started = perf_counter_ns()
        index = assembly.collision_index()
        indexed = perf_counter_ns()
        broad = set()
        broad_count = 0
        for batch in index.candidate_batches(**scan_options):
            broad_count += len(batch)
            broad.update(near_pair(*pair) for pair in batch)
        _require(broad_count == len(broad) and broad == set(expected),
                 'The broad phase must produce the complete analytical candidate set without duplicates')
        exact = set()
        classes = defaultdict(int)
        max_distance_error, max_volume_error = 0.0, 0.0
        exact_start = perf_counter_ns()
        milestone('action-started', exact_start)
        for result in assembly.collisions(**scan_options):
            pair = near_pair(*result.pair)
            if unique:
                reference = expected.get(pair)
                _require(reference is not None, f'Unexpected exact pair {pair}')
                kind, distance, volume = reference
                _require(result.classification == kind and result.distance is not None and result.volume is not None
                         and isclose(result.distance, distance, rel_tol=0.0, abs_tol=1e-7)
                         and isclose(result.volume, volume, rel_tol=0.0, abs_tol=1e-6),
                         f'Exact geometry differs for {pair}: {result} vs {reference}')
                max_distance_error = max(max_distance_error, abs(result.distance - distance))
                max_volume_error = max(max_volume_error, abs(result.volume - volume))
            else:
                require_exact_contact(result)
                max_distance_error = max(max_distance_error, abs(result.distance))
            classes[result.classification] += 1
            _require(pair not in exact, 'The exact scan emitted a duplicate candidate pair')
            exact.add(pair)
            if len(exact) % progress_stride == 0:
                progress = {'validated_pairs': len(exact), 'at_ns': perf_counter_ns()}
                if not unique:
                    progress['validated_contacts'] = len(exact)
                milestone('progress', progress)
        exact_end = perf_counter_ns()
        milestone('action-finished', exact_end)
        _require(exact == broad, 'The exact scan must return every one of the 50,000 analytical pairs')
        profile = assembly.planner_profile
        _require(profile is not None and (serial or profile['mode'] == 'process'),
                 'The planned scan did not dispatch the workload to process workers')
        if unique:
            _require(profile['contact_memo_hits'] == 0 and profile['native_pair_calls'] == len(exact),
                     'A unique pair bypassed the exact classifier via the contact memo')
        return {'geometry_ok': True, 'candidates': broad_count, 'exact_results': len(exact),
                'exact_contacts': classes['contact'], 'classifications': dict(classes),
                'max_distance_error_mm': max_distance_error, 'max_volume_error_mm3': max_volume_error,
                'configuration_check': configurations, 'clearance_window_mm': clearance,
                'pairs_sha256': sha256(json.dumps(sorted(exact), separators=(',', ':')).encode()).hexdigest(),
                'planner': profile, 'opened_exact_bodies': assembly.exact_resident,
                'open_ms': _ms(started, opened), 'oracle_ms': _ms(opened, index_started),
                'index_ms': _ms(index_started, indexed), 'broad_ms': _ms(indexed, exact_start),
                'narrow_ms': _ms(exact_start, exact_end), 'narrow_start_ns': exact_start, 'narrow_end_ns': exact_end}


def _cold_drawing(source, serial, cancel, milestone):
    from phase2.model import Assembly
    from phase3 import fixtures, workbench
    from phase3.vault import Vault
    from phase3.verify import assert_package
    from . import contracts
    from .opus_adapter import _balloon_targets, _drawing_witness, _export_sheets_sha256

    with TemporaryDirectory(prefix='opus-cold-drawing-') as folder:
        directory = Path(folder)
        with Assembly(source) as original:
            counts = len(original.occurrences), len(original.definitions)
            _require(counts == EXPECTED_COUNTS, 'The drawing source must be the registered large fixture')
            modules = fixtures.bolt_modules(original)
            plan = fixtures.scoped_plan(original, modules)
            targets = _balloon_targets(original, plan)
            occurrence = next(item.id for item in original.occurrences.values()
                              if item.definition_id == fixtures.SHARED_BOLT)
            before = original.measure(occurrence)
        opened = perf_counter_ns()
        target = directory / 'changed.opusasm'
        copyfile(source, target)
        old, replacement, affected = fixtures.edit_bolt_definition(target)
        _require(affected == modules and old.bounds == replacement.bounds,
                 'The shared bore edit must preserve the projected scope and outer bounds')
        with Assembly(target) as changed:
            after = changed.measure(occurrence)
        edited = perf_counter_ns()
        vault = Vault(directory / 'vault')
        revision = vault.pin(target, 'changed-bolt', cancel=cancel)
        pinned = perf_counter_ns()
        name, zip_path = 'cold-120-views', directory / 'release.zip'
        manifest, prepared = workbench.release(vault, name, revision, plan, planner=False if serial else None,
                                               cancel=cancel)
        registered = perf_counter_ns()
        vault.export_zip(name, zip_path, cancel=cancel)
        zipped = perf_counter_ns()
        milestone('action-finished', zipped)

        sheet_ids = tuple(sheet.id for sheet in plan.sheets)
        _require(len(sheet_ids) == 20 and len(prepared.drawing.views) == 120
                 and len(prepared.drawing.recomputed_views) == 120,
                 'The release must contain 20 sheets with 120 exact views')
        if not serial:
            _require(prepared.drawing.profile['planner_mode'] == 'process' and
                     prepared.drawing.profile['planner_jobs'] == 24,
                     'The release must schedule the registered 24 distinct exact projections')
        package_bom = assert_package(prepared, revision, sheet_ids)
        with ZipFile(zip_path) as archive:
            _require(archive.testzip() is None and set(archive.namelist()) == {*prepared.files, 'manifest.json'},
                     'The written ZIP must contain every registered file')
            stored = json.loads(archive.read('manifest.json'))
            _require(stored == manifest and stored['source']['revision'] == revision.id
                     and stored['source']['sha256'] == revision.digest,
                     'The ZIP and catalog must reference the same pinned source')
            for filename, metadata in stored['files'].items():
                data = archive.read(filename)
                _require(metadata['source_revision'] == revision.id and data == prepared.files[filename]
                         and len(data) == metadata['bytes'] and sha256(data).hexdigest() == metadata['sha256'],
                         f'ZIP integrity check failed for {filename}')

        original_revision = vault.pin(source, 'original-bolt', cancel=cancel)
        baseline = workbench.prepare_drawing(vault, original_revision, plan, planner=False, cancel=cancel)
        base = _drawing_witness(baseline, plan, targets)
        current = _drawing_witness(prepared, plan, targets)
        quality = contracts.validate(contracts.DRAWING, {
            'native_associative': True, 'occurrences': counts[0], 'unique_definitions': counts[1],
            'before': {'bore_radius_mm': old.bore_radius, 'bolt_volume_mm3': before['volume_mm3']},
            'after': {'bore_radius_mm': replacement.bore_radius, 'bolt_volume_mm3': after['volume_mm3']},
            'bom_unchanged': current['bom_by_sheet'] == base['bom_by_sheet'],
            'changed_views': sorted(view for view, geometry in current['views'].items() if geometry != base['views'][view]),
            **current,
        })
        _require(quality['equivalent'], f'Exact geometry witness verification failed: {quality}')
        _require(len(package_bom['sheets']) == 20, 'The released BOM must cover 20 sheets')
        return {'geometry_ok': True, 'contract': quality, 'sheets': 20, 'exact_views': 120,
                'opening_finished_ns': opened, 'source_edit_ms': _ms(opened, edited),
                'pin_ms': _ms(edited, pinned), 'valid_source_to_registered_ms': _ms(pinned, registered),
                'valid_source_to_zip_ms': _ms(pinned, zipped), 'layout_export_publish': prepared.timings,
                'zip_ms': _ms(registered, zipped), 'zip_bytes': zip_path.stat().st_size,
                'zip_sha256': _hash(zip_path), 'drawings_sha256': sha256(contracts.canonical_json(current).encode('utf-8')).hexdigest(),
                'export_sheets_sha256': _export_sheets_sha256(prepared.sheets),
                'projection_profile': prepared.drawing.profile}


def _worker(connection, task, source, serial, cancelled):
    def milestone(event, value):
        connection.send((event, value))
        if event == 'action-finished':
            connection.recv()  # The supervisor samples before post-action validation starts.

    with connection:
        try:
            action = _scan if task == 'collision' else _cold_drawing
            result = action(source, serial, cancelled.is_set, milestone)
            connection.send(('result', result))
        except Exception:
            connection.send(('failure', format_exc()))


def _trial(task, source, serial):
    context = get_context('spawn')
    connection, child = context.Pipe()
    cancelled = context.Event()
    process = context.Process(target=_worker, args=(child, task, source, serial, cancelled))
    started_utc = datetime.now(timezone.utc).isoformat(timespec='milliseconds')
    started = perf_counter_ns()
    try:
        process.start()
    except BaseException:
        connection.close()
        process.close()
        raise
    finally:
        child.close()
    sampler = None
    finished, next_sample, result = None, started, None
    try:
        with connection:
            sampler = _TreeMemory(process.pid)
            while result is None:
                now = perf_counter_ns()
                if finished is None and now >= next_sample:
                    sampler.sample()
                    next_sample = perf_counter_ns() + MEMORY_INTERVAL_NS
                timeout = .1 if finished is not None else max(0, (next_sample - perf_counter_ns()) / 1e9)
                if not connection.poll(timeout):
                    if not process.is_alive():
                        break
                    continue
                try:
                    event, value = connection.recv()
                except EOFError:
                    break
                if event == 'action-finished':
                    sampler.sample()
                    finished = value
                    connection.send(None)
                elif event == 'progress':
                    print(f"Botsingsscan: {value['validated_contacts']:,} exacte contacten gecontroleerd", flush=True)
                elif event == 'result':
                    result = {'status': 'ok', **value}
                elif event == 'failure':
                    result = {'status': 'failed', 'reason': value}
        process.join()
        if result is None or process.exitcode != 0:
            result = {'status': 'failed', 'reason': f'Benchmark child exit {process.exitcode} without a valid result'}
        return {**result, 'started_utc': started_utc, 'started_ns': started, 'action_finished_ns': finished,
                'cold_launch_to_action_finished_ms': _ms(started, finished) if finished is not None else None,
                'memory': sampler.report()}
    finally:
        cancelled.set()
        if sampler is not None:
            sampler.close()
        if process.is_alive():
            process.join(.75)
        if process.is_alive():
            process.terminate()
            process.join()
        process.close()


def _historical_collision(source_hash):
    report_path = ROOT / 'phase2' / 'verification-results.json'
    report = json.loads(report_path.read_text(encoding='utf-8'))
    prior = report['module_interference']['large']
    _require(prior['narrow_full'] and prior['narrow_exact_pairs'] == 50_000,
             'The recorded comparison must be the previous complete scan')
    return {'scope': 'historical serial exact scan after candidate verification',
            'source_sha256': report['fixture_sha256']['large'],
            'same_source': report['fixture_sha256']['large'] == source_hash, 'narrow_ms': prior['narrow_ms']}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--task', required=True, choices=('collision', 'cold-drawing'))
    parser.add_argument('--source', type=Path, default=LARGE_FIXTURE)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--trials', type=int)
    parser.add_argument('--serial', action='store_true', help='Use the same action with process planning disabled')
    args = parser.parse_args()
    trials = args.trials if args.trials is not None else (1 if args.task == 'collision' else 5)
    if sys.platform != 'win32' or trials < 1 or not args.source.is_file() or args.output.exists():
        parser.error('Gebruik Windows, een bestaande fixture, een nieuwe uitvoerlocatie en positieve herhalingen')
    fingerprint = _hash(args.source)
    protocol = {'schema': 'opus.release-collision-bench.v1', 'task': args.task,
                'route': 'serial' if args.serial else 'planner', 'scheduled_trials': trials,
                'host': {'platform': platform(), 'processor': processor()}, 'source_sha256': fingerprint,
                'cache': 'fresh application process each run, filesystem cache not flushed and source prefingerprinted',
                'registered_action_limit_ms': None,
                'scope': 'cold process launch, assembly open, source edit, revision pin, exact drawing, PDF/DXF, registered release and ZIP'
                if args.task == 'cold-drawing' else 'warm collision index, prior candidate verification, all exact classifications'}
    if args.task == 'collision':
        protocol['historical'] = _historical_collision(fingerprint)
    else:
        protocol['phase3_reference_goal_ms'] = 60_000
    rows = []
    for index in range(1, trials + 1):
        row = {'trial': index, **_trial(args.task, args.source.resolve(), args.serial)}
        rows.append(row)
        print(f'{args.task} {index}/{trials} {row["status"]}', flush=True)
        if row['status'] != 'ok':
            break
    successful = [row for row in rows if row['status'] == 'ok']
    timings = [row['cold_launch_to_action_finished_ms'] for row in successful]
    source_unchanged = _hash(args.source) == fingerprint
    same_results = len({row.get('drawings_sha256', row.get('pairs_sha256')) for row in rows}) == 1
    verified = (len(timings) == trials and source_unchanged and same_results and
                all(row['memory']['valid_samples'] and row['memory']['processes_observed'] >=
                    (1 if args.serial else 2) for row in successful))
    summary = {'cold_launch_to_action_finished_p50_ms': median(timings) if timings else None,
               'whole_tree_max_sampled_private_bytes': max(row['memory']['peak_sample']['private_bytes'] for row in rows)}
    if successful and args.task == 'collision':
        summary['narrow_p50_ms'] = median(row['narrow_ms'] for row in successful)
        historical = protocol['historical']
        if historical['same_source']:
            summary['historical_serial_to_current_ratio'] = historical['narrow_ms'] / summary['narrow_p50_ms']
    elif successful:
        summary['valid_source_to_zip_p50_ms'] = median(row['valid_source_to_zip_ms'] for row in successful)
    report = {'protocol': protocol, 'source_unchanged': source_unchanged, 'same_geometry_each_trial': same_results,
              'verified': verified, 'rows': rows, 'summary': summary}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write('\n')
    return 0 if verified else 1


if __name__ == '__main__':
    freeze_support()
    raise SystemExit(main())
