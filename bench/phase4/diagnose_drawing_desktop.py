"""Time a real DrawingApp request, its interactive budget and an HLR cancellation."""

import argparse
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import asdict
from hashlib import sha256
import json
from multiprocessing import freeze_support
from pathlib import Path
from random import Random
from shutil import copyfile
from statistics import median
from tempfile import TemporaryDirectory
from threading import local
from time import perf_counter_ns, sleep
import tkinter as tk
from unittest.mock import patch
from zipfile import ZipFile

from phase1.planner import Planner
from phase2.model import Assembly
from phase3.app import DrawingApp
from phase3.drawing import _projection_plan
from phase3.fixtures import bolt_modules, edit_bolt_definition, scoped_plan
from phase3.vault import Vault
from phase3.workbench import prepare_drawing
from .diagnose_drawing_workers import REFERENCE, RESAMPLES, SEED, _interval
from .run_inventor_full_baseline import ROOT, SOURCE, clean_commit, save, sha
from .statistics import percentile


def _sheet_digest(sheets):
    encoded = json.dumps([asdict(sheet) for sheet in sheets], ensure_ascii=False,
                         separators=(',', ':'), sort_keys=True, allow_nan=False)
    return sha256(encoded.encode()).hexdigest()


def _pump(app, predicate, deadline):
    while True:
        app.root.update()
        observed = perf_counter_ns()
        if observed >= deadline:
            raise TimeoutError('Desktop drawing action exceeded 180 seconds')
        if predicate():
            return observed
        if not app.worker.is_alive() or not app.pending:
            raise RuntimeError(f'Drawing request ended early: {app.feedback.cget("text")}')
        sleep(.001)


def _trial(app, revision, plan, expected, arm, tickets):
    start = perf_counter_ns()
    deadline = start + 180_000_000_000
    app._submit('render', revision, plan)
    request = start
    old_token = app.latest.value
    revoked = None
    if arm == 'B':
        def hlr_running():
            return any(t.phase_marks and t.phase_marks[-1][0] == 'drawing_hlr' and not t.phase_marks[-1][3]
                       for t in tickets[old_token])

        _pump(app, hlr_running, deadline)
        revoked = perf_counter_ns()
        app.cancel()
        request = perf_counter_ns()
        app._submit('render', revision, plan)

    exact = _pump(app, lambda: app.has_exact and not app.pending, deadline)
    fresh_token = app.latest.value
    if app.plan != plan or app.revision != revision or app._exact != expected:
        raise ValueError('The desktop did not publish the serially verified sheets for the requested revision')
    fresh = tickets[fresh_token]
    if len(fresh) != 24:
        raise ValueError(f'Expected 24 independent interactive projections, observed {len(fresh)}')
    jobs = []
    for ticket in fresh:
        result = ticket.result()
        if result['priority'] != 'interactive':
            raise ValueError('A desktop projection was not interactive')
        attempt, = ticket.startup_attempts
        jobs.append({'submitted_ns': ticket.submitted_ns, 'dispatched_ns': result['dispatched_ns'],
                     'acquire_ns': attempt['compute_budget_started_ns'], 'granted_ns': attempt['compute_budget_ended_ns'],
                     'worker_started_ns': attempt['worker_announced_ns'], 'worker_ended_ns': result['end_ns'],
                     'received_ns': result['received_ns'], 'pid': result['worker_pid']})
    row = {'arm': arm, 'revision': revision.id, 'request_ns': start, 'fresh_request_ns': request, 'exact_ns': exact,
           'fresh_to_exact_ms': (exact - request) / 1e6,
           'fresh_to_first_grant_ms': (min(j['granted_ns'] for j in jobs) - request) / 1e6,
           'job_budget_median_ms': median(j['granted_ns'] - j['acquire_ns'] for j in jobs) / 1e6, 'jobs': jobs}
    if revoked is not None:
        attempts = [a for ticket in tickets[old_token] for a in ticket.startup_attempts]
        # A release timestamp exists only after the actual budget transaction.
        leases = [(a['compute_budget_ended_ns'], a.get('compute_budget_release', {}).get('ended_ns'))
                  for a in attempts if 'compute_budget_ended_ns' in a]
        held = [(granted, released) for granted, released in leases if granted <= revoked
                and (released is None or released >= revoked)]
        if not held or any(end is None for _, end in held):
            raise ValueError('Missing release evidence for the revoked interactive leases')
        row.update(cancel_ns=revoked, held_leases=held,
                   cancel_to_last_release_ms=(max(b for _, b in held) - revoked) / 1e6,
                   cancel_to_new_exact_ms=(exact - revoked) / 1e6)
    tickets.clear()
    return row


def run(output, blocks):
    commit = clean_commit()
    output.mkdir()
    fixture_sha = sha(SOURCE)
    with ZipFile(REFERENCE) as z:
        witness = json.loads(z.read('proof/qualification.json'))['rows']['opus']
    if fixture_sha != witness['fixture_sha256'] or _projection_plan().slots != 4:
        raise ValueError('The r19 assembly and four drawing slots are required')
    sources = ('phase4/diagnose_drawing_desktop.py', 'phase4/diagnose_drawing_workers.py',
               'phase4/run_inventor_full_baseline.py', 'phase4/statistics.py', 'phase3/app.py', 'phase3/workbench.py',
               'phase3/drawing.py', 'phase3/export.py', 'phase3/vault.py', 'phase3/fixtures.py',
               'phase1/planner.py', 'phase1/compute_budget.py', 'phase1/planner_worker.py', 'phase1/cancel_protocol.py')
    seals = {'git_commit': commit, 'dirty': False, 'fixture_sha256': fixture_sha,
             'source_sha256': {s: sha(ROOT / s) for s in sources}, 'reference_zip_sha256': sha(REFERENCE)}
    rng = Random(SEED)
    rows = []
    with TemporaryDirectory(dir=output) as temp, ExitStack() as stack:
        folder = Path(temp)
        with Assembly(SOURCE) as asm:
            plan = scoped_plan(asm, bolt_modules(asm))
        vault = Vault(folder / 'vault.sqlite')
        base = vault.pin(SOURCE, 'drawing')
        edited = folder / 'edited.opusasm'
        copyfile(SOURCE, edited)
        edit_bolt_definition(edited)
        changed = vault.pin(edited, 'drawing', expected=base.id)
        expected = {rev.id: prepare_drawing(vault, rev, plan, planner=False).sheets for rev in (base, changed)}
        seals['expected_sheet_sha256'] = {str(rev): _sheet_digest(sheets) for rev, sheets in expected.items()}
        tickets = defaultdict(list)
        original = Planner.submit
        original_map = Planner.map_jobs
        generation = local()

        def observe_batch(planner, payloads, **kwargs):
            generation.token = app.latest.value
            return original_map(planner, payloads, **kwargs)

        def observe(planner, payload, **kwargs):
            ticket = original(planner, payload, **kwargs)
            tickets[generation.token].append(ticket)
            return ticket

        window = tk.Tk()
        window.withdraw()
        app = DrawingApp(window, vault)
        stack.callback(app.close)
        stack.enter_context(patch.object(Planner, 'map_jobs', observe_batch))
        stack.enter_context(patch.object(Planner, 'submit', observe))
        app._submit('render', base, plan)
        _pump(app, lambda: app.has_exact and not app.pending, perf_counter_ns() + 180_000_000_000)
        if app._exact != expected[base.id]:
            raise ValueError('Initial desktop sheets differ from the serial control')
        tickets.clear()
        target = changed
        for block in range(1, blocks + 1):
            order = ('A0', 'B', 'B', 'A1') if rng.randrange(2) else ('B', 'A0', 'A1', 'B')
            trials = []
            for arm in order:
                try:
                    trials.append(_trial(app, target, plan, expected[target.id], arm, tickets))
                except Exception as error:
                    if clean_commit() == commit:
                        save(output / f'failed-block-{block:02d}.json',
                             {**seals, 'block': block, 'completed_trials': trials, 'failed_arm': arm,
                              'revision': target.id, 'error_type': type(error).__name__, 'error': str(error)})
                    raise
                target = changed if target == base else base
            if clean_commit() != commit:
                raise RuntimeError('Worktree changed before the desktop block was sealed')
            row = {**seals, 'block': block, 'trials': trials}
            save(output / f'block-{block:02d}.json', row)
            rows.append(row)
            print('block', block, [(r['arm'], round(r['fresh_to_exact_ms'])) for r in trials], flush=True)

    def summary(values):
        upper = 'p95_ms' if len(values) >= 20 else 'maximum_ms'
        tail = percentile(values, .95) if len(values) >= 20 else max(values)
        return {'n': len(values), 'median_ms': median(values), upper: tail}

    metrics = {}
    for field in ('fresh_to_exact_ms', 'fresh_to_first_grant_ms', 'job_budget_median_ms'):
        values = [[r[field] for r in b['trials'] if r['arm'] != 'B'] for b in rows]
        other = [[r[field] for r in b['trials'] if r['arm'] == 'B'] for b in rows]
        metrics[field] = {'ordinary': summary([v for a in values for v in a]),
                          'after_cancel': summary([v for b in other for v in b]),
                          'B_minus_A': _interval([median(b) - median(a) for a, b in zip(values, other)]),
                          'A1_minus_A0': _interval([a[1] - a[0] for a in values])}
    for field in ('cancel_to_last_release_ms', 'cancel_to_new_exact_ms'):
        metrics[field] = summary([r[field] for b in rows for r in b['trials'] if r['arm'] == 'B'])
    if clean_commit() != commit:
        raise RuntimeError('Worktree changed during the desktop run')
    save(output / 'desktop.json', {**seals, 'seed': SEED, 'bootstrap_resamples': RESAMPLES, 'blocks': blocks,
                                   'action_limit_seconds': 180, 'tk_window': 'withdrawn', 'metrics': metrics,
                                   'block_sha256': {f.name: sha(f) for f in sorted(output.glob('block-*.json'))}})


if __name__ == '__main__':
    freeze_support()
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--out', required=True, type=Path)
    cli.add_argument('--blocks', default=10, type=int, choices=range(1, 21))
    args = cli.parse_args()
    run(args.out.resolve(), args.blocks)
