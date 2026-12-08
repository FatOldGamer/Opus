"""Reconstruct scheduled host samples in a UTC window of a sealed drawing run."""

import argparse
from bisect import bisect_left
from datetime import datetime
from fractions import Fraction
import json
from pathlib import Path
from zipfile import ZipFile

from .run_inventor_full_baseline import ROOT, clean_commit, save, sha


def _microseconds(delta):
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def scheduled_window(journal, begin, end):
    """Include scheduled instants at both edges, irrespective of the arrival time."""
    meta = journal[0]
    samples = [r for r in journal if r['type'] == 'sample']
    if not samples or meta['interval_ms'] != 1000 or begin > end:
        raise ValueError('Expected a one-second trace and an ordered time window')
    frequency = meta['qpc_frequency']
    origins = {r['qpc'] - r['scheduled_second'] * frequency
               - round(r['schedule_delay_ms'] * frequency / 1000) for r in samples}
    if len(origins) != 1 or frequency <= 0:
        raise ValueError('The samples do not identify a common monotonic schedule')
    origin, = origins
    records = [r for r in journal if r['type'] in ('sample', 'end')]
    clocks = [datetime.fromisoformat(r['utc']) for r in records]
    ticks = [r['qpc'] for r in records]
    slots = [r['scheduled_second'] for r in samples]
    if any(a >= b for series in (clocks, ticks, slots) for a, b in zip(series, series[1:])):
        raise ValueError('Clock discontinuity or out-of-order host samples')

    def to_qpc(at):
        i = bisect_left(clocks, at)
        if i < len(clocks) and at == clocks[i]:
            return Fraction(ticks[i])
        if i == 0 or i == len(clocks):
            raise ValueError('Time window is outside the UTC/QPC anchors')
        # The nearest two UTC/QPC pairs also bracket an edge lying inside a gap.
        elapsed = Fraction(_microseconds(at - clocks[i - 1]), _microseconds(clocks[i] - clocks[i - 1]))
        return ticks[i - 1] + elapsed * (ticks[i] - ticks[i - 1])

    lo = max(1, -((origin - to_qpc(begin)) // frequency))
    hi = min(meta['max_seconds'], (to_qpc(end) - origin) // frequency)
    expected = range(lo, hi + 1)
    present = set(slots)
    missing = [slot for slot in expected if slot not in present]
    return {'begin_utc': begin.isoformat(), 'end_utc': end.isoformat(), 'expected': len(expected),
            'received': len(expected) - len(missing), 'missing': len(missing), 'missing_slots': missing}


def read_run(run):
    archive = ROOT / 'audit/results' / f'inventor-drawing-baseline-{run}.zip'
    checksum, name = (ROOT / 'audit' / f'SHA256SUMS-inventor-baseline-{run}').read_text().split()
    if ROOT / name != archive or sha(archive) != checksum:
        raise ValueError(f'Archive seal mismatch for {run}')
    with ZipFile(archive) as z:
        trace = [json.loads(line) for line in z.read('host-conditions.jsonl').splitlines()]
        edges = [datetime.fromisoformat(json.loads(z.read(f'control/action-{edge}.json'))['utc'])
                 for edge in ('start', 'return')]
        provenance = json.loads(z.read('provenance.json'))
    result = {'archive_sha256': checksum, 'run_commit': provenance['git_commit'],
              'inventor_window': scheduled_window(trace, *edges)}
    if run == 'r24':
        edges = [datetime.fromisoformat('2026-12-06T' + stamp + '+00:00')
                 for stamp in ('09:06:48.921', '09:07:07.928')]
        result['audit_subwindow'] = scheduled_window(trace, *edges)
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--out', required=True, type=Path)
    args = cli.parse_args()
    commit = clean_commit()
    rows = {run: read_run(run) for run in ('r19', 'r24')}
    source_files = ('phase4/drawing_host_slots.py', 'phase4/run_inventor_full_baseline.py',
                    'phase4/inventor_host_conditions.ps1')
    if clean_commit() != commit:
        raise RuntimeError('Worktree changed during the analysis')
    save(args.out, {'git_commit': commit, 'dirty': False, 'runs': rows,
                    'source_sha256': {s: sha(ROOT / s) for s in source_files}})


if __name__ == '__main__':
    main()
