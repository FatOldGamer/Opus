"""Differential ownership and bounded wire tests for the isolated Rust/OCCT C ABI."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from contextlib import ExitStack
import ctypes as C
from dataclasses import dataclass
from hashlib import file_digest
import json
from math import ceil, isclose, prod
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
from struct import pack, unpack, unpack_from
import sys
from threading import Thread
from time import perf_counter_ns


OPS = {name: index for index, name in enumerate(
    ('create', 'read', 'release', 'begin', 'build', 'publish', 'cancel', 'release_job', 'stats', 'clear', 'ping'), 1)}
STATUS = ('ok', 'invalid_wire', 'stale_handle', 'closed_job', 'stale_result', 'not_ready',
          'kernel_fault', 'capacity', 'panic')
CLASSES = ('latest', 'cancel_waiting', 'cancel_ready', 'superseded', 'released_target',
           'reused_job_slot', 'wrong_handle_class', 'explicit_clear')
MAX_U32 = 2**32 - 1
SEED = 1729
HERE = Path(__file__).resolve().parent


def packet(operation, *args):
    base = b'OPE2' + bytes((OPS[operation],))
    if operation == 'create':
        label, dimensions = args
        data = label.encode('utf-8')
        return base + pack('<I', len(data)) + data + pack('<3I', *dimensions)
    if operation == 'begin':
        return base + pack('<6I', *args[0], *args[1])
    return base + (pack('<3I', *args[0]) if args else b'')


def observe_stats(reply):
    if reply[:1] != b'\x00' or len(reply) != 45:
        raise ValueError(f'Invalid stats reply {reply!r}')
    return unpack_from('<3I4Q', reply, 1)


def watch_shape(reply):
    revision, size = unpack_from('<2I', reply, 1)
    end = 9 + size
    name = reply[9:end].decode('utf-8')
    values = unpack('<7d3I', reply[end:])
    return name, revision, values[:6], values[6], values[7:]


def percentile(ordered, fraction):
    return ordered[ceil(len(ordered) * fraction) - 1]


class Recorder:
    def __init__(self):
        self.samples = defaultdict(list)
        self.wire = defaultdict(Counter)
        self.cases = defaultdict(set)
        self.failures = Counter()
        self.examples = []

    def observe(self, action, case, received, duration, request_bytes):
        outcome = STATUS[received[0]] if received and received[0] < len(STATUS) else 'no_reply'
        key = f'{action}.{outcome}'
        self.samples[key].append(duration)
        self.wire[key][(request_bytes, len(received))] += 1
        self.cases[key].add(case)

    def require(self, condition, failure, detail):
        if not condition:
            self.failures[failure] += 1
            if len(self.examples) < 20:
                self.examples.append({'type': failure, 'detail': str(detail)})
            raise ValueError(detail)

    def report(self):
        report = {}
        for key, times in self.samples.items():
            values = sorted(times)
            report[key] = {'calls': len(times), 'independent_cases': len(self.cases[key]),
                           'p50_ns': median(values), 'p95_ns': percentile(values, .95),
                           'p99_ns': percentile(values, .99), 'min_ns': values[0], 'max_ns': values[-1],
                           'wire_bytes': [{'request': a, 'reply': b, 'calls': count}
                                          for (a, b), count in sorted(self.wire[key].items())],
                           'samples_ns': times}
        return dict(sorted(report.items()))


class Abi:
    def __init__(self, path):
        self.module = C.CDLL(str(path))
        self.call = self.module.opus_owner_call_v1
        self.call.argtypes = C.c_char_p, C.c_size_t, C.c_void_p, C.c_size_t
        self.call.restype = C.c_size_t
        self.output = C.create_string_buffer(128)

    def exchange(self, raw, *, size=None, capacity=128, null_output=False, canary=False):
        # Always provide real storage for every byte a non-null pointer permits.
        size = len(raw) if size is None else size
        if canary:
            C.memset(self.output, 0xA7, len(self.output))
        start = perf_counter_ns()
        count = self.call(raw, size, None if null_output else self.output, capacity)
        elapsed = perf_counter_ns() - start
        if not 0 <= count <= len(self.output):
            raise ValueError(f'Impossible output size {count}')
        if canary and self.output.raw[count:] != b'\xA7' * (len(self.output) - count):
            raise ValueError('ABI changed bytes outside its returned reply')
        return self.output.raw[:count], elapsed


@dataclass
class Document:
    name: str
    dimensions: tuple
    revision: int = 1
    last_request: int = 0


@dataclass
class Job:
    target: tuple
    dimensions: tuple
    revision: int
    request: int
    state: str = 'waiting'


class Oracle:
    """Independent Python state machine using symbolic request order and analytic boxes."""

    def __init__(self, abi, measurements):
        self.abi = abi
        self.recorder = measurements
        self.models, self.jobs = {}, {}
        self.issued = set()
        self.generations = {}
        self.request = self.created = 0
        self.case = 'setup'
        self.reused_slots = 0

    def expected(self, action, args):
        if action in ('create', 'stats', 'clear', 'ping'):
            return 0
        identifier = args[0]
        if action in ('read', 'release', 'begin'):
            return 0 if identifier in self.models else 2
        job = self.jobs.get(identifier)
        if job is None:
            return 2
        if action == 'release_job':
            return 0
        if job.state == 'closed' or (action == 'build' and job.state != 'waiting'):
            return 3
        if action == 'publish':
            if job.state == 'waiting':
                return 5
            current = self.models.get(job.target)
            if current is None or current.revision != job.revision or current.last_request != job.request:
                return 4
        return 0

    def _new_handle(self, raw, job):
        handle = unpack('<3I', raw[1:])
        owner, slot, generation = handle
        self.recorder.require(owner > 0 and generation > 0 and bool(slot & (1 << 31)) == job
                              and handle not in self.issued, 'handle_alias', handle)
        other_generation = self.generations.get((owner, slot))
        if other_generation is not None:
            self.recorder.require(generation > other_generation, 'generation_order', handle)
            self.reused_slots += 1
        self.generations[owner, slot] = generation
        self.issued.add(handle)
        return handle

    def step(self, action, *args, timed=False):
        raw = packet(action, *args)
        expected = self.expected(action, args)
        reply, duration = self.abi.exchange(raw)
        if timed:
            self.recorder.observe(action, self.case, reply, duration, len(raw))
        actual = reply[0] if reply else -1
        if actual == 0 and expected in (2, 4):
            self.recorder.failures['silent_stale_accepts'] += 1
        self.recorder.require(actual == expected, 'oracle_mismatches', (self.case, action, args, expected, actual))
        if actual:
            if action == 'publish' and actual == 4:
                self.jobs[args[0]].state = 'closed'
            return None
        if action == 'create':
            handle = self._new_handle(reply, False)
            self.models[handle] = Document(*args)
            self.created += 1
            return handle
        if action == 'begin':
            handle = self._new_handle(reply, True)
            target, dims = args
            self.request += 1
            model = self.models[target]
            model.last_request = self.request
            self.jobs[handle] = Job(target, dims, model.revision, self.request)
            return handle
        if action == 'stats':
            models, jobs, ready, allocated, destroyed, live, panics = observe_stats(reply)
            expected_ready = sum(job.state == 'ready' for job in self.jobs.values())
            expected_live = len(self.models) + expected_ready
            self.recorder.require((models, jobs, ready) == (len(self.models), len(self.jobs), expected_ready),
                                  'table_count_mismatches', (self.case, models, jobs, ready))
            self.recorder.require((allocated, destroyed, live) == (self.created, self.created - expected_live, expected_live),
                                  'allocation_mismatches', (self.case, allocated, destroyed, live, self.created, expected_live))
            self.recorder.require(panics == 0, 'caught_panics', panics)
            return models, jobs, ready, allocated, destroyed, live, panics
        if action == 'clear':
            self.models.clear()
            self.jobs.clear()
        elif action == 'release':
            del self.models[args[0]]
        elif action == 'release_job':
            del self.jobs[args[0]]
        elif action == 'cancel':
            self.jobs[args[0]].state = 'closed'
        elif action == 'publish':
            job = self.jobs[args[0]]
            model = self.models[job.target]
            model.revision += 1
            model.dimensions = job.dimensions
            job.state = 'closed'
        elif action == 'build':
            self.jobs[args[0]].state = 'ready'
            self.created += 1
        elif action == 'read':
            name, revision, bounds, volume, topology = watch_shape(reply)
            model = self.models[args[0]]
            self.recorder.require(name == model.name and revision == model.revision and topology == (1, 6, 12)
                                  and bounds == (0., 0., 0., *model.dimensions)
                                  and isclose(volume, prod(model.dimensions), rel_tol=0, abs_tol=1e-8),
                                  'geometry_mismatches', (self.case, reply, model))
        return duration


def _dimensions(random):
    return tuple(random.randint(1, 64) for _ in range(3))


def _lifecycle(oracle, random, variant):
    def do(action, *args):
        return oracle.step(action, *args, timed=True)

    name = random.choice(('Plaat', 'Vlak', 'Bóx', '部品', 'Maat Δ'))
    model = do('create', name, _dimensions(random))
    job = do('begin', model, _dimensions(random))
    models, jobs = [model], [job]
    if variant == 'latest':
        do('publish', job)
        do('build', job)
        do('publish', job)
        do('read', model)
    elif variant in ('cancel_waiting', 'cancel_ready'):
        if variant == 'cancel_ready':
            do('build', job)
        do('cancel', job)
        do('build', job)
        do('publish', job)
        do('read', model)
    elif variant == 'superseded':
        jobs.append(do('begin', model, _dimensions(random)))
        do('build', job)
        do('publish', job)
        do('build', jobs[-1])
        do('publish', jobs[-1])
        do('read', model)
    elif variant == 'released_target':
        do('release', model)
        models.append(do('create', name, _dimensions(random)))
        do('build', job)
        do('publish', job)
        do('read', model)
        do('read', models[-1])
    elif variant == 'reused_job_slot':
        do('release_job', job)
        jobs.append(do('begin', model, _dimensions(random)))
        do('build', job)
        do('build', jobs[-1])
        do('publish', jobs[-1])
    elif variant == 'wrong_handle_class':
        do('read', job)
        do('build', model)
        do('cancel', job)
    elif variant == 'explicit_clear':
        do('build', job)
        do('clear')
        do('read', model)
        do('publish', job)
    for _ in range(random.randint(5, 14)):
        action = random.choice(tuple(OPS)[:-1])
        if action == 'create':
            models.append(do(action, name, _dimensions(random)))
        elif action == 'begin':
            value = do(action, random.choice(models), _dimensions(random))
            if value is not None:
                jobs.append(value)
        elif action in ('read', 'release'):
            do(action, random.choice(models + jobs))
        elif action in ('build', 'publish', 'cancel', 'release_job'):
            do(action, random.choice(jobs + models))
        else:
            do(action)
    do('stats')
    do('clear')
    do('stats')


def _wire(oracle):
    oracle.case = 'wire/setup'
    model = oracle.step('create', 'Vlak €', (3, 5, 7))
    job = oracle.step('begin', model, (4, 6, 8))
    counts = Counter()

    def check(kind, raw, expected=b'\x01', **options):
        oracle.case = f'wire/{kind}/{counts[kind]}'
        reply, duration = oracle.abi.exchange(raw, canary=True, **options)
        oracle.recorder.observe(f'wire_{kind}', oracle.case, reply, duration, 0 if raw is None else len(raw))
        oracle.recorder.require(reply == expected, 'wire_mismatches', (kind, raw, expected, reply))
        counts[kind] += 1

    templates = {op: packet(op, *args) for op, args in (
        ('create', ('Vlak €', (3, 5, 7))), ('read', (model,)), ('release', (model,)),
        ('begin', (model, (4, 6, 8))), ('build', (job,)), ('publish', (job,)), ('cancel', (job,)),
        ('release_job', (job,)), ('stats', ()), ('clear', ()), ('ping', ()),
    )}
    for operation, raw in templates.items():
        for index in range(len(raw)):
            check(f'truncated_{operation}', raw[:index])
        check('trailing_byte', raw + b'\x00')
    for size in (0, 1, 64, 65):
        check('null_input', None, size=size)
    check('zero_length', templates['create'], size=0)
    check('oversized_request', b'OPE2' + bytes(61))
    check('null_output', templates['create'], b'', null_output=True)
    for capacity in (0, 1, 127):
        check('short_output', templates['create'], b'', capacity=capacity)
    limits = (0, 33, 2**31 - 1, 2**31, MAX_U32 - 1, MAX_U32)
    for size in limits:
        check('u32_text_length', templates['create'][:5] + pack('<I', size) + templates['create'][9:])
    for value in (0, 65, *limits[2:]):
        for axis in range(3):
            dimensions = (3, 5, 7)
            modified = (*dimensions[:axis], value, *dimensions[axis + 1:])
            check('u32_dimension_create', templates['create'][:-12] + pack('<3I', *modified))
            check('u32_dimension_begin', templates['begin'][:-12] + pack('<3I', *modified))
    for value in (0, 2**31 - 1, 2**31, MAX_U32 - 1, MAX_U32):
        for position in range(3):
            for operation, identifier in (('read', model), ('build', job)):
                changed = (*identifier[:position], value, *identifier[position + 1:])
                if changed != identifier:
                    check('u32_handle', packet(operation, changed), b'\x02')
    for invalid in (b'\xff', b'\xfe', b'\xc0\xaf', b'\xe2(\xa1', b'\xf0\x9f', b'\xed\xa0\x80',
                    b'\xf4\x90\x80\x80', b'control\x00name', b'control\nname'):
        check('invalid_utf8_or_controls', templates['create'][:5] + pack('<I', len(invalid)) + invalid + templates['create'][-12:])
    rng = Random(SEED)
    for _ in range(128):
        check('seeded_bounded_wrong_magic', b'X' + rng.randbytes(rng.randrange(64)))
    oracle.step('read', model)
    oracle.step('stats')
    for name in ('x', 'z' * 32, 'é' * 16):
        oracle.case = 'wire/accepted_boundary/' + name
        extra = oracle.step('create', name, (1, 64, 2), timed=True)
        oracle.step('read', extra, timed=True)
        oracle.step('release', extra, timed=True)
        counts['valid_boundary_text_and_dimensions'] += 1
    oracle.step('clear')
    oracle.step('stats')
    return {'classes': dict(counts), 'independent_cases': sum(counts.values()), 'repeat_per_case': 1}


def _thread_exit(path, abi, recorder):
    before = observe_stats(abi.exchange(packet('stats'))[0])
    reply, _ = abi.exchange(packet('create', 'Bestaand', (2, 3, 4)))
    main = unpack('<3I', reply[1:])
    checks = []

    def foreign():
        worker = Abi(path)
        checks.append(worker.exchange(packet('read', main))[0])
        checks.append(worker.exchange(packet('create', 'Draad', (3, 4, 5)))[0])
        # Thread teardown must drop this still-owned body.

    thread = Thread(target=foreign)
    thread.start()
    thread.join()
    recorder.require(len(checks) == 2 and checks[0] == b'\x02' and checks[1][0] == 0, 'cross_thread_access', checks)
    worker = unpack('<3I', checks[1][1:])
    recorder.require(worker[0] != main[0] and abi.exchange(packet('read', worker))[0] == b'\x02',
                     'cross_thread_access', (worker, main))
    live = observe_stats(abi.exchange(packet('stats'))[0])
    recorder.require(live[3:7] == (before[3] + 2, before[4] + 1, 1, before[6]), 'thread_exit_leak', live)
    abi.exchange(packet('release', main))
    after = observe_stats(abi.exchange(packet('stats'))[0])
    recorder.require(after == (0, 0, 0, before[3] + 2, before[4] + 2, 0, before[6]), 'thread_exit_leak', after)
    return {'independent_threads': 2, 'foreign_handle_rejections': len((main, worker)),
            'orphan_body_destroyed_at_thread_exit': live[4] - before[4]}


def _repeatability(oracle):
    """A/A uses the same native query and one different analytic box per paired case."""
    random = Random(SEED + 1)
    rows = []
    seen = set()
    for case in range(96):
        dims = _dimensions(random)
        while dims in seen:
            dims = _dimensions(random)
        seen.add(dims)
        oracle.case = f'control/{case}'
        body = oracle.step('create', 'A/A', dims)
        samples = {'a': [], 'b': []}
        for repeat in range(4):
            for arm in (('a', 'b') if (case + repeat) % 2 == 0 else ('b', 'a')):
                samples[arm].append(oracle.step('read', body))
        oracle.step('release', body)
        rows.append({'dimensions_mm': dims, **samples,
                     'paired_p50_delta_ns': median(samples['b']) - median(samples['a'])})
    deltas = [row['paired_p50_delta_ns'] for row in rows]
    boot = sorted(median(random.choices(deltas, k=len(deltas))) for _ in range(4_000))
    return {'scope': 'identical read operation in both arms plus caller ctypes overhead',
            'independent_boxes': len(rows), 'reads_per_box_per_arm': 4, 'bootstrap_resamples': len(boot),
            'paired_p50_delta_ns': median(deltas), 'paired_bootstrap_95pct_ns': [percentile(boot, .025), percentile(boot, .975)],
            'rows': rows}


def _sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('library', type=Path)
    parser.add_argument('--kernel-dir', type=Path, required=True)
    parser.add_argument('--wheel-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--build-report', type=Path)
    parser.add_argument('--sequences', type=int, default=10_000)
    args = parser.parse_args()
    if (sys.platform != 'win32' or not args.library.is_file() or not args.kernel_dir.is_dir() or not args.wheel_dir.is_dir()
            or args.output.exists() or args.sequences < 1):
        parser.error('Choose the Windows release build, both native DLL directories, a new report and positive count')
    library = args.library.resolve()
    sources = [*HERE.rglob('*.rs'), *HERE.rglob('Cargo.toml'), HERE / 'Cargo.lock', HERE / 'CMakeLists.txt', HERE / 'kernel.cpp',
                HERE / 'owner.h', HERE / 'verify.py', HERE / 'build.ps1']
    sources_before = {path.relative_to(HERE).as_posix(): _sha(path) for path in sorted(sources)}
    measured = Recorder()
    catalog, completed, seeds = Counter(), 0, set()
    with ExitStack() as context:
        for path in (args.kernel_dir, args.wheel_dir):
            context.enter_context(os.add_dll_directory(str(path.resolve())))
        abi = Abi(library)
        oracle = Oracle(abi, measured)
        random = Random(SEED)
        for sequence in range(args.sequences):
            seed = random.getrandbits(64)
            if seed in seeds:
                raise RuntimeError('Random sequence seeds must be distinct')
            seeds.add(seed)
            oracle.case = sequence
            kind = CLASSES[sequence % len(CLASSES)]
            _lifecycle(oracle, Random(seed), kind)
            catalog[kind] += 1
            completed += 1
            if completed % 2_500 == 0:
                print(f'{completed}/{args.sequences} onafhankelijke reeksen gecontroleerd', flush=True)
        wire = _wire(oracle)
        control = _repeatability(oracle)
        threads = _thread_exit(library, abi, measured)
        final = observe_stats(abi.exchange(packet('stats'))[0])
    if sources_before != {path.relative_to(HERE).as_posix(): _sha(path) for path in sorted(sources)}:
        raise RuntimeError('A source changed during the experiment')
    okay = (completed == args.sequences and final[:3] == (0, 0, 0) and final[3] == final[4]
            and final[5:] == (0, 0) and not measured.failures)
    report = {'verified': okay, 'host': {'platform': platform(), 'processor': processor()}, 'source_sha256': sources_before,
              'rust_dll_sha256': _sha(library), 'cpp_dll_sha256': _sha(args.kernel_dir / 'opus_owner_kernel.dll'),
              'wheel_dlls_sha256': {path.name: _sha(path) for path in sorted(args.wheel_dir.glob('TK*.dll'))},
              'sequences': {'seed': SEED, 'completed': completed, 'distinct_seeds': len(seeds),
                            'repetitions_per_sequence': 1, 'classes': dict(catalog),
                            'generation_reuses_checked': oracle.reused_slots},
              'wire': wire, 'thread_lifetime': threads, 'no_workload_difference_control': control,
              'counts': {'native_created': final[3], 'native_destroyed': final[4], 'native_live': final[5],
                         'rust_panics_caught': final[6], 'oracle_mismatches': measured.failures['oracle_mismatches'],
                         'silent_stale_accepts': measured.failures['silent_stale_accepts'],
                         'failures_by_event': dict(measured.failures)},
              'timing_scope': 'wall-clock perf_counter_ns immediately around caller ctypes invocation, construction and response checks excluded',
              'byte_scope': 'request bytes provided and response bytes written, excluding fixed pointer/length call arguments',
              'measured_calls': measured.report()}
    if args.build_report is not None:
        build = json.loads(args.build_report.read_text(encoding='utf-8-sig'))
        if any(build[key] != report[key] for key in ('rust_dll_sha256', 'cpp_dll_sha256')):
            raise RuntimeError('The measured build did not produce the tested DLLs')
        report['build'] = build
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({key: report[key] for key in ('verified', 'sequences', 'wire', 'thread_lifetime', 'counts')}, indent=2))
    return 0 if okay else 1


if __name__ == '__main__':
    raise SystemExit(main())
