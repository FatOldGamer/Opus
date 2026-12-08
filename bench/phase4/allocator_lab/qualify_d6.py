"""Requalify the small plate, and retry exact work inside the original Job Object."""

import argparse
from collections import Counter
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter_ns, sleep
from types import SimpleNamespace
from unittest.mock import patch

from phase1 import fixtures, model, worker
from phase1.allocator_settings import AllocatorSelection, MIB
from phase1.app import OpusApp
from phase1.cpu_topology import physical_cpus
from phase1.planner import Planner, PlannerError
from phase1.planner_worker import PartJob

from . import qualify_d5 as d5


ROOT = Path(__file__).resolve().parents[2]
CRITERIA = ROOT / 'audit/criteria/ronde-a9-e7.json'


def _selection(launcher, cap):
    slots, extra = 2, 64
    if (cap - extra) % slots:
        raise ValueError('Gebruik een even poolgrens in MiB')
    return AllocatorSelection('snel', 'snel', slots, extra, (cap - extra) // slots, launcher, 'default')


@contextmanager
def _pool(selection):
    with patch('phase1.planner.select_allocator', return_value=selection):
        planner = Planner(slots=2, threads_per_job=4, cpus=physical_cpus(8), budget=False, job_timeout=20)
    with planner:
        yield planner


def _offer(planner, job, slot=0):
    ticket = planner.submit(job, worker_slot=slot, interactive=True)
    try:
        row = ticket.result(timeout=30)
    except PlannerError as error:
        started = ticket.started.done() and not ticket.started.cancelled() and ticket.started.exception() is None
        return {'error': type(error).__name__, 'message': str(error), 'started': started}
    return {'brep': sha256(row['brep']).hexdigest(), 'measure': row['measure'],
            'reference_ancestry': row['reference_ancestry'], 'retries': row['resource_retries'],
            'slot': row['worker_slot'], 'started': True}


def _witness(row):
    return {key: row.get(key) for key in ('brep', 'measure', 'reference_ancestry')}


def _attempt_headless(args, exact, small, large):
    with _pool(_selection(args.pool_launcher, args.cap_mib)) as pool:
        guard = pool._commit_guard
        identities = [row['pid'] for row in pool.workers]
        for i in range(len(identities)):
            before = _offer(pool, small, i)
            if 'error' in before:
                return {'setup_error': before, 'limit_mib': args.cap_mib}
        history = model.History()
        prior_limits = {pid: guard.limit_event_count(pid) for pid in identities}
        history.accept(history.request(small.document, action='open').revision)
        attempt = history.request(large.document)
        outcome = _offer(pool, large)
        prepublication = history.current == small.document and history.cursor == 0
        same_geometry = 'error' not in outcome and _witness(outcome) == _witness(exact)
        if same_geometry:
            history.accept(attempt.revision)
        else:
            history.rejects(attempt.revision)
        changes = list(pool.limit_recoveries)
        by_pid = {pid: guard.limit_event_count(pid, wait_ms=25) - prior_limits[pid] for pid in identities}
        return {'application_pid': os.getpid(), 'pool': guard.name, 'same_guard': guard is pool._commit_guard,
                'configured_limit_bytes': guard.limit_bytes, 'last_good_until_complete': prepublication,
                'zero_partial': prepublication, 'geometry_matches': same_geometry,
                'windows_limit_events': sum(by_pid.values()), 'limit_events_by_pid': by_pid,
                'outcome': outcome, 'worker_pids': identities,
                'original_slots': 2, 'active_slots': 2 - len(pool._retired_slots),
                'recoveries': changes, 'peak_mib': pool.peak_commit_bytes / MIB,
                'same_pool_recovered': len(changes) == 1 and changes[0]['pool'] == guard.name and
                changes[0]['limit_bytes'] == guard.limit_bytes and by_pid[changes[0]['retired_pid']] > 0
                and outcome.get('retries') == 1 and
                pool.workers[outcome['slot']]['pid'] in changes[0]['survivor_pids'] and
                pool.healthy and same_geometry and prepublication and history.current == large.document}


def _pump(editor, condition, timeout=30):
    until = monotonic() + timeout
    while monotonic() < until:
        OpusApp._poll(editor)
        if condition():
            return True
        sleep(.02)
    return False


def _attempt_editor(args, exact, small, large):
    selection = _selection(args.pool_launcher, args.cap_mib)
    events = []
    with patch('phase1.planner.select_allocator', return_value=selection):
        backend = worker.Worker()
        try:
            end = monotonic() + 25
            while backend._planner is None and backend.healthy and monotonic() < end:
                sleep(.02)
            pool = backend._planner
            if pool is None:
                return {'setup_error': 'Werkelijke editorworker kon niet starten'}
            guard = pool._commit_guard
            pids = [row['pid'] for row in pool.workers]
            editor = SimpleNamespace(worker=backend, _closing=False, history=model.History(),
                                     opening=None, saved=None, result=None, display_revision=None,
                                     _queued_display=None, _display_failed=False, selected_anchor=None,
                                     selection_text=SimpleNamespace(set=lambda _message: None),
                                     root=SimpleNamespace(after=lambda *_args: None))
            editor._poll = partial(OpusApp._poll, editor)
            editor.status = lambda text, *_args: events.append({'message': text, 'cursor': editor.history.cursor})
            editor.refresh = lambda: None
            editor._present_display = lambda: None
            request = editor.history.request(small.document, 'open')
            backend.submit(request)
            if not _pump(editor, lambda: editor.history.pending is None):
                return {'setup_error': 'Eerste editoractie is niet afgerond'}
            if editor.history.current != small.document or backend is not editor.worker:
                return {'setup_error': 'Eerste editoractie leverde geen geldige toestand op', 'events': events}
            warm = _offer(pool, small, 1)
            if 'error' in warm:
                return {'setup_error': warm, 'events': events}
            prior_revision = editor.result.revision
            prior_limits = {pid: guard.limit_event_count(pid) for pid in pids}
            request = editor.history.request(large.document)
            backend.submit(request)
            last_good = []

            def finished():
                if editor.history.pending is not None:
                    last_good.append(editor.history.current == small.document and editor.result.revision == prior_revision)
                return editor.history.pending is None

            ended = _pump(editor, finished)
            same_backend = editor.worker is backend and backend._planner is pool
            recovery = list(pool.limit_recoveries)
            by_pid = {pid: guard.limit_event_count(pid, wait_ms=25) - prior_limits[pid] for pid in pids} if same_backend else {}
            return {'events': events, 'application_pid': os.getpid(), 'pool': guard.name,
                    'configured_limit_bytes': guard.limit_bytes, 'same_backend_and_planner': same_backend,
                    'windows_limit_events': sum(by_pid.values()), 'limit_events_by_pid': by_pid,
                    'original_pids': pids, 'recoveries': recovery,
                    'zero_partial': bool(last_good) and all(last_good), 'pending_poll_count': len(last_good),
                    'geometry_matches': editor.result.measure == exact['measure'],
                    'same_pool_recovered': ended and same_backend and len(recovery) == 1
                    and by_pid[recovery[0]['retired_pid']] > 0
                    and recovery[0]['pool'] == guard.name and recovery[0]['limit_bytes'] == guard.limit_bytes
                    and len(pool._retired_slots) == 1 and bool(last_good) and all(last_good)
                    and editor.history.current == large.document and editor.result.revision == request.revision
                    and editor.result.measure == exact['measure']}
        finally:
            backend.close()
            if 'editor' in locals() and editor.worker is not backend:
                editor.worker.close()


def _limits(args):
    small = PartJob(model.new_document(), include_brep=True)
    large = PartJob(fixtures.plate(150), include_brep=True)
    controls, rows = [], []
    for arm in range(2):
        with _pool(_selection(args.pool_launcher, 512)) as pool:
            warm = [_offer(pool, small, slot) for slot in (0, 1)]
            pre = pool.peak_commit_bytes / MIB
            exact = _offer(pool, large)
            controls.append({'before_large_mib': pre, 'after_large_mib': pool.peak_commit_bytes / MIB,
                             'exact': exact, 'warm': warm})
    if _witness(controls[0]['exact']) != _witness(controls[1]['exact']) or 'error' in controls[0]['exact']:
        raise RuntimeError('A/A-controles leverden verschillende grote platen op')
    for scope, amount, attempt in (('headless', args.headless, _attempt_headless), ('editor', args.editor, _attempt_editor)):
        for index in range(amount):
            begin = perf_counter_ns()
            row = attempt(args, exact, small, large)
            rows.append({'scope': scope, 'index': index, 'block_start_ns': begin, 'block_end_ns': perf_counter_ns(), **row})
            if (index + 1) % 10 == 0 or index + 1 == amount:
                print(f'D6 {scope} {index + 1}/{amount}', flush=True)
    return {'setup_aa': controls, 'limit_mib': args.cap_mib, 'blocks': rows,
            'cap_between_setup_and_unrestricted_large': all(
                row['before_large_mib'] < args.cap_mib < row['after_large_mib'] for row in controls)}


def _limit_summary(blocks):
    return {scope: {'blocks': len(rows), 'recovered': sum(item.get('same_pool_recovered', False) for item in rows),
                    'partials': sum(not item['zero_partial'] for item in rows if 'zero_partial' in item),
                    'outcome': dict(Counter(item.get('outcome', {}).get('error', 'setup_error' if 'setup_error' in item else 'returned')
                                            for item in rows))}
            for scope in ('headless', 'editor') if (rows := [item for item in blocks if item['scope'] == scope])}


def attach_canary(report, _late_events, _limit):
    criteria = json.loads(CRITERIA.read_bytes())['d6']
    if cell := report['allocator_cell']:
        quiet = [row for row in cell['blocks'] if not row['canary_late']]
        cell['without_late_blocks'] = d5._summarize(quiet, 'part', 4, cell['setup_private_bytes'], cell['warm_private_bytes'])
        for scope in ('all_blocks', 'without_late_blocks'):
            data = cell[scope]
            if not data['comparison']:
                data['acceptance'] = None
                continue
            aa = data['comparison']['ucrt_aa']['paired_gain_percent']['ci95']
            gain = data['comparison']['default']['paired_gain_percent']['ci95']
            data['acceptance'] = {'aa_inside_band': max(abs(value) for value in aa) <= criteria['aa_interval_max_abs_percent'],
                                  'gain_lower_positive': gain[0] > 0,
                                  'required_block_count': data['independent_block_count'] ==
                                  criteria['small_part_4_paired_blocks']}
    if limits := report['commit_limit']:
        blocks = limits['blocks']
        limits['all_blocks'] = _limit_summary(blocks)
        limits['without_late_blocks'] = _limit_summary([row for row in blocks if not row['canary_late']])
        for scope in ('headless', 'editor'):
            observed = limits['all_blocks'].get(scope, {})
            target = criteria[f'{scope}_same_pool_trials']
            limits[f'{scope}_acceptance'] = observed.get('blocks') == target and observed.get('recovered') == target and observed.get('partials') == 0
    return report


def run(args):
    cell, limits = None, None
    args.part_child_module = 'phase4.allocator_lab.qualify_d4'
    if args.blocks:
        with TemporaryDirectory(prefix='d6-small-', dir=ROOT / '.cache') as temp:
            cell = d5._cell(args, Path(temp), 'part', 'small', 4)
    if args.headless or args.editor:
        limits = _limits(args)
    return {'allocator_cell': cell, 'commit_limit': limits,
            'launcher_sha256': {path.name: sha256(path.read_bytes()).hexdigest() for path in (args.launcher, args.pool_launcher)}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ('launcher', 'pool-launcher', 'output'):
        parser.add_argument('--' + field, type=Path, required=True)
    parser.add_argument('--blocks', default=40, type=int)
    parser.add_argument('--headless', default=100, type=int)
    parser.add_argument('--editor', default=20, type=int)
    parser.add_argument('--cap-mib', default=314, type=int)
    args = parser.parse_args()
    args.launcher, args.pool_launcher = args.launcher.absolute(), args.pool_launcher.absolute()
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(run(args), stream, indent=2, allow_nan=False)
        stream.write('\n')
