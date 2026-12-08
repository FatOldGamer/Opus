"""Reconcile eager and native history costs inside the same exact part evaluation."""

from argparse import ArgumentParser
from collections import defaultdict
from contextlib import ExitStack, nullcontext
from hashlib import file_digest
import json
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

from phase0.native_threads.reference_probe import _python_plate as historical_probe
from . import features, model, query, references
from .cpu_topology import physical_cpus, set_affinity
from .verify import require, summary
from .verify_native_history import _witness
import _opus_reference_history as native_history


ROOT = Path(__file__).resolve().parents[1]


def _sha(path):
    with Path(path).open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _paired(values):
    rng = Random(1729)
    resampled = sorted(median(rng.choices(values, k=len(values))) for _ in range(5000))
    return {**summary(values), 'bootstrap_interval_95': [resampled[125], resampled[4874]]}


class _HistoryOperation:
    """Split OCP invocation from Python's consumption of the returned collection."""

    def __init__(self, operation, call):
        self._operation = operation
        self._call = call

    def Modified(self, shape):
        return self._call('modified_ocp', self._operation.Modified, shape)

    def Generated(self, shape):
        members = self._call('generated_ocp', self._operation.Generated, shape)
        return _SizedList(self._call('generated_size', members.Size))

    def IsDeleted(self, shape):
        return self._call('is_deleted_ocp', self._operation.IsDeleted, shape)


class _SizedList:
    def __init__(self, size):
        self._size = size

    def Size(self):
        return self._size


class _Trace:
    def __init__(self):
        self.totals = defaultdict(lambda: [0, 0])
        self.named_requests = []
        self.native_calls = []
        self.resolve_children = []

    def add(self, name, ns):
        row = self.totals[name]
        row[0] += 1
        row[1] += ns

    def call(self, name, action, *args, **kwargs):
        start = perf_counter_ns()
        try:
            return action(*args, **kwargs)
        finally:
            self.add(name, perf_counter_ns() - start)

    def install(self, stack, mode):
        eager = features.inherit_references
        make_copy = features.BRepBuilderAPI_Copy.ModifiedShape
        demand = features.demand_references
        resolve_many = references._DemandedReferences.resolve_many

        def direct(stage, copied, operation, shape, index, label):
            self.named_requests.append({'operation': label, 'keys': len(copied),
                                        'kernel_members': sum(map(len, copied.values()))})
            proxy = _HistoryOperation(operation, self.call)
            return self.call('eager_forward', eager, stage, copied, proxy, shape, index, label)

        def modify_shape(*args):
            return self.call('python_modified_shape', make_copy, *args)

        def request(*args):
            start = perf_counter_ns()
            if len(args) == 5 and hasattr(native_history, 'transfer_batch_profiled'):
                values, inner_ns, groups = native_history.transfer_batch_profiled(*args)
            else:
                values, inner_ns, groups = native_history.transfer_profiled(*args[:4])
                if len(args) == 5:
                    values = references._include_ambiguity(values, args[3], args[4])
            elapsed = perf_counter_ns() - start
            self.add('native_transfer_outer', elapsed)
            self.native_calls.append({'operation_type': type(args[1]).__name__, 'names': sorted(args[3]),
                                      'kernel_members': sum(map(len, args[3].values())),
                                      'outer_ns': elapsed, 'inner_ns': inner_ns,
                                      'native_unattributed_ns': inner_ns - sum(row[1] for row in groups.values()),
                                      'calls_and_ns': groups})
            return values

        def resolve(*args):
            self.resolve_children.append(0)
            start = perf_counter_ns()
            try:
                return resolve_many(*args)
            finally:
                elapsed = perf_counter_ns() - start
                children = self.resolve_children.pop()
                self.add('resolve_excluding_nested', elapsed - children)
                if self.resolve_children:
                    self.resolve_children[-1] += elapsed

        stack.enter_context(patch.object(features.BRepBuilderAPI_Copy, 'ModifiedShape', modify_shape))
        if mode == 'eager':
            stack.enter_context(patch.object(features, 'inherit_references', direct))
            read_modified = references._read_modified_members
            stack.enter_context(patch.object(references, '_read_modified_members',
                                            lambda values: self.call('modified_iteration', read_modified, values)))
            stack.enter_context(patch.object(references, 'descendants',
                                            lambda *args: self.call('python_filter', descendants, *args)))
        else:
            stack.enter_context(patch.object(references, '_native_transfer', request))
            stack.enter_context(patch.object(references._DemandedReferences, 'resolve_many', resolve))
            stack.enter_context(patch.object(features, 'demand_references',
                                            lambda *args: self.call('demand_construction', demand, *args)))

    def report(self):
        def ns(name):
            return self.totals[name][1] if name in self.totals else 0

        eager_known = sum(ns(name) for name in ('modified_ocp', 'modified_iteration', 'generated_ocp',
                                               'generated_size', 'is_deleted_ocp', 'python_filter'))
        return {'calls_and_ns': dict(self.totals), 'eager_features': self.named_requests,
                'native_bridge_calls': self.native_calls,
                'eager_python_bookkeeping_ns': ns('eager_forward') - eager_known,
                'native_python_bookkeeping_ns': ns('resolve_excluding_nested') - ns('native_transfer_outer'),
                'history_scope_ns': ns('python_modified_shape') + ns('eager_forward')
                + ns('resolve_excluding_nested') + ns('demand_construction')}


descendants = references.descendants


def _micro(width):
    corners = ((0., 0.), (width, 0.), (width, 24.), (0., 24.))
    stock = features.extrude(corners, 10., point_ids=tuple('ABCD'), reference_source='Stock')
    return features.fillet(features.hole(stock, 10., 8., 4.), 2.)


def _timed(action, mode, trace=None):
    with ExitStack() as stack:
        stack.enter_context(references.eager_history() if mode == 'eager' else nullcontext())
        if trace is not None:
            trace.install(stack, mode)
        start = perf_counter_ns()
        result = action()
        elapsed = perf_counter_ns() - start
    return result, elapsed


def _pair_evaluations(trials):
    document = model.new_document()
    evaluate = lambda: model.evaluate(document)
    expected, _ = _timed(evaluate, 'eager')
    witness = _witness(expected.stage)
    for mode in ('eager', 'native'):
        _timed(evaluate, mode)
    rows = []
    for index in range(trials):
        modes = ('eager', 'native') if index % 2 == 0 else ('native', 'eager')
        row = {'first': modes[0]}
        for mode in modes:
            for profiled in (index % 2 == 1, index % 2 == 0):
                trace = _Trace() if profiled else None
                result, wall = _timed(evaluate, mode, trace)
                require(result.measure == expected.measure and _witness(result.stage) == witness,
                        'History profiling changed the model output')
                if trace is None:
                    row[mode + '_wall_ns'] = wall
                else:
                    row[mode + '_profiled'] = {'wall_ns': wall, **trace.report()}
        rows.append(row)
    return rows


def _compare_micro(trials):
    widths = list(range(41, 49))
    rows = []
    for index in range(trials):
        width = widths[index % len(widths)]
        trace = _Trace()
        profiled, wall = _timed(lambda: _micro(width), 'eager', trace)
        plain, _ = _timed(lambda: _micro(width), 'eager')
        with references.eager_history():
            history_stages, original = historical_probe(width)
        require(_witness(plain) == _witness(profiled) == _witness(history_stages[-1]),
                'Micro fixture changed under instrumentation')
        rows.append({'width_mm': width, 'wall_ns': wall, 'historical_probe_replay': original, **trace.report()})
    return rows


def _ms(value):
    return value / 1e6


def _aggregate(rows, micro):
    profile = {}
    for mode in ('eager', 'native'):
        trace = [row[mode + '_profiled'] for row in rows]
        keys = sorted({key for row in trace for key in row['calls_and_ns']})
        profile[mode] = {key: {'p50_calls': median(row['calls_and_ns'].get(key, [0, 0])[0] for row in trace),
                               'ms': summary([_ms(row['calls_and_ns'].get(key, [0, 0])[1]) for row in trace])}
                         for key in keys}
    micros = [_ms(row['calls_and_ns']['eager_forward'][1]) * 1000
              / sum(item['kernel_members'] for item in row['eager_features']) for row in micro]
    legacy = [
        sum(step['history_ms'] for step in row['historical_probe_replay']['features'].values()) * 1000
        / sum(step['live_refs'] for step in row['historical_probe_replay']['features'].values()) for row in micro]
    eager_names = [sum(step['kernel_members'] for step in row['eager_profiled']['eager_features']) for row in rows]
    native_names = [sum(call['kernel_members'] for call in row['native_profiled']['native_bridge_calls'])
                    for row in rows]
    require(len(set(eager_names + native_names)) == 1, 'The real evaluation did not use equal reference work')
    return {
        'wall_ms': {mode: summary([_ms(row[mode + '_wall_ns']) for row in rows]) for mode in ('eager', 'native')},
        'wall_native_minus_eager_ms': _paired([_ms(row['native_wall_ns'] - row['eager_wall_ns']) for row in rows]),
        'profiled_wall_native_minus_eager_ms': _paired([_ms(row['native_profiled']['wall_ns'] -
                                                            row['eager_profiled']['wall_ns']) for row in rows]),
        'profiled_history_native_minus_eager_ms': _paired([_ms(row['native_profiled']['history_scope_ns'] -
                                                               row['eager_profiled']['history_scope_ns']) for row in rows]),
        'history_scope_ms': {mode: summary([_ms(row[mode + '_profiled']['history_scope_ns']) for row in rows])
                             for mode in ('eager', 'native')},
        'history_as_share_of_unprofiled_wall': {
            mode: median(row[mode + '_profiled']['history_scope_ns'] / row[mode + '_wall_ns'] for row in rows)
            for mode in ('eager', 'native')},
        'python_micro_history_us_per_name': {key.replace('_ms', '_us'): value for key, value in summary(micros).items()},
        'historical_probe_replayed_history_us_per_name':
            {key.replace('_ms', '_us'): value for key, value in summary(legacy).items()},
        'members_both_routes_per_evaluation': eager_names[0],
        'groups': profile,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, default=32)
    parser.add_argument('--core', choices=('pinned', 'default'), default='pinned')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.trials < 8:
        parser.error('At least eight trials cover eight independent micro fixtures')
    cores = physical_cpus(1) if args.core == 'pinned' else ()
    if args.core == 'pinned':
        require(len(cores) == 1 and set_affinity(cores) == 'process-mask', 'Cannot qualify the one-core mode')
    rows = _pair_evaluations(args.trials)
    micro = _compare_micro(args.trials)
    sources = [Path(module.__file__) for module in (features, model, query, references)] + [
        Path(__file__), ROOT / 'phase1/native_history/history.cpp', ROOT / 'phase0/native_threads/reference_probe.py']
    report = {
        'protocol': {'standard_independent_models': 1, 'micro_independent_models': 8, 'pairs': args.trials,
                     'cpu': cores[0].logical_index if cores else 'OS default',
                     'timer': 'QPC/steady clock, no serialization or parity checks in timed intervals',
                     'binding_scope': 'Python OCP call times include dispatch and OCCT. Native timings split C++ '
                                      'kernel calls from Python object conversions. Outer minus inner bridge '
                                      'also includes creating the timing receipt.',
                     'history_scope': 'disjoint forwarding/shape-copy lookups and demand setup/resolution'},
        'sources_sha256': {str(path.relative_to(ROOT)): _sha(path) for path in sources},
        'native_module_sha256': _sha(native_history.__file__),
        'summary': _aggregate(rows, micro), 'rows': rows, 'micro_rows': micro,
    }
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')
    print(json.dumps({key: value for key, value in report['summary'].items() if key != 'groups'}, indent=2))


if __name__ == '__main__':
    main()
