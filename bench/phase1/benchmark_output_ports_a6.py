"""Measure exact output-port economics on matched production edits."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from math import hypot, isclose, pi, sqrt
from multiprocessing import get_context
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import features, fixtures, model, query, references
from .benchmark_output_ports import _body_digest, _eager
from .benchmark_output_ports_a4 import _surfaces
from .benchmark_output_ports_audit import _paired
from .cpu_topology import physical_cpus
from .output_port_oracle import witness
from .planner_worker import _configure
from .sketch import Point, Sketch
from .verify import require, summary


EQUAL = ('parameter_return', 'reenable', 'outside_stock')
CHANGED = ('blind_depth', 'oblique_planar_cut', 'horizontal_fillet', 'hole_free_contour')
SUFFIX_LENGTHS = (1, 3, 6)
TRIGGER = 'Edited probe'
_A6_AFFINITY = None


@dataclass(frozen=True)
class Spec:
    plate: str
    holes: int
    edit: str
    downstream: int

    @property
    def id(self):
        return f'{self.plate}/{self.edit}/{self.downstream}'


@dataclass(frozen=True)
class Prepared:
    spec: Spec
    prior: model.Evaluation
    exact: model.Evaluation
    prior_witness: object
    final_witness: object
    trigger_id: str
    downstream_ids: tuple


def _hole(label, x, y, depth, diameter=2.):
    return model.Feature(label, 'hole', (('x', x), ('y', y), ('diameter', diameter), ('depth', depth)), 'face')


def _edge(label, kind, value, anchor):
    parameter = 'radius' if kind == 'fillet' else 'distance'
    return model.Feature(label, kind, ((parameter, value),), anchor)


def _stock(spec, inset=0.):
    width, length = (120., 72.) if spec.plate == 'small' else (1200., 80.)
    if spec.plate == 'large' and spec.edit != 'hole_free_contour':
        return fixtures.plate(spec.holes), width, length
    points = tuple(Point(name, x, y) for name, (x, y) in
                   zip('ABCD', ((0., 0.), (width, 0.), (width, length), (inset, length)), strict=True))
    return model.Document('A6 stock', (), Sketch(points), tuple('ABCD'),
                          (model.Feature('Stock', 'extrude', (('height', 12.),)),)), width, length


def _documents(spec):
    stock, width, length = _stock(spec)
    trigger = TRIGGER
    original = stock
    if spec.edit == 'parameter_return':
        cutter = _hole(trigger, 30., 30., 'overtravel')
        original = replace(stock, parameters=(*stock.parameters, ('overtravel', 16.)), features=(*stock.features, cutter))
        before, after = model.update_parameter(original, 'overtravel', 23.), original
    elif spec.edit == 'reenable':
        offstock = _hole('Re-enabled off-stock operation', width + 40., 20., 2.)
        cutter = _hole(trigger, 30., 30., 16.)
        before = replace(stock, features=(*stock.features, replace(offstock, suppressed=True), cutter))
        after = replace(stock, features=(*stock.features, offstock, cutter))
    elif spec.edit == 'outside_stock':
        before = replace(stock, features=(*stock.features, _hole(trigger, width + 35., 30., 2.)))
        after = replace(stock, features=(*stock.features, _hole(trigger, width + 50., 30., 2.)))
    elif spec.edit == 'blind_depth':
        before = replace(stock, features=(*stock.features, _hole(trigger, 30., 30., 2.)))
        after = replace(stock, features=(*stock.features, _hole(trigger, 30., 30., 2.5)))
    elif spec.edit in ('oblique_planar_cut', 'horizontal_fillet'):
        kind = 'chamfer' if spec.edit == 'oblique_planar_cut' else 'fillet'
        before = replace(stock, features=(*stock.features, _edge(trigger, kind, 2., 'rear_top')))
        after = replace(stock, features=(*stock.features, _edge(trigger, kind, 2.5, 'rear_top')))
    else:
        before, *_ = _stock(spec, inset=2.)
        after, *_ = _stock(spec, inset=2.5)
        trigger = 'Stock'
    if spec.edit == 'hole_free_contour':
        # Six distinct original edges keep the contour example free of bores.
        anchors = ('top:A→B', 'bottom:A→B', 'top:B→C', 'bottom:B→C', 'top:C→D', 'bottom:C→D')
        downstream = tuple(_edge(f'Downstream {i + 1}', 'chamfer', .18, anchor)
                           for i, anchor in enumerate(anchors[:spec.downstream]))
    else:
        downstream = tuple(_hole(f'Downstream {i + 1}', 10. + i * 13, 8., 1.8, 1.6)
                           for i in range(spec.downstream))
    return (replace(before, features=(*before.features, *downstream)),
            replace(after, features=(*after.features, *downstream)), trigger, downstream, width, length, original)


def _surface_ok(stage, edit, width, length, value):
    for face, surface in _surfaces(stage):
        close = lambda actual, expected: isclose(actual, expected, abs_tol=1e-8, rel_tol=0)
        if edit in ('blind_depth', 'horizontal_fillet') and surface.GetType() == GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            center = cylinder.Location()
            direction = cylinder.Axis().Direction()
            if edit == 'blind_depth':
                box = features._bounds(face)
                if close(hypot(center.X() - 30, center.Y() - 30), 0) and close(cylinder.Radius(), 1) and close(box[2], 12 - value):
                    return True
            elif (close(abs(direction.X()), 1) and close(cylinder.Radius(), value)
                  and close(center.Y(), length - value) and close(center.Z(), 12 - value)):
                return True
        if surface.GetType() == GeomAbs_Plane:
            a, b, c, d = surface.Plane().Coefficients()
            if edit == 'oblique_planar_cut' and close(a, 0) and close(abs(b), 1 / sqrt(2)) and close(b, c):
                if close(-d / b, length + 12 - value):
                    return True
            if edit == 'hole_free_contour' and close(c, 0) and abs(a) > .5 and close(d, 0):
                if close(-length * b / a, value):
                    return True
    return False


def _prepare(spec):
    before, after, trigger, downstream, width, length, original = _documents(spec)
    prior = model.evaluate(before)
    exact = model.evaluate(after)
    old, new = witness(prior.stage), witness(exact.stage)
    require(prior.measure['valid'] and exact.measure['valid'], f'{spec.id}: invalid exact endpoint')
    require((old == new) == (spec.edit in EQUAL), f'{spec.id}: unexpected full-rebuild equality')
    if spec.edit in CHANGED:
        # Inspect the edited feature independently from any subsequent overlap.
        left, right = prior.features[trigger].stage, exact.features[trigger].stage
        left_measure, right_measure = features.measure(left), features.measure(right)
        require(left.shape.ShapeType() == right.shape.ShapeType() and left_measure['faces'] == right_measure['faces']
                and left_measure['bounds'] == right_measure['bounds'], f'{spec.id}: topology or physical box changed')
        delta = left_measure['volume'] - right_measure['volume']
        expected = {'blind_depth': pi / 2, 'oblique_planar_cut': width * (2.5**2 - 2**2) / 2,
                    'horizontal_fillet': width * (2.5**2 - 2**2) * (1 - pi/4),
                    'hole_free_contour': .5 * length * 12 / 2}[spec.edit]
        require(isclose(delta, expected, abs_tol=1e-6, rel_tol=0), f'{spec.id}: analytic volume mismatch')
        require(_surface_ok(left, spec.edit, width, length, 2.) and _surface_ok(right, spec.edit, width, length, 2.5),
                f'{spec.id}: analytic physical support mismatch')
    if spec.edit == 'parameter_return':
        returned = model.evaluate(original)
        require(witness(returned.stage) == witness(exact.features[trigger].stage),
                f'{spec.id}: the original parameter value did not restore the trigger body')
    return Prepared(spec, prior, exact, old, new, trigger, tuple(item.id for item in downstream))


def _recomputed(evaluation):
    return tuple(step.name for step in evaluation.profile[2:-1] if not step.reused)


def _action(case, mode, *, verify_exact=False):
    compare = model.compare_output_ports
    decisions = Counter()
    gate_events = []
    clock = 0

    def discard(*args, **kwargs):
        compare(*args, **kwargs)
        return query.PortDecision.UNKNOWN

    def observe(*args, **kwargs):
        nonlocal clock
        started = perf_counter_ns()
        result = _eager(*args, **kwargs) if mode == 'observed_eager' else compare(*args, **kwargs)
        elapsed = perf_counter_ns() - started
        clock += elapsed
        decisions[result.value] += 1
        gate_events.append({'decision': result.value, 'ms': elapsed / 1e6})
        return result if mode == 'profile' else query.PortDecision.UNKNOWN

    def evaluate():
        started = perf_counter_ns()
        result = model.evaluate(case.exact.document, previous=case.prior)
        return result, (perf_counter_ns() - started) / 1e6

    if mode == 'gate':
        result, elapsed = evaluate()
    else:
        operation = {'eager': _eager, 'discard': discard}.get(mode, observe)
        with patch.object(model, 'compare_output_ports', operation):
            result, elapsed = evaluate()
    require(result.measure == case.exact.measure and result.document == case.exact.document,
            f'{case.spec.id}/{mode}: measure or authored document changed')
    if verify_exact:
        require(witness(result.stage) == case.final_witness, f'{case.spec.id}/{mode}: literal geometry or named evidence changed')
    ids = _recomputed(result)
    gated = mode in ('gate', 'profile') and case.spec.edit in EQUAL
    require(case.trigger_id in ids and all((feature in ids) != gated for feature in case.downstream_ids),
            f'{case.spec.id}/{mode}: the evaluated logical work differed from the registered edit')
    return elapsed, {'features': ids, 'decisions': dict(decisions), 'gate_ms': clock / 1e6,
                     'whole_edit_ms': elapsed, 'share_percent': 100 * clock / (elapsed * 1e6), 'gate_events': gate_events}


def _mean(values):
    return sum(values) / len(values)


def _difference(order, sample):
    eag = _mean([value for key, value in zip(order, sample, strict=True) if key == 'A'])
    alt = _mean([value for key, value in zip(order, sample, strict=True) if key == 'B'])
    return alt - eag, 100 * (alt - eag) / eag


def _paired_rows(rows, field):
    differences = [_difference(row['order'], row[field]) for row in rows]
    return {'ms': _paired([item[0] for item in differences]), 'percent': _paired([item[1] for item in differences])}


def _stats(samples):
    stats = summary(samples)
    if len(samples) < 20:
        del stats['p95_ms']
    return stats


def _warm(case):
    for mode in ('eager', 'gate'):
        _action(case, mode, verify_exact=True)


def _experiment(spec, blocks, max_blocks):
    case = _prepare(spec)
    _warm(case)
    rows = []
    target = blocks
    while True:
        for i in range(len(rows), target):
            order = 'ABBA' if i % 2 == 0 else 'BAAB'
            arms = ('comparison', 'control') if i % 2 == 0 else ('control', 'comparison')
            block = {'order': order, 'first': arms[0]}
            for arm in arms:
                block[arm] = [_action(case, 'gate' if arm == 'comparison' and key == 'B' else 'eager',
                                      verify_exact=i == target - 1)[0] for key in order]
            rows.append(block)
        aa = _paired_rows(rows, 'control')
        aa_range = aa['percent']['bootstrap_interval_95']
        # Precision-only extension. No A/B result is consulted before stopping.
        if target == max_blocks or aa_range[0] >= -3 and aa_range[1] <= 3:
            break
        target = min(target + 4, max_blocks)
    require(witness(case.prior.stage) == case.prior_witness, f'{spec.id}: authoritative previous state mutated')
    effect = _paired_rows(rows, 'comparison')
    timings = {name: _stats([value for row in rows for key, value in zip(row['order'], row['comparison'], strict=True)
                             if key == code]) for name, code in (('eager', 'A'), ('gate', 'B'))}
    clean = all(stats['max_ms'] <= 3 * stats['p50_ms'] for stats in timings.values())
    aa_ok = aa_range[0] >= -3 and aa_range[1] <= 3 and aa_range[0] <= 0 <= aa_range[1]
    qualified = clean and aa_ok and effect['percent']['bootstrap_interval_95'][1] <= 5
    profiles = [_action(case, 'profile', verify_exact=True)[1] for _ in range(3)]
    downstream_ms = sum(step.elapsed_ms for step in case.exact.profile if step.name in case.downstream_ids)
    prior_ms = sum(step.elapsed_ms for step in case.prior.profile if step.name in case.downstream_ids)
    gate_ms = median(row['gate_ms'] for row in profiles)
    return {'fixture': spec.id, 'cpu': _A6_AFFINITY, 'blocks': len(rows), 'timings': timings, 'effect': effect, 'aa': aa,
            'aa_within_3_percent_and_includes_zero': aa_ok, 'no_tail_above_three_times_median': clean,
            'changed_upper_ci_at_most_five_percent': qualified if spec.edit in CHANGED else None,
            'whole_eval_body_sha256': sha256(case.final_witness.body).hexdigest(),
            'observed_previous_rebuild_downstream_ms': prior_ms, 'observed_full_rebuild_downstream_ms': downstream_ms,
            'observed_downstream_to_gate_ratio': prior_ms / gate_ms if gate_ms else None,
            'profiles': profiles, 'rows': rows}


def _init_worker(assigned):
    global _A6_AFFINITY
    _A6_AFFINITY = _configure(1, (assigned.get(),))


def _oblique(blocks, holes, cpu):
    global _A6_AFFINITY
    _A6_AFFINITY = _configure(1, (cpu,))
    case = _prepare(Spec('large', holes, 'oblique_planar_cut', 0))
    _warm(case)
    rows = []
    for i in range(blocks):
        order = 'ABBA' if i % 2 == 0 else 'BAAB'
        check = i == blocks - 1
        if i % 2:
            gated, gate = _action(case, 'gate', verify_exact=check)
        unobserved = [_action(case, 'eager' if key == 'A' else 'discard', verify_exact=i == blocks - 1)
                      for key in order]
        if i % 2 == 0:
            gated, gate = _action(case, 'gate', verify_exact=check)
        observer_order = ('observed_eager', 'observed_discard') if i % 2 == 0 else ('observed_discard', 'observed_eager')
        observed = {mode: _action(case, mode, verify_exact=i == blocks - 1)[1] for mode in observer_order}
        base = _mean([result[0] for key, result in zip(order, unobserved, strict=True) if key == 'A'])
        discarded = _mean([result[0] for key, result in zip(order, unobserved, strict=True) if key == 'B'])
        gate_work = observed['observed_discard']['gate_ms'] - observed['observed_eager']['gate_ms']
        require(len({result[1]['features'] for result in unobserved} | {gate['features'],
                    *(item['features'] for item in observed.values())}) == 1,
                'Observer or discarded decision changed logical feature work')
        rows.append({'order': order, 'ab': [result[0] for result in unobserved], 'eager_ms': base,
                     'discard_ms': discarded, 'gate_ms': gated, 'observed': observed,
                     'observer_adjusted_gate_cost_ms': gate_work, 'whole_discard_minus_eager_ms': discarded - base,
                     'real_minus_discard_ms': gated - discarded,
                     'unexplained_residual_ms': discarded - base - gate_work})
    fields = ('observer_adjusted_gate_cost_ms', 'whole_discard_minus_eager_ms', 'real_minus_discard_ms',
              'unexplained_residual_ms')
    return {'fixture': case.spec.id, 'blocks': blocks, 'cpu': _A6_AFFINITY, 'same_logical_actions_and_geometry': True,
            'observed_gate_share_percent': median(100 * row['observer_adjusted_gate_cost_ms'] /
                row['observed']['observed_discard']['whole_edit_ms'] for row in rows),
            'paired_ms': {name: _paired([row[name] for row in rows]) for name in fields}, 'rows': rows}


def _break_even(results, plate, length):
    equal = [results[f'{plate}/{edit}/{length}']['effect']['ms']['samples'] for edit in EQUAL]
    changed = [results[f'{plate}/{edit}/{length}']['effect']['ms']['samples'] for edit in CHANGED]

    def threshold(benefit, overhead):
        cost = max(0., overhead)
        return cost / (benefit + cost) if benefit > 0 else None

    benefit = -_mean([median(values) for values in equal])
    cost = _mean([median(values) for values in changed])
    rng = Random(1729)
    distribution = []
    for _ in range(5000):
        saved = -_mean([median(rng.choices(values, k=len(values))) for values in equal])
        added = _mean([median(rng.choices(values, k=len(values))) for values in changed])
        estimate = threshold(saved, added)
        if estimate is not None:
            distribution.append(estimate)
    distribution.sort()
    # A finite interval cannot be reported if almost all resamples lost benefit.
    interval = [distribution[int(len(distribution) * p)] for p in (.025, .975)] if distribution else None
    cases = [results[f'{plate}/{edit}/{length}'] for edit in (*EQUAL, *CHANGED)]
    return {'mean_equal_class_median_saving_ms': benefit, 'mean_changed_class_median_cost_ms': cost,
            'break_even_equal_fraction': threshold(benefit, cost), 'conditional_95_interval_given_positive_benefit': interval,
            'resamples_without_positive_benefit': 5000 - len(distribution),
            'all_position_controls_qualified': all(result['aa_within_3_percent_and_includes_zero'] for result in cases),
            'all_tail_checks_qualified': all(result['no_tail_above_three_times_median'] for result in cases)}


def run(blocks, max_blocks, slots, holes, diagnostic_blocks, only):
    require(not references.uses_native_history(), 'A6 measures the bounded Python history backend')
    cpus = physical_cpus(slots)
    require(len(cpus) == slots, 'Requested disjoint physical CPU slots are unavailable')
    specs = [Spec(plate, holes, edit, length) for plate in ('small', 'large')
             for edit in (*EQUAL, *CHANGED) for length in SUFFIX_LENGTHS if not only or edit == only]
    # Dispatch the estimated largest cases first so low-cost cases can fill the
    # end of the parallel run. All modes for one case stay on its assigned core.
    specs.sort(key=lambda spec: (spec.plate == 'large', spec.downstream), reverse=True)
    context = get_context('spawn')
    results = {}
    assigned = context.Queue()
    try:
        for cpu in cpus:
            assigned.put(cpu)
        with ProcessPoolExecutor(max_workers=slots, mp_context=context, initializer=_init_worker, initargs=(assigned,)) as pool:
            cases = {pool.submit(_experiment, spec, blocks, max_blocks): spec.id for spec in specs}
            for future in as_completed(cases):
                name = cases[future]
                results[name] = future.result()
                print(f'{len(results)}/{len(specs)} {name} gecontroleerd', flush=True)
    finally:
        assigned.close()
        assigned.join_thread()
    attribution = _oblique(diagnostic_blocks, holes, cpus[0]) if diagnostic_blocks else None
    economics = {f'{plate}/{length}': _break_even(results, plate, length)
                 for plate in ('small', 'large') for length in SUFFIX_LENGTHS} if not only else {}
    root = Path(__file__).parent
    files = ('benchmark_output_ports_a6.py', 'benchmark_output_ports_a4.py', 'benchmark_output_ports_audit.py',
             'output_port_oracle.py', 'model.py', 'query.py', 'features.py', 'references.py', 'fixtures.py')
    return {'host': machine_info(), 'kernel': kernel_identity(), 'sources_sha256': {name: _body_digest(root / name) for name in files},
            'protocol': {'initial_blocks_per_cell': blocks, 'max_blocks_per_cell': max_blocks,
                         'extension': 'four blocks when the A/A 95% interval falls outside +/-3%; A/B hidden until stopping',
                         'parallel_cpu_slots': slots, 'one_native_thread_per_cell': True,
                         'orders': ['ABBA', 'BAAB'], 'all_eager_position_control_per_block': True,
                         'literal_verification': 'each arm at warm-up and final block; full exact measures on every offer',
                         'diagnostic_uses_one_separate_physical_cpu': True,
                         'deterministic_geometry': 'small 120×72 and large 1200×80, 12 mm thick; non-contour large has through holes',
                         'large_through_holes': holes, 'bootstrap_resamples': 5000, 'bootstrap_seed': 1729},
            'cases': dict(sorted(results.items())), 'oblique_observer_control': attribution, 'break_even': economics}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, default=12)
    parser.add_argument('--max-blocks', type=int, default=16)
    parser.add_argument('--slots', type=int, default=8)
    parser.add_argument('--holes', type=int, default=150)
    parser.add_argument('--diagnostic-blocks', type=int, default=20)
    parser.add_argument('--only', choices=(*EQUAL, *CHANGED))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.blocks, args.slots, args.holes) < 1 or args.diagnostic_blocks < 0 or args.max_blocks < args.blocks:
        parser.error('Positive blocks, max-blocks >= blocks, positive slots/holes and nonnegative diagnostic-blocks required')
    report = run(args.blocks, args.max_blocks, args.slots, args.holes, args.diagnostic_blocks, args.only)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
