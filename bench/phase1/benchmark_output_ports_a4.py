"""Measure same-size native geometry changes in matched ABBA and A/A blocks."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from math import hypot, isclose, pi, sqrt
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
from OCP.TopAbs import TopAbs_FACE
from OCP.TopoDS import TopoDS

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import features, fixtures, model, query
from .benchmark_output_ports import _body_digest, _eager
from .benchmark_output_ports_audit import _paired
from .cpu_topology import physical_cpus
from .output_port_oracle import witness
from .planner_worker import _configure
from .sketch import Point, Sketch
from .verify import require, summary


@dataclass(frozen=True)
class Edit:
    prior: model.Evaluation
    target: model.Document
    expected: model.Evaluation
    prior_witness: object
    expected_witness: object
    geometry: dict


def _surfaces(stage):
    faces = features._shape_index(stage.shape, TopAbs_FACE)
    for i in range(1, faces.Size() + 1):
        face = faces.FindKey(i)
        yield face, BRepAdaptor_Surface(TopoDS.Face(face))


def _close(value, target, tolerance=1e-8):
    return isclose(value, target, abs_tol=tolerance, rel_tol=0)


def _blind_floor(stage, depth):
    for face, surface in _surfaces(stage):
        if surface.GetType() == GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            center = cylinder.Location()
            if _close(hypot(center.X() - 30, center.Y() - 30), 0) and _close(cylinder.Radius(), 1):
                box = features._bounds(face)
                if _close(box[2], 12 - depth) and _close(box[5], 12):
                    return True
    return False


def _bevel_plane(stage, setback):
    for _, surface in _surfaces(stage):
        if surface.GetType() == GeomAbs_Plane:
            a, b, c, d = surface.Plane().Coefficients()
            if (_close(a, 0) and _close(abs(b), 1 / sqrt(2)) and _close(b, c)
                    and _close(-d / b, 80 + 12 - setback)):
                return True
    return False


def _horizontal_fillet(stage, radius):
    for _, surface in _surfaces(stage):
        if surface.GetType() == GeomAbs_Cylinder:
            cylinder = surface.Cylinder()
            direction = cylinder.Axis().Direction()
            center = cylinder.Location()
            if (_close(abs(direction.X()), 1) and _close(cylinder.Radius(), radius)
                    and _close(center.Y(), 72 - radius) and _close(center.Z(), 12 - radius)):
                return True
    return False


def _oblique_profile(stage, inset):
    for _, surface in _surfaces(stage):
        if surface.GetType() == GeomAbs_Plane:
            a, b, c, d = surface.Plane().Coefficients()
            if _close(c, 0) and abs(a) > .5 and _close(-72 * b / a, inset) and _close(d, 0):
                return True
    return False


def _edit(prior, target, expected_loss, inspect, description):
    before = model.evaluate(prior)
    after = model.evaluate(target)
    old, new = witness(before.stage), witness(after.stage)
    require(before.measure['valid'] and after.measure['valid'] and old.body != new.body,
            'Both endpoints require a valid, genuinely different OCCT solid')
    require(before.measure['bounds'] == after.measure['bounds'] and before.measure['faces'] == after.measure['faces'],
            'The changed fixture must retain all measured box coordinates and the face count')
    require(before.stage.shape.ShapeType() == after.stage.shape.ShapeType() and
            features._bounds(before.stage.shape) == features._bounds(after.stage.shape),
            'The changed fixture must retain the exact coarse bounds and shape type')
    require(_close(before.measure['volume'] - after.measure['volume'], expected_loss, tolerance=1e-6),
            'The material removed differs from the independent analytical oracle')
    require(inspect(before.stage, 2.) and inspect(after.stage, 2.5), 'A physical face differs from the analytic geometry')
    return Edit(before, target, after, old, new, {'oracle': description, 'expected_removed_mm3': expected_loss,
                                                'same_exact_bounds_and_topology': True})


def _fixtures(holes):
    large = fixtures.plate(holes)
    fixtures.plate_oracle(model.evaluate(large), holes)
    small_source = model.new_document()
    small = replace(small_source, features=small_source.features[:1])

    def blind(depth):
        hole = model.Feature('Blinde boring', 'hole', (('x', 30.), ('y', 30.), ('diameter', 2.), ('depth', depth)), 'face')
        return replace(large, features=(*large.features, hole))

    def edge(stock, kind, value):
        dimension = 'radius' if kind == 'fillet' else 'distance'
        feature = model.Feature(kind, kind, ((dimension, value),), 'rear_top')
        return replace(stock, features=(*stock.features, feature))

    def contour(inset):
        coordinates = ((0., 0.), (120., 0.), (120., 72.), (inset, 72.))
        points = tuple(Point(name, x, y) for name, (x, y) in zip('ABCD', coordinates, strict=True))
        return replace(small, sketch=Sketch(points), profile=tuple('ABCD'))

    return {
        'blind_depth': _edit(blind(2.), blind(2.5), pi / 2, _blind_floor, 'Cylinder extent and pi*r^2*depth'),
        'oblique_planar_cut': _edit(edge(large, 'chamfer', 2.), edge(large, 'chamfer', 2.5),
                                    1200 * (2.5**2 - 2**2) / 2, _bevel_plane,
                                    '45 degree face coefficients and triangular prism volume'),
        'horizontal_fillet': _edit(edge(small, 'fillet', 2.), edge(small, 'fillet', 2.5),
                                   120 * (2.5**2 - 2**2) * (1 - pi/4), _horizontal_fillet,
                                   'Horizontal cylindrical support and rounded rectangle volume'),
        'hole_free_contour': _edit(contour(2.), contour(2.5), .5 * 72 * 12 / 2, _oblique_profile,
                                   'Side face plane and trapezoid area times thickness'),
    }


def _verify(edit, result):
    require(result.document == edit.target and result.measure == edit.expected.measure
            and witness(result.stage) == edit.expected_witness,
            'Incremental B-rep, named subshape bytes, provenance or history differs from full rebuild')


def _timed_edit(edit, gated):
    if gated:
        started = perf_counter_ns()
        result = model.evaluate(edit.target, previous=edit.prior)
        elapsed = perf_counter_ns() - started
    else:
        with patch.object(model, 'compare_output_ports', _eager):
            started = perf_counter_ns()
            result = model.evaluate(edit.target, previous=edit.prior)
            elapsed = perf_counter_ns() - started
    _verify(edit, result)
    return elapsed / 1e6


def _instrument(edit):
    compare, certify = model.compare_output_ports, model.output_ports
    counts = Counter()
    gate_ns = certs = 0

    def observe(*args, **kwargs):
        nonlocal gate_ns
        started = perf_counter_ns()
        decision = compare(*args, **kwargs)
        gate_ns += perf_counter_ns() - started
        counts[decision.value] += 1
        return decision

    def exact(stage):
        nonlocal certs
        certs += 1
        return certify(stage)

    with patch.object(model, 'compare_output_ports', observe), patch.object(model, 'output_ports', exact):
        elapsed = _timed_edit(edit, True)
    require(counts.total() > 0 and not counts['equal'], 'Changed geometry incorrectly reused exact output')
    return {'decisions': dict(counts), 'certifications': certs, 'gate_ms': gate_ns / 1e6,
            'whole_edit_ms': elapsed, 'gate_share_percent': 100 * gate_ns / (elapsed * 1e6)}


def _measure(edit, blocks, profile_blocks):
    _timed_edit(edit, False)
    _timed_edit(edit, True)
    rows = []
    for i in range(blocks):
        order = 'ABBA' if i % 2 == 0 else 'BAAB'
        arms = ('comparison', 'control') if i % 2 == 0 else ('control', 'comparison')
        trial = {'order': order, 'first': arms[0]}
        for arm in arms:
            trial[arm] = [_timed_edit(edit, arm == 'comparison' and mode == 'B') for mode in order]
        rows.append(trial)

    def difference(arm):
        result = []
        for row in rows:
            a = sum(ms for mode, ms in zip(row['order'], row[arm], strict=True) if mode == 'A') / 2
            b = sum(ms for mode, ms in zip(row['order'], row[arm], strict=True) if mode == 'B') / 2
            result.append((b - a, 100 * (b - a) / a))
        return {'difference_ms': _paired([row[0] for row in result]),
                'difference_percent': _paired([row[1] for row in result])}

    effect, aa = difference('comparison'), difference('control')
    low, high = effect['difference_percent']['bootstrap_interval_95']
    aa_median = aa['difference_percent']['median']
    aa_low, aa_high = aa['difference_percent']['bootstrap_interval_95']
    timings = {name: summary([ms for row in rows for mode, ms in zip(row['order'], row['comparison'], strict=True)
                              if mode == key]) for name, key in (('eager', 'A'), ('gate', 'B'))}
    for stats in timings.values():
        if stats['n'] < 20:
            del stats['p95_ms']
    require(witness(edit.prior.stage) == edit.prior_witness, 'A benchmark edit mutated the previous exact state')
    profile = [_instrument(edit) for _ in range(profile_blocks)]
    clean = all(item['max_ms'] <= 3 * item['p50_ms'] for item in timings.values())
    return {'independent_edit_cases': 1, 'matched_blocks': blocks, 'geometry': edit.geometry,
            'new_body_sha256': sha256(edit.expected_witness.body).hexdigest(),
            'timings': timings, 'gate_vs_eager': effect, 'position_control': aa,
            'tail_within_3x_median': clean, 'paired_p50_upper_95_within_5_percent': high <= 5,
            'aa_median_inside_effect_interval': low <= aa_median <= high,
            'aa_median_inside_its_own_interval': aa_low <= aa_median <= aa_high,
            'aa_interval_includes_zero': aa_low <= 0 <= aa_high,
            'all_timing_criteria_met': clean and high <= 5 and low <= aa_median <= high and aa_low <= 0 <= aa_high,
            'profile': profile, 'rows': rows}


def run(blocks, profiles, holes, threads):
    cpus = physical_cpus(threads)
    require(len(cpus) == threads, 'Requested physical cores unavailable')
    affinity = _configure(threads, cpus)
    cases = {}
    with features.planned_hole_batches(threads):
        for name, edit in _fixtures(holes).items():
            cases[name] = _measure(edit, blocks, profiles)
            print(f'{name} gecontroleerd', flush=True)
    root = Path(__file__).parent
    filenames = ('benchmark_output_ports_a4.py', 'benchmark_output_ports_audit.py', 'benchmark_output_ports.py',
                 'output_port_oracle.py', 'model.py', 'features.py', 'query.py', 'references.py', 'fixtures.py', 'sketch.py')
    return {'host': machine_info(), 'kernel': kernel_identity(), 'affinity': affinity,
            'sources_sha256': {name: _body_digest(root / name) for name in filenames},
            'protocol': {'blocks': blocks, 'profile_blocks': profiles, 'large_plate_holes': holes,
                         'orders': ['ABBA', 'BAAB'], 'control': 'eager in every position in a separate matched sub-block',
                         'interval': '95% from 5000 bootstraps of the paired block medians, seed 1729',
                         'scope': 'timed whole model.evaluate; checks and profiling separate'},
            'cases': cases}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, default=20)
    parser.add_argument('--profiles', type=int, default=5)
    parser.add_argument('--holes', type=int, default=150)
    parser.add_argument('--threads', type=int, default=4, choices=(1, 2, 4, 8))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.blocks, args.profiles, args.holes) < 1:
        parser.error('Blocks, profiles and holes must be positive')
    report = run(args.blocks, args.profiles, args.holes, args.threads)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
