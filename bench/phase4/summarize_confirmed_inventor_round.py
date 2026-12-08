"""Summarize r12 and its five manually confirmed drawing baseline arms."""

import argparse
from collections import defaultdict
from math import isfinite
from pathlib import Path, PurePosixPath
from random import Random
import re
from statistics import median
import subprocess

from .run_inventor_full_baseline import ROOT, save, sha
from .statistics import percentile
from .summarize_full_inventor_baseline import arm, load, protocol_fixture, stamp


CRITERIA = 'audit/criteria/ronde-inventor-baseline-20261204.json'
SLOTS = [(block, route) for block in (1, 2, 3) for route in ('document', 'sheets')]
OPERATOR_FILES = {
    'phase4/inventor_baseline_gate.ps1',
    'phase4/run_inventor_full_baseline.py',
    'phase4/summarize_confirmed_inventor_round.py',
    'phase4/verify_inventor_operator_gate.ps1',
}
TIMED_FILES = {
    CRITERIA, 'phase4/paired_native.py', 'phase4/benchmark.py', 'phase4/opus_adapter.py',
    'phase4/contracts.py', 'guarded-native/drawing_update_action.ps1',
    'guarded-native/inventor_drawing.ps1', 'guarded-native/inventor_native_serve.ps1',
}


def source_pins(provenance):
    comparable = {}
    for name, digest in provenance['source_sha256'].items():
        path = PurePosixPath(name)
        if path.parent.name == 'guarded-native':
            name = f'guarded-native/{path.name}'
        if name in OPERATOR_FILES or name == 'guarded-native/inventor_baseline_gate.ps1':
            continue
        if name in comparable or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError(f'Ongeldige bronhash voor {name}.')
        comparable[name] = digest
    if not TIMED_FILES <= comparable.keys() or comparable[CRITERIA] != sha(ROOT / CRITERIA):
        raise ValueError('De bronhashes bewijzen de vastgelegde meetcriteria of meetpaden niet.')
    return comparable


def comparable_commits(original, current):
    if not all(re.fullmatch('[0-9a-f]{40}', commit) for commit in (original, current)):
        return False
    changed = subprocess.check_output(
        ['git', 'diff', '--name-only', '--no-renames', original, current, '--'], cwd=ROOT, text=True,
    ).splitlines()
    return all(name in OPERATOR_FILES or name.startswith('audit/') for name in changed)


def operator_confirmed(directory, provenance, row, opus_start):
    control = directory / 'control'
    confirmation = control / 'operator-defender-confirmed.json'
    gate_path = control / 'defender-arm.json'
    stored = load(directory / 'verified-restoration.json')['control_receipt_sha256']
    if not provenance.get('require_operator_confirmation') or not all(
        path.is_file() and sha(path) == stored.get(path.name) for path in (confirmation, gate_path)
    ):
        return False
    gate, operator = load(gate_path), load(confirmation)
    off = load(control / 'defender-off-confirmed.json')
    return (
        operator['run_id'] == row['run_id'] and operator['pid'] == gate['pid'] == row['pid']
        and operator['realtime_enabled'] is False
        and stamp(gate['initial']['observed_utc']) < stamp(operator['confirmed_utc'])
        < stamp(off['observed_utc']) <= opus_start
    )


def checked_attempt(directory, reference, reference_pins, *, reference_fixture, original):
    provenance = load(directory / 'provenance.json')
    row = arm(directory)
    row['round_eligible'] = False
    row['operator_confirmation_required'] = not original
    row['operator_confirmed'] = None
    if not row['accepted']:
        row['round_issue'] = row['reason'] or 'De meetarm voldoet nog niet aan de oorspronkelijke criteria.'
        return row
    control = directory / 'control'
    start = load(control / 'action-start.json')
    end = load(control / 'action-return.json')
    opus_start = stamp(load(control / 'opus-action-complete.json')['started_utc'])
    row['started_utc'] = opus_start.isoformat()
    row['returned_utc'] = end['utc']
    row['tamper_protected_at_inventor_start'] = start['defender'].get('tamper_protected')
    row['tamper_protected_at_inventor_return'] = end['defender'].get('tamper_protected')
    if not original:
        row['operator_confirmed'] = operator_confirmed(directory, provenance, row, opus_start)
    durations = [row['inventor_ms'], row['opus_ms']]
    checks = {
        'meetcommit en herstel bevestigd': provenance['dirty'] is False
        and load(directory / 'verified-restoration.json')['git_commit'] == provenance['git_commit'],
        'identieke proefkopie en rekenbron': provenance['drawing_closure_sha256'] == reference['drawing_closure_sha256']
        and source_pins(provenance) == reference_pins
        and comparable_commits(reference['git_commit'], provenance['git_commit']),
        'identieke Opus-fixture': row['opus_fixture_sha256'] == reference_fixture,
        'realtimebeveiliging uit en toestemming vastgelegd': row['required_realtime_off']
        and row['realtime_condition_matches'] and (original or row['operator_confirmed']),
        'beide acties gereed binnen het plafond': provenance['safety_ceiling_ms'] == 1800000
        and all(type(value) in (float, int) and isfinite(value) and 0 < value < 1800000 for value in durations)
        and opus_start <= stamp(start['utc']) <= stamp(end['utc']),
    }
    row['round_eligible'] = all(checks.values())
    row['round_issue'] = ', '.join(name for name, passed in checks.items() if not passed) or None
    return row


def ratio(values):
    rng = Random(1729)
    boot = [median(rng.choices(values, k=len(values))) for _ in range(5000)]
    return median(values), [percentile(boot, .025), percentile(boot, .975)]


def summarize(directories):
    reference = load(directories[0] / 'provenance.json')
    if (reference['run_id'], reference['block'], reference['route']) != ('r12', 1, 'document'):
        raise ValueError('Geef de oorspronkelijke r12-documentarm als eerste argument.')
    reference_pins = source_pins(reference)
    reference_fixture = protocol_fixture(directories[0])
    rows = [checked_attempt(path, reference, reference_pins, reference_fixture=reference_fixture, original=index == 0)
            for index, path in enumerate(directories)]
    slots = defaultdict(list)
    for row in rows:
        if row['round_eligible']:
            slots[(row['block'], row['route'])].append(row)
    issues = [f'{block}/{route}: {len(slots[(block, route)])} geldige armen' for block, route in SLOTS
              if len(slots[(block, route)]) != 1]
    selected = [slots[slot][0] for slot in SLOTS if len(slots[slot]) == 1]
    pids = [row['pid'] for row in selected]
    if None in pids or len(set(pids)) != len(pids):
        issues.append('De meetarmen hebben geen unieke Inventor-processen.')
    if any(stamp(left['returned_utc']) >= stamp(right['started_utc']) for left, right in zip(selected, selected[1:])):
        issues.append('De volgorde van de meetarmen is onjuist of de acties overlappen.')
    ratios = {}
    for route in ('document', 'sheets'):
        group = [row for row in selected if row['route'] == route]
        ratios[route] = {'status': 'niet vast te stellen', 'valid_blocks': len(group)}
        if not issues:
            value, interval = ratio([row['inventor_ms'] / row['opus_ms'] for row in group])
            ratios[route].update(status='gemeten', inventor_over_opus=value, interval_95=interval)
    result = {'runs': rows, 'expected_arms': len(SLOTS), 'qualified_slots': len(selected), 'issues': issues,
              'ratios': ratios, 'bootstrap_seed': 1729, 'bootstrap_resamples': 5000}
    if not issues:
        values = [sheet['inventor_ms'] / document['inventor_ms'] for document, sheet in zip(selected[::2], selected[1::2])]
        value, interval = ratio(values)
        result['inventor_route_ratio'] = {'sheets_over_document': value, 'interval_95': interval}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('run', type=Path, nargs='+')
    args = parser.parse_args()
    save(args.out, summarize(args.run))


if __name__ == '__main__':
    main()
