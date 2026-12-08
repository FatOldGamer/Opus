"""Qualify the adaptive output gate on real edits and controlled edit streams."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, replace
import json
from multiprocessing import get_context
from pathlib import Path
from random import Random
from time import perf_counter_ns

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import model, references
from .benchmark_output_ports import _body_digest
from .benchmark_output_ports_a6 import CHANGED, Spec, TRIGGER, _hole, _prepare, _recomputed, _stock
from .benchmark_output_ports_audit import _paired
from .cpu_topology import physical_cpus
from .gate_policy import output_gate_mode
from .output_port_oracle import witness
from .planner_worker import _configure
from .verify import require


_ARMS = {
    'A': 'eager',
    'B': 'adaptive',
    'C': 'eager',
    'D': 'fixed',
}
_STREAM_ORDERS = ('ABDC', 'BCAD', 'CDBA', 'DACB')
_STREAM_RATES = (0, 5, 25, 50)
_ACTIONS_PER_BLOCK = 4
_WARM_ACTIONS = 20
_AFFINITY = None


def _init_worker(assigned):
    global _AFFINITY
    _AFFINITY = _configure(1, (assigned.get(),))


def _run_edit(document, prior):
    started = perf_counter_ns()
    result = model.evaluate(document, previous=prior)
    elapsed = (perf_counter_ns() - started) / 1e6
    return result, elapsed


def _check_exact(expected_doc, expected_measure, expected_witness, result):
    require(result.document == expected_doc and result.measure == expected_measure,
            'The edit changed the authored document or exact geometric measurements')
    require(witness(result.stage) == expected_witness,
            'The edit changed literal OCCT body, named subshapes, origins or ancestry')


def _comparisons(result):
    return [asdict(event) for event in result.gate_events if not event.decision.startswith('skipped')]


def _signed_percent(new, old):
    return 100 * (new - old) / old


def _within_noise(effect):
    low, high = effect['bootstrap_interval_95']
    return low >= -3 and high <= 3 and low <= 0 <= high


def _changed_edit(case, mode, check_exact):
    with output_gate_mode(mode):
        result, elapsed = _run_edit(case.exact.document, case.prior)
    require(result.measure == case.exact.measure and result.document == case.exact.document,
            f'{case.spec.id}/{mode}: end-to-end output changed')
    require(_recomputed(result) == (case.trigger_id, *case.downstream_ids),
            f'{case.spec.id}/{mode}: unexpected cutoff in a changed body')
    events = _comparisons(result)
    require(not any(event['decision'] == 'equal' for event in events), f'{case.spec.id}/{mode}: false equality')
    if mode == 'adaptive':
        require(len(events) == 1 and events[0]['feature'] == case.trigger_id,
                f'{case.spec.id}: more than one adaptive comparison on a separated chain')
    if check_exact:
        _check_exact(case.exact.document, case.exact.measure, case.final_witness, result)
    return {'ms': elapsed, 'comparison_ms': sum(event['elapsed_ms'] for event in events), 'events': events}


def _mean(values):
    return sum(values) / len(values)


def _changed_effect(length_rows):
    wall_extra, wall_percent, compare, control, control_ms = [], [], [], [], []
    for row in length_rows:
        eager = _mean([item['ms'] for item in row['actions'] if item['arm'] == 'A'])
        active = [item for item in row['actions'] if item['arm'] == 'B']
        alternative = _mean([item['ms'] for item in active])
        first = _mean([item['ms'] for item in row['control'] if item['position'] == 'A'])
        second = _mean([item['ms'] for item in row['control'] if item['position'] == 'B'])
        wall_extra.append(alternative - eager)
        wall_percent.append(_signed_percent(alternative, eager))
        compare.append(_mean([item['comparison_ms'] for item in active]))
        control.append(_signed_percent(second, first))
        control_ms.append(second - first)
    residual = _paired([wall - event for wall, event in zip(wall_extra, compare, strict=True)])
    control_effect = _paired(control)
    control_noise = _paired([abs(value) for value in control_ms])
    tolerance = control_noise['bootstrap_interval_95'][1]
    lower, upper = residual['bootstrap_interval_95']
    return {'a_a_percent': control_effect, 'a_a_ms': _paired(control_ms), 'a_a_pass': _within_noise(control_effect),
            'eager_versus_adaptive_extra_ms': _paired(wall_extra), 'adaptive_versus_eager_percent': _paired(wall_percent),
            'comparison_event_ms': _paired(compare),
            'wall_minus_events_ms': residual, 'matched_control_absolute_noise_ms': control_noise,
            'events_match_wall': -tolerance <= lower <= upper <= tolerance}


def _length_ratio(short, long, field):
    first, sixth = short[field]['samples'], long[field]['samples']
    return _paired([end - 1.5 * beginning for beginning, end in zip(first, sixth, strict=True)])


def _changed(plate, holes, edit, blocks):
    cases = {length: _prepare(Spec(plate, holes, edit, length)) for length in (1, 6)}
    for case in cases.values():
        for mode in ('eager', 'adaptive', 'fixed'):
            _changed_edit(case, mode, True)
    rows = {length: [] for length in cases}
    for i in range(blocks):
        order = 'ABBA' if i % 2 == 0 else 'BAAB'
        lengths = (1, 6) if i % 4 < 2 else (6, 1)
        for length in lengths:
            case = cases[length]
            row = {'block': i, 'order': order}
            control_first = i % 4 in (1, 2)
            for kind in (('control', 'actions') if control_first else ('actions', 'control')):
                values = []
                for position in order:
                    mode = _ARMS[position] if kind == 'actions' else 'eager'
                    elapsed = _changed_edit(case, mode, i in (0, blocks - 1))
                    values.append(dict(elapsed, arm=position) if kind == 'actions' else dict(elapsed, position=position))
                row[kind] = values
            rows[length].append(row)
    effects = {length: _changed_effect(items) for length, items in rows.items()}
    wall_field = 'eager_versus_adaptive_extra_ms'
    wall = _length_ratio(effects[1], effects[6], wall_field)
    compare = _length_ratio(effects[1], effects[6], 'comparison_event_ms')
    event_ratio = _paired([long / short for short, long in zip(effects[1]['comparison_event_ms']['samples'],
                                                              effects[6]['comparison_event_ms']['samples'], strict=True)])
    wall_denominator = effects[1][wall_field]['bootstrap_interval_95'][0] > 0
    return {'plate': plate, 'edit': edit, 'affinity': _AFFINITY, 'effects': effects,
            'six_minus_1_5_times_one_whole_ms': wall, 'six_minus_1_5_times_one_event_ms': compare,
            'event_six_over_one_ratio': event_ratio,
            'event_chain_cost_at_most_1_5x': compare['bootstrap_interval_95'][1] <= 0,
            'end_to_end_chain_cost_at_most_1_5x': (wall_denominator and wall['bootstrap_interval_95'][1] <= 0
                                                  and all(item['a_a_pass'] for item in effects.values())),
            'blocks': rows}


def _equal_positions(size, percent, seed):
    amount, remainder = divmod(size * percent, 100)
    require(not remainder, 'Edit stream cannot represent the prescribed equality rate')
    return set(Random(seed).sample(range(size), amount))


def _states(initial, actions, percent, seed):
    x, depth = initial
    equal = _equal_positions(actions, percent, seed)
    states = []
    for index in range(actions):
        if index in equal:
            depth = 1 - depth
        else:
            x = 1 - x
        states.append(((x, depth), index in equal))
    return states


def _stream_endpoints(plate, holes):
    stock, *_ = _stock(Spec(plate, holes, 'parameter_return', 1))
    downstream = _hole('Downstream 1', 10., 8., 1.8, 1.6)
    states = {}
    for x in (0, 1):
        for depth in (0, 1):
            operation = _hole(TRIGGER, (30., 40.)[x], 30., (16., 23.)[depth])
            doc = replace(stock, features=(*stock.features, operation, downstream))
            exact = model.evaluate(doc)
            states[x, depth] = (doc, exact.measure, witness(exact.stage), witness(exact.features[TRIGGER].stage))
    for x in (0, 1):
        require(states[x, 0][2:] == states[x, 1][2:], 'Depth-only edit is not exactly equal')
    for depth in (0, 1):
        require(states[0, depth][2] != states[1, depth][2] and states[0, depth][3] != states[1, depth][3],
                'Moving the hole failed to change both the trigger and final bodies')
    return states, downstream.id


def _stream_arm(mode, plans, prior, states, downstream):
    entries = []
    with output_gate_mode(mode):
        for state, equal in plans:
            result, elapsed = _run_edit(states[state][0], prior)
            entries.append((state, equal, result, elapsed, prior))
            prior = result
    counts = Counter()
    calls = []
    for state, expected_equal, result, elapsed, before in entries:
        expected_doc, measure, exact, exact_trigger = states[state]
        _check_exact(expected_doc, measure, exact, result)
        comparisons = _comparisons(result)
        reused = result.features[TRIGGER].stage is before.features[TRIGGER].stage
        suffix_reused = result.features[downstream].stage is before.features[downstream].stage
        actual_trigger = witness(result.features[TRIGGER].stage)
        require(actual_trigger == exact_trigger, 'Edited feature differs from its independent full rebuild')
        observed = actual_trigger == witness(before.features[TRIGGER].stage)
        require(expected_equal == observed, 'The independently qualified equal/changed transition disagrees with OCCT')
        false_equal = (reused or suffix_reused or any(event['decision'] == 'equal' for event in comparisons)) and not observed
        lost_cutoff = expected_equal and not (reused and suffix_reused)
        counts.update(equal=expected_equal, changed=not expected_equal, false_equal=false_equal,
                      lost_cutoff=lost_cutoff, comparisons=len(comparisons))
        for event in comparisons:
            counts['decision_' + event['decision']] += 1
        calls.append({'ms': elapsed, 'state': state, 'exact_equal': expected_equal,
                      'reused_trigger': reused, 'reused_suffix': suffix_reused, 'comparisons': comparisons,
                      'skipped': [asdict(event) for event in result.gate_events if event.decision.startswith('skipped')]})
    return prior, {'actions': calls, 'ms': sum(call['ms'] for call in calls), 'counts': dict(counts)}


def _stream_effect(rows):
    aa, eager, fixed = [], [], []
    for row in rows:
        arms = row['arms']
        aa.append(_signed_percent(arms['C']['ms'], arms['A']['ms']))
        eager.append(_signed_percent(arms['B']['ms'], arms['A']['ms']))
        fixed.append(_signed_percent(arms['B']['ms'], arms['D']['ms']))
    noise = _paired(aa)
    versus_eager = _paired(eager)
    versus_fixed = _paired(fixed)
    a_a_pass = _within_noise(noise)
    return {'a_a_percent': noise, 'a_a_pass': a_a_pass,
            'adaptive_versus_eager_percent': versus_eager, 'adaptive_versus_fixed_percent': versus_fixed,
            'within_2_percent_of_each_baseline': a_a_pass and
            max(versus_eager['bootstrap_interval_95'][1], versus_fixed['bootstrap_interval_95'][1]) <= 2}


def _stream(plate, holes, rate, blocks):
    states, downstream = _stream_endpoints(plate, holes)
    warm = _states((0, 0), _WARM_ACTIONS, rate, 4122 + rate)
    plans = _states(warm[-1][0], blocks * _ACTIONS_PER_BLOCK, rate, 7822 + rate)
    priors = {}
    training = {}
    for arm, mode in _ARMS.items():
        initial = model.evaluate(states[0, 0][0])
        priors[arm], profile = _stream_arm(mode, warm, initial, states, downstream)
        training[arm] = profile
    rows = []
    counter = {arm: Counter() for arm in _ARMS}
    for i in range(blocks):
        start = i * _ACTIONS_PER_BLOCK
        block = plans[start:start + _ACTIONS_PER_BLOCK]
        order = _STREAM_ORDERS[i % len(_STREAM_ORDERS)]
        row = {'block': i, 'order': order, 'arms': {}}
        for arm in order:
            priors[arm], profile = _stream_arm(_ARMS[arm], block, priors[arm], states, downstream)
            row['arms'][arm] = profile
            counter[arm].update(profile['counts'])
        rows.append(row)
    require(not any(counts['false_equal'] for counts in counter.values()), 'False equality in an edit stream')
    estimates = [{'feature': feature, 'kind': kind, 'context': context, **asdict(estimate)}
                 for (feature, kind, context), estimate in sorted(priors['B']._gate_statistics.items())]
    return {'plate': plate, 'rate_percent': rate, 'affinity': _AFFINITY, 'training': training,
            'final_adaptive_estimates': estimates, 'counts': dict(counter),
            'effects': _stream_effect(rows), 'rows': rows}


def _reconvergence():
    results = []
    for position in range(10):
        offset = position * .25
        stock, *_ = _stock(Spec('small', 0, 'parameter_return', 1))
        first = _hole('Moved cut', 30. + offset, 30., 16.)
        moved = _hole(first.id, 32. + offset, 30., 16.)
        covers = _hole('Covering cut', 31. + offset, 30., 16., 8.)
        misses = _hole(covers.id, 31. + offset, 35., 16., 8.)
        suffix = _hole('Unaffected rear cut', 10., 8., 1.8, 1.6)
        for later, expected_cutoff in ((covers, True), (misses, False)):
            before_features = (*stock.features, first, later, suffix)
            after_features = (*stock.features, moved, later, suffix)
            before = model.evaluate(replace(stock, features=before_features))
            after = model.evaluate(replace(stock, features=after_features))
            final_body = witness(after.stage)
            old_body = witness(before.stage)
            compatible = old_body == final_body
            require(compatible == expected_cutoff,
                    f'Translated cutoff {position}: unexpected OCCT reconvergence. '
                    f'B-rep equal {old_body.body == final_body.body}, named equal {old_body.named == final_body.named}')
            require(witness(before.features[first.id].stage) != witness(after.features[first.id].stage),
                    'The first cutter did not change its exact output')
            with output_gate_mode('adaptive'):
                actual, _ = _run_edit(after.document, before)
            _check_exact(after.document, after.measure, final_body, actual)
            evidence = _comparisons(actual)
            require([event['feature'] for event in evidence] == ([first.id, later.id] if expected_cutoff else [first.id]),
                    'Unexpected exact comparisons after a known difference')
            require((actual.features[suffix.id].stage is before.features[suffix.id].stage) == expected_cutoff,
                    'The downstream feature had the wrong exact reuse decision')
            results.append({'index': position, 'expected_cutoff': expected_cutoff, 'comparisons': evidence})
    return results


def run(blocks, slots, holes, only, plate, smoke, output):
    require(not references.uses_native_history(), 'A7 uses the installed Python history path for all arms')
    cpus = physical_cpus(slots)
    require(len(cpus) == slots, 'Requested disjoint physical CPU slots are unavailable')
    phases = ('changed', 'stream') if only is None else (only,)
    specs = []
    workers = {'changed': _changed, 'stream': _stream}
    for size in ('large', 'small'):
        if plate and size != plate:
            continue
        for kind in phases:
            cohort = CHANGED if kind == 'changed' else _STREAM_RATES
            samples = (('blind_depth',) if kind == 'changed' else (25,)) if smoke else cohort
            for value in samples:
                specs.append((kind, size, holes, value, blocks))
    context = get_context('spawn')
    assigned = context.Queue()
    results = {kind: {} for kind in phases}
    try:
        for cpu in cpus:
            assigned.put(cpu)
        with ProcessPoolExecutor(max_workers=slots, mp_context=context, initializer=_init_worker, initargs=(assigned,)) as pool:
            cases = {pool.submit(workers[spec[0]], *spec[1:]): (spec[0], f'{spec[1]}/{spec[3]}') for spec in specs}
            for future in as_completed(cases):
                kind, label = cases[future]
                results[kind][label] = future.result()
                print(f'{kind} {label} gecontroleerd', flush=True)
    finally:
        assigned.close()
        assigned.join_thread()
    _configure(1, (cpus[0],))
    reconvergence = _reconvergence()
    root = Path(__file__).parent
    files = ('benchmark_output_ports_a7.py', 'benchmark_output_ports_a6.py', 'benchmark_output_ports_a4.py',
             'benchmark_output_ports_audit.py', 'benchmark_output_ports.py', 'output_port_oracle.py',
             'gate_policy.py', 'model.py', 'query.py', 'features.py', 'references.py',
             'fixtures.py', 'planner_worker.py', 'cpu_topology.py', '../phase0/geometry.py')
    report = {'machine': machine_info(), 'kernel': kernel_identity(), 'sources_sha256': {name: _body_digest(root / name) for name in files},
              'protocol': {'blocks': blocks, 'parallel_cpu_slots': slots, 'cpu_pins': cpus, 'native_threads_per_slot': 1,
                           'scope': phases, 'plate': plate, 'smoke_only': smoke, 'large_through_holes': holes,
                           'changed_orders': ['ABBA', 'BAAB'], 'stream_order': _STREAM_ORDERS,
                           'stream_actions_per_arm_per_block': _ACTIONS_PER_BLOCK, 'stream_warm_actions_per_arm': _WARM_ACTIONS,
                           'stream_rates_percent': _STREAM_RATES, 'arm_implementations': _ARMS,
                           'stream_shapes': 'synthetic explicit overtravel vs. actual moved hole, one following blind cut',
                           'bootstrap_resamples': 5000, 'bootstrap_seed': 1729},
              'reconvergence': reconvergence, **results}
    with output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, default=20)
    parser.add_argument('--slots', type=int, default=7)
    parser.add_argument('--holes', type=int, default=150)
    parser.add_argument('--only', choices=('changed', 'stream'))
    parser.add_argument('--plate', choices=('small', 'large'))
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.smoke:
        args.blocks = 5
    if args.blocks < (5 if args.smoke else 20) or args.blocks % 5 or args.slots < 1 or args.holes < 1:
        parser.error('Use at least twenty blocks in multiples of five and positive cores and hole count')
    run(args.blocks, args.slots, args.holes, args.only, args.plate, args.smoke, args.output)


if __name__ == '__main__':
    main()
