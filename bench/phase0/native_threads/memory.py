"""Measure fresh-process and concurrent native allocator memory on Windows."""

from argparse import ArgumentParser
from contextlib import ExitStack
import ctypes as C
from ctypes import wintypes as W
from hashlib import file_digest
import json
import os
from pathlib import Path
from platform import platform, processor
from queue import Empty, Queue
from statistics import median
from subprocess import PIPE, Popen
import sys
from threading import Event, Thread
from time import monotonic, perf_counter_ns

from phase2.metrics import _Memory


MIB = 1024**2
CONDITIONS = {'ucrt': {'MIMALLOC_DISABLE_REDIRECT': '1'},
              'mimalloc': {'MIMALLOC_DISABLE_REDIRECT': '0'},
              'mimalloc_purge0': {'MIMALLOC_DISABLE_REDIRECT': '0', 'MIMALLOC_PURGE_DELAY': '0'}}
SAMPLE_INTERVAL = .02
ACTION_TIMEOUT = 60
WORKLOAD = ('private_commit_bytes', 'working_set_bytes')


class _SystemMemory(C.Structure):
    _fields_ = [('size', W.DWORD), ('load', W.DWORD), *[(name, C.c_uint64) for name in (
        'total_phys', 'available_phys', 'commit_limit', 'available_commit', 'total_virtual',
        'available_virtual', 'available_extended_virtual',
    )]]


class _WindowsMemory:
    def __init__(self):
        self.api = C.WinDLL('kernel32', use_last_error=True)
        for name, result, arguments in (
            ('GlobalMemoryStatusEx', W.BOOL, (C.POINTER(_SystemMemory),)),
            ('OpenProcess', W.HANDLE, (W.DWORD, W.BOOL, W.DWORD)),
            ('CloseHandle', W.BOOL, (W.HANDLE,)),
            ('K32GetProcessMemoryInfo', W.BOOL, (W.HANDLE, C.POINTER(_Memory), W.DWORD)),
        ):
            function = getattr(self.api, name)
            function.restype, function.argtypes = result, arguments

    def system(self):
        data = _SystemMemory(size=C.sizeof(_SystemMemory))
        if not self.api.GlobalMemoryStatusEx(C.byref(data)):
            raise C.WinError(C.get_last_error())
        return {'available_physical_bytes': data.available_phys, 'available_commit_bytes': data.available_commit}

    def open(self, pid):
        handle = self.api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            raise C.WinError(C.get_last_error())
        return handle

    def aggregate(self, handles):
        commit, rss = 0, 0
        for handle in handles:
            data = _Memory(size=C.sizeof(_Memory))
            if not self.api.K32GetProcessMemoryInfo(handle, C.byref(data), C.sizeof(data)):
                raise C.WinError(C.get_last_error())
            commit += data.private_usage
            rss += data.working_set
        return {'at_ns': perf_counter_ns(), 'private_commit_bytes': commit, 'working_set_bytes': rss}


class _Child:
    def __init__(self, path, environment, batches, workers):
        self.process = Popen([str(path), '--allocator-memory', str(batches), str(workers)],
                             stdin=PIPE, stdout=PIPE, stderr=PIPE, env=environment,
                             text=True, encoding='utf-8', errors='replace')
        self.output = Queue()
        self.reader = Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            self.output.put(line)
        self.output.put(None)

    def send(self, command):
        self.process.stdin.write(command + '\n')
        self.process.stdin.flush()

    def receive(self, phase, deadline):
        try:
            line = self.output.get(timeout=max(0, deadline - monotonic()))
        except Empty as error:
            raise RuntimeError(f'Memory diagnostic timed out waiting for {phase}') from error
        if line is None:
            raise RuntimeError(f'Memory process stopped before {phase}: {self.process.stderr.read()}')
        row = json.loads(line)
        if row.pop('phase') != phase:
            raise RuntimeError(f'Memory diagnostic reported an unexpected phase instead of {phase}')
        return row

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=10)
        self.reader.join(timeout=10)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


def _read_phase(children, phase):
    deadline = monotonic() + ACTION_TIMEOUT
    return [child.receive(phase, deadline) for child in children]


def _headroom(available, count):
    return (available['available_commit_bytes'] >= (2_048 + count * 256) * MIB
            and available['available_physical_bytes'] >= 2_048 * MIB)


def _run_arm(executable, environment, named_condition, count, batches, workers, windows, reference):
    available = windows.system()
    if count > 1 and not _headroom(available, count):
        return {'condition': named_condition, 'processes': count, 'host_before': available,
                'skipped': 'Insufficient host memory headroom'}
    toggles = CONDITIONS[named_condition]
    with ExitStack() as cleanup:
        children, handles = [], []
        for _ in range(count):
            child = _Child(executable, {**environment, **toggles}, batches, workers)
            cleanup.callback(child.close)
            children.append(child)
            handle = windows.open(child.process.pid)
            cleanup.callback(windows.api.CloseHandle, handle)
            handles.append(handle)

        ready = _read_phase(children, 'ready')
        active = named_condition != 'ucrt'
        for item in ready:
            allocator, settings = item['allocator'], item['settings']
            expected_delay = 0 if named_condition == 'mimalloc_purge0' else 1_000
            if (allocator['redirected'] is not active or allocator['occt_allocation_in_mimalloc_heap'] is not active
                    or allocator['requested_redirect'] is not active or allocator['mimalloc_version'] != 30601
                    or settings['purge_delay_ms'] != expected_delay):
                raise RuntimeError(f'Memory condition not active: {named_condition}, {allocator!r}, {settings!r}')
        stages = {'ready': windows.aggregate(handles)}
        samples, failures = [stages['ready']], []
        stop = Event()

        def watch():
            try:
                while not stop.wait(SAMPLE_INTERVAL):
                    samples.append(windows.aggregate(handles))
            except OSError as error:
                failures.append(error)

        observer = Thread(target=watch)
        observer.start()
        try:
            for child in children:
                child.send('run')
            live = _read_phase(children, 'live')
            stages['live'] = windows.aggregate(handles)
            for child in children:
                child.send('release')
            released = _read_phase(children, 'released')
            stages['released'] = windows.aggregate(handles)
        finally:
            stop.set()
            observer.join()
        if failures:
            raise failures[0]
        for item in live:
            geometry = item.pop('geometry')
            if not reference:
                reference.extend(geometry)
            elif geometry != reference:
                raise RuntimeError('The allocator trial changed the exact geometry and reference witness')
        for child in children:
            child.send('done')
        for child in children:
            if child.process.wait(timeout=10):
                raise RuntimeError(f'Memory process failed on exit: {child.process.stderr.read()}')
        samples.extend((stages['live'], stages['released']))
        return {'condition': named_condition, 'processes': count, 'workers_per_process': workers,
                'batches_per_process': batches, 'host_before': available, 'host_after': windows.system(),
                'simultaneous_held_stage_samples': stages, 'sampled_peaks': {key: max(row[key] for row in samples)
                                                                            for key in WORKLOAD},
                'aggregate_samples': sorted(samples, key=lambda row: row['at_ns']),
                'process_samples': [{**start, 'live': work['memory'], 'released': end['memory']}
                                    for start, work, end in zip(ready, live, released, strict=True)]}


def _summarize(singles, concurrent):
    by_condition = {}
    for kind in CONDITIONS:
        process = [arm['process_samples'][0] for arm in singles if arm['condition'] == kind]
        summary = {phase: {measure: median(row[phase][measure] for row in process) for measure in process[0][phase]}
                   for phase in ('entry', 'after_allocator_probe', 'live', 'released')}
        summary['geometry_workload_peak_commit_growth_p50_bytes'] = median(
            row['live']['peak_commit_bytes'] - row['after_allocator_probe']['peak_commit_bytes'] for row in process)
        by_condition[kind] = summary
    return {'single_process_stage_medians': by_condition,
            'concurrent_processes': {arm['condition']: ({'skipped': arm['skipped']} if 'skipped' in arm else
                                                       {'held_stages': arm['simultaneous_held_stage_samples'],
                                                        'sampled_peaks': arm['sampled_peaks']})
                                     for arm in concurrent}}


def _sha(path):
    with path.open('rb') as source:
        return file_digest(source, 'sha256').hexdigest()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('native_exe', type=Path)
    parser.add_argument('--dll-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--single-repeats', type=int, default=5)
    parser.add_argument('--processes', type=int, default=16)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if (sys.platform != 'win32' or not 1 <= args.single_repeats <= 10 or not 1 <= args.processes <= 16
            or not args.native_exe.is_file() or not args.dll_dir.is_dir() or args.output.exists()):
        parser.error('Choose the Windows allocator diagnostic, valid counts, and a new report path')
    windows, executable, directory = _WindowsMemory(), args.native_exe.resolve(), args.dll_dir.resolve()
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith('MIMALLOC_')}
    environment['PATH'] = str(directory) + os.pathsep + environment['PATH']
    reference, singles, concurrent = [], [], []
    for repeat in range(args.single_repeats):
        rotate = repeat % len(CONDITIONS)
        kinds = list(CONDITIONS)
        for kind in kinds[rotate:] + kinds[:rotate]:
            singles.append(_run_arm(executable, environment, kind, 1, 8, 8, windows, reference))
    print('Afzonderlijke processen gecontroleerd', flush=True)
    if args.processes > 1:
        for kind in CONDITIONS:
            concurrent.append(_run_arm(executable, environment, kind, args.processes, 2, 1, windows, reference))
            status = 'overgeslagen' if 'skipped' in concurrent[-1] else 'gecontroleerd'
            print(f'{args.processes} processen tegelijk, {kind}, {status}', flush=True)
    report = {'host': {'platform': platform(), 'processor': processor()}, 'single_process_runs': singles,
              'concurrent_process_runs': concurrent, 'geometry_and_reference_parity': True,
              'geometry': reference, 'native_executable_sha256': _sha(executable),
              'allocator_dlls_sha256': {name: _sha(executable.parent / name)
                                       for name in ('mimalloc.dll', 'mimalloc-redirect.dll')},
              'occt_tkernel_sha256': _sha(next(directory.glob('TKernel-*.dll'))), 'geometry_workload': 'eight phase-0 plates per batch',
              'working_set_scope': 'sum of Windows working sets, including potentially shared mapped pages',
              'private_commit_scope': 'sum of Windows private usage for diagnostic children only',
              'sample_interval_ms': SAMPLE_INTERVAL * 1000, 'summary': _summarize(singles, concurrent)}
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write('\n')
    print(json.dumps(report['summary'], ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
