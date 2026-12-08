"""Run a JSON contract adapter, compare its observations and write one JSON report."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

if __package__:
    from .portable import validate
else:
    from portable import validate

ROOT = Path(__file__).resolve().parent
CONTRACTS = tuple(f'C{i:02}' for i in range(1, 14))


def equal(actual, expected, tolerance):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and actual.keys() == expected.keys() and all(
            equal(actual[k], v, tolerance) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            equal(a, e, tolerance) for a, e in zip(actual, expected))
    if type(expected) in (float, int):
        return type(actual) in (float, int) and math.isfinite(actual) and abs(actual - expected) <= tolerance
    return type(actual) is type(expected) and actual == expected


def compare(actual, oracle):
    failures = []
    for field, expected in oracle['fields'].items():
        value = actual
        for key in field.split('/'):
            if not isinstance(value, dict) or key not in value:
                failures.append({'missing': field})
                break
            value = value[key]
        else:
            if not equal(value, expected, oracle['absolute_tolerance'].get(field, 0)):
                failures.append({'field': field, 'expected': expected, 'actual': value})
    return failures


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT.parent, text=True).strip()


def rust_binary():
    target = Path(os.environ.get('CARGO_TARGET_DIR', ROOT.parent / 'product' / 'target'))
    name = 'opus-contract-adapter' + ('.exe' if os.name == 'nt' else '')
    return (target / 'release' / name).resolve()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--adapter', default='legacy', help='legacy, rust of pad naar uitvoerbaar adapterprogramma')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--inject-volume-error', action='store_true')
    args = parser.parse_args()
    jobs, oracles, hashes = [], {}, {}
    for family in CONTRACTS:
        folder = ROOT / family
        inputs = sorted((folder/'cases').glob('*.json'))
        if not inputs or {p.name for p in inputs} != {p.name for p in (folder/'expected').glob('*.json')}:
            raise ValueError(f'Onvolledig contract {family}')
        for p in inputs:
            key = family + '/' + p.stem
            oracle = folder/'expected'/p.name
            raw = p.read_bytes()
            hashes[key] = {'case_sha256': hashlib.sha256(raw).hexdigest(),
                           'expected_sha256': hashlib.sha256(oracle.read_bytes()).hexdigest()}
            case = json.loads(raw)
            try:
                validate(family, case)
            except (TypeError, KeyError, ValueError) as exc:
                raise ValueError(f'{key}: {exc}') from exc
            jobs.append({'id': key, 'case': case})
            oracles[key] = json.loads(oracle.read_bytes())
    commit, dirty = git('rev-parse','HEAD'), bool(git('status','--porcelain'))
    with tempfile.TemporaryDirectory() as tmp:
        request, response = (Path(tmp)/name for name in ('request.json','response.json'))
        request.write_text(json.dumps({'schema':1,'seed':1729,'jobs':jobs}), 'utf8')
        if args.adapter == 'legacy':
            cmd = [sys.executable, '-B', str(ROOT/'adapters'/'legacy.py')]
        else:
            cmd = [str(rust_binary()) if args.adapter == 'rust' else args.adapter]
        subprocess.run([*cmd, str(request), str(response)], check=True, stdout=sys.stderr,
                       env={**os.environ,'PYTHONHASHSEED':'1729'})
        rows = json.loads(response.read_bytes())['rows']
    if [r['id'] for r in rows] != [j['id'] for j in jobs]:
        raise ValueError('Adapterantwoord bevat andere cases of een andere volgorde')
    result = {}
    counts = {'passed': 0, 'failed': 0, 'unsupported': 0}
    for row in rows:
        key = row['id']
        if ('observed' in row) == ('error' in row):
            raise ValueError(f'{key}: expected one observation or error')
        unsupported = row.get('error') == {'type': 'unsupported'}
        if args.inject_volume_error and key == 'C03/plate' and 'observed' in row:
            row['observed']['volume'] += 1
        errors = [] if unsupported else compare(row.get('observed', {}), oracles[key])
        group = result.setdefault(key[:3], {'passed': True, 'seconds': 0, 'cases': []})
        ok = not errors and 'error' not in row
        outcome = 'unsupported' if unsupported else 'passed' if ok else 'failed'
        counts[outcome] += 1
        if unsupported:
            row['status'] = 'unsupported'
        group['passed'] &= ok
        group['seconds'] += row['seconds']
        group['cases'].append({**row, **hashes[key], 'passed':ok, 'differences':errors})
    for group in result.values():
        if all(row.get('status') == 'unsupported' for row in group['cases']):
            group['status'] = 'unsupported'
    report = {'schema':1,'seed':1729,'git_commit':commit,'dirty':dirty,'adapter':args.adapter,'counts':counts,
              'injected':args.inject_volume_error,'passed':all(c['passed'] for c in result.values()),'contracts':result}
    registry = ROOT/'deviations'/f'{args.adapter}.json' if args.adapter in ('legacy','rust') else None
    if registry:
        # A registered failure still fails its contract. Unsupported is never a measured deviation.
        entries = json.loads(registry.read_bytes())
        report['registered_failures'] = [entry for entry in entries if any(
            row['id'] == entry['id'] and not row['passed'] and row.get('status') != 'unsupported'
            for row in result[entry['id'][:3]]['cases'])]
    output = json.dumps(report, ensure_ascii=True, indent=2, allow_nan=False)
    if args.out:
        with args.out.open('x',encoding='utf8',newline='\n') as f:
            f.write(output+'\n')
    else:
        print(output)
    return 1 if counts['failed'] else 3 if counts['unsupported'] else 0


if __name__ == '__main__':
    sys.exit(main())
