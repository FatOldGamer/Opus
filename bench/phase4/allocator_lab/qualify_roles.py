"""Qualify allocator time and private commit separately for part and native worker roles."""

from argparse import ArgumentParser
from contextlib import ExitStack
import ctypes as C
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Queue
from random import Random
from statistics import median
from subprocess import PIPE, Popen, TimeoutExpired
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import perf_counter_ns

from phase0 import geometry, occt_collections
from phase0.verify import machine_info
from phase1 import features, fixtures, model, query, references
from phase1.cpu_topology import physical_cpus, set_affinity
from phase1.planner_worker import _configure
from phase1.verify_native_history import _witness
from phase2.metrics import ProcessMemory, _Memory
from phase4.statistics import percentile


ROOT = Path(__file__).resolve().parents[2]
MODELS = tuple(range(8))
FAMILIES = ('small', 'plate150')
BUDGET_MIB = {'part': 64, 'worker': 16}
MIB = 1024**2


def _require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def _hash(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def _mark(result):
    body, port, ambiguous, members = _witness(result.stage)
    reference_data = [(name, [sha256(shape).hexdigest() for shape in shapes])
                      for name, shapes in sorted(members.items())]
    metadata = json.dumps([repr(port), sorted(ambiguous), reference_data, result.measure], sort_keys=True)
    return [sha256(body).hexdigest(), sha256(metadata.encode()).hexdigest()]


def _child(args):
    cpus = physical_cpus(args.cores)
    affinity = _configure(args.cores, cpus)
    _require(len(cpus) == args.cores and affinity['affinity'] == 'process-mask', 'Part CPU mask was not applied')
    _require(not references.uses_native_history(), 'Use the default part route for allocator qualification')
    big = args.family == 'plate150'
    base = fixtures.plate(150) if big else model.new_document()
    widths = {i: (1200 if big else 120) + 2 * i for i in MODELS}
    documents = {i: model.update_parameter(base, 'breedte', f'{widths[i]} mm') for i in MODELS}
    expected = {}
    with features.planned_hole_batches(args.cores) as execution:
        for i, document in documents.items():
            built = model.evaluate(document)
            if big:
                fixtures.plate_oracle(built, 150, width=widths[i])
            else:
                _require(built.measure['valid'] and built.measure['solids'] == 1, 'Invalid small-plate fixture')
            expected[i] = _mark(built)
            del built
        print(json.dumps({'pid': os.getpid(), 'affinity': affinity, 'witnesses': expected, 'width_mm': widths,
                          'python_venv': sys.prefix}), flush=True)
        for command in map(str.strip, sys.stdin):
            if command == 'stop':
                break
            case = int(command)
            last_builds = execution.native_builds
            start = perf_counter_ns()
            exact = model.evaluate(documents[case])
            end = perf_counter_ns()
            mark = _mark(exact)
            _require(expected[case] == mark and execution.native_builds - last_builds == int(big),
                     f'Fixture {case} changed its exact body, design intent or native work')
            del exact
            print(json.dumps({'case': case, 'start_ns': start, 'end_ns': end, 'witness': mark}), flush=True)


class _CommitSensor(ProcessMemory):
    def __init__(self, pid):
        super().__init__(pid)
        self.pid = pid

    def read(self):
        info = _Memory(size=C.sizeof(_Memory))
        if not self._kernel.K32GetProcessMemoryInfo(self._handles[self.pid], C.byref(info), info.size):
            raise C.WinError(C.get_last_error())
        return perf_counter_ns(), info.private_usage, info.peak_commit


class _Actor:
    def __init__(self, args, folder, role, family, cores, mode):
        from .run import _config_allocator

        env = os.environ.copy()
        _config_allocator(env, mode, 'host')
        env['PYTHONPATH'] = ''
        env.pop('OPUS_C3_FIXTURE', None)
        env.pop('OPUS_PROBE_COMMITTED_ARENA_MIB', None)
        dlls = Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs'
        env['PATH'] = os.pathsep.join(map(str, (Path(sys.base_prefix), dlls, env['PATH'])))
        if role == 'part':
            self.receipts = folder / 'receipts'
            self.receipts.mkdir()
            env.update(OPUS_ALLOCATOR_BASE_PYTHON=sys.executable, OPUS_ALLOCATOR_RECEIPTS=str(self.receipts),
                       OPUS_ALLOCATOR_LAUNCHER=str(args.launcher))
            command = [str(args.launcher), '-B', '-m', getattr(args, 'part_child_module', __spec__.name),
                       'child', '--family', family, '--cores', str(cores)]
        else:
            env['OPUS_C3_FIXTURE'] = family
            command = [str(args.native), '--c3-threads', str(folder / 'breps'),
                       *(str(core.logical_index) for core in physical_cpus(8))]
        self.log = (folder / 'stderr.log').open('w+', encoding='utf-8', errors='replace')
        try:
            self.process = Popen(command, cwd=ROOT, env=env, stdin=PIPE, stdout=PIPE, stderr=self.log,
                                 text=True, encoding='utf-8', errors='replace')
        except OSError:
            self.log.close()
            raise
        self.responses = Queue()
        self.reader = Thread(target=self._receive, daemon=True)
        self.reader.start()
        self.sensor = None
        try:
            self.startup = self.read(timeout=90)
            self.native_brep_sha256 = {}
            if role == 'part':
                path = self.receipts / f'{self.process.pid}.json'
                self.allocator = json.loads(path.read_bytes())
                _require(Path(self.startup['python_venv']).samefile(sys.prefix), 'Part worker changed Python environment')
            else:
                self.allocator = self.startup
                self.native_brep_sha256 = {path.name: _hash(path) for path in (folder / 'breps').glob('*.brep')}
                _require(len(self.native_brep_sha256) == 3 * len(MODELS), 'Missing exact body or named member bytes')
            actual = self.allocator['allocator']
            _require(actual['redirected'] is (mode != 'ucrt')
                     and actual['occt_allocation_in_mimalloc_heap'] is (mode != 'ucrt'),
                     f'Allocator activation differs from {mode}')
            _require(self.allocator['purge_delay_ms'] == (0 if mode.startswith('purge0') else 1000),
                     f'Purge option differs from {mode}')
            if mode == 'purge0_arena64':
                _require(self.allocator['arena_reservation_bytes'] == 64 * MIB, 'The requested arena size was not set')
            self.sensor = _CommitSensor(self.process.pid)
        except BaseException:
            self.close()
            raise

    def _receive(self):
        try:
            for line in self.process.stdout:
                self.responses.put(line)
        finally:
            self.responses.put(None)

    def read(self, timeout=30):
        try:
            result = self.responses.get(timeout=timeout)
        except Empty as error:
            raise TimeoutError(f'No allocator actor response within {timeout} seconds') from error
        if not result:
            self.log.seek(0)
            raise RuntimeError(f'Allocator actor stopped ({self.process.poll()}): {self.log.read()[-3000:]}')
        return json.loads(result)

    def request(self, command):
        samples, failures = [self.sensor.read()], []
        stopped = Event()

        def watch():
            try:
                while not stopped.wait(.003):
                    samples.append(self.sensor.read())
            except OSError as error:
                failures.append(error)

        poller = Thread(target=watch)
        poller.start()
        try:
            self.process.stdin.write(command + '\n')
            self.process.stdin.flush()
            response = self.read()
            samples.append(self.sensor.read())
        finally:
            stopped.set()
            poller.join()
        if failures:
            raise failures[0]
        return response, samples

    def close(self):
        if self.sensor is not None:
            self.sensor.close()
        if self.process.poll() is None:
            try:
                self.process.stdin.write('stop\n')
                self.process.stdin.flush()
                self.process.wait(timeout=10)
            except (OSError, TimeoutExpired):
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()
        self.reader.join(timeout=5)
        self.process.stdout.close()
        self.log.close()


def _measurement(actor, role, cores, order):
    if role == 'part':
        case, = order
        row, samples = actor.request(str(case))
        _require(row['case'] == case, 'Received a different part variant')
        start, end = row['start_ns'], row['end_ns']
        times = {case: (end - start) / 1e6}
        evaluation = times[case]
    else:
        mode = 'four' if cores == 4 else 'persistent'
        row, samples = actor.request(mode + ' ' + ' '.join(str(41 + case) for case in order))
        qpc = actor.startup['qpc_frequency']
        start, end = (round(row[key] * 1e9 / qpc) for key in ('offer', 'completed'))
        times = {job['slot'] - 41: job['build_qpc'] * 1000 / qpc for job in row['jobs']}
        _require(set(times) == set(order) and len(row['lanes']) == cores, 'Native worker count or job slots differ')
        evaluation = (end - start) / 1e6
    inner = [memory for at, memory, _ in samples if start <= at <= end]
    before_bytes, after_bytes = samples[0][1], samples[-1][1]
    return {'model_ms': times, 'exact_window_ms': evaluation, 'before_private_bytes': before_bytes,
            'after_private_bytes': after_bytes, 'action_peak_private_bytes': max(before_bytes, after_bytes, *inner),
            'lifetime_peak_commit_bytes': max(sample[2] for sample in samples),
            'samples_in_evaluation': len(inner), 'detail': row}


def _interval(values):
    rng = Random(1729)
    centers = [median(rng.choices(values, k=len(values))) for _ in range(5000)]
    return [percentile(centers, .025), percentile(centers, .975)]


def _times(values):
    result = {'n': len(values), 'p50_ms': median(values), 'max_ms': max(values)}
    if len(values) >= 20:
        result['p95_ms'] = percentile(values, .95)
    return result


def _summary(rows, baseline, candidate, role, cores):
    scopes = {arm: [action for block in rows for action in block['actions'][arm]] for arm in (baseline, candidate)}
    model_stats = {}
    for i in MODELS:
        values = {arm: [action['model_ms'][i] for action in scopes[arm] if i in action['model_ms']]
                  for arm in scopes}
        deltas = []
        for block in rows:
            base, trial = (median(action['model_ms'][i] for action in block['actions'][arm] if i in action['model_ms'])
                           for arm in scopes)
            deltas.append(100 * (base - trial) / base)
        p50, interval = median(deltas), _interval(deltas)
        clean = all(max(measured) <= 3 * median(measured) for measured in values.values())
        model_stats[i] = {'paired_speed_gain_percent': p50, 'gain_ci95_percent': interval,
                          'max_within_three_times_median': clean,
                          'meets_time': clean and p50 >= 3 and interval[0] > 0,
                          'arms': {arm: _times(measured) for arm, measured in values.items()}}
    passed = sum(item['meets_time'] for item in model_stats.values())
    peaks = {arm: max(action['action_peak_private_bytes'] for action in actions) / MIB
             for arm, actions in scopes.items()}
    lifetimes = {arm: max(action['lifetime_peak_commit_bytes'] for action in actions) / MIB
                 for arm, actions in scopes.items()}
    deltas = [max(action['action_peak_private_bytes'] for action in block['actions'][candidate]) / MIB
              - max(action['action_peak_private_bytes'] for action in block['actions'][baseline]) / MIB for block in rows]
    unit_count = cores if role == 'worker' else 1
    budget = BUDGET_MIB[role]
    budget_peaks = {arm: max(peaks[arm], lifetimes[arm]) for arm in scopes}
    delta = (budget_peaks[candidate] - budget_peaks[baseline]) / unit_count
    return {'build_actions_per_arm': {arm: sum(len(action['model_ms']) for action in actions)
                                      for arm, actions in scopes.items()},
            'per_model': model_stats, 'passing_model_count': passed,
            'median_model_gain_percent': median([item['paired_speed_gain_percent'] for item in model_stats.values()]),
            'exact_window_ms': {arm: _times([action['exact_window_ms'] for action in actions])
                                for arm, actions in scopes.items()},
            'sampled_process_peaks_mib': peaks, 'process_lifetime_peaks_mib': lifetimes,
            'budget_process_peaks_mib': budget_peaks,
            'offers_sampled_in_evaluation': {arm: sum(action['samples_in_evaluation'] > 0 for action in actions)
                                             for arm, actions in scopes.items()},
            'paired_process_peak_delta_mib_p50': median(deltas), 'paired_process_peak_delta_mib_ci95': _interval(deltas),
            'peak_delta_mib_per_budget_unit': delta, 'budget_mib': budget,
            'budget_unit': 'active_worker_count_normalized_process_delta' if role == 'worker' else 'evaluation_process',
            'commit_passes': delta <= budget,
            'qualification_passes': len(rows) >= 2 and passed >= 7 and delta <= budget}


def _cell(args, folder, role, family, cores):
    modes = ('ucrt', 'default', 'purge0', 'purge0_arena64')
    with ExitStack() as stack:
        actors = {}
        for mode in modes:
            location = folder / mode
            location.mkdir()
            actor = _Actor(args, location, role, family, cores, mode)
            actors[mode] = actor
            stack.callback(actor.close)
        baseline = actors['ucrt'].startup['witnesses']
        bodies = actors['ucrt'].native_brep_sha256
        _require(all(actor.startup['witnesses'] == baseline and actor.native_brep_sha256 == bodies
                     for actor in actors.values()),
                 'Allocator changed the body and named mapping on at least one plate variant')
        rng = Random(391)
        rows = []
        for block in range(args.blocks):
            active = modes if block < args.control_blocks else modes[:2]
            forward = active[::-1] if block % 2 else active
            order = forward + forward[::-1]
            models = list(MODELS)
            rng.shuffle(models)
            offers = [(i,) for i in models] if role == 'part' else [tuple(models)]
            measurements = {mode: [] for mode in active}
            for offer in offers:
                for mode in order:
                    measurements[mode].append(_measurement(actors[mode], role, cores, offer))
            rows.append({'order': order, 'model_order': models, 'actions': measurements})
            print(f'D3 {role}, {family}, {cores} cores, blok {block + 1}/{args.blocks}', flush=True)
        reports = {}
        for candidate in modes[1:]:
            paired = [row for row in rows if candidate in row['actions']]
            reports[candidate] = _summary(paired, 'ucrt', candidate, role, cores)
        direct = {(baseline, trial): _summary(rows[:args.control_blocks], baseline, trial, role, cores)
                  for baseline, trial in (('default', 'purge0'), ('purge0', 'purge0_arena64'))}
        return {'allocators': {arm: actor.allocator for arm, actor in actors.items()}, 'native_brep_sha256': bodies,
                'setup': {arm: actor.startup for arm, actor in actors.items()}, 'rows': rows, 'comparisons': reports,
                'tuning_contrasts': {f'{trial}_vs_{baseline}': value for (baseline, trial), value in direct.items()}}


def _run(args):
    cpus = physical_cpus(8)
    _require(len(cpus) == 8 and set_affinity(cpus) == 'process-mask', 'Use eight verified physical cores')
    cells = {}
    with TemporaryDirectory(prefix='opus-d3-') as name:
        directory = Path(name)
        for cores in args.cores:
            for family in args.families:
                path = directory / f'{family}-{cores}'
                path.mkdir()
                cells[f'{family}_{cores}'] = _cell(args, path, args.role, family, cores)
    from . import run

    files = [Path(__file__), Path(run.__file__), ROOT / 'phase4/allocator_lab/launcher.cpp',
             ROOT / 'phase2/metrics.py', *(Path(module.__file__) for module in (
                 geometry, occt_collections, features, fixtures, model, query, references))]
    if args.role == 'worker':
        files.extend(p for p in (ROOT / 'phase0/native_threads').glob('*')
                     if p.suffix in ('.hpp', '.cpp') or p.name == 'CMakeLists.txt')
    binary = args.launcher if args.role == 'part' else args.native
    report = {'host': machine_info(), 'sources_sha256': {str(p.relative_to(ROOT)): _hash(p) for p in files},
              'binaries_sha256': {p.name: _hash(p) for p in (binary, binary.parent / 'mimalloc.dll',
                                                            binary.parent / 'mimalloc-redirect.dll')},
              'role': args.role, 'protocol': {'model_variants_per_family': len(MODELS),
                  'blocks': args.blocks, 'control_blocks': args.control_blocks,
                  'pair_order': 'ABCDDCBA and DCBAABCD reduce to ABBA / BAAB for each compared pair',
                  'private_commit': 'sampled Windows PrivateUsage and whole-process PeakPagefileUsage',
                  'budget_mib': BUDGET_MIB[args.role]}, 'cells': cells}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


def main():
    parser = ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest='command', required=True)
    run = modes.add_parser('run')
    run.add_argument('--role', choices=tuple(BUDGET_MIB), required=True)
    run.add_argument('--launcher', type=Path)
    run.add_argument('--native', type=Path)
    run.add_argument('--output', type=Path, required=True)
    run.add_argument('--blocks', default=4, type=int)
    run.add_argument('--control-blocks', default=2, type=int)
    run.add_argument('--cores', default=(4, 8), nargs='+', type=int, choices=(4, 8))
    run.add_argument('--families', default=FAMILIES, nargs='+', choices=FAMILIES)
    child = modes.add_parser('child')
    child.add_argument('--family', choices=FAMILIES, required=True)
    child.add_argument('--cores', type=int, choices=(4, 8), required=True)
    args = parser.parse_args()
    if args.command == 'child':
        _child(args)
    else:
        binary = args.launcher if args.role == 'part' else args.native
        if (binary is None or not binary.is_file() or args.output.exists()
                or not 1 <= args.control_blocks <= args.blocks):
            parser.error('Choose the role binary, positive blocks and a new output file')
        if args.role == 'part':
            args.launcher = binary.resolve()
        else:
            args.native = binary.resolve()
        _run(args)


if __name__ == '__main__':
    main()
