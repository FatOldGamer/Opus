"""M5.1 regression run, including the three portable C05 graphs."""

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from qualify_m41 import ROOT, digest, main, require
from qualify_m44 import PARTS, fixture
from qualify_m45 import qualify as previous
from materialized import build_graph


def canonical_hash(value):
    return digest(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode())


def symbolic(name, rust, legacy):
    """Compare every port with legacy, and replay counts with the independent oracle."""
    oracle = ROOT / 'contracts/C05/expected' / f'{name}.json'
    expected = json.loads(oracle.read_bytes())['fields']
    require(legacy == expected and {k: rust[k] for k in expected} == expected,
            f'C05/{name}: counts or parity differ from oracle')
    graph = build_graph(fixture('C05', name))
    before, full = graph.full(0), graph.full(1)
    reference = canonical_hash(full)
    traces = rust['executed']
    hashes = rust['port_sha256']
    expected_modes = {'full', 'coarse', 'fine', 'reverse'}
    require(traces.keys() == hashes.keys() == expected_modes, f'C05/{name}: missing trace')
    require(sorted(traces['full']) == sorted(graph.nodes), f'C05/{name}: incomplete full evaluation')
    require(all(v == reference for v in hashes.values()), f'C05/{name}: different port values')
    counts = {}
    for mode in ('coarse', 'fine', 'reverse'):
        values, trace = graph.replay(before, 1, coarse=mode == 'coarse', reverse=mode == 'reverse')
        counts[mode] = len(traces[mode])
        require(values == full and traces[mode] == trace and counts[mode] == expected[mode],
                f'C05/{name}: {mode} did not reproduce legacy node order, counts or values')
    print(f"C05/{name} {counts['coarse']}/{counts['fine']}/{counts['reverse']}, "
          f"{len(full)} ports equal across full, coarse, fine, reverse and legacy")
    return {'oracle': expected, 'counts': counts, 'parity': rust['parity'],
            'ports': len(full), 'legacy_port_sha256': reference, 'rust_port_sha256': hashes,
            'trace_sha256': {mode: canonical_hash(trace) for mode, trace in traces.items()}}


def qualify(executable, out, commit, *, expected_passed=51):
    reports = {a: json.loads((out / f'{a}.json').read_bytes()) for a in ('legacy', 'rust')}
    require(reports['rust']['counts'] == {'passed': expected_passed, 'failed': 0,
                                          'unsupported': 67 - expected_passed},
            'Unexpected contract coverage')
    observed = {}
    for adapter, report in reports.items():
        cases = report['contracts']['C05']['cases']
        require(len(cases) == 9 and all(row['passed'] for row in cases), f'{adapter}: C05 failures')
        observed[adapter] = {row['id'].split('/')[1]: row['observed'] for row in cases}
        require(observed[adapter].keys() == {*PARTS, 'assembly', 'drawings'}, f'{adapter}: C05 scope')
    graphs = {k: symbolic(k, observed['rust'][k], observed['legacy'][k])
              for k in ('part', 'assembly', 'drawings')}

    # M4.4 deliberately asserts that its C05 input consists of the seven part
    # cases. Give the historical checks only their scope in a temporary copy.
    # Keep both complete reports untouched and the 67-case fault injection live.
    with TemporaryDirectory() as work:
        scope = Path(work)
        parts = reports['rust']['contracts']['C05']
        parts['cases'] = [row for row in parts['cases'] if row['id'].split('/')[1] in PARTS]
        (scope / 'rust.json').write_bytes(json.dumps(reports['rust']).encode())
        shutil.copyfile(out / 'legacy.json', scope / 'legacy.json')
        extra = previous(executable, scope, commit)
        for src in scope.iterdir():
            if src.name not in ('rust.json', 'legacy.json'):
                require(not (out / src.name).exists(), f'Unexpected file collision: {src.name}')
                shutil.copyfile(src, out / src.name)
    result = {'git_commit': commit, 'dirty': False, 'graphs': graphs}
    (out / 'symbolic-cutoff.json').write_text(json.dumps(result, indent=2) + '\n',
                                               encoding='utf8', newline='\n')
    return {**extra, 'symbolic_cutoff': 'symbolic-cutoff.json'}


if __name__ == '__main__':
    main(supported=('C01', 'C02', 'C03', 'C04', 'C05', 'C07', 'C08'), extra_check=qualify)
