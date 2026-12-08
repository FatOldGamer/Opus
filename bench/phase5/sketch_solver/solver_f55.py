"""Measure F5.5 without modifying the frozen production sketch solver."""

import argparse
from dataclasses import replace
from hashlib import sha256
import json
from math import ceil, hypot
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

from audit.formal import PHASE55_CRITERIA, ROOT
from phase1.sketch import Circle, Constraint, Line, Point, Sketch, rectangle_fixture, solve

from .continuation import DragSession
from .solver_baseline import FIXTURES, grid, rectangle_sizes


def _digest(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _baseline(path):
    receipt = json.loads(path.read_bytes())
    originals = ('phase1/sketch.py', 'phase5/sketch_solver/solver_baseline.py', FIXTURES.relative_to(ROOT).as_posix())
    found = {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in originals}
    if any(digest != receipt['formal_source_sha256'][name] for name, digest in found.items()):
        raise ValueError('The frozen solver or fixture source differs from the formal F5.3 baseline')
    return {'frozen_sources_sha256': found, 'f53_source_commit': receipt['git_commit'],
            'f53_result_sha256': sha256(path.read_bytes()).hexdigest()}


def _full_rectangles(sketch):
    # The length equation retains the x/y graph connection of each rectangle.
    # The horizontal relation and the unchanged starting orientation pick its
    # original positive-width solution.
    constraints = tuple(Constraint('length', (f'{row.refs[0].rsplit(".", 1)[0]}.bottom',), row.value)
                        if row.kind == 'distance_x' else row
                        for row in sketch.constraints if row.kind != 'equal')
    return replace(sketch, constraints=constraints)


def _full_grid(sketch):
    # Every row attaches horizontally, and the first column attaches adjacent
    # rows. Keep original lines and start coordinates for both variants.
    return replace(sketch, constraints=tuple(item for item in sketch.constraints
                                            if not item.id.startswith('vertical-')
                                            or item.id.split('_', 1)[1].startswith('0-')))


def _workloads(criteria, smoke):
    result = {}
    sizes = criteria['island_counts'][:2] if smoke else criteria['island_counts']
    widths = criteria['grid_widths'][:1] if smoke else criteria['grid_widths']
    for size in sizes:
        sketch, expected = rectangle_sizes(rectangle_fixture(size), size)
        result[f'redundant_f53/rectangles:{size}'] = (sketch, expected, size, False)
        result[f'fully_determined/rectangles:{size}'] = (_full_rectangles(sketch), expected, size, True)
    for size in widths:
        sketch, expected = grid(size)
        result[f'redundant_f53/grid:{size}x{size}'] = (sketch, expected, 1, False)
        result[f'fully_determined/grid:{size}x{size}'] = (_full_grid(sketch), expected, 1, True)
    return result


def _evidence(answer):
    return {'status': answer.status, 'rank': answer.rank, 'degrees_of_freedom': answer.degrees_of_freedom,
            'redundant_equations': answer.redundant_equations, 'islands': len(answer.islands),
            'equations': sum(island.equations for island in answer.islands),
            'iterations': answer.iterations, 'max_residual': answer.max_residual,
            'diagnostics': {code: sorted({label for item in answer.diagnostics if item.code == code
                                         for label in item.constraint_ids})
                            for code in sorted({item.code for item in answer.diagnostics})}}


def _observe(workload, criteria):
    sketch, expected, islands, fully_determined = workload
    start = perf_counter_ns()
    result = solve(sketch)
    end = perf_counter_ns()
    evidence = _evidence(result)
    error = max(hypot(*(actual - expected_value for actual, expected_value in zip(result.points[label], point,
                                                                                 strict=True)))
                for label, point in expected.items())
    matches = (error <= criteria['coordinate_tolerance_mm'] and len(result.islands) == islands
               and result.max_residual <= criteria['absolute_residual_tolerance']
               and result.rank == 2 * len(sketch.points)
               and result.degrees_of_freedom == criteria['fully_determined_degrees_of_freedom'])
    if fully_determined:
        matches = (matches and result.status == criteria['fully_determined_status']
                   and result.redundant_equations == criteria['fully_determined_redundant_equations'])
    else:
        matches = matches and result.status == criteria['redundant_status'] and result.redundant_equations > 0
    return {'block_start_ns': start, 'block_end_ns': end, 'solve_ms': (end - start) / 1e6,
            'dimensions': {'points': len(sketch.points), 'lines': len(sketch.lines),
                           'constraints': len(sketch.constraints)},
            **evidence, 'maximum_coordinate_error_mm': error, 'oracle_matches': matches,
            'witness_sha256': _digest([result.points, result.radii, evidence])}


def _score(predicted, truth):
    overlap = predicted & truth
    return {'predicted': sorted(predicted), 'true_positive': len(overlap),
            'false_positive': len(predicted - truth), 'false_negative': len(truth - predicted),
            'precision': len(overlap) / len(predicted) if predicted else None, 'recall': len(overlap) / len(truth)}


def _conflict(need):
    anchors = (Point('A', 0, 0), Point('B', 1, 0))
    core = (Constraint('position_x', ('A',), 0, 'start'),
            Constraint('distance_x', ('A', 'B'), 1, 'separation'),
            Constraint('position_x', ('B',), 2, 'end'))
    helpers = tuple(Point(f'S{index:02d}', index, 0) for index in range(1, need + 1))
    context = tuple(Constraint('distance_x', ('A', item.id), item.x, f'satisfied-{item.id}') for item in helpers)
    sketch = Sketch(anchors + helpers, constraints=core + context)
    # A = 0 and B = 2 imply B - A = 2, contradicting the unit separation.
    # Dropping any one core row leaves the other two plus every helper soluble.
    truth = {item.id for item in core}
    deletions = {}
    for index, (ax, bx) in enumerate(((1, 2), (0, 2), (0, 1))):
        rows = tuple(row for offset, row in enumerate(sketch.constraints) if offset != index)
        x = {'A': ax, 'B': bx, **{item.id: ax + item.x for item in helpers}}
        witness = Sketch(tuple(replace(item, x=x[item.id]) for item in sketch.points), constraints=rows)
        candidate = solve(witness)
        deletions[core[index].id] = {'status': candidate.status, 'max_residual': candidate.max_residual,
                                    'witness': x,
                                    'all_other_rows_satisfied': candidate.max_residual <= 1e-7
                                    and candidate.status in ('solved', 'underconstrained')}
    began = perf_counter_ns()
    observed = solve(sketch)
    ended = perf_counter_ns()
    row = _evidence(observed)
    context_residuals = [abs(observed.points[term.refs[1]][0] - observed.points['A'][0] - term.value)
                         for term in context]
    diagnosed = row['diagnostics']
    return {'block_start_ns': began, 'block_end_ns': ended, 'solve_ms': (ended - began) / 1e6,
            'minimal_conflict_ids': sorted(truth), 'satisfied_context_rows': sum(value <= 1e-7 for value in context_residuals),
            'deletions': deletions, 'observed': row, 'explicit_conflict': _score(set(diagnosed.get('conflict', ())), truth),
            'residual_symptoms': _score(set(diagnosed.get('unsatisfied', ())), truth),
            'oracle_matches': observed.status == 'inconsistent' and all(item <= 1e-7 for item in context_residuals)
            and all(value['all_other_rows_satisfied'] for value in deletions.values())}


def _drag_fixture(fixture):
    source = fixture['source']
    if 'radius' in source:
        sketch = Sketch(tuple(Point(key, *source[key]) for key in ('A', 'B', 'O')), (Line('L', 'A', 'B'),),
                        (Circle('C', 'O', source['radius']),), (Constraint('fix', ('A',), source['A']),
                         Constraint('fix', ('B',), source['B']), Constraint('radius', ('C',), source['radius']),
                         Constraint('tangent', ('L', 'C'))))
        return sketch, 'O'
    return Sketch(tuple(Point(key, *source[key]) for key in ('A', 'B')), constraints=(
        Constraint('fix', ('A',), source['A']), Constraint('distance', ('A', 'B'), source['length']))), 'B'


def _distance(first, second):
    return hypot(*(a - b for a, b in zip(first, second, strict=True)))


def _drag_oracle(solution, point, target, source, tolerance):
    actual = solution.points[point]
    if 'radius' in source:
        expected = target[0], source['radius']
        constraints = (_distance(solution.points['A'], source['A']) <= tolerance
                       and _distance(solution.points['B'], source['B']) <= tolerance
                       and abs(abs(actual[1]) - source['radius']) <= tolerance
                       and abs(solution.radii['C'] - source['radius']) <= tolerance)
        branch = actual[1] > 0
    else:
        delta = tuple(value - anchor for value, anchor in zip(target, source['A'], strict=True))
        expected = tuple(anchor + source['length'] * axis / hypot(*delta)
                         for anchor, axis in zip(source['A'], delta, strict=True))
        constraints = (_distance(solution.points['A'], source['A']) <= tolerance
                       and abs(_distance(actual, source['A']) - source['length']) <= tolerance)
        branch = True
    distance = _distance(actual, expected)
    return {'expected_mm': expected, 'result_mm': actual, 'minimum_position_error_mm': distance,
            'constraints_preserved': constraints, 'branch_preserved': branch,
            'oracle_matches': constraints and branch and distance <= tolerance}


def _trajectory(fixture, trajectory, random, criteria):
    sketch, point = _drag_fixture(fixture)
    offsets = fixture['pointer_offsets']
    source = fixture['source']
    session = DragSession(sketch, point)
    accepted = session.accepted
    steps = []
    for index in range(criteria['accepted_pointer_steps_per_trajectory']):
        delta = offsets[(trajectory + index) % len(offsets)]
        aim = tuple(a + b + random.uniform(-.05, .05) for a, b in zip(source[point], delta, strict=True))
        start = perf_counter_ns()
        event = session.move(aim)
        end = perf_counter_ns()
        cold = solve(replace(sketch, points=tuple(replace(item, x=aim[0], y=aim[1]) if item.id == point else item
                                                  for item in sketch.points)))
        tol = criteria['minimum_position_tolerance_mm']
        continued = _drag_oracle(event.exact, point, aim, source, tol)
        steps.append({'block_start_ns': start, 'block_end_ns': end, 'continuation_ms': (end - start) / 1e6,
                      'generation': event.generation, 'pointer_mm': aim, 'seed_mm': event.seed,
                      'previous_accepted_state_sha256': _digest([accepted.points, accepted.radii]),
                      'accepted_state_sha256': _digest([event.exact.points, event.exact.radii]),
                      'starts_from_previous': event.seed == accepted.points[point], 'accepted': event.accepted,
                      'solver_calls': event.solves, **continued, 'pointer_seed_control':
                      _drag_oracle(cold, point, aim, source, tol)})
        accepted = event.exact
    saved = session.finish()
    reproduced = solve(saved)
    publication = (saved.constraints == sketch.constraints and reproduced.points == accepted.points
                   and reproduced.radii == accepted.radii)
    return {'trajectory': trajectory, 'steps': steps, 'includes_pointer_under_line': any(s['pointer_mm'][1] < 0 for s in steps),
            'includes_pointer_above_line': any(s['pointer_mm'][1] > 0 for s in steps),
            'final_geometry_reproduced': publication,
            'oracle_matches': publication and all(s['accepted'] and s['starts_from_previous'] and s['oracle_matches'] for s in steps)}


def measure(plan, *, smoke=False):
    registered, protocol = plan['phase55'], plan['protocol']
    baseline = _baseline(ROOT / registered['baseline']['f53_reference_result'])
    workloads = _workloads(registered['baseline'], smoke)
    random = Random(protocol['seed'])
    blocks = 1 if smoke else protocol['paired_blocks']
    recorded = {name: [] for name in workloads}
    for index in range(blocks):
        order = list(workloads)
        random.shuffle(order)
        for name in order:
            arms = ['a', 'aa']
            random.shuffle(arms)
            row = {arm: _observe(workloads[name], registered['baseline']) for arm in arms}
            recorded[name].append({'block': index, 'arm_order': arms, **row})
        print(f'F5.5 baseline {index + 1}/{blocks}', flush=True)
    fixtures = json.loads(FIXTURES.read_bytes())['cases']
    gait = registered['drag']
    trajectories = 2 if smoke else gait['trajectories_per_fixture']
    random = Random(protocol['seed'])
    runs = {fixture['id']: [_trajectory(fixture, number, random, gait) for number in range(trajectories)]
            for fixture in fixtures if fixture['id'] in gait['fixtures']}
    conflict = _conflict(registered['conflict']['minimum_satisfied_constraints'])
    return {'smoke': smoke, 'criteria': plan, 'frozen_solver': baseline, 'cases': recorded, 'drag': runs,
            'conflict': conflict, 'drag_fixture_sha256': sha256(FIXTURES.read_bytes()).hexdigest(),
            'drag_path': 'headless pointer sequence from the latest accepted constrained preview',
            'pointer_seed_control_path': 'independent cold solve per pointer, same as the F5.3 diagnostic'}


def _summary(rows, protocol):
    values = sorted(block['a']['solve_ms'] for block in rows)
    if not values:
        return {'pairs': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None, 'aa_delta_ci95_ms': None}
    differences = [row['aa']['solve_ms'] - row['a']['solve_ms'] for row in rows]
    random = Random(protocol['seed'])
    boot = sorted(median(random.choices(differences, k=len(rows))) for _ in range(protocol['bootstrap_repetitions']))
    limit = (1 - protocol['confidence_level']) / 2
    first, last = int(limit * len(boot)), min(len(boot) - 1, ceil((1 - limit) * len(boot)) - 1)
    return {'pairs': len(values), 'p50_ms': median(values),
            'p95_ms': values[ceil(.95 * len(values)) - 1] if len(values) >= protocol['min_offers_for_p95'] else None,
            'max_ms': values[-1], 'aa_delta_ci95_ms': [boot[first], boot[last]],
            'both_oracles_match': sum(row['a']['oracle_matches'] and row['aa']['oracle_matches'] for row in rows),
            'identical_witnesses': sum(row['a']['witness_sha256'] == row['aa']['witness_sha256'] for row in rows)}


def summarize(report):
    protocol = report['criteria']['protocol']
    report['baseline_all'] = {name: _summary(rows, protocol) for name, rows in report['cases'].items()}
    report['drag_summary'] = {}
    for name, rows in report['drag'].items():
        steps = [step for row in rows for step in row['steps']]
        durations = sorted(step['continuation_ms'] for step in steps)
        report['drag_summary'][name] = {
            'trajectories': len(rows), 'distinct_trajectories': len({tuple(tuple(s['pointer_mm']) for s in row['steps'])
                                                                    for row in rows}),
            'passed_trajectories': sum(row['oracle_matches'] for row in rows), 'pointer_steps': len(steps),
            'branch_preserved_steps': sum(step['branch_preserved'] for step in steps),
            'constraints_preserved_steps': sum(step['constraints_preserved'] for step in steps),
            'pointer_seed_control_branch_steps': sum(step['pointer_seed_control']['branch_preserved'] for step in steps),
            'below_line_steps': sum(step['pointer_mm'][1] < 0 for step in steps),
            'maximum_position_error_mm': max(step['minimum_position_error_mm'] for step in steps),
            'pointer_step_p50_ms': median(durations),
            'pointer_step_p95_ms': durations[ceil(.95 * len(durations)) - 1]
            if len(durations) >= protocol['min_offers_for_p95'] else None,
        }
    criteria = report['criteria']['phase55']
    drag_cells = report['drag_summary']
    tangent = report['drag'].get('tangent-circle-stays-on-accepted-side', ())
    enough_drag = not report['smoke'] and all(row['distinct_trajectories'] == criteria['drag']['trajectories_per_fixture']
                                              for row in drag_cells.values())
    report['acceptance'] = {
        'formal_sample_size': not report['smoke'],
        'baseline_geometry_and_constraint_state': all(
            row['pairs'] == row['both_oracles_match'] == row['identical_witnesses'] for row in report['baseline_all'].values()),
        'headless_drag': enough_drag and all(row['passed_trajectories'] ==
                                             criteria['drag']['required_branch_preserving_trajectories_per_fixture']
                                             for row in drag_cells.values())
        and all(row['includes_pointer_under_line'] and row['includes_pointer_above_line'] for row in tangent),
        'conflict_minimality_and_satisfied_context': report['conflict']['oracle_matches'],
        'explicit_conflict_set_found': report['conflict']['explicit_conflict']['predicted'] ==
        report['conflict']['minimal_conflict_ids'],
    }
    return report


def attach_canary(report, wakes, threshold):
    from phase1.output_port_canary_a10 import Canary

    protocol = report['criteria']['protocol']
    detector = Canary(wakes, protocol)
    for rows in report['cases'].values():
        for pair in rows:
            for row in (pair['a'], pair['aa']):
                row['host_filter'] = detector.classify(row['block_start_ns'], row['block_end_ns'])
    report['baseline_without_flagged_pairs'] = {name: _summary([pair for pair in rows
                                                               if not pair['a']['host_filter']['flagged']
                                                               and not pair['aa']['host_filter']['flagged']], protocol)
                                                 for name, rows in report['cases'].items()}
    return summarize(report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--smoke', action='store_true')
    options = parser.parse_args()
    if options.output.exists():
        parser.error('Use a new report file')
    report = summarize(measure(json.loads(PHASE55_CRITERIA.read_bytes()), smoke=options.smoke))
    with options.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
