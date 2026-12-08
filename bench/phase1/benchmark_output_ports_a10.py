"""Verify the ordinary exclusion gate and reproduce the new canary rule."""

from argparse import ArgumentParser
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import nullcontext
import ctypes
from ctypes import wintypes
import json
from multiprocessing import get_context
from pathlib import Path
from random import Random
from statistics import mean
from threading import Thread
from time import perf_counter_ns, sleep

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import model
from .benchmark_output_ports_a7 import _check_exact, _comparisons
from .benchmark_output_ports_a8 import _interval
from .cpu_topology import physical_cpus
from .gate_policy import output_gate_mode
from .output_port_canary_a10 import CRITERIA, Canary, retrospective
from .output_port_reconvergence_a10 import MODELS, SPECIES, SUFFIX, executable_fixtures, prepare, verify_exclusions
from .planner_worker import _configure
from .verify import require


_REPLICAS = {'E': 'eager', 'F': 'fixed', 'K': 'kind'}
_ORDERS = ('EFK', 'FKE', 'KEF')
_COST_BLOCKS = 20
_CANARY_PAIRS = 10
_AFFINITY = None


def _init_worker(assigned):
    global _AFFINITY
    _AFFINITY = _configure(1, (assigned.get(),))


def _order(index):
    order = _ORDERS[index % len(_ORDERS)]
    left, right = ('0', '1') if index % 2 == 0 else ('1', '0')
    return tuple([arm + left for arm in order] + [arm + right for arm in reversed(order)])


def _block(index, case, previous):
    order = _order(index)
    candidates = {}
    arms = {}
    for replica in order:
        arm = _REPLICAS[replica[0]]
        with nullcontext() if arm == 'kind' else output_gate_mode(arm):
            started = perf_counter_ns()
            candidate = model.evaluate(case.expected.document, previous=previous[replica])
            ended = perf_counter_ns()
        arms[replica] = {'start_ns': started, 'end_ns': ended, 'wall_ms': (ended - started) / 1e6}
        candidates[replica] = candidate
    for replica, candidate in candidates.items():
        expected = case.expected
        _check_exact(expected.document, expected.measure, case.final_witness, candidate)
        prior = previous[replica]
        events = _comparisons(candidate)
        reused = case.join_id is not None and all(candidate.features[name].stage is prior.features[name].stage
                                                  for name in (case.join_id, SUFFIX))
        arms[replica].update(comparisons=events, missed_cutoff=bool(case.join_id and not reused),
                             false_equal=sum(event['decision'] == 'equal' and event['feature'] not in case.eligible_equal
                                             for event in events))
    return {'index': index, 'order': order, 'block_start_ns': arms[order[0]]['start_ns'],
            'block_end_ns': arms[order[-1]]['end_ns'], 'arms': arms}


def _cohort(family, species, blocks):
    with executable_fixtures():
        case = prepare(family, species, True)
        previous = {replica: model.evaluate(case.before) for replica in _order(0)}
        _block(-1, case, previous)
        timed = [_block(index, case, previous) for index in range(blocks)]
        control = prepare(family, species, False)
        reject = _block(0, control, {replica: model.evaluate(control.before) for replica in _order(0)})
    return {'model': family, 'species': species, 'affinity': _AFFINITY, 'blocks': timed, 'negative_control': reject}


def _spin(cpu, length, observation):
    # This competitor shares only the sampler CPU, and runs for the fixed
    # disturbance window. The application benchmark has already completed.
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentThread.restype = wintypes.HANDLE
    kernel.SetThreadAffinityMask.argtypes = (wintypes.HANDLE, ctypes.c_size_t)
    kernel.SetThreadAffinityMask.restype = ctypes.c_size_t
    kernel.GetThreadPriority.argtypes = (wintypes.HANDLE,)
    kernel.GetThreadPriority.restype = ctypes.c_int
    kernel.SetThreadPriority.argtypes = (wintypes.HANDLE, ctypes.c_int)
    kernel.SetThreadPriority.restype = wintypes.BOOL
    handle = kernel.GetCurrentThread()
    mask = kernel.SetThreadAffinityMask(handle, 1 << cpu)
    if not mask:
        raise ctypes.WinError(ctypes.get_last_error())
    priority = kernel.GetThreadPriority(handle)
    try:
        if not kernel.SetThreadPriority(handle, 15):
            raise ctypes.WinError(ctypes.get_last_error())
        anchor = perf_counter_ns()
        while perf_counter_ns() < anchor + length:
            pass
        observation.update(start_ns=anchor, end_ns=perf_counter_ns(), logical_cpu=cpu, thread_priority=15)
    finally:
        kernel.SetThreadPriority(handle, priority)
        kernel.SetThreadAffinityMask(handle, mask)


def _disturbance_controls(cpu, duration_ns, pairs):
    rows = []
    for index in range(pairs):
        order = (False, True) if index % 2 == 0 else (True, False)
        for disturbed in order:
            observation = {}
            start = perf_counter_ns()
            sleep(.06)
            if disturbed:
                interference = Thread(target=_spin, args=(cpu, duration_ns, observation), daemon=True)
                interference.start()
                interference.join()
                require('start_ns' in observation, 'Could not schedule the bounded canary competitor')
            else:
                sleep(duration_ns / 1e9)
            sleep(.10)
            rows.append({'pair': index, 'injected': disturbed, 'disturbance': observation or None,
                         'block_start_ns': start, 'block_end_ns': perf_counter_ns()})
    return rows


def run(config, slots, canary_cpu, smoke):
    proofs = verify_exclusions()
    cpus = [cpu for cpu in physical_cpus() if cpu.group != 0 or cpu.logical_index != canary_cpu][:slots]
    require(len(cpus) == slots, 'Available physical cores do not meet the requested test plan')
    assigned = get_context('spawn').Queue()
    result = {}
    try:
        for cpu in cpus:
            assigned.put(cpu)
        with ProcessPoolExecutor(max_workers=slots, mp_context=get_context('spawn'),
                                 initializer=_init_worker, initargs=(assigned,)) as pool:
            cases = {pool.submit(_cohort, family, species, 1 if smoke else _COST_BLOCKS): f'{family}/{species}'
                     for family in MODELS if not smoke or family == 'small' for species in SPECIES}
            for case in as_completed(cases):
                result[cases[case]] = case.result()
                print(f'A10 {len(result)}/{len(cases)} {cases[case]}', flush=True)
    finally:
        assigned.close()
        assigned.join_thread()
    duration = int(config['a10']['injected_disturbance_ms'] * 1e6)
    controls = _disturbance_controls(canary_cpu, duration, 1 if smoke else _CANARY_PAIRS)
    archive = None if smoke else retrospective(config['protocol'])
    return {'schema': 'output-ports-a10', 'criteria': config, 'host': machine_info(), 'kernel': kernel_identity(),
            'smoke': smoke, 'physical_cpus': cpus, 'registered_exclusions': proofs,
            'cohorts': dict(sorted(result.items())), 'canary_controls': controls, 'retrospective': archive}


def _paired(values, protocol):
    if len(values) < 10:
        return None
    random = Random(protocol['seed'])
    bootstrap = [mean(random.choices(values, k=len(values))) for _ in range(protocol['bootstrap_repetitions'])]
    return {'mean': mean(values), 'ci95_mean': _interval(bootstrap, protocol['confidence_level'])}


def _arm_values(block, symbol, metric):
    return [block['arms'][symbol + suffix][metric] for suffix in ('0', '1')]


def _summary(rows, protocol):
    result = {}
    fixed = [mean(_arm_values(row, 'F', 'wall_ms')) for row in rows]
    for symbol, mode in _REPLICAS.items():
        wall = [mean(_arm_values(row, symbol, 'wall_ms')) for row in rows]
        aa = [second - first for row in rows for first, second in [_arm_values(row, symbol, 'wall_ms')]]
        misses = [_arm_values(row, symbol, 'missed_cutoff') for row in rows]
        penalties = [elapsed - baseline for elapsed, baseline, miss in zip(wall, fixed, misses, strict=True) if all(miss)]
        result[mode] = {'opportunities': 2 * len(rows), 'missed_cutoffs': sum(map(sum, misses)),
                        'false_equal': sum(sum(_arm_values(row, symbol, 'false_equal')) for row in rows),
                        'expected_wall_ms': _paired(wall, protocol),
                        'same_arm_aa_delta_ms': _paired(aa, protocol),
                        'paired_delta_versus_fixed_ms': _paired([elapsed - baseline for elapsed, baseline
                                                                 in zip(wall, fixed, strict=True)], protocol),
                        'missed_cutoff_delta_versus_fixed_ms': _paired(penalties, protocol)}
    return result


def postprocess(report, wakes, threshold):
    protocol = report['criteria']['protocol']
    criteria = report['criteria']['a10']
    require(protocol['canary_late_above_ns'] == threshold, 'Canary threshold differs from frozen criteria')
    canary = Canary(wakes, protocol)
    for case in report['cohorts'].values():
        case['negative_control']['canary'] = canary.classify(case['negative_control']['block_start_ns'],
                                                              case['negative_control']['block_end_ns'])
        for row in case['blocks']:
            row['canary'] = canary.classify(row['block_start_ns'], row['block_end_ns'])
        case['all'] = _summary(case['blocks'], protocol)
        case['retained'] = _summary([row for row in case['blocks'] if not row['canary']['flagged']], protocol)
    for row in report['canary_controls']:
        start, end = row['block_start_ns'], row['block_end_ns']
        row['canary'] = canary.classify(start, end)
        target = row['disturbance']
        if target:
            overlap = canary.classify(target['start_ns'], target['end_ns'])
            row['disturbance']['overlapping_canary_late_ns'] = overlap['late_ns']
    positive = [row for row in report['canary_controls'] if row['injected']]
    negative = [row for row in report['canary_controls'] if not row['injected']]
    flagged = sum(row['canary']['flagged'] and row['disturbance']['overlapping_canary_late_ns'] > 0 for row in positive)
    false_equal = sum(sum(arm['false_equal'] for arm in case['all'].values()) +
                      sum(arm['false_equal'] for arm in case['negative_control']['arms'].values())
                      for case in report['cohorts'].values())
    unpriced = sum(arm['missed_cutoffs'] for case in report['cohorts'].values() for arm in case['all'].values()
                   if arm['missed_cutoff_delta_versus_fixed_ms'] is None)
    replay = report['retrospective']
    complete_scope = len(report['cohorts']) == len(MODELS) * len(SPECIES)
    report['acceptance'] = {
        'accepted': (not report['smoke'] and complete_scope and len(SPECIES) >= criteria['min_new_oracle_feature_types']
                     and false_equal <= criteria['max_false_equal'] and unpriced <= criteria['max_unpriced_missed_cutoffs']
                     and flagged / len(positive) >= criteria['required_injected_flag_fraction']
                     and replay['a9_retention'] >= criteria['min_a9_block_retention']),
        'ordinary_default': 'kind', 'oracle_species': list(SPECIES), 'false_equal': false_equal, 'unpriced_missed_cutoffs': unpriced,
        'injected_positives': len(positive), 'flagged_injected_positives': flagged,
        'idle_controls': len(negative), 'flagged_idle_controls': sum(row['canary']['flagged'] for row in negative)}
    return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--slots', type=int, default=4)
    parser.add_argument('--canary-cpu', type=int, default=15)
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--historical-only', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(CRITERIA.read_bytes())
    report = retrospective(config['protocol']) if args.historical_only else run(config, args.slots, args.canary_cpu, args.smoke)
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(report, stream, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
