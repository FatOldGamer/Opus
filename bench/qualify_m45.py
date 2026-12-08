"""Qualify C02 against its unchanged analytical oracles and repeat the M4.4 regression checks."""
import json
import math

from qualify_m41 import ROOT, main, require
from qualify_m44 import PARTS, extra_observation, fixture, qualify as previous


def qualify(executable, out, commit):
    regression = previous(executable, out, commit)
    paired = {}
    for adapter in ('legacy', 'rust'):
        report = json.loads((out / f'{adapter}.json').read_bytes())
        paired[adapter] = {r['id']: r for r in report['contracts']['C02']['cases']}
    rust, legacy = paired['rust'], paired['legacy']
    require(len(rust) == 24 and rust.keys() == legacy.keys(), 'Incomplete C02 comparison')
    legacy_green = [key for key, row in legacy.items() if row['passed']]
    require(len(legacy_green) == 19 and all(rust[k]['passed'] for k in rust), 'C02 parity or extension failed')
    require(json.loads((ROOT/'contracts/deviations/rust.json').read_bytes()) == [], 'Stale Rust deviation')

    def check(key, case):
        return extra_observation(executable, 'C02/' + key, case)

    edit = rust['C02/independent-edit']['observed']
    require(edit['initial_islands'] == [['A', 'B'], ['X', 'Y']] and edit['executed_islands'] == [['A', 'B']],
            'Unexpected read set in independent-edit')
    second = fixture('C02', 'independent-edit')
    second['edit'] = ['r', 12]
    other = check('second-island', second)
    require(other['executed_islands'] == [['X', 'Y']] and math.dist(other['positions_mm']['Y'], [30, 42]) < 1e-7
            and math.dist(other['positions_mm']['B'], [10, 0]) < 1e-7, 'Wrong second-island edit')
    second['edit'] = ['r', 9]
    unchanged = check('equal-edit', second)
    require(unchanged['executed_islands'] == [], 'Equal dimension recomputed an island')
    degenerate = rust['C02/degenerate-tangent-direction']['observed']
    require(degenerate['diagnostic_ids'] == ['t'] and not degenerate['publish']
            and degenerate['status'] == 'undefined_direction', 'Missing typed geometric diagnosis')

    # Independently transform a lower-side solution onto an oblique line, then cross that line.
    oblique = fixture('C02', 'drag-tangent-circle-stays-on-accepted-side1')
    def transform(x, y):
        return [13 + (3*x - 4*y)/5, -7 + (4*x + 3*y)/5]
    for name, point in {'A': (0, 0), 'B': (10, 0), 'O': (4, -2)}.items():
        oblique['points'][name] = transform(*point)
    for relation in oblique['constraints']:
        if relation[1] == 'fix':
            relation[3] = oblique['points'][relation[2][0]]
    oblique['pointer']['target_mm'] = transform(8, 6)
    lower = check('oblique-lower-side', oblique)
    require(lower['anchor_ok'] and math.dist(lower['point'], transform(8, -2)) <= 1e-6,
            'Drag crossed the accepted lower branch')
    antipodal = fixture('C02', 'drag-distance-endpoint-projection0')
    antipodal['pointer']['target_mm'] = [-14, 0]
    opposite = check('opposite-cursor', antipodal)
    require(opposite['anchor_ok'] and math.dist(opposite['point'], [-10, 0]) <= 1e-6,
            'Stationary farthest point accepted')

    drags = []
    for key, row in rust.items():
        if not key.startswith('C02/drag-'):
            continue
        oracle = json.loads((ROOT/'contracts/C02/expected'/(key.split('/')[1] + '.json')).read_bytes())
        expected = oracle['fields']['point']
        drags.append({'id': key, 'expected_mm': expected,
                      'rust_mm': row['observed']['point'], 'legacy_mm': legacy[key]['observed']['point'],
                      'rust_error_mm': math.dist(expected, row['observed']['point']),
                      'rust_constraint_residual': row['observed']['residual']})
    data = {'git_commit': commit, 'dirty': False, 'legacy_green': legacy_green,
            'cases': [{'id': key, 'legacy_passed': legacy[key]['passed'], 'rust_passed': row['passed'],
                       'case_sha256': row['case_sha256'], 'expected_sha256': row['expected_sha256']} for key, row in rust.items()],
            'independent_edit': edit, 'degenerate_tangent': degenerate, 'drags': drags,
            'extra_controls': {'second_island': other, 'equal_edit': unchanged,
                               'oblique_lower_side': lower, 'opposite_cursor': opposite}}
    (out/'sketch-comparison.json').write_text(json.dumps(data, indent=2)+'\n', encoding='utf8', newline='\n')
    print(f"C02 {len(rust)}/24; legacy-green {len(legacy_green)}/19; "
          f"islands {len(edit['initial_islands'])} -> {len(edit['executed_islands'])}; "
          f"{degenerate['status']} {degenerate['diagnostic_ids']}; {len(drags)} drag oracles passed")
    return {**regression, 'sketch': 'sketch-comparison.json'}


if __name__ == '__main__':
    main(supported=('C01', 'C02', 'C03', 'C04', 'C07', 'C08', *(f'C05/{k}' for k in PARTS)), extra_check=qualify)
