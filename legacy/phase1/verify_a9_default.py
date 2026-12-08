"""Verify the promoted default using exact full rebuilds, without selecting a gate mode."""

from argparse import ArgumentParser
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def verify(small_only):
    from phase1 import model
    from phase1.benchmark_output_ports_a9 import _new_case
    from phase1.benchmark_output_ports_a7 import _check_exact, _comparisons
    from phase1.gate_policy import GateRun
    from phase1.output_port_reconvergence_a8 import _KINDS, _EDIT, _REMOVAL

    assert GateRun({}).mode == 'kind', 'The ordinary production gate is not kind-based'
    cases = []
    for family in ('small',) if small_only else ('small', 'plate150'):
        for species in _KINDS:
            for covers in (True, False):
                case = _new_case(family, species, covers)
                previous = model.evaluate(case.before)
                actual = model.evaluate(case.expected.document, previous=previous)
                _check_exact(case.expected.document, case.expected.measure, case.ending, actual)
                decisions = _comparisons(actual)
                assert decisions[0]['feature'] == _EDIT and decisions[0]['decision'] != 'equal'
                assert all(event['decision'] != 'equal' or event['feature'] in case.equal_features
                           for event in decisions)
                assert (actual.features[_REMOVAL].stage is previous.features[_REMOVAL].stage) == covers
                assert all((actual.features[name].stage is previous.features[name].stage) == covers
                           for name in case.followers)
                cases.append({'model': family, 'species': species, 'reconverges': covers,
                              'comparison_decisions': [event['decision'] for event in decisions]})
    return {'ordinary_default': 'kind', 'exact_cases': len(cases), 'cases': cases}


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--small-only', action='store_true')
    args = parser.parse_args()
    print(json.dumps(verify(args.small_only), indent=2))
