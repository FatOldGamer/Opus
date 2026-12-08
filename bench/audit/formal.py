"""Run one audit series against a clean commit and record machine timing."""

import argparse
from bisect import bisect_left
import ctypes
from ctypes import wintypes
import gzip
import hashlib
import importlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[1]
CRITERIA = ROOT / 'audit/criteria/ronde-a8-e6.json'
NEXT_CRITERIA = ROOT / 'audit/criteria/ronde-a9-e7.json'
CURRENT_CRITERIA = ROOT / 'audit/criteria/ronde-a10-e8.json'
ROUND_CRITERIA = ROOT / 'audit/criteria/ronde-e9-f53.json'
INTEGRATION_CRITERIA = ROOT / 'audit/criteria/ronde-e10-d9.json'
PHASE55_CRITERIA = ROOT / 'audit/criteria/ronde-f55.json'
OLD_STEPS = ('a8', 'b6', 'c5', 'd5', 'e6')
NEW_STEPS = ('a9', 'b7', 'c6', 'd6', 'e7', 'phase50')
CURRENT_STEPS = ('a10', 'c7', 'd7', 'e8', 'phase51')
ROUND_STEPS = ('e9', 'd8', 'phase52', 'c8', 'phase53')
INTEGRATION_STEPS = ('e10', 'e10-system', 'd9')
PHASE55_STEPS = ('phase55',)
SAMPLE = struct.Struct('<QQ')
CANARY_RECORDS_PER_WRITE = 256
CANARY_SHUTDOWN_SECONDS = 10


def _git(*args):
    return subprocess.check_output(
        ['git', '--no-optional-locks', *args], cwd=ROOT, text=True
    ).strip()


def clean_commit():
    changed = _git('status', '--porcelain', '--untracked-files=all')
    if changed:
        raise RuntimeError(f'Formele meting vereist een schone werkboom\n{changed}')
    return _git('rev-parse', 'HEAD')


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _signature(api, name, result, *arguments):
    function = getattr(api, name)
    function.argtypes = arguments
    function.restype = result
    return function


def _kernel():
    return ctypes.WinDLL('kernel32', use_last_error=True)


def _affinity():
    api = _kernel()
    handle = _signature(api, 'GetCurrentProcess', wintypes.HANDLE)()
    size = ctypes.c_size_t
    mask, system = size(), size()
    get = _signature(api, 'GetProcessAffinityMask', wintypes.BOOL,
                     wintypes.HANDLE, ctypes.POINTER(size), ctypes.POINTER(size))
    if not get(handle, ctypes.byref(mask), ctypes.byref(system)):
        raise ctypes.WinError(ctypes.get_last_error())
    set_mask = _signature(api, 'SetProcessAffinityMask', wintypes.BOOL, wintypes.HANDLE, size)

    def apply(value):
        if not set_mask(handle, value):
            raise ctypes.WinError(ctypes.get_last_error())

    return mask.value, apply


def _sample(cpu, period, trace, ready, stop, target=0):
    _, restrict = _affinity()
    restrict(1 << cpu)
    api = _kernel()
    create = _signature(api, 'CreateWaitableTimerExW', wintypes.HANDLE, ctypes.c_void_p,
                        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
    timer = create(None, None, 2, 0x100002)
    if not timer:
        raise ctypes.WinError(ctypes.get_last_error())
    arm = _signature(api, 'SetWaitableTimer', wintypes.BOOL, wintypes.HANDLE,
                     ctypes.POINTER(ctypes.c_int64), wintypes.LONG, ctypes.c_void_p,
                     ctypes.c_void_p, wintypes.BOOL)
    wait = _signature(api, 'WaitForSingleObject', wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
    close = _signature(api, 'CloseHandle', wintypes.BOOL, wintypes.HANDLE)
    try:
        with trace.open('xb') as stream, gzip.GzipFile(fileobj=stream, mode='wb', mtime=0,
                                                       compresslevel=1) as zipped:
            records = bytearray()
            emitted = 0
            deadline = time.perf_counter_ns() + period
            ready.touch(exist_ok=False)
            while True:
                now = time.perf_counter_ns()
                ticks = ctypes.c_int64(-max(1, (deadline - now) // 100))
                if not arm(timer, ctypes.byref(ticks), 0, None, None, False) or wait(timer, 1000) != 0:
                    raise RuntimeError('De 1 ms-canary kon niet wachten op zijn timer')
                actual = time.perf_counter_ns()
                records.extend(SAMPLE.pack(deadline, actual))
                emitted += 1
                # One wake represents the whole scheduling delay when ticks were missed.
                deadline += max(1, 1 + (actual - deadline) // period) * period
                if emitted % CANARY_RECORDS_PER_WRITE == 0:
                    zipped.write(records)
                    records.clear()
                if (target and emitted >= target) or (emitted % 64 == 0 and stop.exists()):
                    break
            if records:
                zipped.write(records)
    finally:
        close(timer)


def block_intersects_late(start_ns, end_ns, late_events):
    """Include blocks in progress during a late wake and blocks begun during it."""
    return any(scheduled <= end_ns and actual >= start_ns for scheduled, actual in late_events)


def _annotate_windows(value, late, *, wake_times=None):
    if wake_times is None:
        wake_times = tuple(actual for _, actual in late)
    if isinstance(value, dict):
        if isinstance(value.get('block_start_ns'), int) and isinstance(value.get('block_end_ns'), int):
            # The trace holds chronologically ordered deadlines and actual wakes.
            index = bisect_left(wake_times, value['block_start_ns'])
            value['canary_late'] = index < len(late) and late[index][0] <= value['block_end_ns']
        for item in value.values():
            _annotate_windows(item, late, wake_times=wake_times)
    elif isinstance(value, list):
        for item in value:
            _annotate_windows(item, late, wake_times=wake_times)


def canary_records(trace):
    with gzip.open(trace, 'rb') as stream:
        while chunk := stream.read(SAMPLE.size * 4096):
            yield from SAMPLE.iter_unpack(chunk)


def _hashes(paths):
    return {path.relative_to(ROOT).as_posix(): sha256(path) for path in sorted(set(paths))}


def _ignored_new(path):
    path = path.resolve()
    if not path.is_relative_to(ROOT / '.cache') or path.exists():
        raise ValueError(f'Gebruik een nieuw meetbestand onder .cache: {path}')
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _run(args):
    commit = clean_commit()
    criteria = (CRITERIA if args.step in OLD_STEPS else NEXT_CRITERIA if args.step in NEW_STEPS
                else CURRENT_CRITERIA if args.step in CURRENT_STEPS
                else PHASE55_CRITERIA if args.step in PHASE55_STEPS
                else INTEGRATION_CRITERIA if args.step in INTEGRATION_STEPS else ROUND_CRITERIA)
    raw, output = _ignored_new(args.raw), _ignored_new(args.output)
    trace = _ignored_new(output.with_suffix('.canary.bin.gz'))
    ready = _ignored_new(output.with_suffix('.canary.ready'))
    stop = _ignored_new(output.with_suffix('.canary.stop'))
    if raw == output:
        raise ValueError('Gebruik afzonderlijke tussen- en resultaatbestanden')
    all_files = {Path(__file__).resolve(), criteria}
    for path in args.source:
        path = (ROOT / path).resolve()
        if path.is_dir():
            raise ValueError(f'Geef te hashen bronbestanden afzonderlijk op: {path}')
        all_files.add(path)
    before = _hashes(all_files)
    protocol = json.loads(criteria.read_text(encoding='utf-8'))['protocol']
    period, limit = protocol['canary_period_ns'], protocol['canary_late_above_ns']
    mask, restrict = _affinity()
    reserved = 1 << args.canary_cpu
    if not mask & reserved or not mask & ~reserved:
        raise RuntimeError('De gekozen canary-CPU is niet afzonderlijk beschikbaar')
    sampler = subprocess.Popen([sys.executable, '-B', str(Path(__file__).resolve()), '_sample',
                                str(args.canary_cpu), str(period), str(trace), str(ready), str(stop)], cwd=ROOT)
    try:
        expires = time.monotonic() + 10
        while not ready.exists():
            if sampler.poll() is not None or time.monotonic() >= expires:
                raise RuntimeError('De canary startte niet')
            time.sleep(.02)
        started = time.perf_counter_ns()
        measured_mask = mask if args.share_canary_core else mask & ~reserved
        restrict(measured_mask)
        try:
            subprocess.run(args.command, cwd=ROOT, check=True)
        finally:
            restrict(mask)
        ended = time.perf_counter_ns()
    finally:
        stop.touch(exist_ok=True)
        try:
            sampler.wait(timeout=CANARY_SHUTDOWN_SECONDS)
        except subprocess.TimeoutExpired:
            sampler.terminate()
            sampler.wait(timeout=3)
    if sampler.returncode:
        raise RuntimeError(f'Canary mislukt met exitcode {sampler.returncode}')
    active, late = [], []
    first_due = last_wake = None
    active_samples = peak_lateness_ns = 0
    for due, woke in canary_records(trace):
        if first_due is None:
            first_due = due
        last_wake = woke
        if due <= ended and woke >= started:
            active_samples += 1
            delay = woke - due
            peak_lateness_ns = max(peak_lateness_ns, delay)
            if args.all_canary_wakes:
                active.append((due, woke))
            if delay > limit:
                late.append((due, woke))
    if first_due is None or first_due > started + period or last_wake < ended or not active_samples:
        raise RuntimeError('De canary heeft het meetvenster niet volledig geregistreerd')
    report = json.loads(raw.read_text(encoding='utf-8'))
    _annotate_windows(report, late)
    if args.postprocess:
        module, name = args.postprocess.split(':', 1)
        events = active if args.all_canary_wakes else late
        report = getattr(importlib.import_module(module), name)(report, events, limit)
    if clean_commit() != commit or _hashes(all_files) != before:
        raise RuntimeError('Commit, werkboom of bronhash wijzigde tijdens de formele meting')
    report.update({
        'git_commit': commit,
        'dirty': False,
        'audit_step': args.step,
        'criteria_git_commit': _git('log', '-1', '--format=%H', '--', str(criteria)),
        'formal_source_sha256': before,
        'reproduction_argv': [os.path.relpath(sys.executable, ROOT), '-B', '-m', 'audit.formal', *sys.argv[1:]],
        'canary': {
            'logical_cpu': args.canary_cpu, 'measurement_affinity_mask': hex(measured_mask),
            'measurement_may_share_canary_cpu': args.share_canary_core,
            'period_ns': period, 'late_above_ns': limit, 'active_samples': active_samples, 'late_wakes': len(late),
            'peak_lateness_ns': peak_lateness_ns,
            'trace': trace.name, 'trace_sha256': sha256(trace), 'sample_encoding': 'little-endian uint64 due_ns, wake_ns',
            'measurement_started_ns': started, 'measurement_ended_ns': ended,
        },
    })
    with output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(f'{output.relative_to(ROOT)}  {sha256(output)}  {commit}', flush=True)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '_sample':
        cpu, period, trace, ready, stop, *target = sys.argv[2:]
        _sample(int(cpu), int(period), Path(trace), Path(ready), Path(stop), int(target[0]) if target else 0)
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--step', required=True,
                        choices=OLD_STEPS + NEW_STEPS + CURRENT_STEPS + ROUND_STEPS + INTEGRATION_STEPS + PHASE55_STEPS)
    parser.add_argument('--raw', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--source', required=True, action='append', type=Path)
    parser.add_argument('--canary-cpu', type=int, default=15)
    parser.add_argument('--share-canary-core', action='store_true',
                        help='Allow a full-host SMT arm to use the canary CPU')
    parser.add_argument('--all-canary-wakes', action='store_true',
                        help='Pass every wake to the postprocessor for relative filtering')
    parser.add_argument('--postprocess')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.command[:1] == ['--']:
        args.command.pop(0)
    if not args.command:
        parser.error('Geef het meetcommando na -- op')
    _run(args)


if __name__ == '__main__':
    main()
