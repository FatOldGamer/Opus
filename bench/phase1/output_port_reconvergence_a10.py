"""Exact independent witnesses for reconvergence through earlier CAD edits."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from unittest.mock import patch

from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.collections import List_TopoDS_Shape
from OCP.gp import gp_Pnt

from . import features, model
from .benchmark_output_ports_a6 import Spec, _hole, _stock
from .gate_policy import GateRun, _NON_RECONVERGENCE_TESTS
from .query import PortDecision
from .output_port_oracle import witness
from .output_port_reconvergence_a8 import _pattern
from .verify import require


SPECIES = ('rectangular_edge_pocket', 'stock_intersection')
MODELS = ('small', 'plate150')
EARLY = 'Edited cut'
FIRST = 'First later cutter'
SECOND = 'Second later cutter'
SUFFIX = 'Independent front cut'


@dataclass(frozen=True)
class Case:
    before: model.Document
    expected: model.Evaluation
    final_witness: object
    eligible_equal: frozenset
    join_id: str | None


def _box(op, label, left, bottom, width, length):
    return model.Feature(label, op, (('left', left), ('bottom', bottom), ('width', width), ('length', length)))


def _clipped_cuts(length, positive, family):
    x = 30.
    half_width, protrusion, cut_depth, overhang, control_depth = ((1.4, .1, 1.6, .2, 1.2) if family == 'plate150'
                                                                else (1.5, .125, 1.625, .25, 1.25))
    old_y, new_y = length - .5, length + protrusion
    front, back = length - (cut_depth if positive else control_depth), length + overhang
    require((front < old_y - 1.) == positive and front < new_y - 1. and back < new_y + 1.,
            'The pocket must cover the discrepancy inside stock and leave part of the unbounded move outside')
    return (_hole(EARLY, x, old_y, 16.), _hole(EARLY, x, new_y, 16.),
            (_box('rectangular_edge_pocket', SECOND, x - half_width, front, 2 * half_width, back - front),))


def _pattern_and_intersection(length, positive):
    right = 38. if positive else 50.
    require((right < 42.5) == positive, 'The positive intersection must discard the two remaining moved cavities')
    return (_pattern(EARLY, 30., 30., 1.), _pattern(EARLY, 32., 30., 1.),
            (_hole(FIRST, 31., 30., 16., 6.),
             _box('stock_intersection', SECOND, -1., -1., right + 1., length + 2.)))


def _intersect(stage, solid):
    body, isolated = features._isolate(stage, 'stock_intersection')
    objects, tools = List_TopoDS_Shape(), List_TopoDS_Shape()
    objects.Append(body)
    tools.Append(solid)
    operation = BRepAlgoAPI_Common()
    operation.SetArguments(objects)
    operation.SetTools(tools)
    operation.SetToFillHistory(True)
    operation.SetNonDestructive(True)
    operation.Build()
    shape = features._result(operation, 'stock_intersection', True)
    return features._finish_history(stage, isolated, operation, shape, 'stock_intersection')


@contextmanager
def executable_fixtures():
    """Provide two OCCT-only benchmark features through the normal evaluation path."""
    standard = model._run_feature

    def run(feature, stage, corners, point_ids, args):
        if feature.kind not in SPECIES:
            return standard(feature, stage, corners, point_ids, args)
        solid = BRepPrimAPI_MakeBox(gp_Pnt(args['left'], args['bottom'], -1.), args['width'], args['length'], 14.).Shape()
        if feature.kind == 'rectangular_edge_pocket':
            return features._cut(stage, [solid], feature.kind, True)
        return _intersect(stage, solid)

    with patch.object(model, '_run_feature', run):
        yield


def prepare(family, species, positive):
    size = 'large' if family == 'plate150' else 'small'
    base, _, length = _stock(Spec(size, 150, 'parameter_return', 1))
    if species == 'rectangular_edge_pocket':
        old, new, later = _clipped_cuts(length, positive, family)
    elif species == 'stock_intersection':
        old, new, later = _pattern_and_intersection(length, positive)
    else:
        raise ValueError(f'Unknown A10 geometry {species}')
    suffix = _hole(SUFFIX, 10., 8., 1.8, 1.6)
    before = model.evaluate(replace(base, features=(*base.features, old, *later, suffix)))
    exact = model.evaluate(replace(base, features=(*base.features, new, *later, suffix)))
    equal = frozenset(name for name in (EARLY, *(feature.id for feature in later), SUFFIX)
                      if witness(before.features[name].stage) == witness(exact.features[name].stage))
    expected_equal = frozenset((SECOND, SUFFIX)) if positive else frozenset()
    require(equal == expected_equal,
            f'{family}/{species}/{positive}: literal per-feature convergence {sorted(equal)} differs '
            f'from the independent geometric prediction {sorted(expected_equal)}')
    return Case(before.document, exact, witness(exact.stage), equal, SECOND if positive else None)


def verify_exclusions():
    stock, *_ = _stock(Spec('small', 150, 'parameter_return', 1))
    changed = model.update_parameter(model.new_document(), 'breedte', '126 mm')
    evaluations = (model.evaluate(stock), model.evaluate(changed))
    root_values = {'extrude': (('height', 8.),), 'revolve': (('angle_degrees', 180.),)}
    proofs = {}
    for kind, test in _NON_RECONVERGENCE_TESTS.items():
        require(kind in root_values and test == f'{kind}_rejects_existing_body', f'Missing independent exclusion test: {test}')
        for item in evaluations:
            feature = model.Feature(f'Unsupported late {kind}', kind, root_values[kind])
            document = replace(item.document, features=(*item.document.features, feature))
            try:
                model.evaluate(document)
            except model.ModelError as error:
                require(f'Niet-ondersteunde feature {kind}' in str(error), f'{test} failed for an unrelated reason: {error}')
            else:
                raise AssertionError(f'{test} was invalidated: the operation can modify an existing body')
        proofs[kind] = {'registered_test': test, 'real_existing_bodies_rejected': len(evaluations)}
    gate = GateRun({})
    require(gate.mode == 'kind', 'The ordinary default is not kind')
    before = ('hole', (('x', 30.), ('y', 30.), ('diameter', 2.), ('depth', 16.)), 'face', ())
    after = ('hole', (('x', 32.), ('y', 30.), ('diameter', 2.), ('depth', 16.)), 'face', ())
    cost = lambda: 0.
    gate.finish(EARLY, before, after, True, gate.start(EARLY, before, after, True, cost),
                PortDecision.DIFFERENT_EXACT, 0.)
    for kind in (*SPECIES, 'new_unregistered_feature'):
        left, right = (kind, (('width', 1.),), None, ()), (kind, (('width', 2.),), None, ())
        require(gate.start(kind, left, right, False, cost) is not None, f'Unknown {kind} should remain eligible')
    for kind in proofs:
        key = (kind, root_values[kind], None, ())
        require(gate.start(kind, key, key, False, cost) is None, f'{kind} was not excluded by its registered test')
    return proofs
