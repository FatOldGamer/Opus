"""Count exhausted OCP iterators and compare real evaluations with the optional history shim."""

from argparse import ArgumentParser
from collections import defaultdict
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from hashlib import sha256
from itertools import permutations
import json
import os
from pathlib import Path
from statistics import median
from subprocess import PIPE, Popen
import sys
from time import perf_counter_ns
from unittest.mock import patch

from OCP.collections import List_TopoDS_Shape

from . import features, fixtures, model, occt_runtime, query, references
from .cpu_topology import physical_cpus
from .diagnose_history_cost import ROOT, _interval, _sha
from .planner_worker import _configure
from .sketch import Point, Sketch
from .verify import require, summary
from .verify_native_history import _witness


ARMS = ('without_module', 'import_only', 'native')


def reference_rich_plate():
    base = model.new_document()
    bottom = [(120 * i / 41, 0.4 if i > 1 and i % 2 == 0 else 0.) for i in range(42)]
    points = tuple(Point(f'p{i}', *xy) for i, xy in enumerate((*bottom, (120., 72.), (0., 72.))))
    return replace(base, sketch=Sketch(points), profile=tuple(point.id for point in points))


class _Iterator:
    def __init__(self, source, row):
        self.source = source
        self.row = row

    def __iter__(self):
        return self

    def __next__(self):
        before = perf_counter_ns()
        try:
            value = next(self.source)
        except StopIteration:
            self.row['exhausted'] += 1
            self.row['end_ns'] += perf_counter_ns() - before
            raise
        self.row['successful_next'] += 1
        return value


def _instrument_iterators(action):
    classes = {value for name, namespace in tuple(sys.modules.items()) if name.startswith('OCP.') and namespace
               for value in vars(namespace).values()
               if isinstance(value, type) and value.__module__.startswith('OCP.') and '__iter__' in vars(value)}
    registry = defaultdict(lambda: {'iter_calls': 0, 'successful_next': 0, 'exhausted': 0, 'end_ns': 0})

    def instrument(cls):
        original = cls.__iter__

        def watch(collection):
            frame = sys._getframe(1)
            path = Path(frame.f_code.co_filename)
            site = f'{path.name}:{frame.f_lineno}/{frame.f_code.co_name}'
            row = registry[(f'{cls.__module__}.{cls.__name__}', site)]
            row['iter_calls'] += 1
            return _Iterator(original(collection), row)

        return watch

    with ExitStack() as stack:
        for cls in classes:
            stack.enter_context(patch.object(cls, '__iter__', instrument(cls)))
        before = perf_counter_ns()
        result = action()
        wall = perf_counter_ns() - before
    rows = [{'class': cls, 'site': site, **row} for (cls, site), row in sorted(registry.items())]
    return result, {'patched_iterator_types': len(classes), 'rows': rows, 'instrumented_ns': wall,
                    'exhausted': sum(row['exhausted'] for row in rows),
                    'end_ns': sum(row['end_ns'] for row in rows)}


def _signature(evaluation):
    body, port, ambiguous, members = _witness(evaluation.stage)
    marks = [(name, [sha256(shape).hexdigest() for shape in subshapes]) for name, subshapes in sorted(members.items())]
    exact = json.dumps([sha256(body).hexdigest(), repr(port), sorted(ambiguous), marks, evaluation.measure], sort_keys=True)
    return sha256(exact.encode()).hexdigest()


def _child(args):
    from . import app  # Use the same OCP imports as the desktop entry point.

    del app
    affinity = _configure(args.cores, physical_cpus(args.cores))
    imported = '_opus_reference_history' in sys.modules
    require(imported == (args.arm != 'without_module'), 'Incorrect extension import in history benchmark')
    documents = {'standard': model.new_document(), 'plate150': fixtures.plate(150), 'reference_rich': reference_rich_plate()}
    module = sys.modules.get('_opus_reference_history')
    with (references.eager_history() if args.arm == 'import_only' else nullcontext(),
          features.planned_hole_batches(args.cores)):
        created = {name: model.evaluate(document) for name, document in documents.items()}
        fixtures.plate_oracle(created['plate150'], 150)
        expected = {name: _signature(result) for name, result in created.items()}
        names = {name: len(result.stage.refs) for name, result in created.items()}
        require(names['reference_rich'] >= 5 * names['standard'], 'The rich fixture needs five times the names')
        _, positive = _instrument_iterators(lambda: tuple(List_TopoDS_Shape()))
        require(positive['exhausted'] == 1, 'Iterator instrumentation missed one deliberate exhaustion')
        profiles = {}
        for name, document in documents.items():
            result, profile = _instrument_iterators(lambda: model.evaluate(document))
            require(_signature(result) == expected[name], 'Iterator instrumentation changed the model')
            profiles[name] = profile
        startup_us = occt_runtime.iterator_end_us()
        print(json.dumps({'arm': args.arm, 'affinity': affinity, 'module_loaded': imported,
                          'uses_native': references.uses_native_history(), 'names': names, 'signatures': expected,
                          'module_sha256': _sha(Path(module.__file__)) if module else None,
                          'terminal_next_us_p50': startup_us, 'self_test_passes': startup_us <= 100,
                          'profiles': profiles, 'positive_control': positive}), flush=True)
        for name in map(str.strip, sys.stdin):
            if name == 'stop':
                break
            start = perf_counter_ns()
            result = model.evaluate(documents[name])
            wall_ns = perf_counter_ns() - start
            require(_signature(result) == expected[name], 'Timed evaluation changed body or references')
            print(json.dumps({'fixture': name, 'wall_ns': wall_ns}), flush=True)


def _read(process):
    line = process.stdout.readline()
    require(line, f'History probe returned no data (exit {process.poll()})')
    return json.loads(line)


def _summary(rows, receipts):
    result = {}
    for fixture in rows[0]['samples']:
        samples = {arm: [block['samples'][fixture][arm] / 1e6 for block in rows] for arm in ARMS}
        groups = {arm: summary(values) for arm, values in samples.items()}
        if len(rows) < 20:
            for group in groups.values():
                del group['p95_ms']
        differences = {}
        for label, chosen, other in (('native_gain_vs_python', 'without_module', 'native'),
                                     ('native_gain_after_import', 'import_only', 'native'),
                                     ('import_only_gain', 'without_module', 'import_only')):
            deltas = [before - after for before, after in zip(samples[chosen], samples[other], strict=True)]
            differences[label] = {'paired_p50_ms': median(deltas), 'ci95_ms': _interval(deltas),
                                  'positive_pairs': sum(value > 0 for value in deltas)}
        result[fixture] = {'independent_models': 1, 'arms': groups, 'comparisons': differences,
                           'terminal_ns_share_of_real_p50': {arm: receipts[arm]['profiles'][fixture]['end_ns']
                                                            / (groups[arm]['p50_ms'] * 1e6) for arm in ARMS}}
    return result


def _parent(args):
    processes, receipts = {}, {}
    try:
        for arm in ARMS:
            env = {**os.environ, 'PYTHONPATH': '' if arm == 'without_module' else str(args.module_dir.resolve())}
            process = Popen([sys.executable, '-B', '-m', __spec__.name, 'child', '--arm', arm,
                             '--cores', str(args.cores)], stdin=PIPE, stdout=PIPE, cwd=ROOT, env=env,
                            text=True, encoding='utf-8')
            processes[arm] = process
            receipts[arm] = _read(process)
        signatures = receipts['without_module']['signatures']
        require(all(arm['signatures'] == signatures for arm in receipts.values()), 'Actual routes disagree in geometry')
        require([receipts[arm]['uses_native'] for arm in ARMS] == [False, False, True], 'History route mismatch')
        orders = list(permutations(ARMS))
        output = []
        for i in range(args.blocks):
            order = orders[i % len(orders)]
            measured = {}
            for fixture in signatures:
                measured[fixture] = {}
                for arm in order:
                    process = processes[arm]
                    process.stdin.write(f'{fixture}\n')
                    process.stdin.flush()
                    sample = _read(process)
                    require(sample['fixture'] == fixture, 'Unmatched history sample')
                    measured[fixture][arm] = sample['wall_ns']
            output.append({'order': order, 'samples': measured})
            if (i + 1) % 12 == 0:
                print(f'B4 {i + 1}/{args.blocks} blokken', flush=True)
        totals = _summary(output, receipts)
        files = [Path(item.__file__) for item in (features, model, query, references, occt_runtime)] + [
            Path(__file__), ROOT / 'phase0/occt_collections.py', ROOT / 'phase1/native_history/history.cpp']
        report = {'sources_sha256': {str(p.relative_to(ROOT)): _sha(p) for p in files}, 'cores': args.cores,
                  'paired_blocks': args.blocks, 'receipts': receipts, 'rows': output, 'summary': totals}
        with args.output.open('x', encoding='utf-8') as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
            stream.write('\n')
        print(json.dumps(totals, indent=2))
    finally:
        for process in processes.values():
            if process.poll() is None:
                process.stdin.write('stop\n')
                process.stdin.flush()
                process.wait(timeout=10)
            process.stdin.close()
            process.stdout.close()


def main():
    parser = ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='command', required=True)
    run = subparsers.add_parser('run')
    run.add_argument('--module-dir', required=True, type=Path)
    run.add_argument('--blocks', default=66, type=int)
    run.add_argument('--output', type=Path, required=True)
    child = subparsers.add_parser('child')
    child.add_argument('--arm', choices=ARMS, required=True)
    for command in (run, child):
        command.add_argument('--cores', default=4, type=int, choices=(1, 4, 8))
    args = parser.parse_args()
    if args.command == 'run':
        if args.blocks < 2 or not args.module_dir.is_dir() or args.output.exists():
            parser.error('Choose the native module, at least two blocks and a new output file')
        _parent(args)
    else:
        _child(args)


if __name__ == '__main__':
    main()
