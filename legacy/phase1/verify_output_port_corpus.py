"""Check real OCCT cutoff decisions against independently rebuilt exact stages."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import sha256
import json
from math import isclose, pi
from pathlib import Path
from unittest.mock import patch

from OCP.Precision import Precision
from OCP.TopAbs import TopAbs_FACE

from phase0.model import kernel_identity

from . import features, model, query, references
from .benchmark_output_ports import _body_digest, _brep
from .sketch import Point, Sketch
from .verify import require


_TOLERANCE_FACTORS = (.01, .1, .25, .75, 1., 1.25, 2., 4., 10.)
_HEIGHT = 12.
_EXACT_DECISIONS = ('equal', 'different_exact')


@dataclass(frozen=True)
class Witness:
    brep: bytes
    ports: query.OutputPorts


def _witness(stage):
    ports = query.output_ports(stage)
    require(ports is not None, 'The independently rebuilt stage has incomplete exact evidence')
    return Witness(_brep(stage), ports)


def _stock(corners, identifier='Stock'):
    points = tuple(Point(name, x, y) for name, (x, y) in zip('ABCD', corners, strict=True))
    extrusion = model.Feature(identifier, 'extrude', (('height', _HEIGHT),))
    return model.Document('Exact output corpus', (), Sketch(points), tuple('ABCD'), (extrusion,))


def _rectangle(width, depth):
    return ((0., 0.), (width, 0.), (width, depth), (0., depth))


def _hole(name, x, y, depth=2.):
    return model.Feature(name, 'hole', (('x', x), ('y', y), ('diameter', 2.), ('depth', depth)), 'face')


def _documents(kind, i):
    width = 90 + i / 8
    depth = 60 + (i % 23) / 8
    corners = _rectangle(width, depth)
    stock = _stock(corners)
    factor = _TOLERANCE_FACTORS[i % len(_TOLERANCE_FACTORS)]
    delta = factor * Precision.Confusion_s()
    sign = -1 if i % 2 else 1
    data = {'index': i, 'stock_width_mm': width, 'stock_depth_mm': depth, 'edit': kind}

    if kind == 'planar_skew':
        left = 2. + (i % 19) / 8
        old = _stock((*corners[:3], (left, depth)))
        new = _stock((*corners[:3], (left + sign * delta, depth)))
        data.update(tolerance_factor=factor, delta_mm=sign * delta,
                    expected_volume_mm3=(width - (left + sign * delta) / 2) * depth * _HEIGHT)
        return old, new, data

    if kind == 'blind_depth':
        x, y = 12. + (i % 11) / 8, 15. + (i % 7) / 8
        original_depth = 2. + (i % 17) / 8
        new_depth = original_depth + sign * delta
        old = replace(stock, features=(*stock.features, _hole('Blind', x, y, original_depth)))
        new = replace(stock, features=(*stock.features, _hole('Blind', x, y, new_depth)))
        data.update(tolerance_factor=factor, delta_mm=sign * delta,
                    expected_volume_mm3=width * depth * _HEIGHT - pi * new_depth)
        return old, new, data

    first = _hole('Outside A', 'probe_x', 8.)
    second = _hole('Outside B', width + 60., 16.)
    fillet = model.Feature('Dependent fillet', 'fillet', (('radius', 1.),), 'rear_top')
    old = replace(stock, parameters=(('probe_x', width + 30.),), features=(*stock.features, first, second, fillet))
    if kind == 'parameter':
        new = model.update_parameter(old, 'probe_x', width + 36. + i / 8)
    elif kind == 'suppress':
        new = replace(old, features=(*stock.features, replace(first, suppressed=True), second, fillet))
    else:
        new = replace(old, features=(*stock.features, second, first, fillet))
    return old, new, data


def _same_size(left, right):
    return (left.shape.ShapeType() == right.shape.ShapeType() and
            features._shape_index(left.shape, TopAbs_FACE).Size() == features._shape_index(right.shape, TopAbs_FACE).Size() and
            features._bounds(left.shape) == features._bounds(right.shape))


def _gate_row(label, left, right, new, old, decision, certs):
    evidence_equal = new == old
    return {'feature': label, 'oracle_equal': evidence_equal, 'decision': decision.value,
            'certifications': certs, 'same_type_face_count_and_bounds': _same_size(left, right),
            'body_different': new.brep != old.brep, 'references_different': new.ports.references != old.ports.references,
            'origins_different': new.ports.origins != old.ports.origins,
            'history_different': new.ports.history != old.ports.history,
            'old_body_sha256': sha256(old.brep).hexdigest(), 'new_body_sha256': sha256(new.brep).hexdigest()}


def _sequence(old_document, new_document, definition):
    previous = model.evaluate(old_document)
    fresh = model.evaluate(new_document)
    old_outputs = {id(item.stage): name for name, item in previous.features.items()}
    expected_body = _witness(fresh.stage)
    prior_body = _witness(previous.stage)
    decisions = []
    compare, certify = model.compare_output_ports, model.output_ports

    def observe(left, right, new_cache, old_cache, **kwargs):
        certifications = 0

        def exact(stage):
            nonlocal certifications
            certifications += 1
            return certify(stage)

        outcome = compare(left, right, new_cache, old_cache, certify=exact)
        name = old_outputs[id(right)]
        independent = fresh.features[name].stage
        new, old = _witness(independent), _witness(right)
        comparison = _gate_row(name, independent, right, new, old, outcome, certifications)
        comparison['candidate_matches_rebuild'] = _witness(left) == new
        decisions.append(comparison)
        return outcome

    with patch.object(model, 'compare_output_ports', observe):
        actual = model.evaluate(new_document, previous=previous)
    oracle_matches = actual.measure == fresh.measure and _witness(actual.stage) == expected_body
    require(_witness(previous.stage) == prior_body, 'The retained snapshot changed on incremental evaluation')
    if 'expected_volume_mm3' in definition:
        require(isclose(fresh.measure['volume'], definition['expected_volume_mm3'], rel_tol=0, abs_tol=1e-6),
                'The independent analytical model does not agree with the exact full-rebuild volume')
    return {**definition, 'oracle_matches': oracle_matches, 'equal_final_output': prior_body == expected_body,
            'gate_decisions': decisions}


def _metadata(kind, i):
    corners = _rectangle(62. + i / 8, 38. + i / 16)
    old = model.evaluate(_stock(corners)).stage
    if kind == 'origin':
        new = model.evaluate(_stock(corners, identifier=f'Other stock {i}')).stage
    else:
        new = model.evaluate(_stock(corners)).stage
        if kind == 'reference':
            new = replace(new, refs={**new.refs, 'rear_top': new.refs['front_top']})
        else:
            new = replace(new, ancestry={**new.ancestry, 'control_history': i + 1})
    expected, baseline = _witness(new), _witness(old)
    require(expected.brep == baseline.brep and expected != baseline, 'This metadata control changed geometry or lacked evidence')
    certifications = 0

    def certify(stage):
        nonlocal certifications
        certifications += 1
        return query.output_ports(stage)

    decision = query.compare_output_ports(new, old, query.OutputPortCache(), query.OutputPortCache(), certify=certify)
    gate = _gate_row(kind, new, old, expected, baseline, decision, certifications)
    return {'index': i, 'edit': kind, 'gate_decisions': [gate], 'control': 'direct gate on independently rebuilt OCCT geometry'}


def run(equal_count, near_count, metadata_count):
    require(not references.uses_native_history(), 'Use the registered Python baseline backend for this corpus')
    rows = []
    for kind, count in (('parameter', equal_count), ('suppress', equal_count), ('reorder', equal_count),
                        ('planar_skew', near_count), ('blind_depth', near_count)):
        for i in range(count):
            old, new, data = _documents(kind, i)
            rows.append(_sequence(old, new, data))
        print(f'{kind}: {count} volledige herberekeningen vergeleken', flush=True)
    controls = [_metadata(kind, i) for kind in ('reference', 'origin', 'history') for i in range(metadata_count)]
    production_decisions = [item for row in rows for item in row['gate_decisions']]
    control_decisions = [item for row in controls for item in row['gate_decisions']]
    decisions = production_decisions + control_decisions
    exact_equal_cases = sum(any(gate['oracle_equal'] and gate['decision'] in _EXACT_DECISIONS
                                and gate['certifications'] > 0 for gate in row['gate_decisions']) for row in rows)
    exact_near_cases = sum(row['edit'] in ('planar_skew', 'blind_depth') and any(
        not gate['oracle_equal'] and gate['same_type_face_count_and_bounds'] and gate['decision'] in _EXACT_DECISIONS
        and gate['certifications'] > 0
        for gate in row['gate_decisions']) for row in rows)
    false_equal = sum(gate['decision'] == 'equal' and not gate['oracle_equal'] for gate in decisions)
    lost_cutoffs = sum(gate['decision'] != 'equal' and gate['oracle_equal'] for gate in decisions)
    wrong_final = sum(not row['oracle_matches'] for row in rows)
    wrong_candidates = sum(not gate['candidate_matches_rebuild'] for gate in production_decisions)
    equal_output = sum(row['equal_final_output'] for row in rows)
    coverage = {}
    for kind in dict.fromkeys(row['edit'] for row in (*rows, *controls)):
        cases = [row for row in (*rows, *controls) if row['edit'] == kind]
        outcomes = [gate for row in cases for gate in row['gate_decisions']]
        coverage[kind] = {'cases': len(cases), 'decisions': dict(Counter(gate['decision'] for gate in outcomes)),
                          'body_different': sum(gate['body_different'] for gate in outcomes),
                          'references_different': sum(gate['references_different'] for gate in outcomes),
                          'origins_different': sum(gate['origins_different'] for gate in outcomes),
                          'history_different': sum(gate['history_different'] for gate in outcomes)}
    root = Path(__file__).parent
    source_names = ('verify_output_port_corpus.py', 'benchmark_output_ports.py', 'query.py', 'features.py', 'model.py',
                    'sketch.py', 'references.py')
    return {'kernel': kernel_identity(), 'sources_sha256': {name: _body_digest(root / name) for name in source_names},
            'protocol': {'geometry_tolerance_mm': Precision.Confusion_s(), 'tolerance_factors': _TOLERANCE_FACTORS,
                         'oracle': 'independent full rebuilds, literal OCCT B-reps, exact named references, provenance and history',
                         'qualification_counts_exclude_direct_controls': True},
            'summary': {'sequence_edits': len(rows), 'direct_controls': len(controls), 'real_exact_equal_cases': exact_equal_cases,
                        'real_same_size_exact_near_miss_cases': exact_near_cases, 'false_equal': false_equal,
                        'lost_eligible_cutoffs': lost_cutoffs, 'wrong_final_outputs': wrong_final,
                        'wrong_gate_candidates': wrong_candidates,
                        'edits_with_equal_final_output': equal_output, 'equal_final_output_fraction': equal_output / len(rows),
                        'equal_final_without_gate': sum(row['equal_final_output'] and not row['gate_decisions'] for row in rows),
                        'production_gate_decisions': dict(Counter(gate['decision'] for gate in production_decisions)),
                        'control_gate_decisions': dict(Counter(gate['decision'] for gate in control_decisions)),
                        'all_200_each_safety_met': exact_equal_cases >= 200 and exact_near_cases >= 200 and
                        false_equal == 0 and wrong_final == 0 and wrong_candidates == 0},
            'coverage': coverage, 'rows': rows, 'metadata_controls': controls}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--per-equal-family', type=int, default=72)
    parser.add_argument('--per-near-family', type=int, default=108)
    parser.add_argument('--per-metadata-family', type=int, default=12)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.per_equal_family, args.per_near_family, args.per_metadata_family) < 1:
        parser.error('Family sizes must be positive')
    report = run(args.per_equal_family, args.per_near_family, args.per_metadata_family)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(report['summary'], indent=2))
    if args.per_near_family >= 100 and args.per_equal_family >= 67 and not report['summary']['all_200_each_safety_met']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
