"""Compare standalone C++ and Python on the same cores and OCP kernel DLLs."""

from argparse import ArgumentParser
import ctypes
from ctypes import wintypes
from hashlib import file_digest
import json
from math import isclose
import os
from pathlib import Path
from platform import platform, processor
from statistics import median
from subprocess import check_output
import sys
from tempfile import TemporaryDirectory

from phase0.thread_diagnosis import run
from phase1.cpu_topology import physical_cpus, set_affinity


def _sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _python_module_path(name):
    dll = ctypes.WinDLL('kernel32', use_last_error=True)
    get_handle, get_path = dll.GetModuleHandleW, dll.GetModuleFileNameW
    get_handle.argtypes, get_handle.restype = (wintypes.LPCWSTR,), wintypes.HMODULE
    get_path.argtypes = (wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD)
    get_path.restype = wintypes.DWORD
    module = get_handle(name)
    buffer = ctypes.create_unicode_buffer(32768)
    if not module or not 0 < get_path(module, buffer, len(buffer)) < len(buffer):
        raise RuntimeError(f'Cannot verify the loaded Python kernel DLL {name}')
    return Path(buffer.value)


def _equal(left, right, field):
    if isinstance(left, dict) and isinstance(right, dict) and left.keys() == right.keys():
        for key in left:
            _equal(left[key], right[key], f'{field}.{key}')
    elif isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        for index, (first, second) in enumerate(zip(left, right, strict=True)):
            _equal(first, second, f'{field}[{index}]')
    elif isinstance(left, float) and isinstance(right, (int, float)) and not isinstance(right, bool):
        if not isclose(left, right, rel_tol=0.0, abs_tol=1e-8):
            raise RuntimeError(f'{field} differs: Python {left!r}, C++ {right!r}')
    elif left != right or isinstance(left, bool) != isinstance(right, bool):
        raise RuntimeError(f'{field} differs: Python {left!r}, C++ {right!r}')


def _pin_cores():
    cores = physical_cpus(8)
    if len(cores) != 8 or set_affinity(cores) != 'process-mask':
        raise RuntimeError('This comparison requires eight physical cores in one Windows processor group')
    ids = [core.logical_index for core in cores]
    return ids, sum(1 << index for index in ids)


def _native_run(native_exe, dll_dir, trials, mask, *, flags=(), environment=None):
    child_env = {**(os.environ if environment is None else environment)}
    child_env['PATH'] = str(dll_dir) + os.pathsep + child_env['PATH']
    with TemporaryDirectory(prefix='opus-native-brep-') as folder:
        folder = Path(folder)
        native = json.loads(check_output([str(native_exe), *flags, str(trials), str(folder)], env=child_env))
        if native['windows_affinity_mask'] != mask or not native['brep_and_reference_parity']:
            raise RuntimeError('The native process did not use the qualified affinity or geometry')
        native_digests = {width: _sha(folder / f'{width}.brep') for width in range(41, 49)}
    wheel_dlls = {}
    for location in native['occt_dlls']:
        path = Path(location)
        if not path.parent.samefile(dll_dir) or not path.samefile(_python_module_path(path.name)):
            raise RuntimeError(f'C++ and Python loaded different kernel files for {path.name}')
        wheel_dlls[path.name] = _sha(path)
    if not any(name.startswith('TKernel-') for name in wheel_dlls):
        raise RuntimeError('The native OCCT DLLs could not be verified')
    return native, native_digests, wheel_dlls


def _verify_witnesses(python_witnesses, native, native_digests):
    for a, b in zip(python_witnesses, native['witnesses'], strict=True):
        width = int(a['width_mm'])
        for key in ('width_mm', 'measurement', 'reference_history'):
            _equal(a[key], b[key], f'{width} mm {key}')
        if native_digests[width] != a['brep_sha256']:
            raise RuntimeError(f'The {width} mm C++ B-rep differs from Python')


def compare(native_exe, dll_dir, trials):
    cores, mask = _pin_cores()
    native, native_digests, wheel_dlls = _native_run(native_exe, dll_dir, trials, mask)
    python = run(trials, (1, 2, 4, 8))
    _verify_witnesses(python['witnesses'], native, native_digests)
    wall = native['batch_wall_ms']
    cpu = native['batch_process_cpu_ms']
    summary = {workers: {'native_wall_p50_ms': median(values),
                         'native_cpu_over_wall_p50': median(c / w for c, w in zip(cpu[workers], values, strict=True)),
                         'native_speedup_vs_1': native['speedup_vs_1'][workers],
                         'python_wall_p50_ms': python['median_wall_ms'][workers],
                         'python_cpu_over_wall_p50': python['python_process_effective_cpu_cores_p50'][workers],
                         'python_speedup_vs_1': python['median_wall_ms']['1'] / python['median_wall_ms'][workers]}
               for workers, values in wall.items()}
    return {'host': {'platform': platform(), 'processor': processor()},
            'physical_core_logical_ids': cores, 'affinity_mask': mask,
            'trial_count_per_mode': trials, 'execution_order': ['native', 'python'],
            'native_executable_sha256': _sha(native_exe), 'shared_occt_dlls_sha256': wheel_dlls,
            'summary': summary, 'native': native, 'python': python, 'native_brep_sha256': native_digests,
            'cross_route_geometry_reference_and_brep_parity': True}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('native_exe', type=Path)
    parser.add_argument('--dll-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--header-archive', type=Path)
    parser.add_argument('--trials', type=int, default=21)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.trials < 1 or args.output.exists() or not args.native_exe.is_file() or not args.dll_dir.is_dir():
        parser.error('Use a positive trial count, native executable, wheel DLL directory and new report path')
    report = compare(args.native_exe.resolve(), args.dll_dir.resolve(), args.trials)
    if args.header_archive:
        report['occt_header_archive_sha256'] = _sha(args.header_archive)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(report['summary'], indent=2))


if __name__ == '__main__':
    main()
