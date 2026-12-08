"""Verify cancellation, committed generations, private commit, and exact cache keys."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
from importlib.metadata import version
import json
from math import ceil
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from subprocess import run
import sys

from phase0.rust_e3 import verify as e3


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PHASES = (
    'extrusion', 'copy_before_cut', 'cut_preparation', 'cut_build', 'cut_validation', 'cut_history',
    'copy_before_fillet', 'fillet_build', 'fillet_validation', 'fillet_history', 'validation_of_result',
)
FAMILIES = {
    'extrusion': ('extrusion',),
    'copy': ('copy_before_cut', 'copy_before_fillet'),
    'cut': ('cut_preparation', 'cut_build', 'cut_history'),
    'fillet': ('fillet_build', 'fillet_history'),
    'validation': ('cut_validation', 'fillet_validation', 'validation_of_result'),
}
LIMIT_MS = 50
MEM_LIMIT = 2 * 1024 * 1024
MS = 1_000_000


def memory(samples):
    """OLS slope and 95% circular moving-block bootstrap of fitted residuals."""
    xs = [row['evaluations'] for row in samples]
    ys = [row['bytes'] for row in samples]
    assert xs == list(range(0, xs[-1] + 1, 4))
    count = len(xs)
    mean_x = sum(xs) / count
    centered_x = [x - mean_x for x in xs]
    scale = 500 / sum(x ** 2 for x in centered_x)

    def slope(values):
        return scale * sum(x * y for x, y in zip(centered_x, values, strict=True))

    estimate = slope(ys)
    mean_y = sum(ys) / count
    residuals = [y - mean_y - estimate / 500 * x for x, y in zip(centered_x, ys, strict=True)]
    random = Random(0xE4_2026)
    block_size = min(8, count)
    iterations = 10_000
    slopes = []
    for _ in range(iterations):
        starts = [random.randrange(count) for _ in range(ceil(count / block_size))]
        rotated = [residuals[(start + offset) % count] for start in starts for offset in range(block_size)]
        slopes.append(estimate + slope(rotated[:count]))
    slopes.sort()
    interval = [slopes[249], slopes[9749]]
    for sample in samples:
        wrappers = sample['wrapper_counts']
        native = sample['native_counts']
        assert wrappers[0] - wrappers[1] == sample['current']
        assert native[0] == native[1] == native[2] == wrappers[2]
        assert all(made == dropped for made, dropped in zip(native[3::2], native[4::2], strict=True))
    assert all(row['wrapper_counts'][2] == samples[0]['wrapper_counts'][2] + row['evaluations'] for row in samples)
    return {
        'sample_count': count,
        'measured_native_evaluations_started': xs[-1],
        'first_bytes': ys[0], 'last_bytes': ys[-1], 'min_bytes': min(ys), 'max_bytes': max(ys),
        'slope_bytes_per_500': estimate, 'interval_95_bytes_per_500': interval,
        'method': 'OLS; percentile 95% circular block bootstrap of fitted residuals; 8 waves per block',
        'bootstrap_seed': 0xE4_2026, 'bootstrap_resamples': iterations,
        'limit_bytes_per_500': MEM_LIMIT,
        'pass': -MEM_LIMIT <= interval[0] <= 0 <= interval[1] <= MEM_LIMIT,
        'lifecycle_channels': [
            'committed C++ body wrappers', 'control tokens', 'root TopoDS work scopes',
            'isolated TopoDS input scopes', 'boolean builder stack scopes', 'fillet builder stack scopes',
        ],
        'TShape_scope': 'Root TopoDS handles and release scopes; OCCT internal TShape allocations are not intercepted.',
        'memory_scope': 'Windows process PrivateUsage at drained four-worker boundaries; no per-class byte attribution.',
    }


def stats(values):
    return e3.statistics(values, 'ms') if values else {'n': 0, 'units': 'ms'}


def by_phase(jobs):
    wall = defaultdict(list)
    for job in jobs:
        state = job['state']
        for index, name in enumerate(PHASES):
            begin = state[7 + index]
            end = state[7 + len(PHASES) + index]
            if end:
                assert end >= begin > 0
                if job['status'] == 'ok':
                    wall[name].append((end - begin) / MS)
    output = {}
    for label, group in {'random': {'measured', 'random_extra'}, 'phase_entry': {'phase_entry'}}.items():
        by_name = defaultdict(list)
        details = defaultdict(Counter)
        for job in jobs:
            if job['cohort'] not in group or job['status'] != 'cancelled':
                continue
            start, end, request, index, checks, observed, alert, *_ = job['state']
            assert start <= request <= end <= job['returned'] <= job['received'] and index < len(PHASES)
            assert job['committed'] == job['previous']
            assert not observed or (index == 3 and checks > 0 and request <= observed <= end)
            assert not alert or observed
            name = PHASES[index]
            by_name[name].append((job['received'] - request) / MS)
            details[name]['returned_without_publish'] += 1
            if index == 3:
                details[name]['occt_progress_observed'] += bool(observed)
                details[name]['occt_userbreak_alert'] += bool(alert)
                details[name]['finished_at_checkpoint'] += not bool(alert)
            if label == 'phase_entry':
                assert index == job['target'] and request == job['state'][7 + index]
            else:
                assert job['accepted'] == request
        output[label] = {
            'phases': {name: {**stats(by_name[name]), **details[name]} for name in PHASES},
            'families': {family: stats([value for name in names for value in by_name[name]])
                         for family, names in FAMILIES.items()},
        }
    output['completed_stage_wall'] = {
        name: {**stats(wall[name]), 'interruptible': name == 'cut_build'} for name in PHASES
    }
    return output


def metadata_hash(value):
    return sha256(json.dumps(value, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def verify_digest(evidence, witness, native_exe, env, domain):
    raw = {name: (evidence / f'native-{name}.brep').read_bytes() for name in ('before', 'after', 'alias', 'deep', 'route-control')}
    cut, fillet, members, raw['python'] = e3._production_reference((1201, 1.5, 1.5))
    _, _, _, raw['python-control'] = e3._production_reference((1200, 1.5, 1.5))
    assert cut == witness['cut_history'] and fillet == witness['fillet_history']
    assert e3._same_reference(members, witness['members'])
    records = {name: sha256(data).hexdigest() for name, data in raw.items()}
    geometry = {name: e3._bodies_match(raw['before'], raw[name]) for name in ('after', 'alias', 'deep', 'python')}
    assert all(geometry.values()) and records['before'] == records['after'] == records['alias']
    assert records['before'] != records['python'] and records['before'] != records['deep']
    refs = metadata_hash(witness['members'])
    ancestry = metadata_hash([cut, fillet])
    native = f'native-msvc-occt-8.0.1:{domain}'
    python = f'python-ocp-production-{version("cadquery-ocp-novtk")}:{domain}'
    identity = [native, 'immutable-stage-1201', records['before'], refs, ancestry]
    positive = [
        ('same_route_same_snapshot', identity, identity),
        ('read_only_alias_same_snapshot', identity, [*identity[:2], records['alias'], refs, ancestry]),
        ('original_preserved_after_copy', identity, [*identity[:2], records['after'], refs, ancestry]),
    ]
    negative = [
        ('python_route_distinct_literal', identity, [python, *identity[1:2], records['python'], refs, ancestry]),
        ('deep_copy_new_snapshot', identity, [native, 'deep-copy-new-snapshot', records['deep'], refs, ancestry]),
        ('same_literal_new_snapshot', identity, [native, 'other-generation', *identity[2:]]),
        ('same_domain_distinct_literal', identity, [*identity[:2], records['deep'], refs, ancestry]),
        ('same_literal_different_references', identity, [*identity[:3], metadata_hash([]), ancestry]),
        ('same_literal_different_ancestry', identity, [*identity[:4], metadata_hash([])]),
        ('unavailable_exact_evidence', identity, [*identity[:2], '', refs, ancestry]),
    ]
    if records['route-control'] == records['python-control']:
        negative.append(('different_route_despite_identical_literal',
                         [native, 'immutable-stage-1200', records['route-control'], refs, ancestry],
                         [python, 'immutable-stage-1200', records['python-control'], refs, ancestry]))
    else:
        # A domain fence is required independently of the raw output from this control.
        negative.append(('different_route_with_identical_digest_input', identity,
                         [python, *identity[1:]]))
    cases = {}
    for tests, expected in ((positive, True), (negative, False)):
        for name, base, candidate in tests:
            child = run([str(native_exe), '--digest', *base, *candidate], env=env, capture_output=True, timeout=10)
            assert child.returncode in (0, 1), child.stderr
            cases[name] = {'observed_cache_hit': child.returncode == 0, 'expected_hit': expected}
            assert cases[name]['observed_cache_hit'] == expected, name
    for name in ('python', 'python-control'):
        (evidence / f'{name}.brep').write_bytes(raw[name])
    return {
        'rule': 'One serializer/kernel route per cache, isolated immutable scope; exact SHA-256 for body, references and ancestry mandatory.',
        'same_physical_geometry_by_oracle': geometry,
        'production_histories_and_20_references_equal': True,
        'brep_sha256': records, 'case_results': cases, 'oracle_mismatches': 0, 'pass': True,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('native_exe', type=Path)
    parser.add_argument('--kernel-dir', type=Path, required=True)
    parser.add_argument('--wheel-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--build-report', type=Path, required=True)
    parser.add_argument('--warmup-waves', type=int, default=16)
    parser.add_argument('--measured-waves', type=int, default=128)
    parser.add_argument('--direct-per-phase', type=int, default=6)
    parser.add_argument('--assess-existing-trace', action='store_true')
    args = parser.parse_args()
    if (args.warmup_waves < 0 or args.measured_waves < 1 or args.direct_per_phase < 1
            or args.output.exists() or args.evidence.exists() != args.assess_existing_trace):
        parser.error('Choose valid cohorts, new output, and a matching new or existing trace directory')
    files = [
        *HERE.rglob('*.rs'), *HERE.rglob('Cargo.toml'), HERE / 'Cargo.lock', HERE / 'CMakeLists.txt', HERE / 'kernel.cpp',
        HERE / 'verify.py', HERE / 'build.ps1', HERE.parent / 'rust_e3/kernel.cpp',
        HERE.parent / 'rust_e3/src/owner.rs', Path(e3.__file__),
        *(Path(mod.__file__) for mod in (e3.geometry, e3.features, e3.fixtures, e3.model, e3.references)),
    ]
    hashes = {path.relative_to(ROOT).as_posix(): e3.sha(path) for path in sorted(files)}
    env = {**os.environ, 'PATH': os.pathsep.join((str(args.kernel_dir.resolve()), str(args.wheel_dir.resolve()), os.environ['PATH']))}
    native_exe = args.native_exe.resolve()
    evidence = args.evidence.resolve()
    if not args.assess_existing_trace:
        evidence.mkdir()
        with (evidence / 'stdout.ndjson').open('wb') as stdout, (evidence / 'stderr.txt').open('wb') as stderr:
            command = [str(native_exe), str(evidence), str(args.warmup_waves), str(args.measured_waves), str(args.direct_per_phase)]
            native = run(command, env=env, stdout=stdout, stderr=stderr, timeout=540)
        if native.returncode:
            raise RuntimeError(f'E4 exited with status {native.returncode}. See {evidence / "stderr.txt"}.')
    raw = [json.loads(line) for line in (evidence / 'stdout.ndjson').read_text(encoding='utf-8').splitlines()]
    stderr = (evidence / 'stderr.txt').read_text(encoding='utf-8')
    groups = defaultdict(list)
    for row in raw:
        groups[row['kind']].append(row)
    jobs = groups['job']
    measured = [job for job in jobs if job['cohort'] == 'measured']
    random_eligible = [job for job in jobs if job['requested_delay_ns'] is not None]
    random_admitted = [job for job in random_eligible if job['accepted']]
    memory_result = memory(groups['memory'])
    assert len(measured) == memory_result['measured_native_evaluations_started'] == 4 * args.measured_waves
    assert all(job['status'] == ('cancelled' if job['accepted'] else 'ok') for job in random_eligible)
    assert all(0 <= job['requested_delay_ns'] <= 700 * MS for job in random_eligible)
    missed = Counter('native_ended_before_nominal_offer'
                     if job['state'][1] < job['state'][0] + job['requested_delay_ns']
                     else 'native_ended_before_delivery' for job in random_eligible if not job['accepted'])
    targets = Counter(job['target'] for job in jobs if job['cohort'] == 'phase_entry')
    assert targets == Counter({index: args.direct_per_phase for index in range(len(PHASES))})
    phase_results = by_phase(jobs)
    completions = Counter(job['status'] for job in measured)
    probe_records = groups['panic']
    assert len(probe_records) == 4 and stderr.count('Opus E4 intentional worker panic with a native body') == 4
    assert {row['worker'] for row in probe_records} == set(range(4))
    assert all(row['recovered'] > row['previous'] and [b - a for a, b in zip(row['before'][:2], row['after'][:2], strict=True)] == [1, 1]
               for row in probe_records)
    [final] = groups['final']
    [witness] = groups['digest_witness']
    wrappers = final['wrapper_counts']
    native = final['native_counts']
    assert wrappers[0] == wrappers[1] and native[0] == native[1] == native[2] == wrappers[2] == len(jobs)
    assert all(a == b for a, b in zip(native[3::2], native[4::2], strict=True))
    build = json.loads(args.build_report.read_text(encoding='utf-8-sig'))
    assert build['native_exe_sha256'] == e3.sha(native_exe)
    assert build['kernel_shim_sha256'] == e3.sha(args.kernel_dir / 'opus_e4_kernel.dll')
    digest_result = verify_digest(evidence, witness, native_exe, env, build['kernel_shim_sha256'])
    assert hashes == {path.relative_to(ROOT).as_posix(): e3.sha(path) for path in sorted(files)}
    boolean_latency = phase_results['random']['phases']['cut_build']
    assert all('max' in values for values in phase_results['completed_stage_wall'].values())
    report = {
        'host': {'platform': platform(), 'processor': processor()},
        'source_sha256': hashes, 'build': build,
        'occt_wheel_sha256': {path.name: e3.sha(path) for path in sorted(args.wheel_dir.glob('TK*.dll'))},
        'protocol': {'workers': 4, 'warmup_waves': args.warmup_waves, 'measured_waves': args.measured_waves,
                     'direct_per_phase': args.direct_per_phase, 'random_seed': int('4f50555345342026', 16),
                     'external_random_start_relative_range_ms': [0, 700]},
        'evaluation_outcomes': {'measured': completions, 'all_successes_analytically_validated': sum(job['status'] == 'ok' for job in jobs),
                                'measured_stale_cancellations_published': sum(job['committed'] != job['previous']
                                    for job in jobs if job['status'] != 'ok')},
        'cancellation': {
            'external_offered': len(random_eligible), 'external_delivered': len(random_admitted),
            'external_expired_before_request': len(random_eligible) - len(random_admitted),
            'external_expiration_reasons': missed,
            'schedule_min_ms': min(job['requested_delay_ns'] for job in random_eligible) / MS,
            'schedule_max_ms': max(job['requested_delay_ns'] for job in random_eligible) / MS,
            'delivery_lateness': stats([(job['accepted'] - job['state'][0] - job['requested_delay_ns']) / MS
                                        for job in random_admitted]),
            'request_to_owner_receipt': stats([(job['received'] - job['accepted']) / MS for job in random_admitted]),
            'latency_limit_ms': LIMIT_MS, 'stages': phase_results,
            'noninterruptible_phases_complete_to_checkpoint': [name for name in PHASES if name != 'cut_build'],
            'pass': len(random_admitted) >= 200 and boolean_latency.get('p95', float('inf')) <= LIMIT_MS,
        },
        'private_commit': memory_result, 'owned_worker_panics': probe_records, 'digest_cache': digest_result,
        'lifecycle': final,
        'trace_sha256': e3.sha(evidence / 'stdout.ndjson'), 'stderr_sha256': e3.sha(evidence / 'stderr.txt'),
        'trace': raw,
    }
    report['acceptance'] = {
        'whole_evaluation_random_cancellation': report['cancellation']['pass'],
        'memory_interval': len(measured) >= 500 and memory_result['pass'],
        'owned_panic_recovery': True,
        'exact_digest_separation': digest_result['pass'],
    }
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({key: report[key] for key in ('acceptance', 'evaluation_outcomes', 'cancellation', 'private_commit')}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
