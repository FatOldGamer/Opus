"""Exercise the allocator profiles and a real Windows planner commit limit."""

from argparse import ArgumentParser
import ctypes as C
from ctypes import wintypes as W
from hashlib import sha256
import json
from multiprocessing import freeze_support
import os
from pathlib import Path
from unittest.mock import patch

from phase2.metrics import _Memory
from . import features, fixtures, model
from .allocator_settings import MIB, _ExtendedLimit, _job_api, select_allocator
from .cpu_topology import physical_cpus
from .planner import Planner
from .planner_worker import PartJob, _serve


def _oversize_worker(connection, threads, cpus):
    def prepare(_threads):
        kernel = C.WinDLL('kernel32', use_last_error=True)
        kernel.VirtualAlloc.argtypes = (C.c_void_p, C.c_size_t, W.DWORD, W.DWORD)
        kernel.VirtualAlloc.restype = C.c_void_p
        kernel.VirtualFree.argtypes = (C.c_void_p, C.c_size_t, W.DWORD)
        kernel.VirtualFree.restype = W.BOOL
        kernel.OpenJobObjectW.argtypes = (W.DWORD, W.BOOL, W.LPCWSTR)
        kernel.OpenJobObjectW.restype = W.HANDLE
        kernel.IsProcessInJob.argtypes = (W.HANDLE, W.HANDLE, C.POINTER(W.BOOL))
        kernel.IsProcessInJob.restype = W.BOOL
        kernel.GetCurrentProcess.restype = W.HANDLE
        kernel.K32GetProcessMemoryInfo.argtypes = (W.HANDLE, C.POINTER(_Memory), W.DWORD)
        kernel.K32GetProcessMemoryInfo.restype = W.BOOL

        def private_usage():
            data = _Memory(size=C.sizeof(_Memory))
            _require(kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(), C.byref(data), data.size),
                     'The worker private commit could not be measured')
            return data.private_usage

        def run(extra, announce):
            announce()
            guard = kernel.OpenJobObjectW(0x0004, False, os.environ['OPUS_ALLOCATOR_JOB'])
            limits, member = _ExtendedLimit(), W.BOOL()
            api = _job_api()
            _require(guard, 'The child could not open its named Job Object')
            try:
                _require(kernel.IsProcessInJob(kernel.GetCurrentProcess(), guard, C.byref(member))
                         and api.QueryInformationJobObject(guard, 9, C.byref(limits), C.sizeof(limits), None),
                         'The child could not verify its commit limit')
            finally:
                api.CloseHandle(guard)
            reservation = kernel.VirtualAlloc(None, extra, 0x2000, 0x04)
            _require(reservation, 'The address-space reservation must succeed before commit')
            try:
                small = kernel.VirtualAlloc(reservation, 4096, 0x1000, 0x04)
                private_before = private_usage()
                allocation = kernel.VirtualAlloc(reservation, extra, 0x1000, 0x04)
                error = C.get_last_error()
                private_after = private_usage()
            finally:
                kernel.VirtualFree(reservation, 0, 0x8000)
            return {'commit_refused': not allocation, 'under_limit_commit_succeeded': bool(small),
                    'win32_error': error if not allocation else 0, 'member': bool(member.value),
                    'configured_limit_bytes': limits.job_memory, 'limit_flags': limits.basic.flags,
                    'private_before_bytes': private_before, 'private_after_bytes': private_after}

        return run

    _serve(connection, threads, cpus, prepare)


def _require(condition, detail):
    if not condition:
        raise AssertionError(detail)


def verify(launcher):
    # Fixed allocation-policy fixture for the diagnostic. Production obtains
    # these values from measured cells and never falls back to this fixture.
    offers = {
        'default': {'eligible': True, 'gain_percent': 10, 'extra_commit_mib': 64, 'd6_aa_qualified': True},
        'purge0': {'eligible': True, 'gain_percent': 5, 'extra_commit_mib': 48},
    }
    catalog = {f'part/{family}/4': offers for family in ('small', 'plate150')}
    with patch('phase1.allocator_settings._configured_catalog', return_value=catalog):
        return _verify(launcher)


def _verify(launcher):
    cpus = physical_cpus(8)
    _require(len(cpus) == 8, 'The same eight physical cores are required')
    results = {}
    by_option = (
        ('zuinig', 0, 'zuinig', 2, 'ucrt'),
        ('gebalanceerd', 128, 'zuinig', 2, 'ucrt'),
        ('snel', 0, 'zuinig', 2, 'ucrt'),
        ('snel', 64, 'snel', 1, 'default'),
        ('snel', 96, 'snel', 2, 'purge0'),
        ('snel', 128, 'snel', 2, 'default'),
    )
    part = fixtures.plate(150)
    with features.planned_hole_batches(1):
        expected = model.evaluate(part).measure
    exact_brep = None
    for requested, maximum, selected, slots, strategy in by_option:
        with patch.dict(os.environ, {'OPUS_ALLOCATOR_PROFILE': requested, 'OPUS_ALLOCATOR_EXTRA_MIB': str(maximum),
                                     'OPUS_ALLOCATOR_BASE_MIB': '192', 'OPUS_ALLOCATOR_PROFILE_LAUNCHER': str(launcher)}):
            decision = select_allocator(2, 4, 'part')
            _require((decision.profile, decision.slots, decision.strategy) == (selected, slots, strategy),
                     'Incorrect budget fallback or allocator strategy')
            with Planner(slots=2, threads_per_job=4, cpus=cpus, budget=False) as planner:
                work = planner.map_jobs([PartJob(part, include_brep=True)] * slots)
                proofs = [item.get('allocator_runtime') for item in planner.workers]
                runtime_checks = [item['occt_iterator_runtime'] for item in planner.workers]
                peak = planner.peak_commit_bytes
                for item in work:
                    _require(item['measure'] == expected, 'Profile changed the exact part geometry')
                    if exact_brep is None:
                        exact_brep = item['brep']
                    _require(item['brep'] == exact_brep, 'Profile changed the exact B-rep bytes')
                if selected != 'zuinig':
                    _require(all(proof['profile'] == selected and proof['strategy'] == strategy
                                 and proof['occt_allocation_in_mimalloc_heap']
                                 for proof in proofs), 'OCCT used a different allocator')
                    _require(0 < peak <= decision.pool_limit_bytes and decision.extra_mib <= maximum,
                             'Job memory exceeded the allocator setting')
            results[f'{requested}_{maximum}'] = {'selected': selected, 'strategy': strategy, 'slots': slots, 'maximum_extra_mib': maximum,
                  'reserved_extra_mib': decision.extra_mib, 'commit_limit_mib': decision.pool_limit_bytes // MIB
                  if decision.pool_limit_bytes else None, 'peak_mib': peak / MIB if peak else None,
                  'allocator_proofs': proofs, 'worker_iterator_runtime': runtime_checks}

    with patch.dict(os.environ, {'OPUS_ALLOCATOR_PROFILE': 'snel', 'OPUS_ALLOCATOR_EXTRA_MIB': '64',
                                 'OPUS_ALLOCATOR_BASE_MIB': '192', 'OPUS_ALLOCATOR_PROFILE_LAUNCHER': str(launcher)}):
        with Planner(slots=1, threads_per_job=4, cpus=cpus[:4], budget=False, allocator_role='part',
                     worker_target=_oversize_worker) as planner:
            planner._commit_admission = None  # Force the OS fallback in this diagnostic.
            limit = planner.allocator.pool_limit_bytes
            previous_peak = planner.peak_commit_bytes
            probe = planner.submit(limit + MIB).result(timeout=15)
            peak = planner.peak_commit_bytes
            _require(probe['member'] and probe['configured_limit_bytes'] == limit and probe['under_limit_commit_succeeded']
                     and probe['commit_refused'] and 0 < previous_peak <= limit and probe['private_after_bytes'] <= limit,
                     f'Windows cap verification failed: {probe}, before={previous_peak}, after={peak}, cap={limit}')
        results['over_limit_test'] = {'limit_mib': limit / MIB, 'attempted_mib': limit / MIB + 1,
                                      'peak_before_probe_mib': previous_peak / MIB, 'peak_after_probe_mib': peak / MIB, **probe}
    return results


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('launcher', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.launcher.is_file():
        parser.error('Choose the built Opus compute launcher')
    result = verify(args.launcher.absolute())
    root = Path(__file__).resolve().parents[1]
    inputs = ('phase1/verify_allocator_settings.py', 'phase1/allocator_settings.py', 'phase1/planner.py',
              'phase1/planner_worker.py', 'phase4/allocator_lab/profile_launcher.cpp')
    result['source_sha256'] = {name: sha256((root / name).read_bytes()).hexdigest() for name in inputs}
    result['launcher_sha256'] = sha256(args.launcher.read_bytes()).hexdigest()
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    freeze_support()
    main()
