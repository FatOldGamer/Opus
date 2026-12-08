"""Independent full-rebuild controls for reconvergence after an actual edit."""

from dataclasses import replace

from . import model
from .benchmark_output_ports_a6 import Spec, _edge, _hole, _stock
from .benchmark_output_ports_a7 import _check_exact, _comparisons
from .gate_policy import output_gate_mode
from .output_port_oracle import witness
from .verify import require


_KINDS = ('covering_hole', 'rear_chamfer', 'rear_fillet', 'hole_pattern')
_STATES_PER_KIND = 10
_EDIT = 'Moved removal'
_REMOVAL = 'Later removal'


def _pattern(label, x, y, diameter):
    return model.Feature(label, 'pattern', (('x', x), ('y', y), ('diameter', diameter),
                                            ('count', 2.), ('step_x', 13.), ('step_y', 0.),
                                            ('depth', 16.)), 'face')


def _removals(kind, offset, covers):
    left = 30. + offset
    right = left + 2.
    if kind == 'covering_hole':
        return (_hole(_EDIT, left, 30., 16.), _hole(_EDIT, right, 30., 16.),
                _hole(_REMOVAL, left + 1., 30. if covers else 35., 16., 8.))
    if kind == 'hole_pattern':
        y = 30. if covers else 35.
        return (_pattern(_EDIT, left, 30., 1.), _pattern(_EDIT, right, 30., 1.),
                _pattern(_REMOVAL, left + 1., y, 6.))
    y = 71. if covers else 63.
    kind = 'chamfer' if kind == 'rear_chamfer' else 'fillet'
    return (_hole(_EDIT, left, y, .35, .50), _hole(_EDIT, right, y, .35, .50),
            _edge(_REMOVAL, kind, 5., 'rear_top'))


def _case(kind, index, covers):
    stock, *_ = _stock(Spec('small', 0, 'parameter_return', 1))
    old, new, later = _removals(kind, index * .25, covers)
    suffix = _hole('Independent front cut', 10., 8., 1.8, 1.6)
    before_doc = replace(stock, features=(*stock.features, old, later, suffix))
    after_doc = replace(stock, features=(*stock.features, new, later, suffix))
    before = model.evaluate(before_doc)
    exact = model.evaluate(after_doc)
    intended_witness = witness(exact.stage)
    before_stage = witness(before.features[_REMOVAL].stage)
    after_stage = witness(exact.features[_REMOVAL].stage)
    label = f'{kind}/{index}/covers={covers}'
    require(witness(before.features[_EDIT].stage) != witness(exact.features[_EDIT].stage),
            f'{label}: first edit did not change exact output')
    require((before_stage == after_stage) == covers,
            f'{label}: unexpected equality after later removal. '
            f'B-rep: {before_stage.body == after_stage.body}; names: {before_stage.named == after_stage.named}; '
            f'history: {before_stage.history_record == after_stage.history_record}')
    require((witness(before.stage) == intended_witness) == covers,
            f'{label}: the unrelated suffix did not preserve the independent expected geometry')
    evaluations = {}
    for arm in ('eager', 'chain', 'fixed'):
        # A separate old evaluation prevents one arm from warming another arm's exact output ports.
        prior = model.evaluate(before_doc)
        with output_gate_mode(arm):
            candidate = model.evaluate(after_doc, previous=prior)
        _check_exact(after_doc, exact.measure, intended_witness, candidate)
        require(witness(candidate.features[_REMOVAL].stage) == after_stage,
                f'{label}/{arm}: exact output at the reconvergence point differs from rebuilt geometry')
        decisions = _comparisons(candidate)
        later_reused = candidate.features[_REMOVAL].stage is prior.features[_REMOVAL].stage
        suffix_reused = candidate.features[suffix.id].stage is prior.features[suffix.id].stage
        false_equal = not covers and (later_reused or suffix_reused or any(e['decision'] == 'equal' for e in decisions))
        evaluations[arm] = {'false_equal': false_equal, 'missed_cutoff': covers and not (later_reused and suffix_reused),
                            'reused_suffix': suffix_reused, 'comparisons': decisions}
    require(evaluations['fixed']['missed_cutoff'] is False,
            f'{label}: fixed exact comparator did not recover the independent cutoff control')
    return {'kind': kind, 'case': index, 'exact_reconvergence': covers, 'arms': evaluations}


def run_reconvergence(kinds=_KINDS, per_kind=_STATES_PER_KIND):
    cases = [_case(kind, index, covers) for kind in kinds for index in range(per_kind) for covers in (True, False)]
    return {kind: {'cases': [row for row in cases if row['kind'] == kind],
                   'opportunities': sum(row['exact_reconvergence'] for row in cases if row['kind'] == kind),
                   'missed_cutoffs': {arm: sum(row['arms'][arm]['missed_cutoff'] for row in cases if row['kind'] == kind)
                                      for arm in ('eager', 'chain', 'fixed')},
                   'false_equal': {arm: sum(row['arms'][arm]['false_equal'] for row in cases if row['kind'] == kind)
                                   for arm in ('eager', 'chain', 'fixed')}} for kind in kinds}
