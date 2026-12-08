"""Check production cutoff decisions with independent native subshape and history evidence."""

from argparse import ArgumentParser
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter_ns
from unittest.mock import patch

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import model, query, references
from .benchmark_output_ports import _body_digest
from .cpu_topology import physical_cpus
from .output_port_oracle import rebuild, witness
from .planner_worker import _configure
from .sketch import Point, Sketch
from .verify import require, summary


def _hole(label, x, depth=2.):
    values = (('x', x), ('y', 20.), ('diameter', 2.), ('depth', depth))
    return model.Feature(label, 'hole', values, 'face')


def _stock(i, identifier='Stock'):
    width, length = 80 + i / 8, 52 + (i % 19) / 8
    coordinates = ((0., 0.), (width, 0.), (width, length), (0., length))
    points = tuple(Point(name, x, y) for name, (x, y) in zip('ABCD', coordinates, strict=True))
    return model.Document('Independent exact port oracle', (), Sketch(points), tuple('ABCD'),
                          (model.Feature(identifier, 'extrude', (('height', 12.),)),)), width


def _documents(kind, i):
    stock, width = _stock(i)
    quiet = _hole('Outside', width + 60.)
    fillet = model.Feature('Dependent fillet', 'fillet', (('radius', 1.),), 'rear_top')
    if kind == 'parameter_return':
        # Both depth values pass through the full stock. The machining operation
        # genuinely removes material and the changed parameter then returns.
        base = replace(stock, parameters=(('overtravel', 16. + i / 32),),
                       features=(*stock.features, _hole('Cut through stock', 20., 'overtravel'), fillet))
        return base, model.update_parameter(base, 'overtravel', 23. + i / 32), base
    if kind == 'suppressed_and_enabled':
        base = replace(stock, features=(*stock.features, quiet, _hole('Dependent through hole', 20., 16.), fillet))
        suppressed = replace(base, features=(stock.features[0], replace(quiet, suppressed=True), *base.features[2:]))
        return base, suppressed, base
    base = replace(stock, features=(*stock.features, quiet, fillet))
    moved = replace(base, features=(*stock.features, _hole(quiet.id, width + 41.), fillet))
    return base, moved


def _observe_eval(document, prior):
    trace = []
    compare, certify = model.compare_output_ports, model.output_ports
    active_certification = [0, 0]

    def exact(stage):
        started = perf_counter_ns()
        value = certify(stage)
        active_certification[0] += 1
        active_certification[1] += perf_counter_ns() - started
        return value

    def observe(candidate, previous, *args, **kwargs):
        active_certification[:] = (0, 0)
        started = perf_counter_ns()
        decision = compare(candidate, previous, *args, **kwargs)
        elapsed = perf_counter_ns() - started
        trace.append((candidate, previous, decision, elapsed, *active_certification))
        return decision

    with patch.object(model, 'compare_output_ports', observe), patch.object(model, 'output_ports', exact):
        start = perf_counter_ns()
        result = model.evaluate(document, previous=prior)
        elapsed = perf_counter_ns() - start
    return result, trace, elapsed


def _full_evidence(native_history, stage):
    evidence = witness(stage, native_history=native_history.get(id(stage)))
    if stage.ancestry.get('input_copies') == 1:
        require(evidence.native_history is not None, 'A full rebuilt feature had no direct OCCT history witness')
    return evidence


def _sequence(kind, i):
    documents = _documents(kind, i)
    prior_full, prior_history = rebuild(documents[0])
    prior = prior_full
    rows = []
    for step, document in enumerate(documents[1:], 1):
        full, history = rebuild(document)
        actual, trace, edited_ns = _observe_eval(document, prior)
        ids = {id(feature.stage): name for name, feature in prior.features.items()}
        gates = []
        for candidate, previous, decision, gate_ns, certifications, certify_ns in trace:
            name = ids[id(previous)]
            earlier = prior_full.features[name].stage
            terminal = full.features[name].stage
            old_witness = _full_evidence(prior_history, earlier)
            new_witness = _full_evidence(history, terminal)
            gates.append({'feature': name, 'oracle_equal': old_witness == new_witness,
                          'matched_candidate': witness(candidate) == witness(terminal), 'decision': decision.value,
                          'native_history_equal': old_witness.native_history == new_witness.native_history,
                          'candidate_brep_sha256': sha256(new_witness.body).hexdigest(),
                          'certifications': certifications, 'gate_ms': gate_ns / 1e6,
                          'certification_ms': certify_ns / 1e6})
        exact_gate_ms = sum(gate['gate_ms'] for gate in gates if gate['certifications'])
        rows.append({'edit': kind, 'case': i, 'transition': step, 'gates': gates, 'whole_edit_ms': edited_ns / 1e6,
                     'exact_gate_ms': exact_gate_ms, 'exact_gate_share_percent': 100 * exact_gate_ms / (edited_ns / 1e6),
                     'same_full_output': _full_evidence(prior_history, prior_full.stage) ==
                     _full_evidence(history, full.stage),
                     'result_matches_rebuild': actual.measure == full.measure and witness(actual.stage) == witness(full.stage)})
        prior_full, prior_history, prior = full, history, actual
    return rows


def _metadata(kind, i):
    stock, width = _stock(i)
    with_hole = replace(stock, features=(*stock.features, _hole('A true blind hole', width / 4)))
    before, old_history = rebuild(with_hole)
    alternate = with_hole
    if kind == 'origin':
        renamed = replace(stock.features[0], id=f'Independent origin {i}')
        alternate = replace(with_hole, features=(renamed, *with_hole.features[1:]))
    after, new_history = rebuild(alternate)
    candidate = after.stage
    if kind == 'reference':
        candidate = replace(candidate, refs={**candidate.refs, 'rear_top': candidate.refs['front_top']})
    if kind == 'history':
        # Inject a changed historical record on an independently rebuilt real
        # body while retaining the direct native histories as the control.
        copied = dict(candidate.ancestry['references'])
        original, = copied['face']
        copied['face'] = [{**original, 'deleted': not original['deleted']}]
        candidate = replace(candidate, ancestry={**candidate.ancestry, 'references': copied})
    old = _full_evidence(old_history, before.stage)
    new = witness(candidate, native_history=new_history[id(after.stage)])
    require(old.body == new.body and old != new and old.native_history == new.native_history,
            'The metadata control must use equal bodies and the same original native history')
    decisions = {'reference': old.named != new.named, 'origin': old.origins != new.origins,
                 'history': old.history_record != new.history_record}
    require(decisions[kind] and sum(decisions.values()) == 1, 'The fixture changed more than one evidence class')
    decision = query.compare_output_ports(candidate, before.stage, query.OutputPortCache(), query.OutputPortCache())
    return {'control': kind, 'case': i, 'equal_body_sha256': sha256(old.body).hexdigest(),
            'independent_differences': decisions, 'same_independent_native_history': True, 'decision': decision.value}


def _stats(values, *, percent=False):
    stats = summary(values)
    if len(values) < 20:
        del stats['p95_ms']
    return {key.removesuffix('_ms') + ('_percent' if key.endswith('_ms') else ''): value
            for key, value in stats.items()} if percent else stats


def run(sequences, metadata, threads):
    cpus = physical_cpus(threads)
    require(len(cpus) == threads, 'Requested physical cores unavailable')
    affinity = _configure(threads, cpus)
    all_rows = []
    controls = []
    timing = {}
    phenomena = ('parameter_return', 'suppressed_and_enabled', 'outside_stock')
    with references.eager_history():
        for kind in phenomena:
            rows = [row for i in range(sequences) for row in _sequence(kind, i)]
            eligible = [row for row in rows if any(gate['certifications'] for gate in row['gates'])]
            all_rows.extend(rows)
            timing[kind] = {'independent_sequences': sequences, 'transitions': len(rows),
                            'exact_paths': len(eligible),
                            'oracle_equal_final': sum(row['same_full_output'] for row in rows),
                            'decisions': dict(Counter(gate['decision'] for row in rows for gate in row['gates']))}
            if eligible:
                timing[kind].update(whole_edit=_stats([row['whole_edit_ms'] for row in eligible]),
                                    exact_gate=_stats([row['exact_gate_ms'] for row in eligible]),
                                    exact_gate_share_percent=_stats([row['exact_gate_share_percent'] for row in eligible],
                                                                    percent=True))
            print(f'{kind} gecontroleerd', flush=True)
        for kind in ('reference', 'origin', 'history'):
            controls.extend(_metadata(kind, i) for i in range(metadata))
            print(f'{kind} afzonderlijk gecontroleerd', flush=True)
    gates = [gate for row in all_rows for gate in row['gates']]
    false_equal = sum(gate['decision'] == 'equal' and not gate['oracle_equal'] for gate in gates)
    false_equal += sum(row['decision'] == 'equal' for row in controls)
    lost = sum(gate['oracle_equal'] and gate['decision'] != 'equal' for gate in gates)
    same_without_gate = sum(row['same_full_output'] and not row['gates'] for row in all_rows)
    wrong = sum(not row['result_matches_rebuild'] for row in all_rows)
    wrong_candidates = sum(not gate['matched_candidate'] for gate in gates)
    counted_phenomena = sum(stats['oracle_equal_final'] and stats['decisions'].get('equal', 0) > 0
                            for stats in timing.values())
    metadata_outcomes = dict(Counter(row['decision'] for row in controls))
    files = ('verify_output_ports_a5.py', 'output_port_oracle.py', 'benchmark_output_ports.py',
             'model.py', 'query.py', 'features.py', 'references.py', 'sketch.py')
    root = Path(__file__).parent
    return {'kernel': kernel_identity(), 'host': machine_info(), 'affinity': affinity,
            'sources_sha256': {name: _body_digest(root / name) for name in files},
            'protocol': {'sequences_per_phenomenon': sequences, 'direct_equal_body_controls_per_class': metadata,
                         'oracle': 'literal body and named-subshape OCCT B-reps plus direct Modified/Generated/IsDeleted sets',
                         'timing': 'real incremental model.evaluate, with a timed wrapper around active exact decisions only'},
            'summary': {'independent_equal_phenomena_observed': counted_phenomena, 'edit_transitions': len(all_rows),
                        'direct_equal_body_controls': len(controls), 'direct_control_decisions': metadata_outcomes,
                        'false_equal': false_equal, 'lost_cutoffs': lost, 'equal_final_without_gate': same_without_gate,
                        'wrong_final_outputs': wrong,
                        'wrong_gate_candidates': wrong_candidates,
                        'all_criteria_met': counted_phenomena >= 3 and metadata_outcomes.get('different_exact', 0) >= 200
                        and false_equal == lost == wrong == wrong_candidates == same_without_gate == 0},
            'timing_by_phenomenon': timing, 'rows': all_rows, 'metadata_controls': controls}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--sequences', type=int, default=24)
    parser.add_argument('--metadata', type=int, default=70)
    parser.add_argument('--threads', type=int, default=4, choices=(1, 2, 4, 8))
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.sequences, args.metadata) < 1:
        parser.error('Sequence and metadata counts must be positive')
    report = run(args.sequences, args.metadata, args.threads)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(report['summary'], indent=2))


if __name__ == '__main__':
    main()
