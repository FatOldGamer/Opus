"""Time reference resolution on the regular native route without tracing the C++ bridge."""

from argparse import ArgumentParser
from contextlib import ExitStack
import json
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from unittest.mock import patch

from . import features, model, query, references
from .cpu_topology import physical_cpus, set_affinity
from .profile_history_evaluation import ROOT, _paired, _sha
from .verify import require, summary
from .verify_native_history import _witness


class _HistoryTimer:
    def __init__(self):
        self.started = []
        self.rows = []

    def wrap(self, label, action):
        def timed(*args, **kwargs):
            self.started.append(0)
            begin = perf_counter_ns()
            try:
                return action(*args, **kwargs)
            finally:
                elapsed = perf_counter_ns() - begin
                nested = self.started.pop()
                self.rows.append((label, elapsed - nested))
                if self.started:
                    self.started[-1] += elapsed
        return timed

    def install(self, stack):
        targets = (
            (references._DemandedReferences, 'resolve_many', 'resolve'),
            (references._DemandedReferences, '_release_inputs', 'release_builders'),
            (features, 'demand_references', 'setup'),
            (features.BRepBuilderAPI_Copy, 'ModifiedShape', 'anchor_on_copy'),
        )
        for owner, name, label in targets:
            action = getattr(owner, name, None)
            if action is not None:
                stack.enter_context(patch.object(owner, name, self.wrap(label, action)))


def _measure(trials):
    part = model.new_document()
    expected = model.evaluate(part)
    witness = _witness(expected.stage)
    rows = []
    for i in range(trials):
        record = {}
        for profiled in (i % 2 == 0, i % 2 == 1):
            with ExitStack() as stack:
                trace = _HistoryTimer() if profiled else None
                if trace is not None:
                    trace.install(stack)
                begin = perf_counter_ns()
                result = model.evaluate(part)
                elapsed = (perf_counter_ns() - begin) / 1e6
            require(_witness(result.stage) == witness and result.measure == expected.measure,
                    'Timing reference resolution changed the evaluated part')
            if trace is None:
                record['normal_ms'] = elapsed
            else:
                trace_sum = sum(ns for _, ns in trace.rows)
                builder_release = sum(ns for label, ns in trace.rows if label == 'release_builders')
                record.update(profiled_ms=elapsed, spans_ns=trace.rows, history_ms=trace_sum / 1e6,
                              release_ms=builder_release / 1e6,
                              history_without_builder_release_ms=(trace_sum - builder_release) / 1e6,
                              resolve_calls=sum(label == 'resolve' for label, _ in trace.rows))
        rows.append(record)
    return rows


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, default=64)
    parser.add_argument('--core', choices=('pinned', 'default'), default='pinned')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    require(args.trials >= 20 and references.uses_native_history(), 'Load the native module and use at least 20 trials')
    cpu = None
    if args.core == 'pinned':
        cores = physical_cpus(1)
        require(len(cores) == 1 and set_affinity(cores) == 'process-mask', 'Could not pin evaluation')
        cpu = cores[0].logical_index
    rows = _measure(args.trials)
    fields = ('normal_ms', 'profiled_ms', 'history_ms', 'release_ms', 'history_without_builder_release_ms')
    summaries = {key: summary([row[key] for row in rows]) for key in fields}
    summaries['profiled_minus_normal_ms'] = _paired([row['profiled_ms'] - row['normal_ms'] for row in rows])
    summaries['p50_resolve_calls'] = median(row['resolve_calls'] for row in rows)
    summaries['p50_history_share_of_normal_evaluation'] = median(row['history_ms'] / row['normal_ms'] for row in rows)
    summaries['p50_reference_work_share_of_normal_evaluation'] = median(
        row['history_without_builder_release_ms'] / row['normal_ms'] for row in rows)
    source_files = [Path(module.__file__) for module in (features, model, query, references)] + [
        Path(__file__), ROOT / 'phase1/native_history/history.cpp']
    report = {'independent_models': 1, 'paired_repeats': len(rows), 'cpu': cpu, 'summary': summaries, 'rows': rows,
              'source_sha256': {str(p.relative_to(ROOT)): _sha(p) for p in source_files},
              'module_sha256': _sha(Path(references._history_module.__file__))}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2)
        stream.write('\n')
    print(json.dumps(summaries, indent=2))


if __name__ == '__main__':
    main()
