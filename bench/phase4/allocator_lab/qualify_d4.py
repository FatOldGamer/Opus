"""Pooled allocator qualification, with an ordered GC replay of the D3 outlier."""

from argparse import ArgumentParser
from contextlib import ExitStack
import gc
import json
import os
from pathlib import Path
from random import Random
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns, process_time_ns

from phase0 import geometry, occt_collections
from phase0.verify import machine_info
from phase1 import features, fixtures, model, query, references
from phase1.cpu_topology import physical_cpus, set_affinity
from phase1.planner_worker import _configure
from phase4.statistics import percentile

from . import qualify_roles as d3


ROOT = d3.ROOT
ARMS = ('ucrt', 'purge0', 'default')
ORDER_D3 = (2, 3, 0, 4, 6, 5, 1, 7)
D3_ARMS = ('ucrt', 'default', 'purge0', 'purge0_arena64')


def _child(args):
    cpus = physical_cpus(args.cores)
    affinity = _configure(args.cores, cpus)
    d3._require(len(cpus) == args.cores and affinity['affinity'] == 'process-mask', 'Part CPU mask was not applied')
    d3._require(not references.uses_native_history(), 'Use the bounded Python history route')
    big = args.family == 'plate150'
    base = fixtures.plate(150) if big else model.new_document()
    widths = {i: (1200 if big else 120) + 2 * i for i in d3.MODELS}
    documents = {i: model.update_parameter(base, 'breedte', f'{widths[i]} mm') for i in d3.MODELS}
    expected, events = {}, []
    collection_start = 0
    mode = 'normal'

    def collect(phase, detail):
        nonlocal collection_start
        if phase == 'start':
            collection_start = perf_counter_ns()
        else:
            end = perf_counter_ns()
            events.append({'start_ns': collection_start, 'end_ns': end, **detail})

    with features.planned_hole_batches(args.cores) as execution:
        for i, document in documents.items():
            built = model.evaluate(document)
            if big:
                fixtures.plate_oracle(built, 150, width=widths[i])
            expected[i] = d3._mark(built)
            del built
        gc.callbacks.append(collect)
        print(json.dumps({'pid': os.getpid(), 'affinity': affinity, 'witnesses': expected, 'width_mm': widths,
                          'python_venv': sys.prefix, 'gc_thresholds': gc.get_threshold()}), flush=True)
        for command in map(str.strip, sys.stdin):
            if command == 'stop':
                break
            if command.startswith('gc:'):
                mode = command[3:]
                gc.enable()
                gc.unfreeze()
                if mode == 'freeze':
                    gc.collect()
                    gc.freeze()
                print(json.dumps({'gc_mode': mode, 'frozen_objects': gc.get_freeze_count()}), flush=True)
                continue
            case = int(command)
            before_builds = execution.native_builds
            events.clear()
            if mode == 'off':
                gc.disable()
            cpu_before = process_time_ns()
            start = perf_counter_ns()
            try:
                exact = model.evaluate(documents[case])
            finally:
                end = perf_counter_ns()
                cpu = process_time_ns() - cpu_before
                gc.enable()
            active_gc = [event for event in events if start <= event['start_ns'] <= end]
            hot_steps = sorted(((step.name, step.elapsed_ms) for step in exact.profile),
                               key=lambda step: step[1], reverse=True)[:5]
            mark = d3._mark(exact)
            d3._require(expected[case] == mark and execution.native_builds - before_builds == int(big),
                        'Allocator or GC arm changed the exact fixture')
            del exact
            print(json.dumps({'case': case, 'start_ns': start, 'end_ns': end, 'witness': mark, 'work_cpu_ns': cpu,
                              'gc_mode': mode, 'gc_events': active_gc, 'longest_steps': hot_steps}), flush=True)


def _ci(groups, metric):
    rng = Random(1729)
    center = metric([value for group in groups for value in group])
    reps = [metric([value for group in rng.choices(groups, k=len(groups)) for value in group]) for _ in range(5000)]
    return {'paired_p50': center, 'ci95': [percentile(reps, .025), percentile(reps, .975)]}


def _summary(rows, baseline, candidate, role, cores, setup, warm):
    percent, ms = [], []
    for row in rows:
        by_block_percent, by_block_ms = [], []
        for before, after in zip(row['arms'][baseline], row['arms'][candidate], strict=True):
            for case, a in before['model_ms'].items():
                b = after['model_ms'][case]
                by_block_percent.append(100 * (a - b) / a)
                by_block_ms.append(a - b)
        percent.append(by_block_percent)
        ms.append(by_block_ms)
    summaries = {}
    for arm in (baseline, candidate):
        actions = [item for row in rows for item in row['arms'][arm]]
        timings = [value for action in actions for value in action['model_ms'].values()]
        peak = max(max(row['lifetime_peak_commit_bytes'], row['action_peak_private_bytes']) for row in actions)
        idle = median(row['before_private_bytes'] for row in actions)
        summaries[arm] = {'full_builds': d3._times(timings), 'batch_elapsed': d3._times([
            row['exact_window_ms'] for row in actions]), 'prepared_private_mib': setup[arm] / d3.MIB,
            'idle_after_warm_mib': warm[arm] / d3.MIB, 'median_idle_before_offers_mib': idle / d3.MIB,
            'process_peak_mib': peak / d3.MIB, 'work_peak_above_idle_mib': max(0, peak - idle) / d3.MIB}
    base, trial = summaries[baseline], summaries[candidate]
    delta = trial['process_peak_mib'] - base['process_peak_mib']
    fixed = trial['median_idle_before_offers_mib'] - base['median_idle_before_offers_mib']
    result = {'independent_block_count': len(rows), 'variant_pairs': sum(map(len, percent)),
              'paired_gain_percent': _ci(percent, median), 'paired_gain_ms': _ci(ms, median), 'arms': summaries,
              'extra_peak_process_mib': delta, 'extra_warm_idle_process_mib': fixed,
              'extra_work_peak_above_warm_mib': delta - fixed,
              'normalized_peak_mib_per_active_slot': delta / (cores if role == 'worker' else 1)}
    result['evidence_3_percent'] = (len(rows) >= 12 and result['paired_gain_percent']['paired_p50'] >= 3
                                   and result['paired_gain_percent']['ci95'][0] > 0)
    return result


def _actors(args, root, role, family, cores, arms, stack):
    actors = {}
    for arm in arms:
        path = root / arm
        path.mkdir()
        actors[arm] = actor = d3._Actor(args, path, role, family, cores, arm)
        stack.callback(actor.close)
        if role == 'part':
            response, _ = actor.request('gc:normal')
            d3._require(response['gc_mode'] == 'normal', 'Could not set the normal GC arm')
    base = actors['ucrt']
    d3._require(all(item.startup['witnesses'] == base.startup['witnesses']
                    and item.native_brep_sha256 == base.native_brep_sha256 for item in actors.values()),
                'Actor baseline differs between allocators')
    return actors


def _cell(args, root, role, family, cores):
    rng = Random(391)
    with ExitStack() as stack:
        actors = _actors(args, root, role, family, cores, ARMS, stack)
        setup = {arm: actor.sensor.read()[1] for arm, actor in actors.items()}
        warm = setup.copy()
        if role == 'worker':
            for arm, actor in actors.items():
                for _ in range(2):
                    d3._measurement(actor, role, cores, d3.MODELS)
                warm[arm] = actor.sensor.read()[1]
        rows = []
        for block in range(args.blocks):
            if block == 0:
                variants = ORDER_D3
            else:
                source = list(d3.MODELS[0:4] if block % 2 else d3.MODELS[4:8])
                rng.shuffle(source)
                variants = tuple(source)
            if role == 'worker':
                variants = tuple(rng.sample(d3.MODELS, len(d3.MODELS)))
            start = ARMS if block % 2 == 0 else ARMS[::-1]
            order = start + start[::-1]
            offers = [(i,) for i in variants] if role == 'part' else [variants]
            actions = {arm: [] for arm in ARMS}
            for offer in offers:
                for arm in order:
                    actions[arm].append(d3._measurement(actors[arm], role, cores, offer))
            rows.append({'block': block, 'order': order, 'variants': variants, 'arms': actions})
            print(f'D4 {role} {family} {cores}: {block + 1}/{args.blocks}', flush=True)
        return {'independent_models': len(d3.MODELS), 'rows': rows,
                'receipts': {arm: actor.allocator for arm, actor in actors.items()},
                'comparison': {arm: _summary(rows, 'ucrt', arm, role, cores, setup, warm) for arm in ARMS[1:]}}


def _diagnose(args, base):
    # Each arm starts from a fresh process with D3's original build and offer order.
    result = {}
    for gc_mode in ('normal', 'freeze', 'off'):
        root = base / gc_mode
        root.mkdir()
        with ExitStack() as stack:
            actors = _actors(args, root, 'part', 'plate150', 8, D3_ARMS, stack)
            for actor in actors.values():
                reply, _ = actor.request('gc:' + gc_mode)
                d3._require(reply['gc_mode'] == gc_mode, 'GC condition differs')
            rows = {arm: [] for arm in D3_ARMS}
            for case in ORDER_D3:
                for arm in D3_ARMS + D3_ARMS[::-1]:
                    rows[arm].append(d3._measurement(actors[arm], 'part', 8, (case,)))
            result[gc_mode] = rows
            print(f'D4 uitschieterreplay {gc_mode}', flush=True)
    return {'order': ORDER_D3, 'arms': D3_ARMS, 'maxima_only_per_configuration': True, 'modes': result}


def run(args):
    cpus = physical_cpus(8)
    d3._require(len(cpus) == 8 and set_affinity(cpus) == 'process-mask', 'Use eight verified physical cores')
    args.part_child_module = __spec__.name
    cells, diagnosis = {}, None
    with TemporaryDirectory(prefix='opus-d4-') as name:
        base = Path(name)
        if args.role == 'diagnose':
            diagnosis = _diagnose(args, base)
        else:
            for cores in args.cores:
                for family in args.families:
                    root = base / f'{family}_{cores}'
                    root.mkdir()
                    cells[root.name] = _cell(args, root, args.role, family, cores)
    report = {'host': machine_info(), 'role': args.role, 'protocol': {'blocks': args.blocks, 'arms': ARMS,
              'pooling': 'pair each model and ABBA position, bootstrap whole paired blocks', 'cores': args.cores},
              'cells': cells, 'outlier_replay': diagnosis,
              'binary_sha256': {path.name: d3._hash(path) for path in (args.launcher, args.native) if path},
              'source_sha256': {str(p.relative_to(ROOT)): d3._hash(p) for p in (Path(__file__), Path(d3.__file__),
              *(Path(module.__file__) for module in (features, fixtures, model, query, references, geometry, occt_collections)))}}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


def main():
    parser = ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    parent = sub.add_parser('run')
    parent.add_argument('--role', choices=('part', 'worker', 'diagnose'), required=True)
    parent.add_argument('--launcher', type=Path)
    parent.add_argument('--native', type=Path)
    parent.add_argument('--cores', nargs='+', type=int, choices=(4, 8), default=(4, 8))
    parent.add_argument('--families', nargs='+', choices=d3.FAMILIES, default=d3.FAMILIES)
    parent.add_argument('--blocks', type=int, default=12)
    parent.add_argument('--output', type=Path, required=True)
    child = sub.add_parser('child')
    child.add_argument('--family', choices=d3.FAMILIES, required=True)
    child.add_argument('--cores', type=int, choices=(4, 8), required=True)
    args = parser.parse_args()
    if args.command == 'child':
        _child(args)
        return
    binary = args.native if args.role == 'worker' else args.launcher
    if not binary or not binary.is_file() or args.output.exists() or args.blocks < 1:
        parser.error('Choose the correct binary, positive blocks, and a new output file')
    if args.role == 'worker':
        args.native = binary.resolve()
    else:
        args.launcher = binary.resolve()
    run(args)


if __name__ == '__main__':
    main()
