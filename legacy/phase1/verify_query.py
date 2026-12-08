"""Check exact query cutoff and conservative through-hole batching on real parts."""

from argparse import ArgumentParser
from dataclasses import replace
from hashlib import sha256
import json
from unittest.mock import patch

from OCP.TopAbs import TopAbs_FACE

from . import features, fixtures, model
from .query import output_ports
from .references import capture_reference
from .sketch import Point, Sketch
from .verify import require


def _hole(identifier, x, y, depth=None):
    return model.Feature(identifier, 'hole', (('x', x), ('y', y), ('diameter', 2.), ('depth', depth)))


def _recomputed(evaluation):
    return [step.name for step in evaluation.profile[2:-1] if not step.reused]


def verify_cutoff():
    document = model.new_document()
    extrude, _, fillet = document.features

    def evaluate_hole(x, y):
        return replace(document, features=(extrude, _hole('candidate', x, y, 2.), fillet))

    baseline = model.evaluate(evaluate_hole(500., 80.))
    original_ports = output_ports(baseline.stage)
    require(original_ports is not None, 'Exact final ports must be available')
    edit = evaluate_hole(400., 80.)
    incremental = model.evaluate(edit, previous=baseline)
    complete = model.evaluate(edit)
    require(_recomputed(incremental) == ['candidate'], 'An equal exact result did not stop invalidation')
    require(incremental.stage is baseline.stage and incremental.document == edit and
            incremental.measure == complete.measure and output_ports(complete.stage) == original_ports,
            'Early cutoff lost its new inputs or changed exact shape and references')

    actual_edit = evaluate_hole(30., 20.)
    changed = model.evaluate(actual_edit, previous=baseline)
    complete_changed = model.evaluate(actual_edit)
    require(_recomputed(changed) == ['candidate', fillet.id], 'A genuine B-rep change was skipped')
    require(output_ports(changed.stage) == output_ports(complete_changed.stage) and
            changed.measure == complete_changed.measure and changed.measure['volume'] < baseline.measure['volume'],
            'The changed solid or its references differ from a full rebuild')

    # Equal shape data alone cannot prove that the name still selects the same edge.
    original_stage = baseline.features[extrude.id].stage
    redirected = replace(original_stage, refs={**original_stage.refs, 'rear_top': original_stage.refs['front_top']})
    old_ports, new_ports = output_ports(original_stage), output_ports(redirected)
    require(old_ports.body == new_ports.body and old_ports.references != new_ports.references,
            'A changed named edge was invisible to the query output')

    cancelled = False

    def interrupt(stage):
        nonlocal cancelled
        cancelled = True
        return output_ports(stage)

    with patch.object(model, 'output_ports', side_effect=interrupt):
        try:
            model.evaluate(edit, previous=baseline, cancel=lambda: cancelled)
        except model.Cancelled:
            pass
        else:
            raise AssertionError('Cancelled cutoff still published an evaluation')
    require(output_ports(baseline.stage) == original_ports, 'Cancellation changed the last accepted stage')

    return {'equal_output_recomputed': _recomputed(incremental), 'full_rebuild': _recomputed(complete),
            'different_output_recomputed': _recomputed(changed), 'reference_port_distinct': True,
            'cancellation_preserved_previous': True}


def verify_polygon_holes():
    convex = ((0., 0.), (30., 0.), (35., 15.), (25., 30.), (0., 25.))
    concave = ((0., 0.), (30., 0.), (10., 10.), (25., 30.), (0., 25.))
    cases = {'convex pentagon': (convex, (6., 14.), 1), 'concave pentagon': (concave, (6., 14.), 1),
             'concave recess': (concave, (20., 9.), 0), 'overlapping holes': (convex, (5., 4.), 0)}
    results = {}
    for label, (corners, second, batches) in cases.items():
        points = tuple(Point(str(index), *corner) for index, corner in enumerate(corners))
        profile = tuple(point.id for point in points)
        actions = (model.Feature('stock', 'extrude', (('height', 10.),)),
                   _hole('first', 4., 4.), _hole('second', *second))
        document = model.Document(label, (), Sketch(points=points), profile, actions)
        with features.planned_hole_batches(1) as execution:
            current = model.evaluate(document)

        expected = features.extrude(corners, 10., point_ids=profile)
        expected = features.hole(features.hole(expected, 4., 4., 2.), *second, 2.)
        require(current.measure == features.measure(expected), f'{label} batched result differs from sequential cuts')
        require(execution.native_builds == batches, f'{label} took the wrong batch route')
        results[label] = {'native_batches': execution.native_builds, 'matches_sequential_cuts': True}
    return results


def verify_bound_batch():
    document = model.new_document()
    stock = replace(document, features=document.features[:1])
    anchor = capture_reference(model.evaluate(stock).stage, 'face', TopAbs_FACE)
    holes = (_hole('first', 4., 4.), _hole('second', 6., 14.))
    bound = replace(stock, features=stock.features + tuple(replace(hole, anchor=anchor) for hole in holes))
    with features.planned_hole_batches(1) as execution:
        result = model.evaluate(bound)
    legacy = model.evaluate(replace(stock, features=stock.features + holes))
    require(execution.native_builds == 1 and output_ports(result.stage.materialize(lambda: None)) ==
            output_ports(legacy.stage.materialize(lambda: None)) and result.measure == legacy.measure,
            'Persisted support should take the same proven through-hole batch')

    stale = replace(anchor, origins=tuple(replace(origin, feature='other-stock') for origin in anchor.origins))
    invalid = replace(bound, features=(*bound.features[:2], replace(bound.features[2], anchor=stale)))
    try:
        model.evaluate(invalid, previous=result)
    except model.ModelError as error:
        require('provenance changed' in str(error), 'The stale support failed for the wrong reason')
    else:
        raise AssertionError('The batch bypassed stale support provenance')
    return {'native_batches': execution.native_builds, 'stale_support_blocked': True}


def verify_plate_ports(threads):
    from .cpu_topology import physical_cpus
    from .planner_worker import _configure

    _configure(threads, physical_cpus(threads))
    cases = fixtures.plate_cases(150)
    with features.planned_hole_batches(threads):
        before = model.evaluate(cases['baseline'])
        incremental = model.evaluate(cases['late_radius'], previous=before)
        complete = model.evaluate(cases['late_radius'])
    for result in (incremental, complete):
        fixtures.plate_oracle(result, 150, edited_hole=149)
    require(incremental.measure == complete.measure, 'The planned update differs from a full rebuild')
    ports = output_ports(complete.stage.materialize(lambda: None))
    require(ports is not None, 'The exact plate has no comparable ports')
    return {'threads': threads, 'body': ports.body.hex(),
            'references': sha256(repr((ports.references, ports.origins)).encode()).hexdigest(),
            'measure': sha256(json.dumps(complete.measure, sort_keys=True).encode()).hexdigest()}


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--plate-threads', type=int, choices=(1, 2, 4, 8))
    options = parser.parse_args()
    report = (verify_plate_ports(options.plate_threads) if options.plate_threads else
              {'early_cutoff': verify_cutoff(), 'polygon_holes': verify_polygon_holes(),
               'bound_holes': verify_bound_batch()})
    print(json.dumps(report, indent=2))
