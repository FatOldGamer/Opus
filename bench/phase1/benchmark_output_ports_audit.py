"""Exercise same-bounds cutoffs with matched A/A timing controls."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from itertools import permutations
import json
from math import hypot, isclose, pi
from pathlib import Path
from random import Random
from statistics import median
import sys
from unittest.mock import patch

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.TopAbs import TopAbs_FACE
from OCP.TopoDS import TopoDS

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import features, fixtures, model, query, references
from .benchmark_output_ports import Case, FILLET, PROBE, _body_digest, _brep, _cases, _edit, _one_edit, _verify_evaluation
from .cpu_topology import physical_cpus
from .planner_worker import _configure
from .verify import require, summary


_ORDERS = tuple(permutations(('eager', 'eager_control', 'cutoff')))
_BOOTSTRAP_RESAMPLES = 5_000


def _blind_cylinder(stage, expected):
    faces = features._shape_index(stage.shape, TopAbs_FACE)
    for i in range(1, faces.Size() + 1):
        face = faces.FindKey(i)
        adaptor = BRepAdaptor_Surface(TopoDS.Face(face))
        if adaptor.GetType() == GeomAbs_Cylinder:
            cylinder = adaptor.Cylinder()
            point = cylinder.Location()
            if (hypot(point.X() - expected[0], point.Y() - expected[1]) <= 1e-8
                    and isclose(cylinder.Radius(), expected[2], abs_tol=1e-9, rel_tol=0)):
                box = features._bounds(face)
                if isclose(box[5] - box[2], 2., abs_tol=1e-8, rel_tol=0):
                    return True
    return False


def _same_topology_cases(holes):
    if holes:
        stock = fixtures.plate(holes)
        fixtures.plate_oracle(model.evaluate(stock), holes)
    else:
        template = model.new_document()
        stock = replace(template, features=template.features[:1])
    fillet = model.Feature(FILLET, 'fillet', (('radius', 2.),), 'rear_top')

    def full(x, diameter):
        hole = model.Feature(PROBE, 'hole', (('x', x), ('y', 30.), ('diameter', diameter), ('depth', 2.)), 'face')
        return model.evaluate(replace(stock, features=(*stock.features, hole, fillet)))

    prior = full(30., 2.)
    cases = {}
    for label, x, diameter in (('move_10_mm', 40., 2.), ('diameter_plus_0_5_mm', 30., 2.5)):
        fresh = full(x, diameter)
        ports = query.output_ports(fresh.stage)
        case = Case(prior, fresh, False, ports, _brep(fresh.stage))
        new, old = case.gate_stages
        require(ports is not None and prior.measure['valid'] and fresh.measure['valid'], 'Invalid exact fixture')
        for candidate, previous in ((new, old), (fresh.stage, prior.stage)):
            require(candidate.shape.ShapeType() == previous.shape.ShapeType() and
                    features._shape_index(candidate.shape, TopAbs_FACE).Size() ==
                    features._shape_index(previous.shape, TopAbs_FACE).Size() and
                    features._bounds(candidate.shape) == features._bounds(previous.shape) and
                    _brep(candidate) != _brep(previous), 'The native bodies did not retain topology and bounds with different B-reps')
        require(_blind_cylinder(new, (x, 30., diameter / 2)) and _blind_cylinder(old, (30., 30., 1.)),
                'OCCT cylindrical surface does not match the independent center, radius and depth')
        volume_lost = prior.measure['volume'] - fresh.measure['volume']
        require(isclose(volume_lost, 2 * pi * ((diameter / 2)**2 - 1), abs_tol=1e-6, rel_tol=0),
                'Full rebuild did not lose the expected material')
        cases[label] = case
    return cases


def _paired(values):
    random = Random(1729)
    boot = sorted(median(random.choices(values, k=len(values))) for _ in range(_BOOTSTRAP_RESAMPLES))
    return {'median': median(values), 'bootstrap_interval_95': [boot[125], boot[4874]], 'samples': values}


def _verify_gate(case):
    compare, certify = model.compare_output_ports, model.output_ports
    decisions = Counter()
    certifications = 0

    def observe(*args, **kwargs):
        decision = compare(*args, **kwargs)
        decisions[decision.value] += 1
        return decision

    def count(stage):
        nonlocal certifications
        certifications += 1
        return certify(stage)

    with (patch.object(model, 'compare_output_ports', observe), patch.object(model, 'output_ports', count)):
        result = _edit(case)
    _verify_evaluation(case, result, cutoff=True)
    return {'decisions': dict(decisions), 'exact_serializations': certifications}


def _benchmark(case, trials):
    before = _brep(case.prior.stage)
    rows = []
    for mode in ('eager', 'cutoff'):
        _verify_evaluation(case, _one_edit(case, mode)[0], cutoff=mode == 'cutoff')
    for trial in range(trials):
        order = _ORDERS[trial % len(_ORDERS)]
        row = {'order': order}
        for mode in order:
            cutoff = mode == 'cutoff'
            result, row[f'{mode}_ms'] = _one_edit(case, 'cutoff' if cutoff else 'eager')
            _verify_evaluation(case, result, cutoff=cutoff)
        rows.append(row)
    require(_brep(case.prior.stage) == before, 'Previous exact body changed during qualification')

    def effects(mode):
        ms = [row[f'{mode}_ms'] - row['eager_ms'] for row in rows]
        percent = [100 * value / row['eager_ms'] for value, row in zip(ms, rows, strict=True)]
        return {'difference_ms': _paired(ms), 'difference_percent': _paired(percent)}

    effect, noise = effects('cutoff'), effects('eager_control')
    lower, upper = effect['difference_percent']['bootstrap_interval_95']
    timing = {name: summary([row[f'{name}_ms'] for row in rows]) for name in ('eager', 'eager_control', 'cutoff')}
    high_tails = {name: row['max_ms'] / row['p50_ms'] for name, row in timing.items()}
    return {'independent_edit_cases': 1, 'repetitions': trials, 'timing': timing, 'cutoff_vs_eager': effect,
            'aa_vs_eager': noise, 'aa_point_inside_effect_interval': lower <= noise['difference_percent']['median'] <= upper,
            'aa_interval_includes_zero': noise['difference_percent']['bootstrap_interval_95'][0] <= 0 <=
            noise['difference_percent']['bootstrap_interval_95'][1],
            'changed_paired_p50_upper_95_within_5_percent': upper <= 5 if not case.equal else None,
            'maximum_over_median': high_tails, 'max_over_median_above_3': any(ratio > 3 for ratio in high_tails.values()),
            'gate': _verify_gate(case), 'full_rebuild_brep_sha256': sha256(case.final_brep).hexdigest(),
            'literal_full_body_and_port_parity': True, 'rows': rows}


def run(suite, trials, holes, threads):
    native = references.uses_native_history()
    require(native == (suite == 'native-small'), 'Use the native history module only for --suite native-small')
    cpus = physical_cpus(threads)
    require(len(cpus) == threads, 'The requested physical core count is unavailable')
    affinity = _configure(threads, cpus)
    rows = {}
    with features.planned_hole_batches(threads):
        for count in ((0,) if native else (0, holes)):
            cases = _cases(count) if native else _same_topology_cases(count)
            for case, edit in cases.items():
                name = f'{"small" if not count else f"plate_{count}"}_{case}'
                rows[name] = _benchmark(edit, trials)
                print(f'{name} gecontroleerd', flush=True)
    root = Path(__file__).parent
    files = ('benchmark_output_ports_audit.py', 'benchmark_output_ports.py', 'model.py', 'features.py', 'query.py', 'references.py')
    sources = {name: _body_digest(root / name) for name in files}
    if native:
        binary = Path(sys.modules['_opus_reference_history'].__file__)
        sources[binary.name] = _body_digest(binary)
    return {'protocol': {'suite': suite, 'plate_through_holes': holes if not native else None, 'trials': trials,
                         'orders': _ORDERS, 'bootstrap_resamples': _BOOTSTRAP_RESAMPLES, 'bootstrap_seed': 1729,
                         'eager_control': 'same policy, exact action and prebuilt previous stage as eager',
                         'history_backend': 'native_on_demand' if native else 'python_eager'},
            'environment': machine_info(), 'kernel': kernel_identity(), 'affinity': affinity,
            'sources_sha256': sources, 'cases': rows}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=('same-topology', 'native-small'), default='same-topology')
    parser.add_argument('--trials', type=int, default=25)
    parser.add_argument('--holes', type=int, default=150)
    parser.add_argument('--threads', type=int, default=4, choices=(1, 2, 4, 8))
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    if min(options.trials, options.holes) < 1:
        parser.error('Trials and holes must be positive')
    data = run(options.suite, options.trials, options.holes, options.threads)
    with options.output.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
