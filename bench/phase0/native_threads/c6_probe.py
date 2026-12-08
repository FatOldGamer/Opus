"""Measure topology-aware placement, exact worker scaling and whole-chain cache gains."""

from argparse import ArgumentParser
from bisect import bisect_left, bisect_right
from contextlib import ExitStack
import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
from math import lcm, pi
from pathlib import Path
from random import Random
from statistics import mean, median
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter_ns
from unittest.mock import patch

from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
from OCP.BRepGProp import BRepGProp
from OCP.GProp import GProp_GProps

from phase1 import model
from phase1.cpu_topology import CacheTopology, CpuTarget, cache_topology, cpu_location, cpu_pool_sets, logical_cpus, physical_cpus
from phase1.planner import Planner
from phase1.planner_worker import PartJob, _part_worker
from .c3_probe import _check_startups, _checkpoint, _paired
from .c4_probe import C3_PATH
from .c5_probe import Pipeline
from .compare import _sha
from .publication_probe import (BASELINE_ARTIFACT, ROOT, WIDTHS, _baseline, _decode, _distribution, _environment, _read,
                                _require, _send, _worker)


CRITERIA = ROOT / "audit" / "criteria" / "ronde-a9-e7.json"
SCOPES = ("placement", "scaling", "cache")


def _synthetic(clusters, cores):
    groups = []
    for cluster in range(clusters):
        group = []
        for core in range(cores):
            base = 2 * (cluster * cores + core)
            group.append(tuple(CpuTarget(cpu // 64, cpu % 64, 1000 + cpu) for cpu in (base, base + 1)))
        groups.append(tuple(group))
    return CacheTopology(tuple(groups))


def _placement(criteria):
    outputs = []
    for clusters, cores in criteria["synthetic_cache_groups"]:
        topology = _synthetic(clusters, cores)
        physical = [siblings[0] for group in topology.groups for siblings in group]
        logical = [cpu for group in topology.groups for siblings in group for cpu in siblings]
        cluster_index = {cpu: i for i, group in enumerate(topology.groups) for siblings in group for cpu in siblings}
        physical_index = {cpu: siblings[0] for group in topology.groups for siblings in group for cpu in siblings}
        matrix = ((1, 1, False), (1, cores, False), (clusters, cores, False),
                  (max(1, len(physical) // (cores - 1)), cores - 1, False),
                  (1, min(len(physical), cores + 1), False), (clusters, cores * 2, True))
        receipts = []
        for slots, threads, smt in matrix:
            supply = logical if smt else physical
            fitted = cpu_pool_sets(slots, threads, cpus=reversed(supply), allow_smt=smt, topology=topology)
            remaining = set(supply)
            for pool in fitted:
                available = [sum(cluster_index[cpu] == i for cpu in remaining) for i in range(clusters)]
                _require(len(pool) == threads and len(set(pool)) == threads and set(pool) <= remaining,
                         "Synthetic placement oversubscribed, repeated or lost a CPU")
                _require(max(available) < threads or len({cluster_index[cpu] for cpu in pool}) == 1,
                         "A synthetic pool crossed a cache boundary although it fit")
                _require(smt or len({physical_index[cpu] for cpu in pool}) == threads,
                         "Synthetic placement unintentionally selected SMT siblings")
                remaining.difference_update(pool)
            with patch('phase1.cpu_topology.cache_topology', return_value=topology):
                planner = Planner(slots=slots, threads_per_job=threads,
                                  cpus=tuple(cpu for pool in fitted for cpu in pool), allow_smt=smt, budget=False)
            _require({frozenset(pool) for pool in planner._core_sets} == {frozenset(pool) for pool in fitted},
                     "The standard Planner constructor bypassed synthetic topology placement")
            receipts.append({"slots": slots, "threads": threads, "explicit_smt": smt,
                             "placed": [[list(cpu_location(c)) for c in pool] for pool in fitted]})
        for requested, supply, requested_smt in ((1, logical, False), (len(logical) + 1, logical, True),
                                                  (len(physical) + 1, physical, False)):
            try:
                cpu_pool_sets(1, requested, cpus=supply, allow_smt=requested_smt, topology=topology)
            except ValueError:
                continue
            raise RuntimeError("Synthetic placement accepted oversubscription")
        outputs.append({"cache_groups": clusters, "cores_per_group": cores, "smt_width": 2, "cases": receipts})
    return {"all_passed": True, "topologies": outputs}


def _document(width):
    return model.Document(f'C6 {width} mm', (('breedte', width), ('diepte', 24), ('hoogte', 10)),
                          model.rectangle(width, 24), ('A', 'B', 'C', 'D'),
                          (model.Feature('Extrusie', 'extrude', (('height', 'hoogte'),)),
                           model.Feature('Boring', 'hole', (('x', 10), ('y', 8), ('diameter', 4), ('depth', None)), 'face'),
                           model.Feature('Afronding', 'fillet', (('radius', 2),), 'rear_top')))


def _signature(row):
    return {"body_sha256": sha256(row["brep"]).hexdigest(), "measurement": row["measure"],
            "references": row["reference_ancestry"], "feature_ids": row["feature_ids"]}


def _check_geometry(native, path, python):
    rows = {}
    for slot, measurement in zip(WIDTHS, native["witnesses"], strict=True):
        produced = python[slot]
        expected = slot * (240 - 4 * (1 - pi / 4)) - 40 * pi
        _require(produced["measure"]["valid"] and produced["measure"]["solids"] == 1 and
                 abs(produced["measure"]["volume"] - expected) < 1e-6 and
                 abs(measurement["measurement"]["volume"] - expected) < 1e-6,
                 "The matched native/production part did not preserve the analytic volume")
        native_bytes = (path / f"{slot}.brep").read_bytes()
        byte_equal = native_bytes == produced["brep"]
        if not byte_equal:
            intersection = BRepAlgoAPI_Common(_decode(native_bytes), _decode(produced["brep"]))
            _require(intersection.IsDone() and not intersection.Shape().IsNull(), "Could not compare the two exact B-reps")
            properties = GProp_GProps()
            BRepGProp.VolumeProperties_s(intersection.Shape(), properties)
            _require(abs(properties.Mass() - expected) < 1e-6,
                     "The production and C++ model do not have the same occupied volume")
        rows[slot] = {"byte_equal_across_routes": byte_equal, "volume_mm3": expected,
                      "native_sha256": sha256(native_bytes).hexdigest(), "production_sha256": _signature(produced)["body_sha256"]}
    return rows


class Cycles:
    """Query actual child process cycles, without counting the Python coordinator."""

    def __init__(self, stack, ready):
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.OpenProcess.argtypes = wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
        api.OpenProcess.restype = wintypes.HANDLE
        api.CloseHandle.argtypes, api.CloseHandle.restype = (wintypes.HANDLE,), wintypes.BOOL
        self.query = api.QueryProcessCycleTime
        self.query.argtypes, self.query.restype = (wintypes.HANDLE, ctypes.POINTER(ctypes.c_uint64)), wintypes.BOOL
        self.handles = []
        for row in ready:
            handle = api.OpenProcess(0x1000, False, row['pid'])
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            stack.callback(api.CloseHandle, handle)
            self.handles.append(handle)

    def count(self):
        counts = []
        for handle in self.handles:
            value = ctypes.c_uint64()
            if not self.query(handle, ctypes.byref(value)):
                raise ctypes.WinError(ctypes.get_last_error())
            counts.append(value.value)
        return counts


def _widths(points, canary):
    available = logical_cpus()
    topology = cache_topology()
    physical = len(physical_cpus())
    primary = [choices[0] for group in topology.groups for core in group
               if (choices := [cpu for cpu in core if cpu_location(cpu) != canary])]
    all_primary = [core[0] for group in topology.groups for core in group]
    plans = {}
    for width in points:
        unshared = [cpu for cpu in available if cpu_location(cpu) != canary]
        use = unshared if len(unshared) >= width else available
        eligible = use if width > physical else primary if len(primary) >= width else all_primary
        cpus, = cpu_pool_sets(1, width, cpus=eligible,
                              allow_smt=width > physical, topology=topology)
        plans[width] = cpus
    return plans


def _native_batch(actor, ready, order, cpus):
    _send(actor, " ".join(map(str, order)))
    row = _read(actor)
    lanes = row["lanes"]
    _require(row["verified_bodies"] == len(order) and all(lane["jobs"] > 0 and lane["cycles"] > 0 and
             row["start"] <= lane["start"] < lane["end"] <= row["end"] for lane in lanes), "Native lanes lost actual work")
    if cpus:
        _require(row["placed"] and [(lane["group"], lane["logical"]) for lane in lanes] == list(map(cpu_location, cpus)),
                 "Native scaling changed its planned group affinity")
    return {"wall_ms": (row["end"] - row["start"]) * 1000 / ready["qpc_frequency"],
            "cycles_per_model": sum(lane["cycles"] for lane in lanes) / len(order), "receipt": row}


def _production_batch(planner, sensor, expected, jobs, order):
    first = sensor.count()
    started = perf_counter_ns()
    rows = planner.map_jobs(jobs[slot] for slot in order)
    elapsed = (perf_counter_ns() - started) / 1e6
    last = sensor.count()
    _require(all(_signature(row) == expected[slot] for slot, row in zip(order, rows, strict=True)),
             "Production worker scaling changed the B-rep, references or dimensions")
    used = sorted({row['worker_slot'] for row in rows})
    _require(len(used) == len(planner.workers), 'A requested production worker completed no exact model')
    return {"wall_ms": elapsed, "cycles_per_model": sum(end - start for start, end in zip(first, last, strict=True)) / len(order),
            "verified_bodies": len(rows), "active_worker_slots": used}


def _scaling(exe, dlls, points, criteria, blocks, seed, canary, unplaced_proof):
    case = {slot: PartJob(_document(slot), include_brep=True) for slot in WIDTHS}
    run_inline = _part_worker(1)
    serial = {slot: run_inline(job, perf_counter_ns) for slot, job in case.items()}
    expected = {slot: _signature(data) for slot, data in serial.items()}
    previous = json.loads(BASELINE_ARTIFACT.read_text(encoding='utf-8'))
    native_ready = {}
    production_ready = {}
    jobs = lcm(*points, len(WIDTHS))
    widths = _widths(points, canary)
    arms = [*(str(width) for width in points), "aa_one"]
    sessions = {}
    proof_native = proof_production = None
    with TemporaryDirectory(prefix='opus-c6-') as name, ExitStack() as stack:
        directory = Path(name)
        for width, cpus in widths.items():
            folder = directory / str(width)
            arguments = ["--c6-native", str(folder), str(jobs), str(width),
                         *(f'{group}:{index}' for group, index in map(cpu_location, cpus))]
            actor = stack.enter_context(_worker(exe, arguments, _environment(dlls, 'threads')))
            ready = _read(actor)
            _require(ready['allocator']['name'] == 'ucrt', 'Native scaling changed allocator')
            _baseline(ready, folder, ready['windows_affinity_mask'], previous)
            native_ready[width] = ready
            sessions[width] = actor
        _check_startups(list(native_ready.values()), dlls, previous['occt_dll_sha256'])
        cross_route = _check_geometry(native_ready[1], directory / '1', serial)
        if unplaced_proof:
            count = max(criteria['byte_parity_workers'])
            folder = directory / 'oversubscribed-parity'
            arguments = ["--c6-native", str(folder), str(count), str(count)]
            with _worker(exe, arguments, _environment(dlls, 'threads')) as actor:
                ready = _read(actor)
                _baseline(ready, folder, ready['windows_affinity_mask'], previous)
                sample = _native_batch(actor, ready, list(WIDTHS) * (count // len(WIDTHS)), ())
                _require(not sample['receipt']['placed'] and len(sample['receipt']['lanes']) == count,
                         'The native 64-worker proof did not run actual unplaced work')
                proof_native = sample['receipt']

        def capture(path, action):
            data = []
            random = Random(seed)
            for block in range(blocks + 1):
                order = list(WIDTHS) * (jobs // len(WIDTHS))
                random.shuffle(order)
                sequence = random.sample(arms, len(arms))
                began = perf_counter_ns()
                records = {}
                for arm in sequence:
                    start = perf_counter_ns()
                    records[arm] = {**action(1 if arm == 'aa_one' else int(arm), order), 'offer_start_ns': start,
                                    'offer_end_ns': perf_counter_ns()}
                if block:
                    data.append({'block': block, 'block_start_ns': began, 'block_end_ns': perf_counter_ns(),
                                 'sequence': sequence, 'slots': order, 'arms': records})
                    if block == 1 or block % 5 == 0:
                        print(f'C6 {path}: {block}/{blocks}', flush=True)
            return data

        native_data = capture('native', lambda width, order: _native_batch(sessions[width], native_ready[width], order, widths[width]))
    with ExitStack() as stack:
        planners = {}
        for width, cpus in widths.items():
            planner = stack.enter_context(Planner(slots=width, threads_per_job=1, cpus=cpus,
                                                  allow_smt=width > len(physical_cpus()), budget=False))
            _require(len(planner.workers) == width and {cpu_location(row['assigned_cpus'][0]) for row in planner.workers}
                     == set(map(cpu_location, cpus)), 'Production pool width or affinity differs from the native arm')
            _require(planner.allocator.profile == 'zuinig', 'Production scaling did not use the standard UCRT profile')
            planners[width] = planner, Cycles(stack, planner.workers)
            production_ready[width] = planner.workers
        data = capture('production', lambda width, order: _production_batch(*planners[width], expected, case, order))
    if unplaced_proof:
        count = max(criteria['byte_parity_workers'])
        gate = Barrier(count)

        def task(slot):
            gate.wait(timeout=60)
            return _signature(_part_worker(1)(case[slot], perf_counter_ns))

        order = list(WIDTHS) * (count // len(WIDTHS))
        with ThreadPoolExecutor(count) as threads:
            receipt = list(threads.map(task, order))
        _require(all(value == expected[slot] for slot, value in zip(order, receipt, strict=True)),
                 "Unplaced production feature threads changed serialized geometry or references")
        proof_production = {'active_workers': count, 'verified_bodies': len(receipt), 'unplaced_in_one_python_process': True}
    return {"jobs_per_batch": jobs, "points": points, "production_byte_baseline": expected, "cross_route_geometry": cross_route,
            "assigned_cpu_by_point": {width: list(map(cpu_location, cpus)) for width, cpus in widths.items()},
            "sharing_canary_points": [width for width, cpus in widths.items() if canary in tuple(map(cpu_location, cpus))],
            "placed_native": {"startup": native_ready, "blocks": native_data},
            "placed_production": {"startup": production_ready, "blocks": data, "exclusive_qualification_pool_no_shared_admission": True},
            "oversubscribed_parity": {"native": proof_native, "production_feature_path": proof_production}}


def _cache(exe, dlls, cores, fixture, blocks, rates, seed):
    old = json.loads(C3_PATH.read_text(encoding='utf-8'))
    ratios = tuple(round(rate * 100) for rate in rates)
    _require(all(blocks * ratio % 100 == 0 for ratio in ratios), 'Use blocks that realize each whole-chain ratio exactly')
    training = ('train_miss', 'train_hit')
    arms = (*training, 'aa_miss', '0', *map(str, ratios))
    random = Random(seed)
    assignments = {str(ratio): set(random.sample(range(1, blocks + 1), blocks * ratio // 100)) for ratio in ratios}
    with ExitStack() as stack:
        known = old['publication'][fixture]
        pipeline = Pipeline(stack, exe, dlls, cores, fixture, known, old['occt_dll_sha256'], _sha(exe), cache=True)
        slots = list(WIDTHS)
        for shift in range(len(slots)):
            pipeline.run(slots[shift:] + slots[:shift], hits=set())
        data = []
        for block in range(1, blocks + 1):
            order = random.sample(slots, len(slots))
            sequence = random.sample(arms, len(arms))
            start = perf_counter_ns()
            rows = {}
            for arm in sequence:
                hit = arm == 'train_hit' or block in assignments.get(arm, ())
                offer = perf_counter_ns()
                result = pipeline.run(order, hits=set(slots) if hit else set())
                rows[arm] = {**result, 'whole_chain_hit': hit, 'offer_start_ns': offer, 'offer_end_ns': perf_counter_ns()}
            data.append({'block': block, 'block_start_ns': start, 'block_end_ns': perf_counter_ns(),
                         'sequence': sequence, 'arms': rows})
            if block == 1 or block % 5 == 0:
                print(f'C6 {fixture} whole-chain cache: {block}/{blocks}', flush=True)
        return {'fixture': fixture, 'blocks': data, 'assignment_hit_blocks': {k: sorted(v) for k, v in assignments.items()},
                'engine_namespaces': pipeline.identities}


def _interval(values):
    sample = sorted(values)
    return [sample[125], sample[4874]]


def _scaling_summary(rows, specification):
    if not rows:
        return None
    curves = {}
    points = sorted(int(arm) for arm in rows[0]['arms'] if arm != 'aa_one')
    data = {point: [row['arms'][str(point)]['wall_ms'] for row in rows] for point in points}
    measurements = {point: median(values) for point, values in data.items()}
    random = Random(specification['protocol']['seed'])
    draws = [random.choices(range(len(rows)), k=len(rows)) for _ in range(specification['protocol']['bootstrap_repetitions'])]
    base = [median(data[1][i] for i in indexes) for indexes in draws]
    previous = 1
    last = [1.0] * len(draws)
    for point in points:
        walls = data[point]
        speed = measurements[1] / measurements[point]
        boot = [reference / median(walls[i] for i in indexes) for reference, indexes in zip(base, draws, strict=True)]
        cycle_series = [row['arms'][str(point)]['cycles_per_model'] for row in rows]
        item = {'wall_ms': _distribution(walls), 'cycles_per_model': _distribution(cycle_series),
                'speedup': speed, 'speedup_ci95': _interval(boot), 'efficiency_percent': 100 * speed / point,
                'efficiency_ci95_percent': _interval([100 * value / point for value in boot])}
        if point != 1:
            item['marginal_percent'] = 100 * (speed - measurements[1] / measurements[previous]) / (point - previous)
            item['marginal_ci95_percent'] = _interval([100 * (after - before) / (point - previous)
                                                      for before, after in zip(last, boot, strict=True)])
        curves[point] = item
        previous, last = point, boot
    minimum = specification['c6']['min_rendement_percent']
    first = next((point for point, item in curves.items() if item.get('marginal_percent', minimum) < minimum), None)
    overall = next((point for point, item in curves.items() if item['efficiency_percent'] < minimum), None)
    control = [row['arms']['aa_one']['wall_ms'] for row in rows]
    return {'points': curves, 'first_marginal_point_below_threshold': first,
            'first_overall_point_below_threshold': overall,
            'rental_indicated': first is not None and first < max(specification['c6']['local_worker_counts']),
            'aa_one_against_one': _paired(data[1], control)}


def _cache_summary(rows, specification):
    if not rows:
        return None
    random = Random(specification['protocol']['seed'])
    rates = specification['c6']['cache_hit_rates']
    strata = {}
    for index, row in enumerate(rows):
        assignment = tuple(row['arms'][str(round(100 * rate))]['whole_chain_hit'] for rate in rates)
        strata.setdefault(assignment, []).append(index)
    # Keep each deliberately fixed hit population intact while resampling paired blocks.
    draws = [[index for stratum in strata.values() for index in random.choices(stratum, k=len(stratum))]
             for _ in range(specification['protocol']['bootstrap_repetitions'])]
    scores = {}
    for field in ('offer_to_consumer_start_ms', 'offer_to_consumer_finish_ms'):
        observed = {arm: [row['arms'][arm][field] for row in rows] for arm in rows[0]['arms']}
        averages = {arm: mean(values) for arm, values in observed.items()}
        means = [{arm: mean(values[i] for i in indexes) for arm, values in observed.items()} for indexes in draws]

        outcomes = {}
        for probability in rates:
            arm = str(round(100 * probability))
            hits = sum(row['arms'][arm]['whole_chain_hit'] for row in rows)
            expected_fraction = hits / len(rows)

            def prediction(values):
                predicted = expected_fraction * 100 * (1 - values['train_hit'] / values['train_miss'])
                measured = 100 * (1 - values[arm] / values['0'])
                return predicted, measured, measured - predicted

            predicted, gain, error = prediction(averages)
            simulations = [prediction(values) for values in means]
            limit = specification['c6']['max_cache_model_error_percentage_points']
            error_ci = _interval([output[2] for output in simulations])
            outcomes[arm] = {'observed_full_hit_evaluations': hits, 'observed_full_hit_fraction': expected_fraction,
                             'predicted_gain_percent': predicted, 'measured_gain_percent': gain, 'error_percentage_points': error,
                             'measured_gain_ci95_percent': _interval([output[1] for output in simulations]),
                             'error_ci95_percentage_points': error_ci, 'point_within_limit': abs(error) <= limit,
                             'interval_within_limit': max(map(abs, error_ci)) <= limit}
        scores[field] = {'arm_means_ms': averages, 'wall_ms': {arm: _distribution(values) for arm, values in observed.items()},
                         'model': outcomes, 'aa_cold': _paired(observed['0'], observed['aa_miss'])}
    return scores


def postprocess(report, late_events, limit_ns):
    """Summarize full and canary-clean cohorts with absolute and relative rules."""
    specification = report['specification']
    wakes = sorted((due, actual) for due, actual in late_events if due < actual)
    due_times = [due for due, _ in wakes]
    actual_times = [actual for _, actual in wakes]
    _require(actual_times == sorted(actual_times), 'Host canary clock order changed')

    def overlaps(start, end):
        return wakes[bisect_left(actual_times, start):bisect_right(due_times, end)]

    scopes = [(report[name][path], _scaling_summary) for name, path in
              (('scaling', 'placed_native'), ('scaling', 'placed_production')) if name in report]
    if 'cache' in report:
        scopes.append((report['cache'], _cache_summary))
    for section, summarize in scopes:
        rows = section['blocks']
        absolute, relative = [], []
        for row in rows:
            start, end = row['block_start_ns'], row['block_end_ns']
            windows = overlaps(start, end)
            if any(actual - due > limit_ns for due, actual in windows):
                absolute.append(row['block'])
            stop, total, peak = start, 0, 0
            for due, actual in windows:
                left, right = max(start, due, stop), min(end, actual)
                if left < right:
                    total += right - left
                    stop = right
            for arm in row['arms'].values():
                a, b = arm['offer_start_ns'], arm['offer_end_ns']
                delay = max((actual - due for due, actual in overlaps(a, b)), default=0)
                peak = max(peak, delay / (b - a))
            fraction = total / (end - start)
            row['canary_relative'] = {'maximum_offer_delay_fraction': peak, 'late_time_fraction_of_block': fraction}
            if fraction > specification['protocol']['canary_relative_block'] or peak > specification['protocol']['canary_relative_offer']:
                relative.append(row['block'])
        for label, rejected in (('all', ()), ('without_absolute_late', absolute), ('without_relative_late', relative)):
            accepted = [row for row in rows if row['block'] not in rejected]
            section[label] = {'included_blocks': len(accepted), 'excluded_blocks': rejected,
                              'summary': summarize(accepted, specification)}
    return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('executable', type=Path)
    parser.add_argument('--dll-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--blocks', type=int, default=20)
    parser.add_argument('--points', type=int, nargs='+')
    parser.add_argument('--only', choices=SCOPES, action='append')
    parser.add_argument('--cache-fixture', choices=('plate150', 'compound'), default='compound')
    parser.add_argument('--canary-logical', type=int, default=15)
    parser.add_argument('--skip-unplaced-parity', action='store_true')
    parser.add_argument('--checkpoint', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    exe, dlls = args.executable.absolute(), args.dll_dir.absolute()
    if args.blocks < 1 or not exe.is_file() or not dlls.is_dir() or args.output.exists() or (args.checkpoint and args.checkpoint.exists()):
        parser.error('Choose the native scaling executable, DLLs and new output paths')
    specification = json.loads(CRITERIA.read_text(encoding='utf-8'))
    criteria = specification['c6']
    points = sorted(set(args.points or criteria['local_worker_counts']))
    if points[0] != 1:
        parser.error('Provide the one-worker baseline in the worker counts')
    seed = specification['protocol']['seed']
    chosen = args.only or SCOPES
    report = {'specification': specification, 'criteria_sha256': _sha(CRITERIA), 'native_sha256': _sha(exe),
              'blocks': args.blocks, 'detected_topology': cache_topology().groups}
    if 'placement' in chosen:
        report['placement'] = _placement(criteria)
        _checkpoint(args.checkpoint, report)
    if 'scaling' in chosen:
        report['scaling'] = _scaling(exe, dlls, points, criteria, args.blocks, seed,
                                     (0, args.canary_logical), not args.skip_unplaced_parity)
        _checkpoint(args.checkpoint, report)
    if 'cache' in chosen:
        # Replay the same eight physically separate C5 pipeline lanes.
        cores = [cpu.logical_index for cpu in physical_cpus(len(WIDTHS))]
        _require(len(cores) == len(WIDTHS) and args.canary_logical not in cores, 'No separate C5 pipeline on this host')
        report['cache'] = _cache(exe, dlls, cores, args.cache_fixture, args.blocks, criteria['cache_hit_rates'], seed)
        _checkpoint(args.checkpoint, report)
    postprocess(report, (), specification['protocol']['canary_late_above_ns'])
    with args.output.open('x', encoding='utf-8') as file:
        json.dump(report, file, indent=2, allow_nan=False)
        file.write('\n')


if __name__ == '__main__':
    main()
