"""Reproduce the registered C11 comparisons using the sealed C10-r5 canary and C8 geometry."""

import argparse
from contextlib import contextmanager, ExitStack
import ctypes
from importlib.util import module_from_spec, spec_from_file_location
from itertools import islice
import json
from math import exp, log
from pathlib import Path
from random import Random
import re
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

ROOT = Path.cwd().resolve()
sys.path.insert(0, str(ROOT))
HERE = Path(__file__).resolve().parent
from audit.formal import _affinity, clean_commit, sha256
from phase0.native_threads.c3_probe import _check_startups, _native
from phase0.native_threads.publication_probe import BASELINE_ARTIFACT, _baseline
from phase1 import cpu_topology
import c11_protocol as protocol
from c11_layout import placement

C8 = 'ee9517e3cc91504798907c682344c5c6175eda05'
C10 = ROOT / 'audit/results/c10-calibration-r5-evidence.zip'


def save(path, data):
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False)
        stream.write('\n')


@contextmanager
def worker_cpus(layout):
    original, apply = _affinity()
    mask = original & ~sum(1 << cpu for cpu in layout['canary_core'])
    try:
        apply(mask)
        if _affinity()[0] != mask:
            raise RuntimeError('Canarycore niet uitgesloten')
        yield mask
    finally:
        apply(original)


def c10_helpers(temp):
    with ZipFile(C10) as archive:
        for name in ('c10-calibration.py', 'c8_probe.py', 'criteria.json'):
            (temp / name).write_bytes(archive.read('sources/' + name))
    spec = spec_from_file_location('c11_c10', temp / 'c10-calibration.py')
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, json.loads((temp / 'criteria.json').read_bytes())


def native_identity(stage):
    files = json.loads((stage / 'source-manifest.json').read_bytes())
    sources = {}
    for name in files:
        path = stage / 'src' / name
        data = path.read_bytes()
        if sha256(path) != files[name]:
            raise ValueError(f'C11 native bron wijkt af van bouwmanifest: {name}')
        if name == 'c11_probe.hpp':
            expected = (HERE / name).read_bytes()
        else:
            expected = subprocess.check_output(['git', 'show', f'{C8}:phase0/native_threads/{name}'], cwd=ROOT)
        if name == 'main.cpp':
            data = data.replace(b'#include "c11_probe.hpp"\n', b'').replace(
                b'        if (command == "--c11-measure") {\n            return opus_c11_probe::run(argc, argv);\n        }\n', b'')
            if b'--c11-measure' not in path.read_bytes():
                raise ValueError('C11 ingang ontbreekt')
        if data.replace(b'\r\n', b'\n') != expected.replace(b'\r\n', b'\n'):
            raise ValueError(f'C11 build wijkt af van vastgelegde basis: {name}')
        sources[name] = files[name]
    required = {'main.cpp', 'CMakeLists.txt', 'c8_probe.hpp', 'c11_probe.hpp'}
    if not required <= files.keys() or set(files) != {p.name for p in (stage / 'src').iterdir()}:
        raise ValueError('Onvolledig C11-bouwmanifest')
    cache = stage.parent
    files = [stage / 'build' / name for name in
             ('opus_native_threads.exe', 'mimalloc.dll', 'mimalloc-redirect.dll', 'CMakeCache.txt')]
    files += [cache / name for name in ('occt-v8.0.1-source.zip', 'mimalloc-v3.6.1.zip',
                                          'occt-sdk/OpenCASCADEConfigVersion.cmake', 'occt-sdk/CMakeCache.txt')]
    return {'c8_source_commit': C8, 'staged_sha256': sources,
            'build_and_sdk_sha256': {str(p): sha256(p) for p in files}}


def cache_bytes():
    api = cpu_topology._windows()
    def query(buffer, capacity, actual):
        ctypes.cast(actual, ctypes.POINTER(ctypes.c_uint32)).contents.value = capacity
        return api.GetLogicalProcessorInformationEx(cpu_topology._CACHE_RELATIONSHIP, buffer, actual)
    data = bytes(cpu_topology._read_array(query, ctypes.c_ubyte))
    sizes = []
    offset = 0
    while offset < len(data):
        relationship, size = cpu_topology._HEADER.unpack_from(data, offset)
        if size < 8:
            raise ValueError('Ongeldig cache-record')
        if relationship == cpu_topology._CACHE_RELATIONSHIP:
            level, _, _, capacity, kind, _ = cpu_topology._CACHE_HEADER.unpack_from(data, offset + 8)
            if level == 3 and kind in (0, 2):
                sizes.append(capacity)
        offset += size
    if not sizes or max(sizes) >= 64 * 1024**2:
        raise ValueError('Geheugenbuffer van 64 MiB niet groter dan gemeten L3')
    return sizes


def plan_for(layout):
    cells = protocol.cells(layout)
    rng = Random(protocol.SEED)
    for cell in cells.values():
        names = list(cell['arms'])
        orders = list(islice(protocol.balanced_orders(names), protocol.MAX_BLOCKS))
        cell['schedule'] = [{'order': o, 'rotation': rng.randrange(8)} for o in orders]
    return cells


def calibration(c10, period, settings, out, run_id, layout, actors, hz, cells):
    result, targets = {}, {}
    for name, cell in cells.items():
        if not name.startswith('mixed'):
            continue
        by_role = {}
        for arm in cell['arms'].values():
            rows = [r for r in arm['placement'] if r['role'] != 'occt']
            key = tuple(r['cpu'] for r in rows)
            by_role.setdefault(rows[0]['role'], {})[key] = rows
        for role, places in by_role.items():
            saturated = {}
            for cpus, rows in places.items():
                key = role + '-' + '-'.join(map(str, cpus))
                if key not in result:
                    action = lambda: protocol.native_action(actors['ucrt'], rows, hz, active_ms=protocol.LOAD_CALIBRATION_MS)
                    with worker_cpus(layout):
                        action()  # first-touch, before the five paced windows
                    with c10.sampler(out, f'c11-{run_id}-saturation-{key}', layout['canary_cpu'], period) as trace:
                        with worker_cpus(layout):
                            windows = [c10.window(settings['arm_window_ns'], action) for _ in range(5)]
                    trace_info = c10.mark(windows, trace, period)
                    rates = [protocol.achieved_load(w['action'], role, hz) for w in windows]
                    result[key] = {'windows': windows, 'trace': trace_info, 'rates': rates,
                                   'unit': 'useful_bytes_per_second' if role == 'memory' else 'arithmetic_chunks_per_second',
                                   'minimum': min(rates), 'maximum': max(rates), 'median': median(rates),
                                   'flagged_windows': [i for i,w in enumerate(windows, 1) if w['canary']['flagged']],
                                   'envelope_overruns': sum(w['envelope_overrun'] for w in windows)}
                saturated[key] = [w['action'] for w in result[key]['windows']]
            targets[name, role] = protocol.calibrated_target(saturated, role, hz)
    return result, targets


def log_fit(groups):
    """Matched-pair log contrasts remove the block and CPU intercept. Bootstrap whole blocks."""
    def fit(sample):
        rows = [item for group in sample for item in group]
        xbar = sum(x for x, _ in rows) / len(rows)
        ybar = sum(y for _, y in rows) / len(rows)
        denom = sum((x - xbar)**2 for x, _ in rows)
        if not denom:
            return None
        slope = sum((x - xbar) * (y - ybar) for x, y in rows) / denom
        return exp(ybar - slope * xbar), exp(slope)
    if len(groups) < 10 or fit(groups) is None:
        return {'n': len(groups), 'status': 'niet vast te stellen'}
    rng = Random(protocol.SEED)
    estimates = [fit(rng.choices(groups, k=len(groups))) for _ in range(protocol.BOOTSTRAPS)]
    values = [value for value in estimates if value is not None]
    result = {'n': len(groups), 'bootstrap_valid_replicates': len(values)}
    for i, label in enumerate(('treatment_ratio', 'factor_per_position')):
        dist = sorted(item[i] for item in values)
        result[label] = {'value': fit(groups)[i], 'ci95': [dist[len(dist)//40], dist[-1-len(dist)//40]]}
    return result


def summarize(blocks, cell, hz):
    status = protocol.power(blocks, cell['aa'], hz)
    arms = cell['arms']
    if 'ab' in cell:
        comparisons = [(a, b) for a in ('a', 'a_repeat') for b in ('b', 'b_repeat')]
        primary = [('a', 'b')]
    elif 'scale_relative_to' in cell:
        comparisons = [(solo, scaled) for solo in cell['scale_relative_to'] for scaled in ('a', 'a_repeat')]
        primary = [(solo, 'a') for solo in cell['scale_relative_to']]
    else:
        comparisons = primary = [cell['aa'][0]]
    def occt_cpus(label):
        return {protocol.location(row['cpu']) for row in arms[label]['placement'] if row['role'] == 'occt'}

    status['comparison_scope'] = 'matched_physical_OCCT_lanes'
    status['primary_matched_OCCT_cpus'] = {f'{a}/{b}': sorted(occt_cpus(a) & occt_cpus(b)) for a,b in primary}
    control_only = 'ab' not in cell and 'scale_relative_to' not in cell
    status['contrast_type'] = 'A/A_only' if control_only else 'treatment'
    if 'scale_relative_to' in cell:
        status['scale_AA_scope'] = 'within block on scaled arm; solo denominator A/A in independent cells'
        status['solo_denominator_AA_cells'] = {name: f'solo-{cpu}' for name,cpu in cell['scale_relative_to'].items()}
    for label, chosen in (('all', blocks), ('neutral_clean', [b for b in blocks if b['neutral_clean'] and not b['technical_invalid']])):
        ratios, model = [], []
        for block in chosen:
            actions = block['arms']
            ratios.append(median(protocol.matched_ratio(actions[a], actions[b], hz) for a,b in primary))
            pairs = []
            for a,b in comparisons:
                pos = block['order'].index(b) - block['order'].index(a)
                al, bl = protocol.lane_ms(actions[a], hz), protocol.lane_ms(actions[b], hz)
                pairs.extend((pos, log(bl[cpu] / al[cpu])) for cpu in al.keys() & bl.keys())
            model.append(pairs)
        stats = protocol.paired_interval(ratios)
        arm_details = {}
        for name in arms:
            rates = [median(protocol.lane_ms(b['arms'][name], hz).values()) for b in chosen]
            arm_details[name] = {'lane_median_ms_per_model': median(rates) if rates else None,
                                 'positions': [b['order'].index(name) for b in chosen],
                                 'flagged': sum(b['windows'][name]['canary']['flagged'] for b in chosen)}
            loaders = [r for r in arms[name]['placement'] if r['role'] in ('memory', 'compute')]
            if loaders and chosen:
                role = loaders[0]['role']
                field = 'useful_copy_bytes' if role == 'memory' else 'job_count'
                totals, actuals, targets = [], [], []
                for block in chosen:
                    action = block['arms'][name]
                    lanes = [r for r in action['lanes'] if r['role'] == role]
                    totals.append(sum(r[field] for r in lanes))
                    actuals.append(action['achieved_units_per_second'])
                    targets.append(sum(r['target_per_second'] for r in lanes))
                if len(set(targets)) != 1 or targets[0] <= 0:
                    raise ValueError(f'Geen vast positief concurrentdoel voor arm {name}')
                arm_details[name]['load'] = {
                    'unit': 'useful_copy_bytes' if role == 'memory' else 'arithmetic_chunks',
                    'target_units_per_second': targets[0], 'delivered_units_per_arm': protocol.paired_interval(totals),
                    'delivered_units_per_second': protocol.paired_interval(actuals),
                    'delivered_over_target': protocol.paired_interval([r / targets[0] for r in actuals])}
        status[label] = {'B_over_A': stats, 'log_position_model': log_fit(model), 'arms': arm_details}
    ci = status['neutral_clean']['B_over_A']
    widths = [item['half_width'] for item in status['A/A'].values()]
    status['relevant_effect_qualified'] = None if control_only else bool(status['technical_validity'] and status['precise_enough']
        and ci['ci95'] and (ci['ci95'][0] > 1 or ci['ci95'][1] < 1)
        and abs(ci['median'] - 1) >= protocol.DETECTABLE_EFFECT and max(widths) < abs(ci['median']-1)/2)
    status['envelope_overrun_blocks'] = sum(b['technical_invalid'] for b in blocks)
    status['verified_exact_bodies'] = sum(a['verified_exact_bodies'] for b in blocks for a in b['arms'].values())
    return status


def run_series(c10, period, settings, out, run_id, layout, actors, hz, name, cell, targets, meta):
    history = []
    def action(label, rotation):
        arm = cell['arms'][label]
        rows = arm['placement']
        role = next((r['role'] for r in rows if r['role'] in ('memory', 'compute')), None)
        target = targets[name, role]['units_per_lane_per_second'] if role else 0
        receipt = protocol.native_action(actors[arm['allocator']], rows, hz, target=target, rotation=rotation)
        if role:
            receipt['achieved_units_per_second'] = protocol.achieved_load(receipt, role, hz)
        return receipt

    with worker_cpus(layout):
        for label in cell['arms']:
            action(label, 0)
    with (out / f'c11-{run_id}-{name}-blocks.jsonl').open('x', encoding='utf-8', newline='\n') as journal:
        for number, schedule in enumerate(cell['schedule'], 1):
            order, rotation = schedule['order'], schedule['rotation']
            stem = f'c11-{run_id}-{name}-b{number:03d}'
            with c10.sampler(out, stem, layout['canary_cpu'], period) as trace:
                with worker_cpus(layout):
                    neutral = c10.window(settings['arm_window_ns'])
                    windows = {key: c10.window(settings['arm_window_ns'], lambda: action(key, rotation)) for key in order}
            receipt = c10.mark([neutral, *windows.values()], trace, period)
            actions = {key: w.pop('action') for key, w in windows.items()}
            row = {**meta, 'cell': name, 'block': number, 'order': order, 'rotation': rotation,
                   'neutral_clean': not neutral['canary']['flagged'], 'neutral': neutral, 'windows': windows,
                   'technical_invalid': any(w['envelope_overrun'] for w in windows.values()),
                   'arms': actions, 'trace': receipt}
            history.append(row)
            journal.write(json.dumps(row, separators=(',', ':'), allow_nan=False) + '\n')
            journal.flush()
            if protocol.power(history, cell['aa'], hz)['stop']:
                break
    status = summarize(history, cell, hz)
    print(f"{name}: {status['clean_blocks']}/{len(history)} schoon, {status['classification']}", flush=True)
    return status


def host_gate(c10, layout, period, settings, out, run_id):
    # C10's stimulus, duration, detector and thresholds are used verbatim. Give the trace its C11 run-ID.
    controls = []
    with c10.sampler(out, f'c11-hostcheck-{run_id}', layout['canary_cpu'], period) as trace:
        for n in range(settings['quiet_blocks']):
            for injected in ((False, True) if n % 2 == 0 else (True, False)):
                stimulus = (lambda: c10.disturbance(layout['canary_cpu'], 20_000_000)) if injected else None
                controls.append({'id': n, 'injected': injected, **c10.window(settings['arm_window_ns'], stimulus)})
    receipt = c10.mark(controls, trace, period)
    bad = sum(r['canary']['flagged'] for r in controls if not r['injected'])
    positives = sum(r['canary']['flagged'] and r['injected_overlap_ns'] > 0 and not r['envelope_overrun']
                    for r in controls if r['injected'])
    passed = bad / settings['quiet_blocks'] <= settings['max_flagged_quiet_fraction'] and positives == settings['quiet_blocks']
    return {'controls': controls, 'trace': receipt, 'quiet_flags': bad, 'quiet_blocks': settings['quiet_blocks'],
            'injections_detected': positives, 'gate_passed': passed}


def measure(args, c10, spec, layout, cells, temp, meta):
    out, run_id = args.out, args.run_id
    # No native worker or concurrent load is started until the host passes in this same session.
    period, settings = spec['protocol'], spec['c10']
    gate = host_gate(c10, layout, period, settings, out, run_id)
    save(out / f'c11-hostcheck-{run_id}.json', {**meta, **gate})
    print(f"C11 {run_id} rusttoets {gate['gate_passed']}; stil {gate['quiet_flags']}/10, injecties {gate['injections_detected']}/10", flush=True)
    if not gate['gate_passed']:
        return 3
    with ExitStack() as stack:
        known = json.loads(BASELINE_ARTIFACT.read_bytes())
        dlls = Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs'
        actors, startups = {}, {}
        exe = args.stage / 'build/opus_native_threads.exe'
        with worker_cpus(layout) as mask:
            for allocator in ('ucrt', 'mimalloc'):
                folder = temp / allocator
                folder.mkdir()
                actors[allocator], ready = _native(exe, ['--c11-measure', str(folder), '64'], dlls, allocator, stack)
                _baseline(ready, folder, mask, known)
                startups[allocator] = ready
        hz = _check_startups(list(startups.values()), dlls, known['occt_dll_sha256'])
        save(out / f'c11-native-{run_id}.json', {**meta, 'startup': startups, 'qpc_frequency': hz,
             'occt_dll_sha256': known['occt_dll_sha256'], 'worker_affinity_mask': hex(mask),
             'measurement_may_share_canary_cpu': False, 'baseline_witnesses': known['baseline_witnesses'],
             'verified_baseline_brep_sha256': known['geometry_sha256']})
        targets = {}
        completed = {}
        for name, cell in cells.items():
            if name.startswith('mixed') and not targets:
                saturation, targets = calibration(c10, period, settings, out, run_id, layout, actors, hz, cells)
                save(out / f'c11-saturation-{run_id}.json', {**meta, 'measurements': saturation,
                     'targets': {f'{c}/{r}': value for (c,r),value in targets.items()}})
            summary = run_series(c10, period, settings, out, run_id, layout, actors, hz, name, cell, targets, meta)
            if name.startswith('mixed'):
                used = set()
                for arm in (cell['arms']['a'], cell['arms']['b']):
                    loaders = [r for r in arm['placement'] if r['role'] != 'occt']
                    used.add(loaders[0]['role'] + '-' + '-'.join(str(r['cpu']) for r in loaders))
                summary['saturation_flagged_windows'] = {k: saturation[k]['flagged_windows'] for k in sorted(used)}
                if any(saturation[k]['envelope_overruns'] for k in used):
                    summary.update(classification='niet vast te stellen', technical_validity=False,
                                   relevant_effect_qualified=False, calibration_envelope_overrun=True)
            if 'solo_denominator_AA_cells' in summary:
                summary['independent_solo_AA'] = {denominator: completed[other_cell]['A/A']
                    for denominator, other_cell in summary['solo_denominator_AA_cells'].items()}
            if clean_commit() != meta['git_commit']:
                raise RuntimeError('Meetcommit veranderde')
            completed[name] = summary
            save(out / f'c11-{run_id}-{name}-result.json', {**meta, **summary})
        save(out / f'c11-results-{run_id}.json', {**meta, 'completed': completed})
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--stage', required=True, type=Path)
    parser.add_argument('--suite', choices=['allocator', 'remaining', 'all'], default='all')
    parser.add_argument('--preflight', action='store_true', help='Validate sources and placements only.')
    args = parser.parse_args()
    if not re.fullmatch(r'r[0-9]+', args.run_id):
        parser.error('Geef een nieuw run-ID r<number>')
    args.out = args.out.resolve()
    args.stage = args.stage.resolve()
    commit = None if args.preflight else clean_commit()
    native = native_identity(args.stage)
    with TemporaryDirectory(prefix='c11-control-') as scratch:
        temp = Path(scratch)
        c10, spec = c10_helpers(temp)
        reference = c10.topology(spec['c10'])
        layout = placement(reference['l3_domains'], slow_cpu=0)
        for width, options in reference['placement_cells'].items():
            for name, expected in options.items():
                actual = [r['cpu'] for r in layout['arms'][f'c10-{width}-{name}']]
                if actual != expected:
                    raise ValueError(f'C11 changed the C10 placement {width}/{name}: {actual}')
        if layout['canary_core'] != reference['canary_core']:
            raise ValueError('C11 changed the reserved physical core')
        cells = plan_for(layout)
        ordering = [k for k in cells if k.startswith('allocator')] + [k for k in cells if not k.startswith('allocator')]
        cells = {k: cells[k] for k in ordering if args.suite == 'all' or (args.suite == 'allocator') == k.startswith('allocator')}
        capacities = cache_bytes()
        if args.preflight:
            print(json.dumps({'preflight': True, 'cells': list(cells), 'canary_core': layout['canary_core'],
                              'l3_bytes': capacities, 'source_commit': native['c8_source_commit']}))
            return 0
        args.out.mkdir(parents=True, exist_ok=False)
        run_id = args.run_id
        meta = {'run_id': run_id, 'git_commit': commit, 'dirty': False}
        env_script = HERE / 'c10-environment.ps1'
        raw_env = temp / 'current-environment.json'
        subprocess.run(['powershell.exe', '-NoProfile', '-File', str(env_script), '-Python', sys.executable,
                        '-Destination', str(raw_env)], check=True)
        watched = [*sorted(p for p in HERE.iterdir() if p.is_file()), C10, BASELINE_ARTIFACT,
                   ROOT / 'audit/formal.py', ROOT / 'phase1/cpu_topology.py', ROOT / 'phase1/output_port_canary_a10.py',
                   ROOT / 'phase1/benchmark_output_ports_a10.py', *sorted((ROOT / 'phase0/native_threads').glob('*.py'))]
        pin = {str(f): sha256(f) for f in watched}
        save(args.out / f'c11-protocol-{run_id}.json', {**meta, 'sources_sha256': pin, 'native': native,
             'layout': layout, 'l3_capacity_bytes': capacities, 'bytes_per_memory_lane_per_direction': 64*1024**2,
             'scale_1_solo': f"solo-{layout['basis_cpu']}", 'criteria': spec, 'cells': cells,
             'environment': json.loads(raw_env.read_bytes()), 'seed': protocol.SEED, 'bootstrap': protocol.BOOTSTRAPS,
             'argv': [sys.executable, '-B', *sys.argv], 'working_directory': str(ROOT)})
        code = measure(args, c10, spec, layout, cells, temp, meta)
        if clean_commit() != commit or native != native_identity(args.stage) or any(sha256(Path(f)) != h for f,h in pin.items()):
            raise RuntimeError('Bronbestanden zijn gewijzigd')
        manifest = args.out / f'SHA256SUMS-c11-{run_id}'
        with manifest.open('x', encoding='utf-8', newline='\n') as stream:
            for p in sorted(args.out.iterdir()):
                if p != manifest and p.is_file():
                    stream.write(f'{sha256(p)}  {p.name}\n')
        return code


if __name__ == '__main__':
    raise SystemExit(main())
