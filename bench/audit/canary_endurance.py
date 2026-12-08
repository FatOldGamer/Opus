"""Verify that the live Windows host sampler exports a complete long trace."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep

from audit.formal import ROUND_CRITERIA, ROOT, _hashes, _ignored_new, canary_records, clean_commit, sha256
from phase1.benchmark_output_ports_a10 import _disturbance_controls
from phase1.output_port_canary_a10 import Canary


def verify_trace(path, protocol):
    count = 0
    delayed = []
    first = previous = None
    period = protocol['canary_period_ns']
    for due, wake in canary_records(path):
        if previous is not None and (due <= previous[0] or wake < previous[1] or (due - previous[0]) % period):
            raise RuntimeError(f'Ongeldige canaryvolgorde bij record {count}')
        if first is None:
            first = due, wake
        previous = due, wake
        count += 1
        if wake - due > protocol['canary_late_above_ns']:
            delayed.append((due, wake))
    if not count:
        raise RuntimeError('Leeg canaryspoor')
    return {'samples': count, 'late_wakes': len(delayed), 'first_due_ns': first[0],
            'last_wake_ns': previous[1], 'uncompressed_bytes': count * 16,
            'duration_s': (previous[1] - first[0]) / 1e9, 'trace_sha256': sha256(path)}, delayed


def run(output, cpu):
    from audit import formal
    from phase1 import benchmark_output_ports_a10, output_port_canary_a10

    version = clean_commit()
    files = [Path(__file__), Path(formal.__file__), ROUND_CRITERIA,
             Path(benchmark_output_ports_a10.__file__), Path(output_port_canary_a10.__file__)]
    source_hashes = _hashes(files)
    criteria = json.loads(ROUND_CRITERIA.read_bytes())
    protocol = criteria['protocol']
    target = criteria['e9']['canary_endurance_samples']
    trace = _ignored_new(output.with_suffix('.canary.bin.gz'))
    ready = _ignored_new(output.with_suffix('.canary.ready'))
    stop = _ignored_new(output.with_suffix('.canary.stop'))
    argv = [sys.executable, '-B', '-m', 'audit.formal', '_sample', str(cpu),
            str(protocol['canary_period_ns']), str(trace), str(ready), str(stop), str(target)]
    child = subprocess.Popen(argv, cwd=ROOT)
    try:
        expires = monotonic() + 10
        while not ready.exists():
            if child.poll() is not None or monotonic() > expires:
                raise RuntimeError('De canary startte niet')
            sleep(.02)
        controls = _disturbance_controls(cpu, 20_000_000, 10)
        print(f'Canary op CPU {cpu}, echte waarnemingen tot {target:,}', flush=True)
        if child.wait(timeout=2400):
            raise RuntimeError(f'De canary eindigde met exitcode {child.returncode}')
    finally:
        if child.poll() is None:
            stop.touch(exist_ok=True)
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.terminate()
                child.wait(timeout=3)
    metrics, delayed = verify_trace(trace, protocol)
    detector = Canary(delayed, protocol)
    for row in controls:
        row['canary'] = detector.classify(row['block_start_ns'], row['block_end_ns'])
        if actual := row['disturbance']:
            row['injected_overlap_ns'] = detector.classify(actual['start_ns'], actual['end_ns'])['late_ns']
    positive = sum(row['canary']['flagged'] and row['injected_overlap_ns'] > 0
                   for row in controls if row['injected'])
    negative = sum(row['canary']['flagged'] for row in controls if not row['injected'])
    if clean_commit() != version or _hashes(files) != source_hashes:
        raise RuntimeError('De bronversie wijzigde tijdens de lange canaryproef')
    report = {'audit_step': 'e9_canary_endurance', 'git_commit': version, 'dirty': False,
              'formal_source_sha256': source_hashes, 'trace': trace.relative_to(ROOT).as_posix(), **metrics,
              'format': 'gzip, little-endian pairs of uint64 deadlines and wake times in ns',
              'controls': controls, 'positive_flags': positive, 'negative_flags': negative,
              'min_samples': target, 'export_passed': metrics['samples'] >= target,
              'positive_control_passed': positive == 10,
              'reproduction_argv': [sys.executable, '-B', '-m', 'audit.canary_endurance', *sys.argv[1:]]}
    print(f'{metrics["samples"]:,} samples, {positive}/10 injecties en {negative}/10 rustblokken gevlagd', flush=True)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cpu', type=int, default=15)
    args = parser.parse_args()
    path = _ignored_new(args.output)
    report = run(path, args.cpu)
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')
