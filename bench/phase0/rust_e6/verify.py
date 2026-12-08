"""Reproduce the C4 corpus, measure E6 whole-lifecycle cancellation, and assess memory."""

from argparse import ArgumentParser
from bisect import bisect_right
from collections import Counter
from hashlib import file_digest
import json
from math import ceil
import os
from pathlib import Path
from random import Random
from shutil import copyfile
from subprocess import run
import sys

from phase1.cpu_topology import physical_cpus
from .prepare_validation import SOURCE_HASHES, build_sources


ROOT = Path(__file__).resolve().parents[2]
CRITERIA = ROOT / 'audit/criteria/ronde-a8-e6.json'
PREVIOUS = ROOT / 'phase0/native-c4-results.json'
PHASES = (
    'extrusion', 'copy_before_cut', 'cut_preparation', 'cut_build', 'cut_validation', 'cut_history',
    'copy_before_fillet', 'fillet_build', 'fillet_validation', 'fillet_history', 'validation_of_result',
)
INTERIOR = {3, 4, 8}
MIB = 1024**2


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def rows(path):
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            yield json.loads(line)


def available_cores():
    cores = [core.logical_index for core in physical_cpus() if core.group == 0 and core.logical_index != 15][:4]
    require(len(cores) == 4, 'Four physical Group 0 cores besides the canary CPU are required')
    return cores


def capture(exe, arguments, directory, environment, timeout=180):
    directory.mkdir()
    trace = directory / 'trace.ndjson'
    with trace.open('wb') as stdout, (directory / 'stderr.txt').open('wb') as stderr:
        child = run([exe, *arguments], stdout=stdout, stderr=stderr, env=environment, timeout=timeout)
    require(child.returncode == 0, f'See {directory / "stderr.txt"}. Process exit {child.returncode}')
    return trace


def native_corpus(exe, generator, prior, evidence, environment, smoke):
    data = evidence / 'c4-corpus'
    if smoke:
        return None
    require(run([generator, '--c4-corpus', data], env=environment, timeout=90).returncode == 0,
            'Could not regenerate the C4 fixture')
    info = {}
    for row in prior['validation']['corpus']:
        suffix = '-' + row['damage'] if row['damage'] else ''
        case = f"{row['fixture']}-{row['slot']}{suffix}"
        path = data / f'{case}.brep'
        require(path.is_file() and sha(path) == row['sha256'] and path.stat().st_size == row['bytes'],
                f'C4 case {case} is not the previously qualified exact B-rep')
        info[case] = row
    trace = capture(exe, ['corpus', data], evidence / 'c4', environment)
    aa_trace = capture(exe, ['corpus', data], evidence / 'c4-stock-aa', environment)
    actual = list(rows(trace))
    aa_cases = list(rows(aa_trace))
    stock_repeated = {row['case']: row['stock'] for row in aa_cases}
    require(len(aa_cases) == len(info) and set(stock_repeated) == set(info), 'Stock A/A corpus IDs changed')
    require({row['case'] for row in actual} == set(info) and len(actual) == len(info), 'C4 fixture IDs changed')
    cases = [{**row, 'fixture_sha256': info[row['case']]['sha256'], 'prior_stock': info[row['case']]['accepted']['full'],
              'damage': info[row['case']]['damage']} for row in actual]
    mismatches = [row['case'] for row in cases if not row['stock'] == row['derived'] == row['prior_stock']]
    aa_mismatches = [row['case'] for row in cases if row['stock'] != stock_repeated[row['case']]]
    return {'cases': cases, 'case_count': len(cases), 'healthy': sum(row['damage'] is None for row in cases),
            'damaged': sum(row['damage'] is not None for row in cases), 'mismatches': mismatches,
            'stock_aa_cases': aa_cases, 'stock_aa_mismatches': aa_mismatches,
            'stock_aa_sha256': sha(aa_trace), 'stock_aa_scope': 'Independent processes, same immutable input and two healthy warmups',
            'sha256': sha(trace)}


def baseline(trace, cores):
    ns = [0] * len(PHASES)
    minimum = {index: None for index in INTERIOR}
    seen = 0
    tokens = {}
    waves = {}
    for row in rows(trace):
        if row['kind'] == 'pin':
            tokens[row['worker']] = row['mask']
        if row['kind'] != 'job':
            continue
        require(row['status'] == 'ok', 'A baseline evaluation must be uninterrupted')
        seen += 1
        state = row['state']
        for index, (start, end) in enumerate(zip(state[7:18], state[18:29], strict=True)):
            require(end > start > 0, 'Missing baseline phase interval')
            ns[index] += end - start
        for index in INTERIOR:
            count = state[31 + index]
            require(count >= 4, f'Insufficient interior checkpoints in {PHASES[index]}')
            minimum[index] = count if minimum[index] is None else min(minimum[index], count)
        block = row['id'] // 4
        start, end = waves.get(block, (state[0], row['received_ns']))
        waves[block] = (min(start, state[0]), max(end, row['received_ns']))
    require([tokens[key] for key in range(4)] == [1 << cpu for cpu in cores], 'Unexpected worker affinity')
    return {'evaluations': seen, 'phase_wall_ns': dict(zip(PHASES, ns, strict=True)),
            'sum_phase_wall_ns': sum(ns), 'minimum_available_interior_checkpoints': minimum,
            'worker_affinity_masks': tokens, 'native_trace_sha256': sha(trace), 'blocks': list(waves.values())}


def phase_schedule(reference, size, seed, path):
    n = size // 4
    minimum = reference['minimum_available_interior_checkpoints']
    raw = [n * weight / reference['sum_phase_wall_ns'] for weight in reference['phase_wall_ns'].values()]
    quota = [max(1, int(value)) for value in raw]
    while sum(quota) != n:
        if sum(quota) < n:
            quota[max(range(len(raw)), key=lambda index: raw[index] - quota[index])] += 1
        else:
            winner = max((index for index in range(len(raw)) if quota[index] > 1),
                         key=lambda index: quota[index] - raw[index])
            quota[winner] -= 1
    phases = [phase for phase, count in enumerate(quota) for _ in range(count)]
    random = Random(seed)
    random.shuffle(phases)
    work = []
    for wave, phase in enumerate(phases):
        trigger = random.randint(max(2, minimum[phase] // 4), max(2, 3 * minimum[phase] // 4)) if phase in INTERIOR else 0
        work.extend((phase, trigger) if worker == wave % 4 else (len(PHASES), 0) for worker in range(4))
    path.write_text(''.join(f'{phase} {trigger}\n' for phase, trigger in work), encoding='ascii')
    return quota, work


def fits(samples, series, seed, repetitions):
    """OLS per 500 evaluations with paired, circular moving-block residual intervals."""
    values = [sample['evaluations'] for sample in samples]
    center = sum(values) / len(values)
    weights = [value - center for value in values]
    dot = sum(weight * weight for weight in weights)
    if dot <= 0:
        return None
    slopes = [sum(weight * value for weight, value in zip(weights, values, strict=True)) / dot for values in series]
    residuals = []
    for data, slope in zip(series, slopes, strict=True):
        mean = sum(data) / len(data)
        residuals.append([value - mean - slope * weight for value, weight in zip(data, weights, strict=True)])
    length = len(weights)
    block_size = 8
    blocks = []
    for offset in range(0, length, block_size):
        block = weights[offset:offset + block_size]
        blocks.append((block[0], tuple(weight - block[0] for weight in block)))
    patterns = set(delta for _, delta in blocks)
    projections = []
    for residual in residuals:
        circular = residual + residual[:block_size]
        sums = {}
        moments = {}
        for delta in patterns:
            width = len(delta)
            if width not in sums:
                sums[width] = [sum(circular[start:start + width]) for start in range(length)]
            moments[delta] = [sum(weight * value for weight, value in zip(delta, circular[start:start + width], strict=True))
                              for start in range(length)]
        projections.append([(anchor, sums[len(delta)], moments[delta]) for anchor, delta in blocks])
    random = Random(seed)
    estimates = [[] for _ in series]
    for _ in range(repetitions):
        starts = random.choices(range(length), k=len(blocks))
        for slope, projection, draws in zip(slopes, projections, estimates, strict=True):
            estimate = sum(anchor * sums[start] + moments[start]
                           for start, (anchor, sums, moments) in zip(starts, projection, strict=True))
            draws.append(500 * (slope + estimate / dot))
    for draws in estimates:
        draws.sort()
    return [{'slope_bytes_per_500': float(slope * 500),
             'ci95_bytes_per_500': [float(values[ceil(p * repetitions) - 1]) for p in (.025, .975)]}
            for slope, values in zip(slopes, estimates, strict=True)]


def summary(samples, seed, repetitions, start_of_second_half):
    half = [row for row in samples if row['evaluations'] >= start_of_second_half]
    scope = {'samples': len(samples), 'second_half_samples': len(half)}
    if len(half) < 10:
        return scope
    measurements = {'private_commit': [row['bytes'] for row in half]}
    if all(row['heap'][4] == row['heap'][1] for row in half):
        measurements.update({
            'heap_allocated': [row['heap'][5] for row in half],
            'heap_committed': [row['heap'][6] for row in half],
            'heap_unallocated_commit': [row['heap'][6] - row['heap'][5] for row in half],
            'process_heap_committed': [row['heap'][9] for row in half],
            'private_residual_after_heap_commit': [row['bytes'] - row['heap'][6] for row in half],
        })
    jumps = [row['bytes'] - previous['bytes'] for previous, row in zip(samples, samples[1:])
             if row['evaluations'] == previous['evaluations'] + 4]
    return {**scope, 'adjacent_pairs': len(jumps), 'largest_rise_bytes': max(0, *jumps),
            'largest_drop_bytes': min(0, *jumps), 'drops_exceeding_2mib': sum(value < -2 * MIB for value in jumps),
            'rises_exceeding_2mib': sum(value > 2 * MIB for value in jumps),
            'first_private_bytes': samples[0]['bytes'], 'last_private_bytes': samples[-1]['bytes'],
            'first_regression_evaluation': half[0]['evaluations'],
            'fit': dict(zip(measurements, fits(half, list(measurements.values()), seed, repetitions), strict=True))}


def memory(trace, work, quota, cores, protocol):
    samples, outcome, boolean_count = [], Counter(), 0
    cancelled, checkpoint_aborts = Counter(), Counter()
    times, pins, seen = [], {}, set()
    final = None
    for row in rows(trace):
        if row['kind'] == 'memory':
            samples.append(row)
        if row['kind'] == 'pin':
            pins[row['worker']] = row['mask']
        if row['kind'] == 'final':
            final = row
        if row['kind'] != 'job':
            continue
        index = row['id'] - 128
        require(0 <= index < len(work) and index not in seen, 'Duplicate or unexpected job')
        seen.add(index)
        state = row['state']
        phase, trigger = work[index]
        require((row['target'], row['trigger']) == (phase, trigger), 'Native phase differs from the frozen schedule')
        outcome[row['status']] += 1
        if state[10] > 0 and state[34] > 0:
            boolean_count += 1
        if row['status'] == 'cancelled':
            require(state[3] == phase and row['committed'] == row['previous'] and state[0] <= state[2] <= state[1],
                    'Cancellation changed a published generation or missed its planned phase')
            cancelled[phase] += 1
            times.append((index // 4 + 1, (row['received_ns'] - state[2]) / 1e6))
            if phase in INTERIOR:
                marker = state[6] if phase == 3 else state[30]
                reached = state[31 + phase]
                require(marker and (reached == trigger or phase == 3 and reached > trigger),
                        'Expected an in-operation native stop, not just rejection at publication')
                checkpoint_aborts[phase] += 1
        else:
            require(phase == len(PHASES) and row['committed'] > row['previous'], 'Invalid native publication')
    require(len(seen) == len(work) and [cancelled[phase] for phase in range(len(PHASES))] == quota,
            'Not all frozen phase quotas were received')
    require(final is not None and final['native_counts'][2] == len(seen) + 128, 'Incomplete native lifecycle')
    require([pins[i] for i in range(4)] == [1 << cpu for cpu in cores], 'Bad worker core masks')
    require([row['evaluations'] for row in samples] == list(range(0, len(work) + 1, 4)), 'Missing drained heap snapshot')
    second_half = 4 * ceil(len(work) / 8)
    return {'evaluations': len(seen), 'booleans_entered_with_native_callbacks': boolean_count,
            'outcomes': dict(outcome), 'scheduled_and_realized_cancels': dict(zip(PHASES, quota, strict=True)),
            'physical_native_cancels': {PHASES[index]: count for index, count in checkpoint_aborts.items()},
            'checkpoint_only_phases': [phase for index, phase in enumerate(PHASES) if index not in INTERIOR],
            'whole_cohort_cancel_times_ms': times,
            'full': summary(samples, protocol['seed'], protocol['bootstrap_repetitions'], second_half),
            'samples': samples, 'second_half_start': second_half, 'native_trace_sha256': sha(trace),
            'final_lifetime_counts': final}


def attributed_cause(memory_result, soak):
    """A positive drift is localized only if native heap accounting explains it."""
    primary = memory_result['full']['fit']
    if primary['private_commit']['ci95_bytes_per_500'][0] <= 0:
        return {'soak_required': False, 'method': 'Primary process-commit CI includes zero or a decrease.'}
    if not soak:
        return {'soak_required': True, 'proved_cause': None}
    evidence = soak['full']['fit']
    for label, allocation in (('primary', primary), ('soak_second_half', evidence)):
        names = ('private_commit', 'heap_unallocated_commit', 'heap_allocated', 'private_residual_after_heap_commit')
        if not all(name in allocation for name in names):
            continue
        private, account, live, residual = (allocation[name]['ci95_bytes_per_500'] for name in names)
        if private[0] > 0 and account[0] > 0 and live[0] <= 0 <= live[1] and residual[0] <= 0 <= residual[1]:
            return {'soak_required': True, 'proved_cause': 'Unallocated but still committed Windows heap pages.',
                    'matched_accounting_scope': label, 'evidence_after_100k': evidence}
    return {'soak_required': True, 'proved_cause': None, 'evidence_after_100k': evidence}


def p95(values, minimum):
    return sorted(values)[ceil(len(values) * .95) - 1] if len(values) >= minimum else None


def with_host_canary(report, late_events, limit_ns):
    """Attach the clean-block analysis without changing the registered full-cohort verdict."""
    disturbances = sorted((start, end) for start, end in late_events if end - start > limit_ns)
    begins, ends = [], []
    for start, end in disturbances:
        begins.append(start)
        ends.append(max(end, ends[-1] if ends else end))

    def quiet(start, end):
        index = bisect_right(begins, end) - 1
        return index < 0 or ends[index] < start

    protocol = report['registered_protocol']
    minimum = protocol['min_offers_for_p95']
    b = report['baseline']
    b['host_canary_blocks'] = {'full': len(b['blocks']), 'clean': sum(quiet(*row) for row in b['blocks'])}
    if report['corpus'] is not None:
        cases = report['corpus']['cases']
        report['corpus']['host_canary_cases'] = {'full': len(cases), 'clean': sum(quiet(row['start_ns'], row['end_ns']) for row in cases)}
        aa_cases = report['corpus']['stock_aa_cases']
        report['corpus']['stock_aa_host_canary_cases'] = {
            'full': len(aa_cases), 'clean': sum(quiet(row['start_ns'], row['end_ns']) for row in aa_cases),
        }
    for key in ('memory', 'soak'):
        scope = report.get(key)
        if scope is None:
            continue
        calm = [row for row in scope['samples'] if quiet(row['start_ns'], row['end_ns'])]
        if len(calm) == len(scope['samples']):
            clean_summary = scope['full']
        else:
            clean_summary = summary(calm, protocol['seed'], protocol['bootstrap_repetitions'], scope['second_half_start'])
        ids = {row['evaluations'] // 4 for row in calm}
        all_times = scope['whole_cohort_cancel_times_ms']
        clean_times = [ms for i, ms in all_times if i in ids]
        scope['without_host_late_blocks'] = clean_summary
        scope['whole_cohort_cancellation_ms'] = {
            'full_n': len(all_times), 'full_p95_ms': p95([ms for _, ms in all_times], minimum),
            'clean_n': len(clean_times), 'clean_p95_ms': p95(clean_times, minimum),
        }
    return report


def build_guard_controls(build, evidence):
    cache = (build / 'kernel/CMakeCache.txt').read_text(encoding='utf-8')
    params = dict(line.split(':PATH=', 1) for line in cache.splitlines()
                  if line.startswith(('OPUS_OCCT_WHEEL_SDK:PATH=', 'OPUS_E6_SOURCE:PATH=')))
    source = Path(params['OPUS_E6_SOURCE'])
    sdk = Path(params['OPUS_OCCT_WHEEL_SDK'])
    generated = build / 'validation'
    build_sources(source, sdk, generated, check=True)
    controls = evidence / 'build-guard-controls'
    bad_sdk = controls / 'different-version'
    (bad_sdk / 'include').mkdir(parents=True)
    (bad_sdk / 'include/Standard_Version.hxx').write_text(
        '#define OCC_VERSION_MAJOR 8\n#define OCC_VERSION_MINOR 0\n#define OCC_VERSION_MAINTENANCE 2\n')
    bad_source = controls / 'different-upstream'
    bad_source.mkdir()
    for name in SOURCE_HASHES:
        copyfile(source / name, bad_source / name)
    changed = bad_source / 'BRepCheck_Analyzer.cxx'
    changed.write_bytes(changed.read_bytes() + b'\n')
    stale = controls / 'different-generated'
    stale.mkdir()
    for name in (filename.name for filename in generated.iterdir()):
        copyfile(generated / name, stale / name)
    changed = stale / 'OpusE6Analyzer.cxx'
    changed.write_bytes(changed.read_bytes() + b'\n')
    checks = {}
    for label, arguments in (('wrong_version', (source, bad_sdk, generated)),
                             ('wrong_official_source_sha', (bad_source, sdk, generated)),
                             ('generated_edit', (source, sdk, stale))):
        try:
            build_sources(*arguments, check=True)
        except ValueError as error:
            checks[label] = str(error)
        else:
            raise RuntimeError(f'Native build guard admitted {label}')
    return checks


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--build-root', type=Path, required=True)
    parser.add_argument('--c4-exe', type=Path, required=True)
    parser.add_argument('--wheel-dir', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--smoke', action='store_true')
    args = parser.parse_args()
    registered = json.loads(CRITERIA.read_bytes())
    settings, protocol = registered['e6'], registered['protocol']
    prior = json.loads(PREVIOUS.read_bytes())
    build = args.build_root.resolve()
    wheel = args.wheel_dir.resolve()
    exe = build / 'target/release/opus-e6.exe'
    compiled = json.loads((build / 'build.json').read_text(encoding='utf-8-sig'))
    require(compiled['native_exe_sha256'] == sha(exe) and compiled['kernel_shim_sha256'] == sha(build / 'kernel/opus_e6_kernel.dll'),
            'The test executable and shim must match the pinned build receipt')
    dll_receipts = {path.name: sha(path) for path in sorted(wheel.glob('TK*.dll'))}
    require(all(dll_receipts.get(name) == digest for name, digest in prior['occt_dll_sha256'].items()),
            'Use the same OCCT toolkit binaries as C4')
    environment = {**os.environ, 'PATH': os.pathsep.join((str(build / 'kernel'), str(wheel), os.environ['PATH']))}
    evidence = args.evidence.resolve()
    evidence.mkdir()
    guard = build_guard_controls(build, evidence)
    args.output.parent.mkdir(exist_ok=True, parents=True)
    cores = available_cores()
    cpu_list = ','.join(map(str, cores))
    proof = native_corpus(exe, args.c4_exe.resolve(), prior, evidence, environment, args.smoke)
    baseline_count = 64 if args.smoke else 512
    reference = baseline(capture(exe, ['baseline', cpu_list, str(baseline_count)], evidence / 'baseline', environment), cores)
    print('E6 primary lifecycle', flush=True)
    size = 96 if args.smoke else 5500
    path = evidence / 'schedule.txt'
    quota, work = phase_schedule(reference, size, protocol['seed'], path)
    main_memory = memory(capture(exe, ['memory', cpu_list, path], evidence / 'memory', environment), work, quota, cores, protocol)
    main_memory['frozen_schedule_sha256'] = sha(path)
    confidence = main_memory['full']['fit']['private_commit']['ci95_bytes_per_500']
    soak = None
    if not args.smoke and confidence[0] > 0:
        print('E6 conditional 100,000 actual evaluations', flush=True)
        path = evidence / 'soak-schedule.txt'
        quota, work = phase_schedule(reference, settings['conditional_soak_if_ci95_lower_positive'], protocol['seed'], path)
        soak = memory(capture(exe, ['memory', cpu_list, path], evidence / 'soak', environment, timeout=1800),
                      work, quota, cores, protocol)
        soak['frozen_schedule_sha256'] = sha(path)
    cause = attributed_cause(main_memory, soak)
    low, high = settings['memory_post_trim_ci95_bounds_mib_per_500']
    interval_pass = all(low * MIB <= value <= high * MIB for value in confidence)
    jump_pass = main_memory['full']['largest_rise_bytes'] <= settings['max_upward_step_mib'] * MIB
    soak_pass = not cause['soak_required'] or soak is not None and cause['proved_cause'] is not None
    parity_pass = (proof is not None and proof['case_count'] == settings['min_stock_parity_cases']
                   and not proof['mismatches'] and not proof['stock_aa_mismatches'])
    memory_pass = size >= settings['min_real_evaluations'] and interval_pass and jump_pass and soak_pass
    report = {
        'build': compiled, 'source_sha256_occt_validation': SOURCE_HASHES, 'occt_wheel_sha256': dll_receipts,
        'generated_sha256': {path.name: sha(path) for path in sorted((build / 'validation').iterdir())},
        'build_guard_controls': guard,
        'c4_receipt_sha256': sha(PREVIOUS), 'c4_generator_sha256': sha(args.c4_exe), 'criteria_sha256': sha(CRITERIA),
        'worker_logical_cpus': cores, 'canary_excluded_cpu': 15, 'registered_protocol': protocol, 'smoke': args.smoke,
        'corpus': proof, 'baseline': reference, 'memory': main_memory, 'soak': soak, 'memory_attribution': cause,
        'acceptance': {'exact_stock_c4_corpus': parity_pass, 'memory_bound_ci95': interval_pass,
                       'memory_no_rise_over_limit': jump_pass, 'conditional_soak_and_cause': soak_pass,
                       'memory_with_scoped_cancels': memory_pass,
                       'production_integration_eligible': parity_pass and memory_pass},
    }
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps({key: report[key] for key in ('acceptance', 'memory_attribution')}))


if __name__ == '__main__':
    main()
