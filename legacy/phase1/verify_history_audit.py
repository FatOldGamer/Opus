"""Reproduce the reference corpus and real planner proof with source receipts."""

from argparse import ArgumentParser
from contextlib import nullcontext
from dataclasses import replace
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from . import features, model, query, references, verify_planner, verify_references
from .profile_history_evaluation import ROOT, _sha


def _counter_control():
    inspect = references.inspect_reference

    def hide_wrong_binding(*args):
        result = inspect(*args)
        if result.status == 'provenance changed':
            return replace(result, status='resolved')
        return result

    with patch.object(references, 'inspect_reference', hide_wrong_binding):
        result = verify_references.mutation_corpus(4, strict=False)
    if result['oracle_mismatches'] != 1 or result['silent_wrong_bindings'] != 1:
        raise AssertionError('The counter missed the deliberate wrong binding')
    return result['violations']


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--mutations', default=2000, type=int)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not references.uses_native_history() or args.mutations < 1:
        parser.error('Add the profiled native history extension to PYTHONPATH and use a positive mutation count')
    corpora = {}
    for mode in ('eager', 'native'):
        with references.eager_history() if mode == 'eager' else nullcontext():
            corpora[mode] = verify_references.mutation_corpus(args.mutations, strict=False)

    loader = unittest.defaultTestLoader
    names = ('phase1.verify_references.VerifyReferences',
             'phase1.verify_planner.VerifyPlanner.test_default_worker_matches_direct_and_incremental_part')
    result = unittest.TextTestRunner(verbosity=2).run(loader.loadTestsFromNames(names))
    control = _counter_control()
    files = [Path(module.__file__) for module in
             (model, features, references, query, verify_references, verify_planner)] + [
        Path(__file__), ROOT / 'phase1/native_history/history.cpp', ROOT / 'phase1/planner_worker.py']
    dll = Path(sys.modules['_opus_reference_history'].__file__)
    verified = not any(item['oracle_mismatches'] for item in corpora.values()) and result.wasSuccessful()
    report = {
        'verified': verified, 'corpora': corpora, 'deliberate_wrong_binding_control': control,
        'native_test_suite': {'test_classes_and_methods': names, 'tests_run': result.testsRun,
                             'failures': [(test.id(), trace) for test, trace in result.failures],
                             'errors': [(test.id(), trace) for test, trace in result.errors]},
        'source_sha256': {str(file.relative_to(ROOT)): _sha(file) for file in files}, 'native_dll_sha256': _sha(dll),
        'independent_reference_mutation_families': 4,
    }
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')
    return int(not verified)


if __name__ == '__main__':
    raise SystemExit(main())
