"""Compare expected CAD edit costs and replay the A8 host-wake evidence."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, replace
import json
from math import isclose
from multiprocessing import get_context
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import model
from .benchmark_output_ports_a6 import CHANGED, Spec, _hole, _prepare, _stock
from .benchmark_output_ports_a7 import _check_exact, _comparisons
from .benchmark_output_ports_a8 import _changed as repeat_a8_changed, _interval
from .cpu_topology import physical_cpus
from .gate_policy import GateRun, output_gate_mode
from .output_port_canary_a9 import A8_RESULTS, CRITERIA, FRESH_ID, Canary, describe, retrospective
from .output_port_oracle import witness
from .output_port_reconvergence_a8 import _EDIT, _KINDS, _REMOVAL, _removals
from .planner_worker import _configure
from .verify import require


_BLOCKS = 20
_MIN_STAT_BLOCKS = 10
_MODES = {'E': 'eager', 'C': 'chain', 'F': 'fixed', 'K': 'kind'}
_MIRRORS = ('ECFK', 'CFKE', 'FKEC', 'KECF')
_CATEGORIES = ('equal', *_KINDS, *(f'changed/{key}' for key in CHANGED))
_AFFINITY = None


@dataclass(frozen=True)
class Case:
    before: model.Document
    expected: model.Evaluation
    ending: object
    equal_features: frozenset
    cutoff: str | None
    followers: tuple


def _init_worker(assigned):
    global _AFFINITY
    _AFFINITY = _configure(1, (assigned.get(),))


def _schedule(index):
    modes = _MIRRORS[index % len(_MIRRORS)]
    first, last = ('0', '1') if index % 2 == 0 else ('1', '0')
    return tuple([mode + first for mode in modes] + [mode + last for mode in reversed(modes)])


def _port_evidence(prior, exact, feature_ids):
    return frozenset(name for name in feature_ids
                     if witness(prior.features[name].stage) == witness(exact.features[name].stage))


def _move_y(feature, offset):
    return replace(feature, values=tuple((key, value + offset if key == 'y' else value) for key, value in feature.values))


def _new_case(family, category, covers=True):
    size = 'large' if family == 'plate150' else 'small'
    if category in _KINDS:
        stock, *_ = _stock(Spec(size, 150, 'parameter_return', 1))
        old, new, later = _removals(category, 0., covers)
        if size == 'large' and category in ('rear_chamfer', 'rear_fillet'):
            old, new = _move_y(old, 8.), _move_y(new, 8.)
        follower = _hole('Independent front cut', 10., 8., 1.8, 1.6)
        prior = model.evaluate(replace(stock, features=(*stock.features, old, later, follower)))
        exact = model.evaluate(replace(stock, features=(*stock.features, new, later, follower)))
        equal = _port_evidence(prior, exact, (_EDIT, _REMOVAL, follower.id))
        intended = frozenset((_REMOVAL, follower.id)) if covers else frozenset()
        require(equal == intended, f'{family}/{category}/{covers}: full rebuilds differ from intended reconvergence, {equal}')
        return Case(prior.document, exact, witness(exact.stage), equal, _REMOVAL if covers else None, (follower.id,))
    operation = 'parameter_return' if category == 'equal' else category.removeprefix('changed/')
    prepared = _prepare(Spec(size, 150, operation, 1))
    stage_ids = (prepared.trigger_id, *prepared.downstream_ids)
    equal = _port_evidence(prepared.prior, prepared.exact, stage_ids)
    require(equal == (frozenset(stage_ids) if category == 'equal' else frozenset()),
            f'{family}/{category}: independent feature evidence changed unexpectedly')
    return Case(prepared.prior.document, prepared.exact, prepared.final_witness, equal,
                prepared.trigger_id if category == 'equal' else None, prepared.downstream_ids)


def _block(index, case, primaries, *, literal):
    order = _schedule(index)
    outcomes = {}
    arms = {}
    for replica in order:
        mode = _MODES[replica[0]]
        prior = primaries[replica]
        with nullcontext() if mode == 'chain' else output_gate_mode(mode):
            start = perf_counter_ns()
            candidate = model.evaluate(case.expected.document, previous=prior)
            end = perf_counter_ns()
        arms[replica] = {'offers_ns': [[start, end]]}
        outcomes[replica] = candidate
    block = {'index': index, 'order': order, 'arms': arms, 'start_ns': arms[order[0]]['offers_ns'][0][0],
             'end_ns': arms[order[-1]]['offers_ns'][-1][-1]}
    for replica, candidate in outcomes.items():
        prior = primaries[replica]
        expected = case.expected
        require(candidate.document == expected.document and candidate.measure == expected.measure,
                f'{replica}: A9 geometry or authored parameters differ from the full rebuild')
        if literal:
            _check_exact(expected.document, expected.measure, case.ending, candidate)
        comparisons = _comparisons(candidate)
        false_equal = sum(event['decision'] == 'equal' and event['feature'] not in case.equal_features
                          for event in comparisons)
        missed_cutoff = bool(case.cutoff and not all(candidate.features[name].stage is prior.features[name].stage
                                                     for name in (case.cutoff, *case.followers)))
        arms[replica].update(comparisons=comparisons, false_equal=false_equal, missed_cutoff=missed_cutoff,
                             first_comparison_ms=comparisons[0]['elapsed_ms'] if comparisons else None)
    return block


def _cohort(family, category, smoke):
    case = _new_case(family, category)
    previous = {replica: model.evaluate(case.before) for replica in _schedule(0)}
    warm = _block(-1, case, previous, literal=True)
    require(not warm['arms']['F0']['missed_cutoff'], 'Fixed port gate missed a confirmed A9 opportunity')
    if category in _KINDS:
        require(not warm['arms']['K0']['missed_cutoff'], 'Typed port gate missed a confirmed A9 opportunity')
    rows = [_block(i, case, previous, literal=i in (0, _BLOCKS - 1)) for i in range(1 if smoke else _BLOCKS)]
    control = None
    if category in _KINDS:
        negative = _new_case(family, category, covers=False)
        control = _block(0, negative, {replica: model.evaluate(negative.before) for replica in _schedule(0)}, literal=True)
    return {'family': family, 'category': category, 'exact_cutoff': case.cutoff,
            'affinity': _AFFINITY, 'blocks': rows, 'negative_control': control}


def _fresh_confirmation(criteria, smoke):
    result = repeat_a8_changed('small', 'blind_depth', 1, criteria['protocol'], criteria['a8'], smoke)
    return {**result, 'affinity': _AFFINITY}


def _window_ms(arm):
    return sum(end - start for start, end in arm['offers_ns']) / 1e6


def _arm_values(block, symbol, metric):
    return tuple(metric(block['arms'][symbol + suffix]) for suffix in ('0', '1'))


def _mean(values):
    values = tuple(values)
    return sum(values) / len(values)


def _paired_stats(values, protocol):
    if len(values) < _MIN_STAT_BLOCKS:
        return None
    generator = Random(protocol['seed'])
    estimates = [_mean(generator.choices(values, k=len(values))) for _ in range(protocol['bootstrap_repetitions'])]
    return {'mean': _mean(values), 'p50': median(values), 'ci95_mean': _interval(estimates, protocol['confidence_level'])}


def _cohort_summary(rows, protocol, is_cutoff):
    aa = [100 * (right / left - 1) for left, right in (_arm_values(row, 'E', _window_ms) for row in rows)]
    policies = {}
    for symbol, mode in _MODES.items():
        timing = [_mean(_arm_values(row, symbol, _window_ms)) for row in rows]
        first_pairs = [_arm_values(row, symbol, lambda item: item['first_comparison_ms']) for row in rows]
        first = [_mean(values) for values in first_pairs if None not in values]
        missed = sum(sum(_arm_values(row, symbol, lambda offer: offer['missed_cutoff'])) for row in rows)
        false = sum(sum(_arm_values(row, symbol, lambda offer: offer['false_equal'])) for row in rows)
        penalty = [value - _mean(_arm_values(row, 'F', _window_ms))
                   for value, row in zip(timing, rows, strict=True)
                   if all(_arm_values(row, symbol, lambda offer: offer['missed_cutoff']))]
        policies[mode] = {
            'end_to_end_ms': _paired_stats(timing, protocol), 'first_comparison_ms': _paired_stats(first, protocol),
            'blocks_with_first_comparison': len(first), 'missed_cutoffs': missed, 'false_equal': false,
            'missed_cutoff_delta_versus_fixed_ms': _paired_stats(penalty, protocol), 'paired_blocks_with_miss': len(penalty),
        }
    return {'blocks': len(rows), 'opportunities_per_policy': 2 * len(rows) if is_cutoff else 0,
            'eager_a_a_percent': _paired_stats(aa, protocol), 'policies': policies}


def _weights(cohorts, mixes, families):
    weights = {}
    for mix in mixes:
        cells = {}
        for category, weight in mix.items():
            if category == 'name':
                continue
            for family in families:
                matching = [label for label, cohort in cohorts.items() if cohort['family'] == family and
                            (cohort['category'] == category or cohort['category'].startswith(category + '/'))]
                require(matching, f'No measured A9 cohort for {category}/{family}')
                cells.update({label: weight / (len(families) * len(matching)) for label in matching})
        require(isclose(sum(cells.values()), 1, abs_tol=1e-12), f'Invalid weights for {mix["name"]}')
        weights[mix['name']] = cells
    return weights


def _evaluate_mixes(values, weights):
    expected = {mix: {mode: sum(values[cell][mode] * weight for cell, weight in cells.items())
                      for mode in _MODES.values()} for mix, cells in weights.items()}
    regret = {mix: {mode: 100 * (value / min(modes.values()) - 1) for mode, value in modes.items()}
              for mix, modes in expected.items()}
    worst = {mode: max(modes[mode] for modes in regret.values()) for mode in _MODES.values()}
    return expected, regret, worst


def _mean_arms(rows, indices):
    return {mode: _mean(rows[i][position] for i in indices) for position, mode in enumerate(_MODES.values())}


def _minimax(population, weights, protocol, criteria):
    used = sorted(set.union(*(set(items) for items in weights.values())))
    low = [cell for cell in used if len(population[cell]) < _MIN_STAT_BLOCKS]
    if low:
        return {'status': 'niet vast te stellen, minder dan tien gepaarde blokken', 'cohorts_below_10': low,
                'passes_regret': False}
    pairs = {key: [tuple(_mean(_arm_values(row, symbol, _window_ms)) for symbol in _MODES)
                   for row in population[key]] for key in used}
    points = {cell: _mean_arms(rows, range(len(rows))) for cell, rows in pairs.items()}
    expected, regrets, worst = _evaluate_mixes(points, weights)
    generator = Random(protocol['seed'])
    confidence = protocol['confidence_level']
    draws = []
    for _ in range(protocol['bootstrap_repetitions']):
        values = {cell: _mean_arms(rows, generator.choices(range(len(rows)), k=len(rows)))
                  for cell, rows in pairs.items()}
        draws.append(_evaluate_mixes(values, weights))
    mixes = {}
    for name in weights:
        mixes[name] = {mode: {
            'expected_ms': expected[name][mode], 'expected_ms_ci95': _interval([d[0][name][mode] for d in draws], confidence),
            'regret_percent': regrets[name][mode], 'regret_percent_ci95': _interval([d[1][name][mode] for d in draws], confidence),
        } for mode in _MODES.values()}
    ranking = {mode: {'worst_regret_percent': point,
                      'worst_regret_percent_ci95': _interval([d[2][mode] for d in draws], confidence)}
               for mode, point in worst.items()}
    picked = min(ranking, key=lambda mode: ranking[mode]['worst_regret_percent'])
    upper = ranking[picked]['worst_regret_percent_ci95'][1]
    qualifies = upper <= criteria['max_minimax_regret_percent']
    return {'status': 'gehaald' if qualifies else 'niet gehaald, bovengrens spijt boven drie procent',
            'mixes': mixes, 'ranking': ranking, 'minimax_policy': picked, 'passes_regret': qualifies}


def postprocess(report, samples, old_limit):
    """Score paired durations on all blocks and under both preregistered filters."""
    protocol = report['criteria']['protocol']
    criteria = report['criteria']['a9']
    require(old_limit == protocol['canary_late_above_ns'], 'Unexpected previous-rule cutoff')
    canary = Canary(samples, protocol)
    populations = {'all': {}, 'old_absolute_filter': {}, 'relative_filter': {}}
    false_equal = 0
    unpriced = 0
    for key, cell in report['cohorts'].items():
        for block in cell['blocks']:
            block['canary'] = canary.classify(block)
        for name, view in populations.items():
            view[key] = [row for row in cell['blocks'] if name == 'all' or not row['canary']
                         ['old_absolute_late' if name == 'old_absolute_filter' else 'relative_late']]
        cell['cohort_results'] = {name: _cohort_summary(view[key], protocol, cell['exact_cutoff'] is not None)
                                  for name, view in populations.items()}
        all_results = cell['cohort_results']['all']['policies']
        false_equal += sum(item['false_equal'] for item in all_results.values())
        if cell['negative_control']:
            false_equal += sum(offer['false_equal'] for offer in cell['negative_control']['arms'].values())
        unpriced += sum(item['missed_cutoffs'] for item in all_results.values()
                        if item['missed_cutoffs'] and item['missed_cutoff_delta_versus_fixed_ms'] is None)
    weights = _weights(report['cohorts'], criteria['mixes'], criteria['model_families'])
    results = {name: _minimax(view, weights, protocol, criteria) for name, view in populations.items()}
    fresh = report['fresh_confirmation']
    fresh['results'] = describe(fresh['cohort'], canary, fresh['a8_criteria'])
    false_equal += sum(counts.get('false_equal', 0) for counts in fresh['results']['all']['counts'].values())
    selected = results['all'].get('minimax_policy')
    report.update(cost_weights=weights, expected_cost_results=results, acceptance={
        'accepted': (not report['smoke'] and false_equal <= criteria['max_false_equal']
                     and unpriced <= criteria['max_unpriced_missed_cutoffs'] and results['all']['passes_regret']),
        'false_equal': false_equal, 'unpriced_missed_cutoffs': unpriced,
        'minimax_policy': selected, 'production_at_measurement': 'chain',
        'previously_indeterminate_fresh_cohorts': 1})
    return report


def run(slots, smoke):
    document = json.loads(CRITERIA.read_bytes())
    criteria = document['a9']
    require(tuple(criteria['arms']) == tuple(_MODES.values()) and GateRun({}).mode == 'chain',
            'The A9 receipt must include the actual current default')
    cpus = physical_cpus(slots)
    require(len(cpus) == slots and all(cpu[1] != 15 for cpu in cpus), 'Use verified physical slots away from canary CPU 15')
    a8_criteria = json.loads(A8_RESULTS.read_bytes())['criteria']
    groups = [(family, category) for family in reversed(criteria['model_families']) for category in _CATEGORIES]
    if smoke:
        groups = [part for part in groups if part[0] == 'small' and part[1] in ('equal', 'rear_fillet')]
    assigned = get_context('spawn').Queue()
    cohorts = {}
    try:
        for cpu in cpus:
            assigned.put(cpu)
        with ProcessPoolExecutor(max_workers=slots, mp_context=get_context('spawn'),
                                 initializer=_init_worker, initargs=(assigned,)) as pool:
            offers = {pool.submit(_cohort, *part, smoke): '/'.join(part) for part in groups}
            repeat = pool.submit(_fresh_confirmation, a8_criteria, smoke)
            for offer in as_completed(offers):
                cohorts[offers[offer]] = offer.result()
                print(f'A9 {len(cohorts)}/{len(groups)} {offers[offer]}', flush=True)
            fresh = repeat.result()
    finally:
        assigned.close()
        assigned.join_thread()
    return {'schema': 'output-ports-a9', 'criteria': document, 'host': machine_info(), 'kernel': kernel_identity(),
            'smoke': smoke, 'physical_cpus': cpus, 'cohorts': dict(sorted(cohorts.items())),
            'fresh_confirmation': {'a8_cohort_id': FRESH_ID, 'a8_criteria': a8_criteria, 'cohort': fresh}}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--slots', type=int, default=7)
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--offline-a8', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.slots < 1:
        parser.error('Use at least one pinned worker slot')
    report = retrospective() if args.offline_a8 else run(args.slots, args.smoke)
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(report, stream, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
