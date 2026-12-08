"""Verify exact cutoff decisions on the existing reference mutation corpus."""

from argparse import ArgumentParser
from collections import Counter
from hashlib import file_digest
import json
from pathlib import Path
from unittest.mock import patch

from . import model, query, verify_references


_CASES = ('persisted_edge', 'changed_alias', 'split_edge_stock_edit', 'revolution')


def _sha(path):
    with Path(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def measure(count):
    evaluate = model.evaluate
    compare = model.compare_output_ports
    decisions = []
    previous_ports = {}
    rows = []

    def observe_gate(*args, **kwargs):
        decision = compare(*args, **kwargs)
        decisions.append(decision.value)
        return decision

    def observe_evaluation(document, previous=None, cancel=None):
        if previous is None:
            return evaluate(document, cancel=cancel)
        decisions.clear()
        updated = evaluate(document, previous=previous, cancel=cancel)
        fresh = evaluate(document, cancel=cancel)
        if id(previous) not in previous_ports:
            previous_ports[id(previous)] = query.output_ports(previous.stage)
        old_ports = previous_ports[id(previous)]
        fresh_ports = query.output_ports(fresh.stage)
        updated_ports = query.output_ports(updated.stage)
        if old_ports is None or fresh_ports is None or updated_ports is None:
            raise AssertionError('This corpus requires exact, addressable output ports')
        unchanged = old_ports == fresh_ports
        if updated.measure != fresh.measure or updated_ports != fresh_ports:
            raise AssertionError(f'Incremental result differs from the full model at amendment {len(rows)}')
        if decisions.count('equal') and not unchanged:
            raise AssertionError(f'Cutoff hid changed geometry or references at amendment {len(rows)}')
        rows.append({
            'index': len(rows),
            'case': _CASES[len(rows) % len(_CASES)],
            'certified_same_output_with_full_rebuild': unchanged,
            'gate_decisions': decisions.copy(),
            'old_body_sha256': old_ports.body.hex(),
            'new_body_sha256': fresh_ports.body.hex(),
        })
        return updated

    with (patch.object(model, 'compare_output_ports', observe_gate),
          patch.object(model, 'evaluate', observe_evaluation)):
        corpus = verify_references.mutation_corpus(count)
    if len(rows) != count:
        raise AssertionError('The fixture no longer issues one incremental document evaluation per mutation')
    return {
        'mutations': count,
        'scope': 'one incremental document evaluation per unchanged reference fixture row',
        'outside_evaluator': 'the separate split-edge hole is still checked by the reference corpus',
        'sources_sha256': {Path(module.__file__).name: _sha(module.__file__)
                           for module in (model, query, verify_references)},
        'reference_statuses': corpus['statuses'],
        'exact_same_output': sum(row['certified_same_output_with_full_rebuild'] for row in rows),
        'exact_same_output_with_gate': sum(row['certified_same_output_with_full_rebuild'] and bool(row['gate_decisions'])
                                          for row in rows),
        'gate_decisions': dict(Counter(decision for row in rows for decision in row['gate_decisions'])),
        'edits_without_gate': sum(not row['gate_decisions'] for row in rows),
        'rows': rows,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--mutations', type=int, default=2000)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.mutations < 1:
        parser.error('Use a positive number of mutations')
    data = measure(args.mutations)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(data, stream, indent=2)
        stream.write('\n')
    print(json.dumps({key: value for key, value in data.items() if key != 'rows'}, indent=2))


if __name__ == '__main__':
    main()
