"""Measure adapter bookkeeping and a verified allocator change on the eight-plate fixture."""

from argparse import ArgumentParser
import json
from math import ceil
import os
from pathlib import Path
from platform import platform, processor
from random import Random
from statistics import median
import sys
from time import perf_counter_ns
from unittest.mock import patch

from phase0 import geometry, model
from phase0.thread_diagnosis import WIDTHS, _witness

from .compare import _native_run, _pin_cores, _sha, _verify_witnesses


_FEATURES = ('extrude', 'cut', 'fillet', 'measure')
_MODES = ('1', '2', '4', '8')


def _full(width):
    return model.evaluate(model.Params(width=width, hole_x=10.))


def _direct(width):
    prism = geometry.extrude(width)
    cut = geometry.cut(prism, 10.)
    result = geometry.fillet(cut, 2.)
    # Keep the same stages alive until the end of the batch in both arms.
    return prism, cut, result, geometry.measure(result)


def _direct_candidate(width, outputs):
    prism, cut, result, measured = outputs
    stages = {'extrude': (None, prism), 'cut': (None, cut), 'fillet': (None, result)}
    return model.Candidate(model.Params(width=width, hole_x=10.), tuple(stages), stages, measured, None)


def _batch(function, order):
    results = [None] * len(WIDTHS)
    for index in order:
        results[index] = function(WIDTHS[index])
    return results


def _python_ablation(trials, expected):
    rng = Random(1729)
    order = list(range(len(WIDTHS)))
    for run in (_full, _direct):
        _batch(run, order)
    paired = []
    for trial in range(trials):
        rng.shuffle(order)
        modes = ('full', 'direct') if trial % 2 == 0 else ('direct', 'full')
        row = {'first': modes[0], 'width_order': [WIDTHS[i] for i in order]}
        for mode in modes:
            run = _full if mode == 'full' else _direct
            start = perf_counter_ns()
            results = _batch(run, order)
            row[mode + '_ms'] = (perf_counter_ns() - start) / 1e6
            checked = (results if mode == 'full' else
                       [_direct_candidate(width, body) for width, body in zip(WIDTHS, results, strict=True)])
            if _witness(checked) != expected:
                raise RuntimeError(f'Python bookkeeping ablation changed the exact witness in trial {trial + 1}')
            del checked, results
        row['full_minus_direct_ms'] = row['full_ms'] - row['direct_ms']
        paired.append(row)

    # Separate instrumented batches to keep stage timers out of the A/B times.
    totals, profile = {}, []

    def timer(name):
        original = getattr(geometry, name)

        def timed(*args):
            start = perf_counter_ns()
            try:
                return original(*args)
            finally:
                totals[name] += perf_counter_ns() - start

        return timed

    with patch.multiple(geometry, **{name: timer(name) for name in _FEATURES}):
        for _ in range(trials):
            rng.shuffle(order)
            totals = dict.fromkeys(_FEATURES, 0)
            start = perf_counter_ns()
            results = _batch(_full, order)
            elapsed = perf_counter_ns() - start
            if _witness(results) != expected:
                raise RuntimeError('Python profiling changed the exact witness')
            profile.append({**{name + '_ms': value / 1e6 for name, value in totals.items()},
                            'wall_ms': elapsed / 1e6,
                            'outside_geometry_calls_ms': (elapsed - sum(totals.values())) / 1e6})
            del results
    return {'paired': paired, 'stage_profiles': profile,
            'summary': {key: median(row[key] for row in paired)
                        for key in ('full_ms', 'direct_ms', 'full_minus_direct_ms')},
            'profile_summary': {key: median(row[key] for row in profile) for key in profile[0]}}


def _speed(timings):
    wall = timings['batch_wall_ms']
    cpu = timings['batch_process_cpu_ms']
    cycles = timings['batch_process_cycles']
    median_one = median(wall['1'])
    return {workers: {'wall_p50_ms': median(wall[workers]),
                      'wall_p95_ms': sorted(wall[workers])[ceil(.95 * len(wall[workers])) - 1],
                      'speedup_vs_1': median_one / median(wall[workers]),
                      'process_cycles_p50': median(cycles[workers]),
                      'cpu_ms_over_wall_ms_aggregate': sum(cpu[workers]) / sum(wall[workers])}
            for workers in _MODES}


def _bookkeeping(native_exe, dlls, trials, mask, witness):
    native, breps, wheel = _native_run(native_exe, dlls, trials, mask, flags=('--bookkeeping',))
    _verify_witnesses(witness, native, breps)
    matched = native['bookkeeping']
    if not matched['verified_against_native'] or not matched['candidate_keys_verified']:
        raise RuntimeError('The native candidate did not preserve the exact stage representation')
    _verify_witnesses(witness, matched, breps)
    python = _python_ablation(trials, witness)
    profiles = matched['profile_samples']
    paired_deltas = [b - a for a, b in zip(native['batch_wall_ms']['1'], matched['batch_wall_ms']['1'], strict=True)]
    return {'native': native, 'python': python, 'shared_occt_dlls_sha256': wheel,
            'output_parity': True, 'native_brep_sha256': breps,
            'summary': {'native_direct': _speed(native), 'native_bookkeeping': _speed(matched),
                        'native_bookkeeping_delta_p50_ms': median(paired_deltas),
                        'native_bookkeeping_delta_positive_samples': sum(value > 0 for value in paired_deltas),
                        'native_stage_profile': {key: median(row[key] for row in profiles) for key in profiles[0]},
                        'python': python['summary'], 'python_stage_profile': python['profile_summary']}}


def _allocator(native_exe, dlls, allocator_dir, trials, rounds, mask, witness):
    grouped = {kind: {sample: {workers: [] for workers in _MODES}
                      for sample in ('batch_wall_ms', 'batch_process_cpu_ms', 'batch_process_cycles')}
               for kind in ('crt', 'mimalloc')}
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith('MIMALLOC_')}
    environment['PATH'] = str(allocator_dir) + os.pathsep + environment['PATH']
    reference_dlls = None
    pairs = []
    for block in range(rounds):
        order = ('crt', 'mimalloc') if block % 2 == 0 else ('mimalloc', 'crt')
        pair = {'first': order[0]}
        for kind in order:
            env = {**environment, 'MIMALLOC_DISABLE_REDIRECT': '1' if kind == 'crt' else '0'}
            native, breps, wheel = _native_run(native_exe, dlls, trials, mask, flags=('--bookkeeping',), environment=env)
            _verify_witnesses(witness, native, breps)
            if reference_dlls is None:
                reference_dlls = wheel
            if wheel != reference_dlls:
                raise RuntimeError('The native allocator comparison changed kernel DLLs')
            probe = native['allocator']
            redirected = kind == 'mimalloc'
            if (probe['redirected'] is not redirected or probe['occt_allocation_in_mimalloc_heap'] is not redirected
                    or probe['requested_redirect'] is not redirected or probe['occt_allocator_type'] != 0):
                raise RuntimeError(f'The {kind} allocator did not service OCCT as configured. Probe {probe!r}')
            if not native['bookkeeping']['verified_against_native'] or not native['bookkeeping']['candidate_keys_verified']:
                raise RuntimeError('The native allocator comparison changed the candidate')
            samples = native['bookkeeping']
            _verify_witnesses(witness, samples, breps)
            pair[kind] = {'native': native, 'brep_sha256': breps}
            for sample, modes in grouped[kind].items():
                for workers, values in modes.items():
                    values.extend(samples[sample][workers])
        pairs.append(pair)
        print(f'{block + 1}/{rounds} allocatorparen gecontroleerd', flush=True)
    summary = {kind: _speed(timings) for kind, timings in grouped.items()}
    for workers in _MODES:
        ratios = [median(pair['crt']['native']['bookkeeping']['batch_wall_ms'][workers]) /
                  median(pair['mimalloc']['native']['bookkeeping']['batch_wall_ms'][workers]) for pair in pairs]
        summary['mimalloc'][workers]['wall_speedup_vs_crt_paired_p50'] = median(ratios)
        summary['mimalloc'][workers]['paired_wall_speedups_vs_crt'] = ratios
    dll_hashes = {name: _sha(allocator_dir / name) for name in ('mimalloc.dll', 'mimalloc-redirect.dll')}
    peaks = {kind: {key: median(pair[kind]['native']['process_memory'][key] for pair in pairs)
                    for key in ('peak_rss_bytes', 'peak_commit_bytes')} for kind in grouped}
    return {'condition_pairs': pairs, 'shared_occt_dlls_sha256': reference_dlls, 'allocator_dlls_sha256': dll_hashes,
            'process_peak_medians_bytes': peaks, 'output_parity': True,
            'rounds': rounds, 'trials_per_worker_per_condition': rounds * trials, 'summary': summary}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('experiment', choices=('bookkeeping', 'allocator'))
    parser.add_argument('native_exe', type=Path)
    parser.add_argument('--dll-dir', type=Path, default=Path(sys.prefix) / 'Lib/site-packages/cadquery_ocp_novtk.libs')
    parser.add_argument('--allocator-dir', type=Path)
    parser.add_argument('--allocator-archive', type=Path)
    parser.add_argument('--trials', type=int, required=True)
    parser.add_argument('--rounds', type=int, default=6)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.trials < 1 or args.rounds < 1 or args.output.exists() or not args.native_exe.is_file() or not args.dll_dir.is_dir():
        parser.error('Use positive counts, a native executable, the wheel DLL directory and a new report path')
    if args.experiment == 'allocator' and (args.allocator_dir is None or not args.allocator_dir.is_dir()):
        parser.error('Provide the directory containing the allocator DLLs')

    cores, mask = _pin_cores()
    dlls, native_exe = args.dll_dir.resolve(), args.native_exe.resolve()
    witness = _witness(_batch(_full, range(len(WIDTHS))))
    if args.experiment == 'bookkeeping':
        report = _bookkeeping(native_exe, dlls, args.trials, mask, witness)
    else:
        report = _allocator(native_exe, dlls, args.allocator_dir.resolve(), args.trials, args.rounds, mask, witness)
    if args.allocator_archive:
        report['allocator_archive_sha256'] = _sha(args.allocator_archive)
    report.update(experiment=args.experiment, host={'platform': platform(), 'processor': processor()},
                  physical_core_logical_ids=cores, affinity_mask=mask, trials=args.trials,
                  native_executable_sha256=_sha(native_exe))
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(report['summary'], indent=2))


if __name__ == '__main__':
    main()
