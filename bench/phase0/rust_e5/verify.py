"""Verify the Rust E5 cancellation, drained/trimmed memory, and byte replay."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
import json
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
from subprocess import run
import sys

from phase0.rust_e4 import verify as e4
from .prepare_validation import SOURCE_HASHES


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODES = ('cancellation', 'memory', 'parity')
MIB = 1024**2
MS = 1_000_000
LIMIT_MS = 50
OBSERVER_CLOCK_TOLERANCE_NS = 1000


def parse_trace(path):
    rows = defaultdict(list)
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            row = json.loads(line)
            rows[row['kind']].append(row)
    [final] = rows['final']
    native = final['native_counts']
    wrappers = final['wrapper_counts']
    assert wrappers[0] == wrappers[1]
    assert native[0] == native[1] == native[2] == wrappers[2] == len(rows['job'])
    assert all(a == b for a, b in zip(native[3::2], native[4::2], strict=True))
    for row in rows['job']:
        assert row['committed'] == (row['generation'] if row['status'] == 'ok' else row['previous'])
    return rows


def cancel_assessment(events):
    jobs = events['job']
    cohort = [job for job in jobs if job['requested_delay_ns'] is not None]
    accepted = [job for job in cohort if job['accepted'] > 0]
    assert all(job['status'] == ('cancelled' if job['accepted'] else 'ok') for job in cohort)
    assert all(0 <= job['requested_delay_ns'] <= 700 * MS for job in cohort)
    assert all(job['previous'] == job['committed'] and job['accepted'] == job['state'][2] for job in accepted)
    delivered = [(job['received'] - job['accepted']) / MS for job in accepted]
    complete = e4.stats(delivered)
    stages = e4.by_phase(jobs)
    validation_phases = ('cut_validation', 'fillet_validation')
    for phase in validation_phases:
        stages['completed_stage_wall'][phase]['interruptible'] = True
    observed_during_check = defaultdict(list)
    negative_clock_deltas = []
    latency_blocks = {job['id'] // 4: [] for job in cohort}
    for job, latency in zip(accepted, delivered, strict=True):
        state = job['state']
        validation_checks, validation_observed = state[-2:]
        latency_blocks[job['id'] // 4].append(latency)
        if validation_observed:
            assert validation_checks and state[2] - OBSERVER_CLOCK_TOLERANCE_NS <= validation_observed <= state[1]
            phase = e4.PHASES[state[3]]
            assert phase in validation_phases
            delta = validation_observed - state[2]
            if delta < 0:
                # The native observer only writes after reading the published atomic.
                negative_clock_deltas.append(delta)
            observed_during_check[phase].append(max(0, delta) / MS)
    randomized = Random(0xE5C0)
    blocks = list(latency_blocks.values())
    interval = None
    if len(accepted) >= 20:
        estimates = []
        while len(estimates) < 5000:
            draw = randomized.choices(blocks, k=len(blocks))
            ordered = sorted(value for wave in draw for value in wave)
            if ordered:
                estimates.append(ordered[(95 * len(ordered) + 99) // 100 - 1])
        estimates.sort()
        interval = [estimates[124], estimates[4874]]
    return {
        'random_offers': len(cohort),
        'random_cancellations_received': len(accepted),
        'offers_expired': len(cohort) - len(accepted),
        'requested_relative_ms_min_max': [
            min(row['requested_delay_ns'] for row in cohort) / MS,
            max(row['requested_delay_ns'] for row in cohort) / MS,
        ],
        'entire_random_cohort_request_to_owner_ms': complete,
        'entire_random_cohort_p95_ci95_by_wave_ms': interval,
        'entire_random_cohort_p95_le_50ms': len(accepted) >= 200 and complete.get('p95', float('inf')) <= LIMIT_MS,
        'validation_native_checkpoint_latency_after_request_ms': {
            phase: e4.stats(observed_during_check[phase]) for phase in validation_phases
        },
        'cross_thread_checkpoint_clock_adjustments_ns': negative_clock_deltas,
        'scope': 'Every admitted random cancellation in all phases. Targeted phase-entry observations are separate.',
        'no_cancelled_generation_published': all(job['committed'] == job['previous'] for job in jobs if job['status'] == 'cancelled'),
        'stages': stages,
        'trace': cohort,
    }


def memory_assessment(events):
    rows = events['memory']
    native_jobs = [row for row in events['job'] if row['cohort'] == 'memory']
    assert rows[-1]['evaluations'] == len(native_jobs)
    assert all(row['heaps_trimmed'] > 0 and row['bytes'] > 0 for row in rows)
    assert all(row['state'][7 + 3] > 0 and row['state'][7 + len(e4.PHASES) + 3] > 0 for row in native_jobs)
    assert all(row['state'][6] > 0 and row['state'][3] == 3 for row in native_jobs if row['status'] == 'cancelled')
    second_half_start = rows[len(rows) // 2]['evaluations']
    adjusted = [{**row, 'evaluations': row['evaluations'] - second_half_start} for row in rows[len(rows) // 2:]]
    fit = e4.memory(adjusted)
    interval = fit['interval_95_bytes_per_500']
    max_step = lambda series: max(abs(current['bytes'] - previous['bytes'])
                                  for previous, current in zip(series, series[1:]))
    full_jump = max_step(rows)
    second_half_jump = max_step(adjusted)
    outcomes = Counter(row['status'] for row in native_jobs)
    assert all(row['native_counts'][2] == rows[0]['native_counts'][2] + row['evaluations'] for row in rows)
    return {
        'true_occt_boolean_starts': len(native_jobs),
        'model': '120/122/124/126 by 80 by 12 mm, single 16 mm bore, 2 mm rear fillet',
        'outcomes': dict(outcomes),
        'native_boolean_cancel_alerts': sum(row['state'][6] > 0 for row in native_jobs),
        'trim': 'GetProcessHeaps + HeapCompact on each native Win32 heap at a drained four-worker boundary',
        'heap_counts_seen': sorted({row['heaps_trimmed'] for row in rows}),
        'full_series_samples': len(rows),
        'first_bytes': rows[0]['bytes'], 'last_bytes': rows[-1]['bytes'],
        'min_bytes': min(row['bytes'] for row in rows), 'max_bytes': max(row['bytes'] for row in rows),
        'median_trim_delta_bytes': median(row['before_trim_bytes'] - row['bytes'] for row in rows),
        'maximum_adjacent_step_bytes': full_jump,
        'second_half_maximum_adjacent_step_bytes': second_half_jump,
        'second_half_first_evaluation': second_half_start,
        'second_half_samples': fit['sample_count'],
        'second_half_slope_bytes_per_500': fit['slope_bytes_per_500'],
        'second_half_ci95_bytes_per_500': interval,
        'method': fit['method'],
        'bootstrap_resamples': fit['bootstrap_resamples'],
        'budget_bytes_per_500': 2 * MIB,
        'second_half_ci95_within_2mib_and_no_full_series_step_over_2mib': (
            len(native_jobs) >= 5000 and outcomes['cancelled'] > 0 and full_jump <= 2 * MIB
            and all(-2 * MIB <= bound <= 2 * MIB for bound in interval)
        ),
        'samples': rows,
    }


def parity_assessment(events, directory):
    jobs = {row['id']: row for row in events['job'] if row['cohort'] == 'parity'}
    rows = sorted(events['parity'], key=lambda row: row['id'])
    assert {row['id'] for row in rows} == set(jobs)
    cases = []
    base = None
    for row in rows:
        assert jobs[row['id']]['worker'] == row['worker'] and jobs[row['id']]['status'] == 'ok'
        body = e4.e3.sha(directory / f'body-{row["id"]}.brep')
        metadata = sha256(json.dumps([row['members'], row['cut'], row['fillet']], separators=(',', ':')).encode()).hexdigest()
        if base is None:
            base = body, metadata
        cases.append({
            'job_id': row['id'], 'worker': row['worker'], 'brep_sha256': body, 'references_and_history_sha256': metadata,
            'matches_first': base == (body, metadata),
        })
    differences = [row for row in cases if not row['matches_first']]
    oracles = events['validation_oracle']
    oracle_mismatches = [row for row in oracles if row['stock'] != row['derived'] or row['stock'] != (row['defect'] == 0)]
    return {
        'evaluations': len(cases), 'evaluations_per_worker': dict(Counter(row['worker'] for row in cases)),
        'model': '1201 mm, 150 holes with 1.5 mm radius and a rear fillet',
        'byte_mismatches': differences,
        'at_least_50_evaluations_within_one_route_byte_equal': len(cases) >= 50 and not differences,
        'cases': cases,
        'stock_analyzer_validation_oracles': len(oracles),
        'stock_analyzer_oracle_mismatches': oracle_mismatches,
        'oracle_cases': oracles,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('native_exe', type=Path)
    parser.add_argument('--kernel-dir', type=Path, required=True)
    parser.add_argument('--wheel-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--build-report', type=Path, required=True)
    parser.add_argument('--smoke', action='store_true')
    parser.add_argument('--assess-existing-trace', action='store_true')
    args = parser.parse_args()
    if args.output.exists() or args.evidence.exists() != args.assess_existing_trace:
        parser.error('Choose valid new output and a matching new or existing trace directory')
    build = json.loads(args.build_report.read_text(encoding='utf-8-sig'))
    assert build['native_exe_sha256'] == e4.e3.sha(args.native_exe)
    assert build['kernel_shim_sha256'] == e4.e3.sha(args.kernel_dir / 'opus_e5_kernel.dll')
    validation = args.kernel_dir.parent / 'validation'
    files = [
        *HERE.rglob('*.rs'), *HERE.rglob('Cargo.toml'), HERE / 'Cargo.lock', HERE / 'CMakeLists.txt', HERE / 'kernel.cpp',
        HERE / 'verify.py', HERE / 'build.ps1', HERE / 'prepare_validation.py', HERE.parent / 'rust_e3/kernel.cpp',
        HERE.parent / 'rust_e3/src/owner.rs', Path(e4.__file__), Path(e4.e3.__file__),
    ]
    hashes = {path.relative_to(ROOT).as_posix(): e4.e3.sha(path) for path in sorted(files)}
    env = {**os.environ, 'PATH': os.pathsep.join((str(args.kernel_dir.resolve()), str(args.wheel_dir.resolve()), os.environ['PATH']))}
    evidence = args.evidence.resolve()
    if not args.assess_existing_trace:
        evidence.mkdir()
    report = {
        'host': {'platform': platform(), 'processor': processor()}, 'source_sha256': hashes,
        'original_occt_validation_source_sha256': SOURCE_HASHES,
        'instrumented_source_sha256': {path.name: e4.e3.sha(path) for path in sorted(validation.iterdir())},
        'occt_wheel_sha256': {path.name: e4.e3.sha(path) for path in sorted(args.wheel_dir.glob('TK*.dll'))},
        'build': build, 'protocol': {'workers': 4, 'smoke': args.smoke, 'whole_cohort_limit_ms': LIMIT_MS},
    }
    for mode, approve, smoke_waves in zip(MODES, (cancel_assessment, memory_assessment, parity_assessment), (3, 10, 1), strict=True):
        path = evidence / mode
        stderr_path = path / 'stderr.txt'
        trace_path = path / 'trace.ndjson'
        if not args.assess_existing_trace:
            path.mkdir()
            print(f'E5 {mode}', flush=True)
            with trace_path.open('wb') as stdout, stderr_path.open('wb') as stderr:
                cmd = [str(args.native_exe.resolve()), str(path), mode]
                if args.smoke:
                    cmd.append(str(smoke_waves))
                child = run(cmd, stdout=stdout, stderr=stderr, env=env, timeout=360)
            if child.returncode:
                raise RuntimeError(f'E5 {mode} exited with status {child.returncode}. See {stderr_path}')
        events = parse_trace(trace_path)
        assessment = approve(events, path) if mode == 'parity' else approve(events)
        assessment['native_trace_sha256'] = e4.e3.sha(trace_path)
        assessment['final_lifetime_counts'] = events['final'][0]
        report[mode] = assessment
    assert hashes == {path.relative_to(ROOT).as_posix(): e4.e3.sha(path) for path in sorted(files)}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    hide = {'trace', 'stages', 'samples', 'cases', 'oracle_cases'}
    print(json.dumps({mode: {name: value for name, value in report[mode].items() if name not in hide} for mode in MODES}, indent=2))


if __name__ == '__main__':
    main()
