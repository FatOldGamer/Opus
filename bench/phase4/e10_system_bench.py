"""Measure E10's eight-worker C7 control and the OCP startup boundaries."""

import argparse
import ctypes
from hashlib import file_digest
from importlib import import_module
from importlib.machinery import ExtensionFileLoader
import json
import os
from pathlib import Path
from random import Random
from statistics import median
from subprocess import check_output
import sys
from time import monotonic, perf_counter_ns, sleep


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def distribution(values):
    return {'n': len(values), 'p50': median(values), 'min': min(values), 'max': max(values)}


def interval(values, protocol):
    rng = Random(protocol['seed'])
    count = protocol['bootstrap_repetitions']
    estimate = sorted(median(rng.choices(values, k=len(values))) for _ in range(count))
    return {'n': len(values), 'p50': median(values), 'ci95': [estimate[count // 40], estimate[-count // 40 - 1]]}


def startup_child(preload):
    package = Path(sys.prefix) / 'Lib/site-packages/OCP'
    binary, = package.glob('OCP.*.pyd')
    dll_path = package.parent / 'cadquery_ocp_novtk.libs'
    stamps = {}
    if 'OCP' in sys.modules:
        raise RuntimeError('OCP already loaded before the startup probe')
    original = {name: getattr(ExtensionFileLoader, name) for name in ('create_module', 'exec_module')}

    def observe(name):
        def observed(loader, argument):
            if loader.name != 'OCP.OCP':
                return original[name](loader, argument)
            start = perf_counter_ns()
            try:
                return original[name](loader, argument)
            finally:
                stamps[name] = (perf_counter_ns() - start) / 1e6
        return observed

    for name in original:
        setattr(ExtensionFileLoader, name, observe(name))
    native_load_ms = None
    dll = None
    if preload:
        with os.add_dll_directory(str(dll_path)):
            start = perf_counter_ns()
            dll = ctypes.WinDLL(str(binary))
            native_load_ms = (perf_counter_ns() - start) / 1e6
    try:
        started = perf_counter_ns()
        ocp = import_module('OCP')
        import_ms = (perf_counter_ns() - started) / 1e6
        if preload and not dll._handle:
            raise RuntimeError('The preloaded OCP image was not retained')
    finally:
        for name, function in original.items():
            setattr(ExtensionFileLoader, name, function)
    native = stamps['create_module'] + stamps['exec_module']
    exported_classes = {(value.__module__, value.__qualname__) for key, module in tuple(sys.modules.items())
                        if key.startswith('OCP.') and module is not None
                        for value in vars(module).values() if isinstance(value, type)
                        and value.__module__.startswith('OCP.')}
    return {'ocp_version': ocp.__version__, 'extension': str(binary), 'dll_load_ms': native_load_ms,
            'package_import_ms': import_ms, 'extension_create_ms': stamps['create_module'],
            'extension_exec_ms': stamps['exec_module'], 'extension_total_ms': native,
            'package_other_ms': import_ms - native, 'exported_class_count': len(exported_classes)}


def startup(protocol, count):
    rng = Random(protocol['seed'])
    rows = []
    for block in range(count):
        modes = rng.sample(('normal', 'mapped'), 2)
        begin = perf_counter_ns()
        results = {mode: json.loads(check_output([sys.executable, '-B', '-m', 'phase4.e10_system_bench',
                                                '--ocp-child', mode]))
                   for mode in modes}
        end = perf_counter_ns()
        normal, mapped = results['normal'], results['mapped']
        if normal['ocp_version'] != mapped['ocp_version'] or normal['exported_class_count'] != mapped['exported_class_count']:
            raise RuntimeError('OCP startup instrumentation changed the resulting binding')
        rows.append({'block': block, 'order': modes, 'arms': results, 'block_start_ns': begin, 'block_end_ns': end})
    components = {key: distribution([row['arms'][mode][field] for row in rows]) for key, mode, field in (
        ('normal_import', 'normal', 'package_import_ms'), ('os_dll_mapping', 'mapped', 'dll_load_ms'),
        ('mapped_extension_init_and_type_registration', 'mapped', 'extension_total_ms'),
        ('normal_package_other', 'normal', 'package_other_ms'), ('mapped_package_other', 'mapped', 'package_other_ms'))}
    components['mapped_inclusive_minus_normal_ms'] = interval([
        row['arms']['mapped']['dll_load_ms'] + row['arms']['mapped']['package_import_ms'] - row['arms']['normal']['package_import_ms']
        for row in rows], protocol)
    return {'blocks': rows, 'summary_ms': components, 'wheel_extension_sha256': sha(Path(rows[0]['arms']['normal']['extension'])),
            'classification': 'Loader wall time, native extension initialization including type registration, Python packaging remainder. Individual native type-registration calls are not separately timed.'}


def c7_document(width):
    from phase1 import model

    return model.Document(f'C6 {width} mm', (('breedte', width), ('diepte', 24), ('hoogte', 10)),
                          model.rectangle(width, 24), ('A', 'B', 'C', 'D'),
                          (model.Feature('Extrusie', 'extrude', (('height', 'hoogte'),)),
                           model.Feature('Boring', 'hole', (('x', 10), ('y', 8), ('diameter', 4), ('depth', None)), 'face'),
                           model.Feature('Afronding', 'fillet', (('radius', 2),), 'rear_top')))


def witness(row):
    from hashlib import sha256

    return (sha256(row['brep']).hexdigest(), row['measure'], row['reference_ancestry'], row['feature_ids'])


def c7(protocol, settings, count):
    from phase1.cpu_topology import cpu_location, physical_cpus
    from phase1.planner import Planner
    from phase1.planner_worker import PartJob, _part_worker

    widths = tuple(range(41, 49))
    jobs = {width: PartJob(c7_document(width), include_brep=True) for width in widths}
    serial = _part_worker(1)
    expected = {key: witness(serial(payload, perf_counter_ns)) for key, payload in jobs.items()}
    lanes = settings['c7_workers']
    cpus = physical_cpus(lanes)
    if len(cpus) != lanes:
        raise RuntimeError('The original C7 worker count is not available')
    rng = Random(protocol['seed'])
    arms = {'off': 0, 'off_aa': 0, **{f'reserve_{depth}': depth for depth in settings['c7_depths']}}
    rows = []
    def run_arm(depth, fixtures):
        with Planner(slots=lanes, threads_per_job=1, cpus=cpus, budget=False, reserve_depth=depth,
                     allocator_role='part') as planner:
            until = monotonic() + 40
            while len(planner.reserve_pids) != depth and monotonic() < until:
                sleep(.02)
            before = tuple(planner.reserve_pids)
            if len(before) != depth:
                raise RuntimeError('Incorrect number of ready reserves before the C7 arm')
            planner.map_jobs(jobs[key] for key in widths)
            begin = perf_counter_ns()
            results = list(planner.map_jobs(jobs[key] for key in fixtures))
            end = perf_counter_ns()
            after = tuple(planner.reserve_pids)
            if (len(results) != len(fixtures) or set(before) != set(after)
                    or len({row['worker_slot'] for row in results}) != lanes
                    or any(witness(row) != expected[key] for row, key in zip(results, fixtures, strict=True))):
                raise RuntimeError('C7 lost a worker, idle reserve, exact body or reference')
            return {'wall_ms': (end - begin) / 1e6, 'block_start_ns': begin, 'block_end_ns': end,
                    'ready_reserve_pids': before, 'verified_jobs': len(results),
                    'windows_refusals': planner._commit_guard.limit_event_count(),
                    'allocator': planner.allocator.profile}

    pressure = settings['c7_jobs_per_batch']
    for block in range(count):
        fixtures = list(widths) * (pressure // len(widths))
        rng.shuffle(fixtures)
        modes = rng.sample(list(arms), len(arms))
        begin = perf_counter_ns()
        measures = {mode: run_arm(arms[mode], fixtures) for mode in modes}
        rows.append({'block': block, 'order': modes, 'fixtures': fixtures, 'arms': measures,
                     'block_start_ns': begin, 'block_end_ns': perf_counter_ns()})
        if (block + 1) % 5 == 0 or block + 1 == count:
            print(f'E10 C7: {block + 1}/{count}', flush=True)
    observed = [arm for row in rows for arm in row['arms'].values()]
    ratios = {mode: interval([row['arms'][mode]['wall_ms'] / row['arms']['off']['wall_ms'] for row in rows], protocol)
              for mode in arms if mode != 'off'}
    aa_bound = ratios['off_aa']['ci95'][1]
    accepted = {mode: ('gehaald' if stat['ci95'][1] <= aa_bound else
                       'niet gehaald' if stat['ci95'][0] > aa_bound else 'niet vast te stellen')
                for mode, stat in ratios.items() if mode != 'off_aa'}
    return {'blocks': rows, 'paired_duration_ratio': ratios, 'aa_upper_bound': aa_bound, 'outcomes': accepted,
            'workers': lanes, 'cpu_locations': list(map(cpu_location, cpus)),
            'allocator': sorted({arm['allocator'] for arm in observed}),
            'windows_refusals': sum(arm['windows_refusals'] for arm in observed), 'original_fixture_widths': widths}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--protocol', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--mode', choices=('ocp', 'c7', 'both'), default='both')
    parser.add_argument('--ocp-child', choices=('normal', 'mapped'))
    options = parser.parse_args()
    if options.ocp_child is not None:
        print(json.dumps(startup_child(options.ocp_child == 'mapped')))
        return
    if options.protocol is None or options.output is None:
        parser.error('Geef --protocol en --output op')
    settings = json.loads(options.protocol.read_bytes())
    protocol, e10 = settings['protocol'], settings['e10']
    result = {}
    if options.mode in ('ocp', 'both'):
        result['ocp_import'] = startup(protocol, e10['ocp_import_paired_blocks'])
    if options.mode in ('c7', 'both'):
        result['c7_throughput'] = c7(protocol, e10, e10['c7_paired_blocks'])
    with options.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
