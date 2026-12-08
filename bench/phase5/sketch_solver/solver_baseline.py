"""Freeze the original Opus sketch solver's scale, drag and conflict behaviour."""

import argparse
from dataclasses import replace
from hashlib import sha256
import json
from math import hypot
from pathlib import Path
from random import Random
from statistics import median
from time import perf_counter_ns

from audit.formal import ROUND_CRITERIA, ROOT
from phase1.sketch import Circle, Constraint, Line, Point, Sketch, rectangle_fixture, solve
from phase1.output_port_canary_a10 import Canary


FIXTURES = Path(__file__).with_name('drag-fixtures.json')


def grid(size):
    rng = Random(1729)
    points = []
    lines = []
    constraints = [Constraint('fix', ('p0_0',), (0, 0), 'origin')]
    expected = {}
    for row in range(size):
        for column in range(size):
            name = f'p{row}_{column}'
            x, y = 10 * column, 6 * row
            expected[name] = x, y
            points.append(Point(name, x + rng.uniform(-.2,.2), y + rng.uniform(-.2,.2)))
            for kind, a, other, length in (('horizontal', column, f'p{row}_{column-1}', 10),
                                           ('vertical', row, f'p{row-1}_{column}', 6)):
                if a:
                    link = f'{kind}-{name}'
                    lines.append(Line(link, other, name))
                    constraints += [Constraint(kind, (link,), id=f'{link}-direction'),
                                    Constraint('length', (link,), length, f'{link}-length')]
    return Sketch(tuple(points), tuple(lines), constraints=tuple(constraints)), expected


def _failure_chain():
    points = tuple(Point(name, x, 0) for name, x in zip('ABC', (0,3,6), strict=True))
    constraints = (Constraint('fix', ('A',), (0,0), 'fixed'),
                   Constraint('distance_x', ('A','B'), 3, 'ab'),
                   Constraint('distance_x', ('B','C'), 3, 'bc'),
                   Constraint('position_x', ('C',), 7, 'end'))
    return Sketch(points, constraints=constraints)


def rectangle_sizes(document, count):
    expected = {}
    for index in range(count):
        origin = 28.0 * index
        width, height = 20.0 + index % 4, 8.0 + index % 3
        for end, coords in zip('abcd', ((origin,0), (origin+width,0), (origin+width,height), (origin,height)), strict=True):
            expected[f'r{index:03d}.{end}'] = coords
    return document, expected


def _solution_shape(result):
    return {'status': result.status, 'dof': result.degrees_of_freedom, 'rank': result.rank,
            'iterations': result.iterations, 'islands': len(result.islands), 'max_residual': result.max_residual,
            'redundant_equations': result.redundant_equations,
            'diagnostics': [{'code': row.code, 'constraint_ids': row.constraint_ids} for row in result.diagnostics]}


def _solve(case, expected, tolerance, *, inconsistent=False):
    start = perf_counter_ns()
    answer = solve(case)
    end = perf_counter_ns()
    row = _solution_shape(answer)
    if inconsistent:
        row['oracle_matches'] = answer.status == 'inconsistent'
        row['conflict_ids_traceable'] = any(d.code == 'conflict' and d.constraint_ids for d in answer.diagnostics)
    else:
        error = max(hypot(*(actual - correct for actual, correct in zip(answer.points[key], point, strict=True)))
                    for key, point in expected.items())
        row.update(oracle_matches=error <= tolerance and answer.degrees_of_freedom == 0,
                   maximum_coordinate_error_mm=error)
    witness = json.dumps([answer.points, answer.radii, row], sort_keys=True, allow_nan=False).encode()
    return {'block_start_ns': start, 'block_end_ns': end, 'solve_ms': (end - start)/1e6,
            'witness_sha256': sha256(witness).hexdigest(), **row}


def drag(fixture, fixture_type, index, tolerance):
    source = fixture['source']
    if fixture_type == 'tangent-circle-stays-on-accepted-side':
        name = 'O'
        initial = Sketch(tuple(Point(key, *source[key]) for key in ('A','B','O')), (Line('L','A','B'),),
                         (Circle('C','O',source['radius']),),
                         (Constraint('fix', ('A',), source['A']), Constraint('fix', ('B',), source['B']),
                          Constraint('radius', ('C',), source['radius']), Constraint('tangent', ('L','C'))))
    else:
        name = 'B'
        initial = Sketch((Point('A', *source['A']), Point('B', *source['B'])),
                         constraints=(Constraint('fix', ('A',), source['A']),
                                      Constraint('distance', ('A','B'), source['length'])))
    offset = fixture['pointer_offsets'][index % len(fixture['pointer_offsets'])]
    pointer = tuple(a + b for a,b in zip(source[name], offset, strict=True))
    seeded = replace(initial, points=tuple(replace(p,x=pointer[0],y=pointer[1]) if p.id == name else p
                                           for p in initial.points))
    if name == 'B':
        norm = hypot(*pointer)
        expected = tuple(source['length'] * point/norm for point in pointer)
    else:
        expected = pointer[0], source['radius']
    start = perf_counter_ns()
    answer = solve(seeded)
    end = perf_counter_ns()
    actual = answer.points[name]
    minimum_error = hypot(actual[0]-expected[0], actual[1]-expected[1])
    branch_ok = name == 'B' or actual[1] > 0
    anchor_ok = all(hypot(*(actual_value - exact for actual_value, exact in
                            zip(answer.points[key], source[key], strict=True))) <= tolerance
                    for key in (('A',) if name == 'B' else ('A','B')))
    size_ok = (abs(hypot(*actual) - source['length']) <= tolerance if name == 'B' else
               abs(abs(actual[1]) - answer.radii['C']) <= tolerance and
               abs(answer.radii['C'] - source['radius']) <= tolerance)
    return {'block_start_ns': start, 'block_end_ns': end, 'solve_ms': (end - start) / 1e6,
            **_solution_shape(answer), 'pointer_mm': pointer, 'expected_mm': expected, 'result_mm': actual,
            'minimum_position_error_mm': minimum_error, 'branch_preserved': branch_ok,
            'constraints_preserved': anchor_ok and size_ok,
            'oracle_matches': minimum_error <= tolerance and branch_ok and anchor_ok and size_ok}


def measure(blocks, plan):
    file = json.loads(FIXTURES.read_bytes())
    tolerance = file['absolute_tolerance_mm']
    cases = {f'islands:{count}': rectangle_sizes(rectangle_fixture(count), count)
             for count in plan['phase53']['island_counts']}
    cases.update({f'grid:{width}x{width}': grid(width) for width in (3,5,7)})
    cases['conflict'] = _failure_chain(), {}
    data = {}
    for name in (*cases, *(f"drag:{item['id']}" for item in file['cases'])):
        fixture = next((row for row in file['cases'] if name == 'drag:' + row['id']), None)
        rows = []
        for index in range(blocks):
            if fixture is not None:
                a = drag(fixture, fixture['id'], index, tolerance)
                aa = drag(fixture, fixture['id'], index, tolerance)
            else:
                document, expected = cases[name]
                a = _solve(document, expected, tolerance, inconsistent=name == 'conflict')
                aa = _solve(document, expected, tolerance, inconsistent=name == 'conflict')
            rows.append({'block': index, 'a': a, 'aa': aa})
        data[name] = rows
        print(f'F5.3 {name} {len(rows)} paren', flush=True)
    return {'cases': data, 'criteria': plan, 'fixture_sha256': sha256(FIXTURES.read_bytes()).hexdigest(),
            'drive_path': 'direct current solve from pointer-seeded sketches, no editor drag lifecycle'}


def _summary(rows, protocol):
    values = sorted(row['a']['solve_ms'] for row in rows)
    minimum = protocol['min_offers_for_p95']
    if not values:
        return {'n': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None, 'aa_p50_delta_ms_ci95': None}
    pairs = [row['aa']['solve_ms'] - row['a']['solve_ms'] for row in rows]
    rng = Random(protocol['seed'])
    differences = sorted(median(rng.choices(pairs, k=len(pairs))) for _ in range(protocol['bootstrap_repetitions']))
    det_keys = ('oracle_matches','status','dof','rank','minimum_position_error_mm','branch_preserved',
                'constraints_preserved','witness_sha256')
    return {'n': len(values), 'p50_ms': median(values),
            'p95_ms': values[(95*len(values)+99)//100-1] if len(values) >= minimum else None,
            'max_ms': values[-1], 'oracle_matches': sum(row['a']['oracle_matches'] for row in rows),
            'identical_repeated_results': sum(all(row['a'].get(key) == row['aa'].get(key) for key in det_keys) for row in rows),
            'aa_p50_delta_ms_ci95': [differences[124], differences[4874]] if len(rows) >= 10 else None}


def attach_canary(report, wakes, threshold):
    protocol = report['criteria']['protocol']
    detector = Canary(wakes, protocol)
    for rows in report['cases'].values():
        for block in rows:
            for row in (block['a'], block['aa']):
                row['host_filter'] = detector.classify(row['block_start_ns'], row['block_end_ns'])
    report['all_blocks'] = {name: _summary(rows, protocol) for name, rows in report['cases'].items()}
    report['without_flagged'] = {
        name: _summary([row for row in rows if not row['a']['host_filter']['flagged']
                       and not row['aa']['host_filter']['flagged']], protocol)
        for name, rows in report['cases'].items()
    }
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, default=20)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    plan = json.loads(ROUND_CRITERIA.read_bytes())
    with options.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(measure(options.blocks, plan), stream, indent=2, allow_nan=False)
        stream.write('\n')
