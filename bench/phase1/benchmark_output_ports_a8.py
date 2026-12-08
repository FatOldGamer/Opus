"""Measure Opus's default chain policy against both eager and fixed comparison."""

from argparse import ArgumentParser
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import nullcontext
from hashlib import sha256
import json
from multiprocessing import get_context
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import model, references
from .benchmark_output_ports_a6 import CHANGED, Spec, TRIGGER, _prepare, _recomputed
from .benchmark_output_ports_a7 import _check_exact, _comparisons, _states, _stream_endpoints
from .cpu_topology import physical_cpus
from .gate_policy import GateRun, output_gate_mode
from .output_port_oracle import witness
from .output_port_reconvergence_a8 import run_reconvergence
from .planner_worker import _configure
from .verify import require


_CRITERIA = Path(__file__).resolve().parents[1] / 'audit' / 'criteria' / 'ronde-a8-e6.json'
_ARM_MODES = {'E': 'eager', 'C': 'default_chain', 'F': 'fixed'}
_MIRRORS = ('ECF', 'CFE', 'FEC')
_STATES_PER_BLOCK = 4
_MIN_STAT_BLOCKS = 10
_AFFINITY = None


def _init_worker(assigned):
    global _AFFINITY
    _AFFINITY = _configure(1, (assigned.get(),))


def _schedule(index):
    modes = _MIRRORS[index % len(_MIRRORS)]
    first, last = ('0', '1') if index % 2 == 0 else ('1', '0')
    return tuple([mode + first for mode in modes] + [mode + last for mode in reversed(modes)])


def _context(replica):
    mode = _ARM_MODES[replica[0]]
    return nullcontext() if mode == 'default_chain' else output_gate_mode(mode)


def _measure(doc, previous):
    started = perf_counter_ns()
    result = model.evaluate(doc, previous=previous)
    finished = perf_counter_ns()
    return result, [started, finished]


def _elapsed(arm):
    return sum(finish - start for start, finish in arm['offers_ns'])


def _relative(value, base):
    return 100 * (value / base - 1)


def _row_values(block):
    e0, e1, c0, c1, f0, f1 = (_elapsed(block['arms'][mode]) for mode in ('E0', 'E1', 'C0', 'C1', 'F0', 'F1'))
    return _relative(e1, e0), _relative(c0 + c1, e0 + e1), _relative(c0 + c1, f0 + f1)


def _interval(values, confidence):
    values = sorted(values)
    tail = (1 - confidence) / 2
    return [values[int(len(values) * tail)], values[len(values) - 1 - int(len(values) * tail)]]


def _bootstrap(rows, protocol, *, aa_only=False):
    if len(rows) < _MIN_STAT_BLOCKS:
        return None
    samples = [_row_values(block) for block in rows]
    random = Random(protocol['seed'])
    draws = [random.choices(samples, k=len(samples)) for _ in range(protocol['bootstrap_repetitions'])]
    ci = protocol['confidence_level']
    if aa_only:
        return _interval([median(row[0] for row in take) for take in draws], ci)
    a_a = [median(row[0] for row in take) for take in draws]
    versus_eager = [median(row[1] for row in take) for take in draws]
    versus_fixed = [median(row[2] for row in take) for take in draws]
    values = [median(row[i] for row in samples) for i in range(3)]
    bounds = [_interval(items, ci) for items in (a_a, versus_eager, versus_fixed,
                                                list(map(max, versus_eager, versus_fixed)))]
    return {name: {'median': point, 'ci95': interval} for name, point, interval in
            zip(('a_a_percent', 'chain_versus_eager_percent', 'chain_versus_fixed_percent', 'chain_versus_best_percent'),
                (*values, max(values[1:])), bounds, strict=True)}


def _aa_in_band(interval, criteria):
    return interval is not None and max(map(abs, interval)) <= criteria['aa_ci95_max_abs_percent']


def _assemble_block(index, order, arms):
    return {'index': index, 'order': order, 'arms': arms,
            'start_ns': arms[order[0]]['offers_ns'][0][0], 'end_ns': arms[order[-1]]['offers_ns'][-1][-1]}


def _extension_state(rows, protocol, criteria):
    interval = _bootstrap(rows, protocol, aa_only=True)
    return {'initial_a_a_ci95_percent': interval,
            'extend_to_40': not _aa_in_band(interval, criteria)}


def _stream_block(index, plan, primaries, endpoints, downstream):
    order = _schedule(index)
    replies = {}
    arms = {}
    for replica in order:
        snapshots = []
        prior = primaries[replica]
        with _context(replica):
            for state, equal in plan:
                updated, clocks = _measure(endpoints[state][0], prior)
                snapshots.append((state, equal, prior, updated, clocks))
                prior = updated
        primaries[replica] = prior
        replies[replica] = snapshots
        arms[replica] = {'offers_ns': [item[-1] for item in snapshots]}
    block = _assemble_block(index, order, arms)
    for replica in order:
        counts = Counter()
        comparisons = []
        for state, equal, before, result, _ in replies[replica]:
            authored, measure, match, trigger = endpoints[state]
            _check_exact(authored, measure, match, result)
            require(witness(result.features[TRIGGER].stage) == trigger, 'Edited hole differs from its independent full rebuild')
            events = _comparisons(result)
            equal_claim = any(e['decision'] == 'equal' for e in events)
            reused = result.features[TRIGGER].stage is before.features[TRIGGER].stage
            suffix_reused = result.features[downstream].stage is before.features[downstream].stage
            counts.update(equal=equal, changed=not equal,
                          false_equal=not equal and (equal_claim or reused or suffix_reused),
                          missed_cutoffs=equal and not (reused and suffix_reused))
            comparisons.append(events)
        arms[replica].update(counts=counts, comparisons=comparisons)
    block['transitions'] = [{'state': state, 'exact_equal': equal} for state, equal in plan]
    return block


def _stream(plate, rate, protocol, criteria, smoke):
    size = 'large' if plate == 'plate150' else 'small'
    endpoints, downstream = _stream_endpoints(size, 150)
    before_warm = (0, 0)
    warm = _states(before_warm, 20, rate, 10000 + rate)
    initial = _states(warm[-1][0], criteria['initial_aa_blocks'] * _STATES_PER_BLOCK, rate, 11000 + rate)
    extra = _states(initial[-1][0], (criteria['extended_aa_blocks'] - criteria['initial_aa_blocks'])
                    * _STATES_PER_BLOCK, rate, 12000 + rate)
    primaries = {replica: model.evaluate(endpoints[before_warm][0]) for replica in _schedule(0)}
    for index in range(0, len(warm), _STATES_PER_BLOCK):
        _stream_block(index // _STATES_PER_BLOCK, warm[index:index + _STATES_PER_BLOCK], primaries, endpoints, downstream)
    rows = []
    for index in range(0, len(initial) if not smoke else _STATES_PER_BLOCK, _STATES_PER_BLOCK):
        rows.append(_stream_block(len(rows), initial[index:index + _STATES_PER_BLOCK], primaries, endpoints, downstream))
    extension = _extension_state(rows, protocol, criteria)
    if extension['extend_to_40'] and not smoke:
        for index in range(0, len(extra), _STATES_PER_BLOCK):
            rows.append(_stream_block(len(rows), extra[index:index + _STATES_PER_BLOCK], primaries, endpoints, downstream))
    endpoints_evidence = {str(state): {'body_sha256': sha256(data[2].body).hexdigest(),
                                      'trigger_sha256': sha256(data[3].body).hexdigest()}
                          for state, data in endpoints.items()}
    return {'kind': 'stream', 'model': plate, 'equal_percent': rate, 'affinity': _AFFINITY,
            'extension': extension, 'oracle_endpoints': endpoints_evidence, 'blocks': rows}


def _changed_block(index, case, primaries):
    order = _schedule(index)
    outcomes = {}
    arms = {}
    for replica in order:
        with _context(replica):
            result, clocks = _measure(case.exact.document, primaries[replica])
        arms[replica] = {'offers_ns': [clocks]}
        outcomes[replica] = result
    block = _assemble_block(index, order, arms)
    for replica, result in outcomes.items():
        require(result.document == case.exact.document and result.measure == case.exact.measure,
                f'{case.spec.id}/{replica}: edited dimensions differ from the full rebuild')
        expected_recomputed = (case.trigger_id, *case.downstream_ids)
        require(_recomputed(result) == expected_recomputed, f'{case.spec.id}/{replica}: changed chain cut off')
        if index in (-1, 0, 19, 39):
            _check_exact(case.exact.document, case.exact.measure, case.final_witness, result)
        events = _comparisons(result)
        arms[replica].update(comparisons=[events],
                             counts={'changed': 1, 'false_equal': int(any(e['decision'] == 'equal' for e in events))})
    return block


def _changed(plate, edit, length, protocol, criteria, smoke):
    size = 'large' if plate == 'plate150' else 'small'
    case = _prepare(Spec(size, 150, edit, length))
    primaries = {replica: model.evaluate(case.prior.document) for replica in _schedule(0)}
    _changed_block(-1, case, primaries)
    rows = [_changed_block(index, case, primaries) for index in range(1 if smoke else criteria['initial_aa_blocks'])]
    extension = _extension_state(rows, protocol, criteria)
    if extension['extend_to_40'] and not smoke:
        rows.extend(_changed_block(index, case, primaries)
                    for index in range(criteria['initial_aa_blocks'], criteria['extended_aa_blocks']))
    return {'kind': 'changed', 'model': plate, 'operation': edit, 'following_features': length,
            'affinity': _AFFINITY, 'extension': extension, 'blocks': rows}


def _counts(blocks):
    result = {name: Counter() for name in _ARM_MODES.values()}
    for block in blocks:
        for replica, arm in block['arms'].items():
            result[_ARM_MODES[replica[0]]].update(arm['counts'])
    return result


def _score(blocks, protocol, criteria):
    statistics = _bootstrap(blocks, protocol)
    if statistics is None:
        decision = 'niet vast te stellen, minder dan tien gepaarde blokken'
    elif not _aa_in_band(statistics['a_a_percent']['ci95'], criteria):
        decision = 'niet vast te stellen, A/A buiten de band'
    elif statistics['chain_versus_best_percent']['ci95'][1] <= criteria['max_joint_upper_ci95_regression_vs_best_percent']:
        decision = 'gehaald'
    else:
        decision = 'niet gehaald, bovengrens boven de prestatiedrempel'
    return {'blocks': len(blocks), 'statistics': statistics, 'status': decision, 'counts': _counts(blocks)}


def postprocess(report, late_events, limit_ns):
    """Annotate raw paired blocks with overlapping canary wakes and score both views."""
    protocol = report['criteria']['protocol']
    criteria = report['criteria']['a8']
    require(limit_ns == protocol['canary_late_above_ns'], 'Canary threshold differs from immutable A8 criteria')
    timeline = sorted(late_events, key=lambda event: event[1])
    actual = [event[1] for event in timeline]
    scheduled = [event[0] for event in timeline]
    require(scheduled == sorted(scheduled), 'Canary deadlines must follow wake observations in time order')
    for cohort in report['cohorts'].values():
        blocks = cohort['blocks']
        for block in blocks:
            begin = bisect_left(actual, block['start_ns'])
            end = bisect_right(scheduled, block['end_ns'])
            delay = max((wake - due for due, wake in timeline[begin:end]), default=0)
            block['max_over_threshold_canary_delay_ns'] = delay if delay > limit_ns else None
            block['late_canary'] = delay > limit_ns
        clean = [block for block in blocks if not block['late_canary']]
        cohort['all_blocks'] = _score(blocks, protocol, criteria)
        cohort['blocks_without_late_canary'] = _score(clean, protocol, criteria)
    all_cohorts = report['cohorts'].values()
    false_equal = sum(counts.get('false_equal', 0) for row in all_cohorts for counts in row['all_blocks']['counts'].values())
    false_equal += sum(sum(row['false_equal'].values()) for row in report['reconvergence'].values())
    required_kinds = 1 + criteria['min_new_reconvergence_kinds']
    report['acceptance'] = {
        'false_equal': false_equal, 'reconvergence_kinds': len(report['reconvergence']),
        'accepted': (not report['smoke'] and false_equal <= criteria['max_false_equal']
                     and len(report['reconvergence']) >= required_kinds
                     and len(all_cohorts) == len(criteria['fixtures']) * (len(criteria['equal_edit_percentages'])
                                                                          + 2 * len(CHANGED))
                     and all(cohort[side]['status'] == 'gehaald' for cohort in all_cohorts
                             for side in ('all_blocks', 'blocks_without_late_canary')))}
    return report


def run(slots, smoke):
    criteria_doc = json.loads(_CRITERIA.read_bytes())
    protocol, criteria = criteria_doc['protocol'], criteria_doc['a8']
    require(GateRun({}).mode == 'chain', 'A8 must measure the actual current default policy')
    require(not references.uses_native_history(), 'A8 uses the installed Python history path for all arms')
    require(len(CHANGED) >= criteria['min_real_changed_edit_kinds'], 'Missing required changed edit fixtures')
    cpus = physical_cpus(slots)
    require(len(cpus) == slots and all(cpu[1] != 15 for cpu in cpus), 'Use physical slots distinct from canary logical CPU 15')
    specs = []
    for model_size in reversed(criteria['fixtures']):
        specs.extend((f'{model_size}/stream/{rate}', _stream, (model_size, rate))
                     for rate in criteria['equal_edit_percentages'])
        specs.extend((f'{model_size}/changed/{edit}/{length}', _changed, (model_size, edit, length))
                     for length in (6, 1) for edit in CHANGED)
    if smoke:
        specs = [item for item in specs if item[0] in ('small/stream/25', 'small/changed/blind_depth/1')]
    context = get_context('spawn')
    assigned = context.Queue()
    cohorts = {}
    try:
        for cpu in cpus:
            assigned.put(cpu)
        with ProcessPoolExecutor(max_workers=slots, mp_context=context, initializer=_init_worker, initargs=(assigned,)) as pool:
            jobs = {pool.submit(worker, *args, protocol, criteria, smoke): label for label, worker, args in specs}
            for job in as_completed(jobs):
                cohorts[jobs[job]] = job.result()
                print(f'{len(cohorts)}/{len(specs)} {jobs[job]} gecontroleerd', flush=True)
    finally:
        assigned.close()
        assigned.join_thread()
    _configure(1, (cpus[0],))
    proof = run_reconvergence(per_kind=1) if smoke else run_reconvergence()
    return {'schema': 'output-ports-a8', 'host': machine_info(), 'kernel': kernel_identity(), 'criteria': criteria_doc,
            'smoke': smoke, 'worker_cpu_slots': cpus, 'native_threads_per_slot': 1, 'cohorts': dict(sorted(cohorts.items())),
            'reconvergence': proof}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--slots', type=int, default=7)
    parser.add_argument('--smoke', action='store_true')
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument('--output', type=Path)
    command.add_argument('--check-receipt', type=Path)
    args = parser.parse_args()
    if args.check_receipt:
        report = json.loads(args.check_receipt.read_bytes())
        require(report['schema'] == 'output-ports-a8' and report['audit_step'] == 'a8'
                and report['dirty'] is False and report['git_commit'] and report['criteria_git_commit'],
                'Use a formal A8 receipt from a clean Git commit')
        print(json.dumps(report['acceptance'], ensure_ascii=False))
        raise SystemExit(int(not report['acceptance']['accepted']))
    if args.slots < 1:
        parser.error('Use at least one pinned worker slot')
    report = run(args.slots, args.smoke)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
