"""Pair allocator settings on real part rebuilds and a bounded mixed workbench sample."""

from argparse import ArgumentParser
from functools import partial
from hashlib import file_digest
import json
from math import isclose
from multiprocessing import freeze_support, set_executable
import os
from pathlib import Path
from random import Random
from statistics import median
from subprocess import Popen
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns, sleep
from traceback import format_exc
from unittest.mock import patch

from phase1 import features, fixtures, model
from phase1.cpu_topology import physical_cpus
from phase1.planner_worker import _configure
from phase1.verify_native_history import _witness
from phase4 import mixed_workbench_bench as mixed
from phase4 import unique_collision_fixture as unique
from phase4.release_collision_bench import LARGE_FIXTURE, ROOT, _TreeMemory, _hash
from phase4.statistics import percentile


_ALLOCATOR = {
    'ucrt': {'MIMALLOC_DISABLE_REDIRECT': '1'},
    'default': {'MIMALLOC_DISABLE_REDIRECT': '0'},
    'purge0': {'MIMALLOC_DISABLE_REDIRECT': '0', 'MIMALLOC_PURGE_DELAY': '0'},
    'purge0_arena64': {'MIMALLOC_DISABLE_REDIRECT': '0', 'MIMALLOC_PURGE_DELAY': '0',
                       'MIMALLOC_ARENA_RESERVE': '64M'},
}
_MIXED_ARMS = {
    'ucrt': ('ucrt', 'ucrt'),
    'default_workers': ('ucrt', 'default'),
    'purge0_workers': ('ucrt', 'purge0'),
    'purge0_all': ('purge0', 'purge0'),
}
_BASE = ROOT / 'phase2' / '.fixtures' / 'collision-unique-50k.opusasm'


def _require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def _sha(path):
    with Path(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _write(path, result):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')


def _python_runtime():
    return {'executable': sys.executable, 'prefix': sys.prefix, 'base_executable': sys._base_executable}


def _config_allocator(environment, condition, role):
    for key in list(environment):
        if key.upper().startswith('MIMALLOC_'):
            del environment[key]
    environment.update(_ALLOCATOR[condition])
    environment['OPUS_ALLOCATOR_ROLE'] = role


def _plate(cores, repetitions):
    cpus = physical_cpus(cores)
    _require(len(cpus) == cores, 'Not enough physical cores')
    settings = _configure(cores, cpus)
    from hashlib import sha256

    documents = {
        'small': [model.update_parameter(model.new_document(), 'breedte', f'{width} mm')
                  for width in (120, 122, 124, 126)],
        'plate150': [model.update_parameter(fixtures.plate(150), 'breedte', f'{width} mm')
                     for width in (1200, 1202, 1204, 1206)],
    }
    results = {}
    with features.planned_hole_batches(cores) as execution:
        for label, inputs in documents.items():
            baseline = model.evaluate(inputs[0])
            rows, witnesses = [], []
            if label == 'plate150':
                fixtures.plate_oracle(baseline, 150)
            for position in range(repetitions):
                case = position % len(inputs)
                previous_builds = execution.native_builds
                start = perf_counter_ns()
                candidate = model.evaluate(inputs[case])
                duration = (perf_counter_ns() - start) / 1e6
                batches = execution.native_builds - previous_builds
                if label == 'plate150':
                    fixtures.plate_oracle(candidate, 150, width=1200 + 2 * case)
                    _require(batches == 1, 'The 150-hole test must run one qualified native batch')
                body, ports, ambiguity, members = _witness(candidate.stage)
                mark = (sha256(body).hexdigest(),
                        sha256(repr((ports, ambiguity, members, candidate.measure)).encode('utf-8')).hexdigest())
                rows.append({'case': case, 'wall_ms': duration, 'native_batches': batches, 'witness': mark})
                witnesses.append(mark)
            results[label] = {'distinct_models': len(inputs), 'rows': rows}
    return {'pid': os.getpid(), 'affinity': settings, 'python_runtime': _python_runtime(), 'plate': results}


def _sample_collision(source, pairs, stop, milestone):
    from collections import Counter

    from phase2.model import Assembly
    from phase2.verify import near_pair

    oracle = unique.expected_pairs(count=pairs)
    options = dict(batch_size=256, clearance=unique.CLEARANCE, dirty=tuple(pair[0] for pair in oracle),
                   max_pairs=pairs, cancel=stop.is_set)
    with Assembly(source) as assembly:
        index = assembly.collision_index()
        expected = [near_pair(*pair) for batch in index.candidate_batches(**options) for pair in batch]
        _require(len(set(expected)) == len(expected) == pairs and all(pair in oracle for pair in expected),
                 'Candidate prefix differs from independently enumerated pairs')
        count = Counter()
        found = set()
        start = perf_counter_ns()
        milestone('action-started', start)
        for item in assembly.collisions(**options):
            pair = near_pair(*item.pair)
            kind, distance, volume = oracle[pair]
            _require(pair not in found and item.classification == kind
                     and isclose(item.distance, distance, rel_tol=0, abs_tol=1e-7)
                     and isclose(item.volume, volume, rel_tol=0, abs_tol=1e-6),
                     f'Collision oracle failed at {pair}')
            found.add(pair)
            count[kind] += 1
            if len(found) % 1000 == 0:
                milestone('progress', {'at_ns': perf_counter_ns(), 'validated_pairs': len(found)})
        end = perf_counter_ns()
        milestone('action-finished', end)
        profile = assembly.planner_profile
        _require(found == set(expected) and profile['mode'] == 'process' and profile['slots'] == 4
                 and profile['native_pair_calls'] == pairs and profile['contact_memo_hits'] == 0,
                 'Sample did not finish through the exact worker route')
    from hashlib import sha256
    return {'pairs': pairs, 'classes': dict(count), 'narrow_start_ns': start, 'narrow_end_ns': end,
            'narrow_ms': (end - start) / 1e6, 'planner': profile,
            'pairs_sha256': sha256(json.dumps(sorted(found)).encode('utf-8')).hexdigest()}


# Capture the regular target before the coordinator substitutes this wrapper.
_production_serve = mixed._serve


def _workbench(role, conn, source, workspace, source_hash, part_cores, stop, use_unique, *,
               worker_condition, pairs):
    _config_allocator(os.environ, worker_condition, 'worker')
    set_executable(os.environ['OPUS_ALLOCATOR_LAUNCHER'])
    if role != 'collision':
        return _production_serve(role, conn, source, workspace, source_hash, part_cores, stop, use_unique)
    with conn:
        try:
            conn.send(('ready', 0, []))
            scan = conn.recv()
            if scan is not None:
                def milestone(event, value):
                    conn.send((event, scan, value))
                result = _sample_collision(source, pairs, stop, milestone)
                conn.send(('result', scan, result))
                conn.recv()
        except Exception:
            conn.send(('failed', 0, format_exc()))


def _mixed(cores, worker_condition, pairs, blocks, folder):
    cpus = physical_cpus(cores)
    _require(len(cpus) == cores, 'Not enough physical cores')
    affinity = _configure(cores, cpus)
    ledger = folder / 'budget.sqlite'
    os.environ['OPUS_COMPUTE_BUDGET_PATH'] = str(ledger)
    os.environ['OPUS_ALLOCATOR_ROLE'] = 'host'
    set_executable(os.environ['OPUS_ALLOCATOR_LAUNCHER'])
    source_hash = _hash(LARGE_FIXTURE)
    target = partial(_workbench, worker_condition=worker_condition, pairs=pairs)
    with (patch.object(mixed, '_serve', target),
          mixed._Coordinator(LARGE_FIXTURE, folder, source_hash, 4, _BASE) as control,
          mixed.MixedObservation(os.getpid(), ledger) as observer):
        roles = (*mixed.FOREGROUND_ROLES, 'collision')
        ready = control.get([('ready', 0, role) for role in roles], 120)
        control.observer = observer
        mixed._prepare_foreground(control, 1)
        control.send('collision', 1)
        control.get([('action-started', 1, 'collision')], 30)
        rows = [mixed._offer_foreground(control, 1, 1)]
        for number in range(2, blocks + 1):
            mixed._prepare_foreground(control, number)
            rows.append(mixed._offer_foreground(control, number, 1))
        scan, = control.get([('result', 1, 'collision')], mixed.SCAN_WATCHDOG_S)
        control.sample()
        observation = observer.report()
    overlap = sum(mixed._fully_overlapped(row, scan) for row in rows)
    budget = observation['budget']
    _require(overlap == len(rows) and budget['peak']['cpu_slots_used'] == cores
             and budget['explicit_core_overlap_samples'] == budget['over_capacity_samples'] == 0,
             f'This sample needs full overlap at {cores} cores: observed {overlap}/{len(rows)} with {budget}')
    _require(_hash(LARGE_FIXTURE) == source_hash, 'The fixture was modified during the allocator experiment')
    return {'pid': os.getpid(), 'affinity': affinity, 'python_runtime': _python_runtime(),
            'ready_worker_pids': dict(zip(roles, ready, strict=True)),
            'blocks': rows, 'collision': scan, 'observation': observation, 'overlapped': overlap,
            'source_sha256': source_hash, 'collision_source_sha256': _hash(_BASE)}


def _qualify_receipts(result, receipts, host, workers):
    for receipt in receipts:
        mode = workers if receipt['role'] == 'worker' else host
        allocation = receipt['allocator']
        _require(allocation['redirected'] is (mode != 'ucrt')
                 and allocation['occt_allocation_in_mimalloc_heap'] is (mode != 'ucrt')
                 and receipt['purge_delay_ms'] == (0 if mode.startswith('purge0') else 1000),
                 f'Allocator does not match process role: {receipt}')
        if mode == 'purge0_arena64':
            _require(receipt['arena_reservation_bytes'] == 64 * 1024**2, 'The arena override was not active')
    pids = {row['pid']: row['role'] for row in receipts}
    _require(pids.get(result['pid']) == 'host', 'Missing the parent allocator activation')
    if 'observation' in result:
        sampled = set(map(int, result['observation']['memory']['individual_peak_bytes']))
        known_workers = {pid for ids in result['ready_worker_pids'].values() for pid in ids}
        _require(sampled <= pids.keys() and known_workers
                 and all(pids.get(pid) == 'worker' for pid in known_workers),
                 f'Missing allocator evidence for sampled or planned PIDs {sampled - pids.keys()}, {known_workers}')


def _run_arm(args, mode, condition, cores):
    with TemporaryDirectory(prefix='opus-allocator-arm-') as name:
        folder = Path(name)
        receipts = folder / 'receipts'
        receipts.mkdir()
        report = folder / 'arm.json'
        host, workers = _MIXED_ARMS[condition] if mode == 'mixed' else (condition, condition)
        environment = os.environ.copy()
        _config_allocator(environment, host, 'host')
        environment.update(OPUS_ALLOCATOR_BASE_PYTHON=sys.executable, OPUS_ALLOCATOR_RECEIPTS=str(receipts),
                           OPUS_ALLOCATOR_LAUNCHER=str(args.launcher))
        dlls = Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs'
        environment['PATH'] = os.pathsep.join(map(str, (Path(sys.base_prefix), dlls, environment['PATH'])))
        command = [str(args.launcher), '-B', '-m', __spec__.name, 'child', '--mode', mode, '--cores', str(cores),
                   '--worker-condition', workers, '--pairs', str(args.pairs), '--blocks', str(args.blocks),
                   '--repeat', str(args.repeat), '--output', str(report)]
        log = folder / 'stderr.log'
        with log.open('wb') as stderr, Popen(command, cwd=ROOT, env=environment, stderr=stderr) as process:
            memory = _TreeMemory(process.pid)
            try:
                while process.poll() is None:
                    memory.sample()
                    sleep(.05)
            finally:
                observation = memory.report()
                memory.close()
        diagnostics = log.read_text(encoding='utf-8', errors='replace').splitlines()
        location_warnings = sum(line.startswith('Failed to find real location of ') for line in diagnostics)
        actionable = [line for line in diagnostics if not line.startswith('Failed to find real location of ')]
        _require(process.returncode == 0 and report.is_file(),
                 f'{mode} {condition} child failed:\n' + '\n'.join(actionable[-60:]))
        result = json.loads(report.read_text(encoding='utf-8'))
        _require(Path(result['python_runtime']['prefix']).samefile(sys.prefix),
                 f'Launcher changed the Python environment: {result["python_runtime"]}')
        data = [json.loads(path.read_text(encoding='utf-8')) for path in sorted(receipts.glob('*.json'))]
        _qualify_receipts(result, data, host, workers)
        if mode == 'plate':
            result['observation'] = {'memory': observation}
        else:
            result['whole_lifecycle_memory'] = observation
        return {'allocator_receipts': data, 'launcher_location_warnings': location_warnings,
                'other_stderr': actionable[-60:], 'result': result}


def _interval(values):
    rng = Random(1729)
    boot = [median(rng.choices(values, k=len(values))) for _ in range(5000)]
    return [percentile(boot, .025), percentile(boot, .975)]


def _metric(row, name):
    result = row['result']
    if name == 'peak_commit_mib':
        memory = result.get('whole_lifecycle_memory', result['observation']['memory'])
        return memory['peak_sample']['private_bytes'] / 1024**2
    if name in ('small', 'plate150'):
        return median(item['wall_ms'] for item in result['plate'][name]['rows'])
    if name == 'scan':
        return result['collision']['narrow_ms']
    return median(block[name]['duration_ms'] for block in result['blocks'])


def _summary(rows, criteria, conditions):
    pairs = (('purge0', 'default'), ('purge0_arena64', 'purge0'),
             ('purge0_workers', 'default_workers'), ('purge0_all', 'purge0_workers'))
    report = {}
    for field in criteria:
        standard = [_metric(block['arms']['ucrt'], field) for block in rows]
        cells = {}
        for name in conditions:
            values = [_metric(block['arms'][name], field) for block in rows]
            deltas = [current - before for current, before in zip(values, standard, strict=True)]
            cells[name] = {'p50': median(values), 'p95': percentile(values, .95), 'min': min(values), 'max': max(values),
                           'paired_delta_p50': median(deltas), 'paired_delta_ci95': _interval(deltas)}
            if field in ('part', 'joint', 'drawing'):
                pooled = [item[field]['duration_ms'] for block in rows
                          for item in block['arms'][name]['result']['blocks']]
                cells[name]['pooled_action_count'] = len(pooled)
                cells[name]['pooled_action_p95_ms'] = percentile(pooled, .95)
        cells['direct_contrasts'] = {}
        for new, base in pairs:
            if new in conditions and base in conditions:
                deltas = [_metric(block['arms'][new], field) - _metric(block['arms'][base], field) for block in rows]
                cells['direct_contrasts'][f'{new}_minus_{base}'] = {'paired_delta_p50': median(deltas),
                                                                   'paired_delta_ci95': _interval(deltas)}
        report[field] = cells
    return report


def _verify_across_arms(baseline, other, mode):
    if mode == 'plate':
        for key in baseline['plate']:
            _require([row['witness'] for row in baseline['plate'][key]['rows']] ==
                     [row['witness'] for row in other['plate'][key]['rows']],
                     f'Allocator changed geometry or references for {key}')
    else:
        _require(baseline['collision']['pairs_sha256'] == other['collision']['pairs_sha256']
                 and baseline['collision']['classes'] == other['collision']['classes'],
                 'Allocator changed the sampled collision output')


def _experiment(args):
    runs = {}
    modes = ('plate', 'mixed') if args.mode == 'both' else (args.mode,)
    for mode in modes:
        conditions = tuple(args.arms or (_ALLOCATOR if mode == 'plate' else _MIXED_ARMS))
        criteria = ('small', 'plate150') if mode == 'plate' else ('part', 'joint', 'drawing', 'scan')
        for cores in args.cores:
            rows = []
            for repeat in range(args.trials if mode == 'plate' else args.mixed_trials):
                shift = repeat % len(conditions)
                order = conditions[shift:] + conditions[:shift]
                arms = {}
                for condition in order:
                    print(f'{mode}, {cores} cores, block {repeat + 1}: {condition}', flush=True)
                    arms[condition] = _run_arm(args, mode, condition, cores)
                base = arms['ucrt']['result']
                for arm in arms.values():
                    _verify_across_arms(base, arm['result'], mode)
                rows.append({'block': repeat + 1, 'order': order, 'arms': arms})
            runs[f'{mode}_{cores}'] = {'cores': cores, 'independent_plate_models_per_size': 4 if mode == 'plate' else None,
                                       'independent_workbench_models': 1 if mode == 'mixed' else None,
                                       'paired_blocks': rows, 'summary': _summary(rows, (*criteria, 'peak_commit_mib'),
                                                                                  conditions)}
    files = [Path(__file__), ROOT / 'phase4/allocator_lab/launcher.cpp', ROOT / 'phase4/mixed_workbench_bench.py',
             ROOT / 'phase1/features.py', ROOT / 'phase1/model.py', ROOT / 'phase1/query.py',
             ROOT / 'phase2/planner_jobs.py', ROOT / 'phase3/workbench.py']
    return {'sources_sha256': {str(file.relative_to(ROOT)): _sha(file) for file in files},
            'launcher_sha256': _sha(args.launcher), 'plate_rebuilds_per_arm': args.repeat,
            'mimalloc_dll_sha256': _sha(args.launcher.parent / 'mimalloc.dll'),
            'mixed_collision_prefix': args.pairs, 'mixed_foreground_offers_per_arm': args.blocks,
            'summary_scope': 'percentiles of arm-level medians, with separately identified pooled action p95',
            'mixed_scope': 'actual 150-hole editor, 50k-occurrence joint, 120 drawing views and a '
                           'bounded unique exact narrow-phase prefix of the 50k-pair fixture',
            'runs': runs}


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    parent = commands.add_parser('measure')
    parent.add_argument('launcher', type=Path)
    parent.add_argument('--mode', choices=('plate', 'mixed', 'both'), default='both')
    parent.add_argument('--cores', type=int, nargs='+', choices=(4, 8), default=(4, 8))
    parent.add_argument('--trials', type=int, default=8)
    parent.add_argument('--mixed-trials', type=int, default=4)
    parent.add_argument('--arms', nargs='+', help='Run a subset including ucrt for a quick qualification')
    child = commands.add_parser('child')
    child.add_argument('--mode', choices=('plate', 'mixed'), required=True)
    child.add_argument('--cores', type=int, choices=(4, 8), required=True)
    child.add_argument('--worker-condition', choices=tuple(_ALLOCATOR), required=True)
    for command in (parent, child):
        command.add_argument('--repeat', type=int, default=4)
        command.add_argument('--pairs', type=int, default=3000)
        command.add_argument('--blocks', type=int, default=2)
        command.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.repeat < 4 or not 1 <= args.pairs <= unique.PAIR_COUNT or args.blocks < 1 or args.output.exists():
        parser.error('Choose valid workloads and a new output file')
    if args.command == 'measure':
        names = _ALLOCATOR.keys() if args.mode == 'plate' else _MIXED_ARMS.keys()
        if args.mode == 'both':
            names &= _ALLOCATOR.keys()
        if (args.trials < 1 or args.mixed_trials < 1
                or args.arms and ('ucrt' not in args.arms or not set(args.arms) <= set(names))):
            parser.error('Choose positive trial counts and arms including ucrt')
        args.launcher = args.launcher.absolute()
        if not args.launcher.is_file():
            parser.error('Choose the built allocator launcher')
        _write(args.output, _experiment(args))
    elif args.mode == 'plate':
        _write(args.output, _plate(args.cores, args.repeat))
    else:
        with TemporaryDirectory(prefix='opus-allocator-workbench-') as name:
            _write(args.output, _mixed(args.cores, args.worker_condition, args.pairs, args.blocks, Path(name)))


if __name__ == '__main__':
    freeze_support()
    main()
