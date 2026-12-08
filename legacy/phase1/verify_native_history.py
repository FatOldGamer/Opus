"""Verify demand-driven native history against the original eager feature route."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from OCP.BRepTools import BRepTools
from OCP.TopAbs import TopAbs_EDGE
from OCP.TopTools import TopTools_FormatVersion

from . import features, fixtures, model, query, references
from .verify import require, summary


def _brep(shape):
    buffer = BytesIO()
    BRepTools.Write_s(shape, buffer, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    return buffer.getvalue()


def _witness(stage):
    return (_brep(stage.shape), query.output_ports(stage), stage.ambiguous,
            {name: tuple(_brep(candidate) for candidate in candidates) for name, candidates in stage.refs.items()})


def _staged_views():
    corners = ((0., 0.), (120., 0.), (120., 72.), (0., 72.))
    stock = features.extrude(corners, 12., point_ids=('A', 'B', 'C', 'D'), reference_source='Stock')
    hole = features.hole(stock, 30., 20., 4., 3.)
    rounded = features.fillet(hole, 2.)
    return stock, hole, rounded


def _trace_demand():
    calls = []
    transfer = references._native_transfer

    def observe(*args):
        names = args[3]
        result = transfer(*args)
        calls.append(tuple(names))
        return result

    with references.eager_history():
        eager = tuple(_witness(stage) for stage in _staged_views())
    with patch.object(references, '_native_transfer', observe):
        stock, hole, rounded = _staged_views()
        require(calls == [('rear_top',)], 'Fillet input must demand just its named edge')
        before_inspection = calls.copy()
        require(references.inspect_reference(rounded, 'edge', TopAbs_EDGE).status == 'resolved',
                'An uncached edge could not be inspected after the feature finished')
        require(calls[len(before_inspection):] == [('edge',), ('edge',)],
                'Single-edge inspection must resolve just its lineage')
        after_inspection = calls.copy()
        require(tuple(_witness(stage) for stage in (stock, hole, rounded)) == eager,
                'Full history, body bytes or named member bytes differ from the eager route')
        bulk = calls[len(after_inspection):]
        require(len(bulk) == 2 and sorted(map(len, bulk)) == [18, 19], 'Full exports must batch remaining names')
        require(hole.refs.depth == rounded.refs.depth == 0, 'Full export must release pending OCCT builders')
    return {'aliases': len(stock.refs), 'before_inspection': before_inspection, 'after_inspection': after_inspection,
            'bulk_completion': bulk, 'resolved_name_operations': sum(map(len, calls)),
            'eager_history_matches': True, 'released_completed_builders': True}


def _benchmark(trials):
    document = model.new_document()
    with references.eager_history():
        expected = model.evaluate(document)
        witness = _witness(expected.stage)
    rows = []
    for trial in range(trials):
        order = ('native', 'eager') if trial % 2 == 0 else ('eager', 'native')
        row = {'first': order[0]}
        for mode in order:
            with references.eager_history() if mode == 'eager' else nullcontext():
                start = perf_counter_ns()
                measured = model.evaluate(document)
                row[mode + '_ms'] = (perf_counter_ns() - start) / 1e6
            require(measured.measure == expected.measure and _witness(measured.stage) == witness,
                    f'The {mode} standard document differs from the original eager route')
        row['native_minus_eager_ms'] = row['native_ms'] - row['eager_ms']
        rows.append(row)
    return {'trials': trials, 'rows': rows, 'body_sha256': sha256(witness[0]).hexdigest(),
            'summary': {key: summary([row[key] for row in rows])
                        for key in ('eager_ms', 'native_ms', 'native_minus_eager_ms')}}


def _verify_large():
    document = fixtures.plate(150)
    with references.eager_history():
        eager = model.evaluate(document)
    native = model.evaluate(document)
    fixtures.plate_oracle(eager, 150)
    fixtures.plate_oracle(native, 150)
    require(eager.measure == native.measure and _witness(eager.stage) == _witness(native.stage),
            'The 150-hole plate differs between eager and native history')
    return {'holes': 150, 'body_sha256': sha256(_brep(native.stage.shape)).hexdigest()}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, default=25)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error('Use a positive number of trials')
    if not references.uses_native_history():
        parser.error('Add the built native history extension to PYTHONPATH')
    data = {'demand': _trace_demand(), 'timing': _benchmark(args.trials), 'large_plate': _verify_large()}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2)
        stream.write('\n')
    print(json.dumps(data['timing']['summary'], indent=2))


if __name__ == '__main__':
    main()
