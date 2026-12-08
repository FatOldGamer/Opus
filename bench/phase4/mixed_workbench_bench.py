"""Measure production Opus workloads sharing the same budget on Windows."""

from argparse import ArgumentParser
from hashlib import sha256
import json
from multiprocessing import freeze_support, get_context
from multiprocessing.connection import wait
import os
from pathlib import Path
from platform import platform, processor
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter_ns, sleep
from traceback import format_exc

from . import benchmark, contracts
from .mixed_observation import MixedObservation
from .release_collision_bench import LARGE_FIXTURE, MEMORY_INTERVAL_NS, _hash, _scan
from .statistics import percentile


ACTIONS = {'joint': contracts.ASSEMBLY, 'drawing': contracts.DRAWING}
FOREGROUND_ROLES = ('part', 'joint', 'drawing')
INTERACTIVE_TARGET_MS = 1_000
# A late edit has a p95 target. A separate harness cutoff bounds a stuck test.
LATE_EDIT_WATCHDOG_MS = 180_000
SCAN_WATCHDOG_S = 600
ROOT = Path(__file__).resolve().parents[1]


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _ms(begin, end):
    return (end - begin) / 1e6


def _known_witness(task):
    path = ROOT / 'phase4' / 'planned-workflow-results' / task / 'planner-witness.json'
    evidence = json.loads(path.read_text(encoding='utf-8'))
    evidence.pop('baseline', None)
    return sha256(contracts.canonical_json(evidence).encode('utf-8')).hexdigest()


def _exact_actions(role, connection, source, workspace, source_hash, stop):
    task = ACTIONS[role]
    expected = _known_witness(task)
    block, offered = 0, None

    def gate():
        nonlocal offered
        if block == 0:
            return perf_counter_ns()
        connection.send(('prepared', block, perf_counter_ns()))
        offered = connection.recv()
        if offered is None or stop.is_set():
            raise InterruptedError('Benchmark stopped before offer')
        return offered

    with benchmark.prepare_opus(task, workspace, source, replay_changed_source=True, action_gate=gate) as run:
        warm, _ = benchmark._measure(task, run, 0, 0, source_hash)
        _require(warm['status'] == 'ok' and warm['evidence_sha256'] == expected,
                 f'{role} warmup differs from the qualified geometry: {warm.get("notes")}')
        connection.send(('ready', 0, warm['diagnostics'].get('planner_worker_pids', [])))
        while (block := connection.recv()) is not None:
            row, _ = benchmark._measure(task, run, block, 0, source_hash)
            row['offered_ns'] = offered
            if row['status'] == 'ok':
                _require(row['evidence_sha256'] == expected, f'{role} geometry or references changed under load')
                if role == 'drawing':
                    d = row['diagnostics']
                    _require(d['recomputed_views'] == 120 and d['planner_jobs'] == d['hlr_calls'] == 24
                             and d['planner_slots'] == 4, 'Drawing workload did not execute the 24 exact jobs')
                else:
                    _require(row['diagnostics']['exact_definitions_for_edit'] == 1, 'Joint loaded extra exact bodies')
                row['exact_ns'] = offered + round(row['duration_ms'] * 1e6)
            connection.send(('result', block, row))


def _part_actions(connection, part_cores, stop):
    from phase1 import fixtures
    from phase1.cpu_topology import physical_cpus, set_affinity
    from phase1.model import History, evaluate
    from phase1.worker import Result, Worker

    if part_cores == 2:
        # Exercise the smaller real desktop profile by restricting its host affinity.
        set_affinity(physical_cpus(2))
    cases = fixtures.plate_cases(150)
    documents = (cases['baseline'], cases['late_radius'])
    reference = []
    for index, document in enumerate(documents):
        exact = evaluate(document)
        fixtures.plate_oracle(exact, 150, edited_hole=149 if index else None)
        reference.append(exact.measure)

    history = History()
    worker = Worker()

    def publish(which, offered, action='edit'):
        request = history.request(documents[which], action=action)
        deadline = offered + LATE_EDIT_WATCHDOG_MS * 1_000_000
        worker.submit(request)
        ticket = worker._ticket
        while not stop.is_set() and perf_counter_ns() < deadline:
            _require(worker.healthy, 'Part workbench failed')
            ticket = ticket or worker._ticket
            for result in worker.results():
                if not isinstance(result, Result) or result.revision != request.revision:
                    continue
                finished = perf_counter_ns()
                if finished >= deadline:
                    break
                _require(not result.error and history.accept(result.revision), f'Part update rejected: {result.error}')
                _require(result.measure == reference[which] and result.native_threads == part_cores,
                         'Part geometry, named references or configured native thread count changed')
                worker.render(result.revision)
                timings = ticket.result()
                worker_started = ticket.started.result()
                return {'status': 'ok', 'offered_ns': offered, 'exact_ns': finished,
                        'duration_ms': _ms(offered, finished), 'queue_ms': _ms(offered, worker_started),
                        'resource_wait_ms': timings['resource_wait_ms'], 'dispatched_ns': timings['dispatched_ns'],
                        'worker_started_ns': worker_started, 'received_ns': timings['received_ns'],
                        'native_threads': result.native_threads, 'geometry_and_references_match': True}
            else:
                ticket = ticket or worker._ticket
                sleep(.002)
                continue
            break
        worker.cancel(history.cancel())
        return {'status': 'timeout', 'offered_ns': offered, 'duration_ms': _ms(offered, perf_counter_ns())}

    try:
        warm = publish(0, perf_counter_ns(), action='open')
        _require(warm['status'] == 'ok', 'Part workbench failed to warm')
        connection.send(('ready', 0, [w['pid'] for w in worker._planner.workers]))
        while (command := connection.recv()) is not None:
            block, offered = command
            connection.send(('result', block, publish(block % 2, offered)))
    finally:
        worker.close()


def _serve(role, connection, source, workspace, source_hash, part_cores, stop, unique_collisions):
    with connection:
        try:
            if role == 'part':
                _part_actions(connection, part_cores, stop)
            elif role == 'collision':
                connection.send(('ready', 0, []))
                while (scan := connection.recv()) is not None:
                    def milestone(event, payload):
                        connection.send((event, scan, payload))

                    result = _scan(source, False, stop.is_set, milestone, progress_stride=1_000,
                                   unique=unique_collisions)
                    connection.send(('result', scan, result))
            else:
                _exact_actions(role, connection, source, workspace, source_hash, stop)
        except (BrokenPipeError, EOFError, InterruptedError):
            if not stop.is_set():
                raise
        except Exception:
            try:
                connection.send(('failed', 0, format_exc()))
            except (BrokenPipeError, EOFError, OSError):
                pass


class _Coordinator:
    def __init__(self, source, workspace, source_hash, part_cores, collision_source):
        self.context = get_context('spawn')
        self.stop = self.context.Event()
        self.parameters = source, workspace, source_hash, part_cores, self.stop
        self.collision_source = collision_source
        self.processes = {}
        self.receipts = {}
        self.progress = []
        self.observer = None
        self._next_sample = 0

    def __enter__(self):
        try:
            for role in ('part', 'collision', 'joint', 'drawing'):
                parent, child = self.context.Pipe()
                directory = self.parameters[1] / role
                directory.mkdir()
                source, _, source_hash, part_cores, stop = self.parameters
                unique_collisions = self.collision_source is not None and role == 'collision'
                if unique_collisions:
                    source = self.collision_source
                process = self.context.Process(target=_serve, args=(role, child, source, directory,
                                                                       source_hash, part_cores, stop,
                                                                       unique_collisions))
                self.processes[role] = process, parent
                try:
                    process.start()
                finally:
                    child.close()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop.set()
        for process, connection in self.processes.values():
            try:
                connection.send(None)
            except (BrokenPipeError, EOFError, OSError):
                pass
            connection.close()
        for process, _ in self.processes.values():
            if process.pid is not None:
                process.join(2)
                if process.is_alive():
                    process.terminate()
                    process.join()
            process.close()

    def send(self, role, message):
        self.processes[role][1].send(message)

    def sample(self):
        if self.observer is not None and perf_counter_ns() >= self._next_sample:
            self.observer.sample()
            self._next_sample = perf_counter_ns() + MEMORY_INTERVAL_NS

    def get(self, keys, timeout):
        deadline = monotonic() + timeout
        connections = {c: role for role, (_, c) in self.processes.items()}
        while any(key not in self.receipts for key in keys):
            self.sample()
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError(f'Missing benchmark receipts for {[key for key in keys if key not in self.receipts]}')
            for connection in wait(connections, timeout=min(remaining, .025)):
                role = connections[connection]
                try:
                    kind, block, payload = connection.recv()
                except EOFError:
                    raise RuntimeError(f'{role} exited before the benchmark finished') from None
                if kind == 'failed':
                    raise RuntimeError(f'{role}: {payload}')
                if kind == 'progress':
                    self.progress.append({'scan': block, **payload})
                    count = payload['validated_pairs']
                    if not count % 10_000:
                        print(f'Botsingsscan {block}: {count:,} paren gecontroleerd', flush=True)
                else:
                    self.receipts[kind, block, role] = payload
        return [self.receipts[key] for key in keys]


def _latency(rows):
    values = [row['duration_ms'] for row in rows]
    return {'count': len(values), 'p50_ms': median(values), 'p95_ms': percentile(values, .95), 'max_ms': max(values)}


def _fully_overlapped(block, scan):
    return all(scan['narrow_start_ns'] <= block[role]['offered_ns'] < scan['narrow_end_ns']
               and block[role]['exact_ns'] <= scan['narrow_end_ns'] for role in FOREGROUND_ROLES)


def _summarize(blocks, scans, progress, observation, timeline, pids):
    windows = {}
    fully_overlapped = simultaneous = 0
    all_offers_during_scan = True
    by_scan = {scan['scan']: scan for scan in scans}
    window_begin = min(block['part']['offered_ns'] for block in blocks)
    window_end = max(block[role]['exact_ns'] for block in blocks for role in FOREGROUND_ROLES)
    for block in blocks:
        number = block['scan']
        scan = by_scan[number]
        scan_begin, scan_end = scan['narrow_start_ns'], scan['narrow_end_ns']
        offers = [block[role]['offered_ns'] for role in FOREGROUND_ROLES]
        finishes = [block[role]['exact_ns'] for role in FOREGROUND_ROLES]
        all_offers_during_scan &= all(scan_begin <= offer < scan_end for offer in offers)
        simultaneous += max(max(offers), scan_begin) < min(min(finishes), scan_end)
        fully_overlapped += _fully_overlapped(block, scan)
        begin, end = windows.get(number, (scan_end, scan_begin))
        windows[number] = max(scan_begin, min(begin, min(offers))), min(scan_end, max(end, max(finishes)))
    mixed_samples = [sample for sample in timeline
                     if any(begin <= sample['at_ns'] <= end for begin, end in windows.values())]
    part_pids, drawing_pids = set(pids['part']), set(pids['drawing'])
    overlaps = 0
    for sample in mixed_samples:
        computing = set(sample.get('active_pids', ()))
        overlaps += bool(computing & part_pids and computing & drawing_pids and computing - part_pids - drawing_pids)
    timings = {role: _latency([block[role] for block in blocks]) for role in FOREGROUND_ROLES}
    span_seconds = (window_end - window_begin) / 1e9
    mixed_pairs = 0
    for item in progress:
        window = windows.get(item['scan'])
        if window and window[0] <= item['at_ns'] <= window[1]:
            mixed_pairs += 1_000
    first = scans[0]
    scan_seconds = sum(scan['narrow_ms'] for scan in scans) / 1_000
    scan_pairs = sum(scan['exact_results'] for scan in scans)
    throughput = {'mixed_phase_seconds': span_seconds,
                  'mixed_phase_scope': 'from first counted offer to last counted exact result, including gaps',
                  'parts_per_second': len(blocks) / span_seconds,
                  'joints_per_second': len(blocks) / span_seconds,
                  'views_per_second': len(blocks) * 120 / span_seconds,
                  'mixed_pairs_per_second_approx': mixed_pairs / span_seconds,
                  'collision_pair_sampling_granularity': 1_000,
                  'full_scan_pairs_per_second': first['exact_results'] * 1_000 / first['narrow_ms'],
                  'completed_full_scans': len(scans), 'total_full_scan_pairs': scan_pairs,
                  'total_full_scan_seconds': scan_seconds,
                  'all_full_scans_pairs_per_second': scan_pairs / scan_seconds}
    if all(scan['exact_contacts'] == scan['exact_results'] for scan in scans):
        throughput.update(mixed_contacts_per_second_approx=throughput['mixed_pairs_per_second_approx'],
                          collision_contact_sampling_granularity=1_000,
                          full_scan_contacts_per_second=throughput['full_scan_pairs_per_second'],
                          total_full_scan_contacts=scan_pairs,
                          all_full_scans_contacts_per_second=throughput['all_full_scans_pairs_per_second'])
    return {'latency': timings, 'part_queue': _latency([{'duration_ms': b['part']['queue_ms']} for b in blocks]),
            'part_resource_wait': _latency([{'duration_ms': b['part']['resource_wait_ms']} for b in blocks]),
            'part_interactive_target_ms': INTERACTIVE_TARGET_MS,
            'part_target_met': timings['part']['p95_ms'] <= INTERACTIVE_TARGET_MS,
            'simultaneous_submissions_during_scan': all_offers_during_scan,
            'simultaneous_action_blocks': simultaneous, 'fully_overlapped_action_blocks': fully_overlapped,
            'three_workbench_active_lease_samples': overlaps, 'mixed_samples': len(mixed_samples),
            'throughput': throughput,
            'mixed_phase_sampled_private_bytes': max((row.get('private_bytes') or 0 for row in mixed_samples), default=0),
            **observation}


def _prepare_foreground(control, block):
    for role in ACTIONS:
        control.send(role, block)
    control.get([('prepared', block, role) for role in ACTIONS], 120)


def _offer_foreground(control, block, scan):
    offered = perf_counter_ns()
    for role in ACTIONS:
        control.send(role, offered)
    control.send('part', (block, offered))
    outcomes = control.get([('result', block, role) for role in FOREGROUND_ROLES], 200)
    rows = dict(zip(FOREGROUND_ROLES, outcomes, strict=True))
    for role, row in rows.items():
        cap = LATE_EDIT_WATCHDOG_MS if role == 'part' else benchmark.TIMEOUT_MS[ACTIONS[role]]
        _require(row['status'] == 'ok' and row['duration_ms'] < cap,
                 f'{role} action deadline or validation failed in block {block}')
    return {'block': block, 'scan': scan, **rows}


def _exercise(control, requested, continuous, expected_pairs, blocks, excluded, scans):
    block, prepared, no_overlap = 1, False, 0
    while len(blocks) < requested:
        scan = len(scans) + 1
        if continuous and not prepared:
            _prepare_foreground(control, block)
            prepared = True
        control.send('collision', scan)
        control.get([('action-started', scan, 'collision')], 30)
        candidates = []
        for _ in range(requested - len(blocks)):
            if not prepared:
                _prepare_foreground(control, block)
                prepared = True
            if continuous and ('action-finished', scan, 'collision') in control.receipts:
                break
            candidates.append(_offer_foreground(control, block, scan))
            prepared = False
            if block % 10 == 0:
                print(f'{block} actieseries gecontroleerd, overlap volgt na voltooiing van de scan', flush=True)
            block += 1
        result, = control.get([('result', scan, 'collision')], SCAN_WATCHDOG_S)
        _require(result['geometry_ok'] and result['candidates'] == result['exact_results'] == 50_000
                 and (expected_pairs is None or result['pairs_sha256'] == expected_pairs)
                 and (not scans or result['pairs_sha256'] == scans[0]['pairs_sha256'])
                 and result['planner']['slots'] == 4,
                 f'Collision evidence or execution route changed in scan {scan}')
        scans.append({'scan': scan, **result})
        accepted = 0
        for candidate in candidates:
            if continuous and not _fully_overlapped(candidate, result):
                excluded.append(candidate)
            else:
                blocks.append(candidate)
                accepted += 1
        print(f'{len(blocks)}/{requested} gemengde blokken gevalideerd', flush=True)
        no_overlap = 0 if accepted else no_overlap + 1
        _require(no_overlap < 3, 'Three complete scans could not contain a full foreground block')


def run(source, workspace, blocks, part_cores, *, continuous_scans=False, collision_source=None):
    source_hash = _hash(source)
    collision_path = source if collision_source is None else collision_source
    collision_hash = _hash(collision_path)
    ledger = workspace / 'budget.sqlite'
    os.environ['OPUS_COMPUTE_BUDGET_PATH'] = str(ledger)
    pids, rows, excluded, scans, error = {}, [], [], [], None
    with (_Coordinator(source, workspace, source_hash, part_cores, collision_source) as control,
          MixedObservation(os.getpid(), ledger) as observer):
        try:
            historical = json.loads((ROOT / 'phase4/collision-planner-results.json').read_text(encoding='utf-8'))
            _require(historical['protocol']['source_sha256'] == source_hash,
                     'Joint and drawing source differs from the qualified fixture')
            expected_pairs = historical['rows'][0]['pairs_sha256'] if collision_source is None else None
            roles = ('part', 'collision', 'joint', 'drawing')
            print('Werkbanken en exacte bronnen voorbereiden', flush=True)
            pids = dict(zip(roles, control.get([('ready', 0, role) for role in roles], 120), strict=True))
            control.observer = observer
            _exercise(control, blocks, continuous_scans, expected_pairs, rows, excluded, scans)
        except Exception:
            error = format_exc()
            print(error, flush=True)
        finally:
            control.sample()
            observation, timeline, progress = observer.report(), observer.timeline, control.progress
    unchanged = _hash(source) == source_hash
    collision_unchanged = _hash(collision_path) == collision_hash
    summary = _summarize(rows, scans, progress, observation, timeline, pids) if not error else observation
    verified = (not error and unchanged and collision_unchanged and summary['simultaneous_submissions_during_scan'] and
                summary['part_target_met'] and (not continuous_scans or summary['fully_overlapped_action_blocks'] == blocks) and
                observation['memory']['valid_samples'] > 0 and observation['budget']['valid_samples'] > 0 and
                observation['budget']['peak']['cpu_slots_used'] == 8 and
                observation['budget']['explicit_core_overlap_samples'] == observation['budget']['over_capacity_samples'] == 0 and
                (part_cores != 2 or summary['three_workbench_active_lease_samples'] > 0))
    return {'verified': bool(verified), 'error': error, 'host': {'platform': platform(), 'processor': processor()},
            'protocol': {'blocks': blocks, 'part_native_threads': part_cores, 'source_sha256': source_hash,
                         'source_unchanged': unchanged, 'order': 'one common offer once joint and drawing sources are ready',
                         'collision_source_sha256': collision_hash, 'collision_source_unchanged': collision_unchanged,
                         'collision_fixture': 'unique' if collision_source is not None else 'repeated-contact',
                         'continuous_scans': continuous_scans, 'excluded_boundary_blocks': len(excluded),
                         'joint_action_limit_ms': benchmark.TIMEOUT_MS[contracts.ASSEMBLY],
                         'drawing_action_limit_ms': benchmark.TIMEOUT_MS[contracts.DRAWING],
                         'late_edit_harness_watchdog_ms': LATE_EDIT_WATCHDOG_MS,
                         'collision_action_limit_ms': None, 'private_commit_scope': 'entire sibling workbench process tree'},
            'summary': summary, 'blocks': rows, 'excluded_blocks': excluded,
            'collision': scans[0] if scans else None, 'collision_scans': scans, 'collision_progress': progress,
            'worker_pids': pids, 'reservation_and_memory_samples': timeline}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, default=60)
    parser.add_argument('--part-cores', type=int, choices=(2, 4), default=4)
    parser.add_argument('--continuous-scans', action='store_true',
                        help='repeat fresh full scans until each sampled block fits within one scan')
    parser.add_argument('--source', type=Path, default=LARGE_FIXTURE)
    parser.add_argument('--unique-collisions', type=Path, help='use the separate analytical 50,000-pair collision fixture')
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    if (options.blocks < 1 or options.output.exists() or not options.source.is_file()
            or options.unique_collisions is not None and not options.unique_collisions.is_file()):
        parser.error('Gebruik een positief aantal blokken, een geldige bron en een nieuw uitvoerbestand')
    with TemporaryDirectory(prefix='opus-shared-test-') as folder:
        result = run(options.source.resolve(), Path(folder), options.blocks, options.part_cores,
                     continuous_scans=options.continuous_scans,
                     collision_source=None if options.unique_collisions is None else options.unique_collisions.resolve())
    with options.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({**result['summary'], 'verified': result['verified']}, ensure_ascii=False, indent=2), flush=True)
    return 0 if result['verified'] else 1


if __name__ == '__main__':
    freeze_support()
    raise SystemExit(main())
