"""Measure the exact output-port cutoff against an eager evaluation of the same edit."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import dataclass, replace
from hashlib import file_digest, sha256
from io import BytesIO
from itertools import permutations
import json
from math import isclose, pi
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import features, fixtures, model, query, references
from .cpu_topology import physical_cpus
from .planner_worker import _configure
from .verify import require, summary


PROBE = 'Blinde proefboring'
FILLET = 'Achterafronding'
MODES = ('eager', 'previous_cutoff', 'cutoff')
ORDERS = tuple(permutations(MODES))


@dataclass(frozen=True)
class Case:
    prior: model.Evaluation
    complete: model.Evaluation
    equal: bool
    final_ports: query.OutputPorts
    final_brep: bytes

    @property
    def gate_stages(self):
        return self.complete.features[PROBE].stage, self.prior.features[PROBE].stage


def _timed(action):
    start = perf_counter_ns()
    result = action()
    return result, (perf_counter_ns() - start) / 1e6


def _body_digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _brep(stage):
    buffer = BytesIO()
    query.BRepTools.Write_s(stage.shape, buffer, False, False,
                            query.TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    return buffer.getvalue()


def _recomputed(evaluation):
    return tuple(step.name for step in evaluation.profile[2:-1] if not step.reused)


def _compare_gate(case, ports_for=query.output_ports):
    new, old = map(ports_for, case.gate_stages)
    return new is not None and old is not None, new == old


def _cases(holes):
    if holes:
        stock = fixtures.plate(holes)
        qualification = model.evaluate(stock)
        fixtures.plate_oracle(qualification, holes)
        width = fixtures.PLATE_WIDTH
    else:
        source = model.new_document()
        stock = replace(source, features=source.features[:1])
        width = 120.0
    fillet = model.Feature(FILLET, 'fillet', (('radius', 2.),), 'rear_top')

    def with_hole(x):
        hole = model.Feature(PROBE, 'hole', (('x', x), ('y', 30.), ('diameter', 2.), ('depth', 2.)), 'face')
        return replace(stock, features=(*stock.features, hole, fillet))

    before = model.evaluate(with_hole(width + 100.))
    require(query.output_ports(before.stage) is not None, 'The fixture has no exact output ports')
    cases = {}
    for label, x, equal in (('unchanged', width + 50., True), ('changed', 30., False)):
        complete = model.evaluate(with_hole(x))
        final_ports = query.output_ports(complete.stage)
        require(final_ports is not None and complete.measure['valid'] and complete.measure['solids'] == 1,
                'The full evaluation did not return valid exact geometry')
        removed = before.measure['volume'] - complete.measure['volume']
        require(isclose(removed, 0. if equal else 2 * pi, abs_tol=1e-6, rel_tol=0),
                'The real blind cut did not remove the analytically expected volume')
        case = Case(before, complete, equal, final_ports, _brep(complete.stage))
        require(_compare_gate(case) == (True, equal), f'The {label} gate fixture has the wrong exact evidence')
        cases[label] = case
    return cases


def _verify_evaluation(case, result, *, cutoff):
    skipped = case.equal and cutoff
    require(_recomputed(result) == ((PROBE,) if skipped else (PROBE, FILLET)),
            'The active evaluation performed the wrong feature work')
    require((result.stage is case.prior.stage) == skipped, 'The active evaluation retained the wrong terminal body')
    require(result.document == case.complete.document and result.measure == case.complete.measure and
            query.output_ports(result.stage) == case.final_ports and _brep(result.stage) == case.final_brep,
            'The evaluated document, solid or named reference ports differ from a full rebuild')


def _previous_cutoff(candidate, previous, fresh_cache, previous_cache, *, certify=query.output_ports):
    new = certify(candidate)
    old = certify(previous) if new is not None else None
    if new is None or old is None:
        return query.PortDecision.UNKNOWN
    return query.PortDecision.EQUAL if new == old else query.PortDecision.DIFFERENT_EXACT


def _eager(*args, **kwargs):
    return query.PortDecision.UNKNOWN


def _edit(case):
    return model.evaluate(case.complete.document, previous=case.prior)


class _GateProfile:
    def __init__(self):
        self._write = query.BRepTools.Write_s
        self._sha256 = query.sha256
        self.gate_ns = self.port_ns = self.serialization_ns = self.hash_ns = 0
        self.port_calls = self.writes = self.hashes = self.bytes = 0
        self.decisions = Counter()

    def gate(self, compare, *args, **kwargs):
        start = perf_counter_ns()
        result = compare(*args, **kwargs)
        self.gate_ns += perf_counter_ns() - start
        self.decisions[result.value] += 1
        return result

    def port(self, stage):
        start = perf_counter_ns()
        result = query.output_ports(stage)
        self.port_ns += perf_counter_ns() - start
        self.port_calls += 1
        return result

    def write(self, shape, stream, *options):
        start = perf_counter_ns()
        result = self._write(shape, stream, *options)
        self.serialization_ns += perf_counter_ns() - start
        self.writes += 1
        self.bytes += stream.tell()
        return result

    def sha256(self, namespace):
        start = perf_counter_ns()
        digest = self._sha256(namespace)
        self.hash_ns += perf_counter_ns() - start
        self.hashes += 1
        return _DigestProfile(digest, self)

    def report(self):
        return {'decisions': dict(self.decisions), 'gate_ms': self.gate_ns / 1e6,
                'port_calls': self.port_calls, 'serialized_breps': self.writes, 'sha256_digests': self.hashes,
                'serialized_bytes': self.bytes, 'ports_ms': self.port_ns / 1e6,
                'serialization_ms': self.serialization_ns / 1e6, 'sha256_ms': self.hash_ns / 1e6,
                'remaining_port_work_ms': (self.port_ns - self.serialization_ns - self.hash_ns) / 1e6}


class _DigestProfile:
    def __init__(self, digest, profile):
        self._digest = digest
        self._profile = profile

    def update(self, payload):
        start = perf_counter_ns()
        self._digest.update(payload)
        self._profile.hash_ns += perf_counter_ns() - start

    def digest(self):
        start = perf_counter_ns()
        value = self._digest.digest()
        self._profile.hash_ns += perf_counter_ns() - start
        return value


def _gate(case, compare, cache, *, certify=query.output_ports):
    return compare(*case.gate_stages, query.OutputPortCache(), cache, certify=certify)


def _profile_action(case, *, edit, mode, old_cache):
    profile = _GateProfile()
    compare = model.compare_output_ports if mode == 'cutoff' else _previous_cutoff

    def gate(*args, **kwargs):
        return profile.gate(compare, *args, **kwargs)

    with (patch.object(model, 'output_ports', profile.port),
          patch.object(model, 'compare_output_ports', gate),
          patch.object(query, 'BRepTools', SimpleNamespace(Write_s=profile.write)),
          patch.object(query, 'sha256', profile.sha256)):
        result = _edit(case) if edit else _gate(case, gate, old_cache, certify=profile.port)
    equal = query.PortDecision.EQUAL
    expected_decision = (equal if case.equal else query.PortDecision.BYPASSED_DIFFERENT if mode == 'cutoff'
                         else query.PortDecision.DIFFERENT_EXACT)
    if edit:
        _verify_evaluation(case, result, cutoff=True)
    else:
        require(result is expected_decision, 'Instrumentation changed isolated port equality')
    gates = 2 if edit and not case.equal else 1
    expected = 2 * gates if mode == 'previous_cutoff' else int(case.equal)
    require(profile.decisions == {expected_decision.value: gates}, 'Unexpected gate decision or feature scope')
    require(profile.port_calls == profile.writes == profile.hashes == expected,
            'The production edit used the wrong number of exact gate serializations or hashes')
    return profile.report()


def _benchmark(case, trials, profile_trials):
    before = query.output_ports(case.prior.stage)
    for mode in MODES:
        _verify_evaluation(case, _one_edit(case, mode)[0], cutoff=mode != 'eager')
    compare = model.compare_output_ports
    previous_cache = query.OutputPortCache()
    expected_gate = query.PortDecision.EQUAL if case.equal else query.PortDecision.BYPASSED_DIFFERENT
    require(_gate(case, compare, previous_cache) is expected_gate, 'The optimized gate took the wrong route')
    rows = []
    for trial in range(trials):
        order = ORDERS[trial % len(ORDERS)]
        row = {'order': order}
        for mode in order:
            result, row[f'{mode}_ms'] = _one_edit(case, mode)
            _verify_evaluation(case, result, cutoff=mode != 'eager')
        gates = (('cutoff', compare), ('previous_cutoff', _previous_cutoff))
        for mode, action in gates if trial % 2 == 0 else reversed(gates):
            decision, row[f'isolated_{mode}_ms'] = _timed(lambda: _gate(case, action, previous_cache))
            require((decision is query.PortDecision.EQUAL) == case.equal, 'The isolated gate changed classification')
        row['cutoff_minus_eager_ms'] = row['cutoff_ms'] - row['eager_ms']
        row['cutoff_minus_previous_ms'] = row['cutoff_ms'] - row['previous_cutoff_ms']
        rows.append(row)
    profiles = {mode: {label: [_profile_action(case, edit=edit, mode=mode, old_cache=previous_cache)
                              for _ in range(profile_trials)]
                       for label, edit in (('whole_edit', True), ('isolated_gate', False))}
                for mode in ('previous_cutoff', 'cutoff')}
    require(query.output_ports(case.prior.stage) == before, 'An evaluation changed the authoritative previous body')
    metrics = ('eager_ms', 'previous_cutoff_ms', 'cutoff_ms', 'isolated_previous_cutoff_ms', 'isolated_cutoff_ms',
               'cutoff_minus_eager_ms', 'cutoff_minus_previous_ms')
    timing = {name: summary([row[name] for row in rows]) for name in metrics}
    overhead = 100 * (timing['cutoff_ms']['p50_ms'] / timing['eager_ms']['p50_ms'] - 1)
    gate = overhead < 0 if case.equal else overhead <= 5
    return {'equal_output_ports': case.equal, 'valid_exact_output_matches_full_rebuild': True,
            'full_rebuild_brep_sha256': sha256(case.final_brep).hexdigest(),
            'recomputed_eager': (PROBE, FILLET), 'recomputed_cutoff': (PROBE,) if case.equal else (PROBE, FILLET),
            'p50_overhead_vs_eager_percent': overhead, 'goal_met': gate, 'summary': timing,
            'rows': rows, 'instrumented_port_profiles': profiles}


def _one_edit(case, mode):
    if mode == 'cutoff':
        return _timed(lambda: _edit(case))
    # Alter only equality evaluation or the gate decision in the same model
    # evaluator. All three execute the usual feature and validity checks.
    compare = _eager if mode == 'eager' else _previous_cutoff
    with patch.object(model, 'compare_output_ports', compare):
        return _timed(lambda: _edit(case))


def _break_even(unchanged, changed, mode):
    saving = [row['eager_ms'] - row[f'{mode}_ms'] for row in unchanged['rows']]
    cost = [row[f'{mode}_ms'] - row['eager_ms'] for row in changed['rows']]

    def threshold(benefit, overhead):
        if benefit <= 0:
            return 1.0
        overhead = max(0., overhead)
        return overhead / (benefit + overhead)

    rng = Random(1729)
    boot = sorted(threshold(median(rng.choices(saving, k=len(saving))), median(rng.choices(cost, k=len(cost))))
                  for _ in range(5000))
    return {'paired_equal_saving_p50_ms': median(saving), 'paired_changed_cost_p50_ms': median(cost),
            'median_proxy_fraction': threshold(median(saving), median(cost)),
            'bootstrap_interval_95': [boot[125], boot[4874]]}


def run(trials, profile_trials, holes, threads):
    cpus = physical_cpus(threads)
    require(len(cpus) == threads, 'Not enough physical cores for the requested native thread budget')
    affinity = _configure(threads, cpus)
    results, break_even = {}, {}
    with features.planned_hole_batches(threads):
        for size in (0, holes):
            label = f'plate_{size}' if size else 'small'
            print(f'Exacte uitgangsmodellen voorbereiden voor {label}', flush=True)
            for name, case in _cases(size).items():
                results[f'{label}_{name}'] = _benchmark(case, trials, profile_trials)
                print(f'{label} {name} gecontroleerd', flush=True)
            break_even[label] = {mode: _break_even(results[f'{label}_unchanged'], results[f'{label}_changed'], mode)
                                 for mode in ('previous_cutoff', 'cutoff')}
    path = Path(__file__).parent
    return {'environment': machine_info(), 'kernel': kernel_identity(), 'affinity': affinity,
            'sources_sha256': {name: _body_digest(path / name)
                               for name in ('benchmark_output_ports.py', 'model.py', 'features.py', 'query.py',
                                            'references.py')},
            'protocol': {'trials_per_case': trials, 'instrumented_trials_per_case': profile_trials,
                         'plate_through_holes': holes, 'cut_probe': '2 mm deep, radius 1 mm',
                         'timer': 'whole model.evaluate from the same materialized baseline, except isolated gate rows',
                         'order': 'rotate all six mode orders over three-way paired trials',
                         'history_backend': 'native_on_demand' if references.uses_native_history() else 'python_eager',
                         'geometry_check': 'literal body bytes and complete exact ports against full rebuild',
                         'break_even': 'median-pair scenario, resampled independently within the two fixture strata',
                         'eager': 'production evaluator with equality gate replaced by an always-unknown decision',
                         'previous_cutoff': 'prior policy using two fresh exact output_ports evaluations per eligible gate',
                         'cutoff': 'current production gate with a warmed process-local previous feature output',
                         'isolated_gate': 'existing exact stages, both registered policies, fresh candidate evidence',
                         'profile': 'separate isolated gate and full active-edit runs measuring native writes and SHA-256 calls'},
            'cases': results, 'break_even': break_even}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, default=25)
    parser.add_argument('--profile-trials', type=int, default=5)
    parser.add_argument('--holes', type=int, default=150)
    parser.add_argument('--threads', type=int, default=4, choices=(1, 2, 4, 8))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.trials, args.profile_trials, args.holes) < 1:
        parser.error('trials, profile-trials and holes must be positive')
    report = run(args.trials, args.profile_trials, args.holes, args.threads)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
