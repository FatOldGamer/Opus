"""Requalify archived allocator cells and exercise the three bounded pool cases."""

import argparse
from collections import Counter
from concurrent.futures import CancelledError
from contextlib import contextmanager
from hashlib import sha256
import json
from math import sqrt
import os
from pathlib import Path
from time import perf_counter_ns

from phase1 import fixtures, model
from phase1.allocator_settings import AllocatorSelection, MIB
from phase1.cpu_topology import physical_cpus
from phase1.output_port_canary_a10 import Canary
from phase1.planner import Planner, PlannerCancelled, PlannerError, PlannerResourceError
from phase1.planner_worker import PartJob
from phase4.allocator_lab import qualify_d6 as d6


ROOT = Path(__file__).resolve().parents[2]
STRATEGIES = ('default', 'purge0', 'purge0_arena64')
CRITERIA = ROOT / 'audit/criteria/ronde-a10-e8.json'


def wilson(successes, total):
    if not total:
        return None
    p = successes / total
    z = 1.959963984540054
    scale = 1 + z * z / total
    center = (p + z * z / (2 * total)) / scale
    half = z * sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / scale
    return [max(0, center - half), min(1, center + half)]


def retrospect():
    cells, data, sources = {}, [], {}
    for step in ('d5', 'd6'):
        path = ROOT / f'audit/results/{step}.json'
        raw = path.read_bytes()
        receipt = json.loads(raw)
        if receipt['dirty']:
            raise ValueError(f'Archived {step} has no clean provenance')
        sources[step] = {'git_commit': receipt['git_commit'], 'sha256': sha256(raw).hexdigest()}
        items = (receipt['cells'] if step == 'd5' else {'part/small/4': receipt['allocator_cell']})
        for cell, prior in sorted(items.items()):
            comparison = prior['all_blocks']['comparison']
            aa = comparison['ucrt_aa']['paired_gain_percent']
            new = {'ucrt': {'eligible': True, 'gain_percent': 0, 'gain_ci95': [0, 0],
                            'extra_commit_mib': 0, 'measurement': 'achteraf ' + step}}
            for name in STRATEGIES:
                arm = comparison[name]
                gain = arm['paired_gain_percent']
                option = {'eligible': gain['ci95'][0] > aa['ci95'][1], 'gain_percent': gain['paired_p50'],
                          'gain_ci95': gain['ci95'], 'aa_ci95': aa['ci95'],
                          'blocks': arm['independent_block_count'], 'measurement': 'achteraf ' + step,
                          'extra_commit_mib': arm['normalized_peak_mib_per_active_slot']}
                new[name] = option
                data.append({'cell': cell, 'strategy': name, **option})
            cells[cell] = new
    return {'qualification': 'achteraf', 'rule': 'gain confidence lower > A/A confidence upper',
            'overlap_rule': 'D6 replaces D5 for part/small/4 in the operational catalog; both retained below',
            'sources': sources, 'cells': cells, 'all_reprocessed_arms': data}


@contextmanager
def pool(launcher, slots, cap):
    physical = physical_cpus(slots * 4)
    if len(physical) != slots * 4 or cap % slots:
        raise ValueError('Configuratie ondersteunt de gekozen fysieke slotindeling niet')
    selection = AllocatorSelection('snel', 'snel', slots, 0, cap // slots, launcher, 'default')
    from unittest.mock import patch
    with patch('phase1.planner.select_allocator', return_value=selection):
        planner = Planner(slots=slots, threads_per_job=4, cpus=physical, budget=False, job_timeout=20)
    with planner:
        yield planner


def _outcome(ticket, warm, history, request):
    accepted = bool(history.current == warm and history.pending == request)
    control = None
    try:
        value = ticket.result(timeout=30)
        control = {'brep': sha256(value['brep']).hexdigest(), 'measure': value['measure'],
                   'reference_ancestry': value['reference_ancestry']}
        captured = {'success': True, 'worker_slot': value['worker_slot'],
                    'resource_retries': value['resource_retries'], 'received_ns': value['received_ns'],
                    'witness': control}
        history.accept(request.revision)
    except (PlannerError, PlannerCancelled, CancelledError, TimeoutError) as error:
        history.rejects(request.revision)
        captured = {'success': False, 'typed': isinstance(error, PlannerResourceError),
                    'class': type(error).__name__, 'message': str(error), 'received_ns': perf_counter_ns()}
    ready = ticket.started.done() and not ticket.started.cancelled() and ticket.started.exception() is None
    start = ticket.started.result() if ready else None
    return {**captured, 'started': start, 'first_attempt_ended_ns': ticket.first_attempt_ended_ns,
            'zero_partial': accepted and history.current ==
            (request.document if control is not None else warm)}


def _trial(launcher, scope, cap, small, large, exact, recovery_pool, small_witness):
    slots = 1 if scope == 'single_slot_too_low' else 2
    jobs = 2 if scope == 'simultaneous_limit' else 1
    pid = os.getpid()
    before_trial = perf_counter_ns()
    with pool(launcher, slots, cap) as planner:
        guard = planner._commit_guard
        identities = [row['pid'] for row in planner.workers]
        warm_results = [d6._offer(planner, small, slot) for slot in range(slots)]
        if any('error' in row for row in warm_results):
            return {'setup_error': warm_results, 'application_pid': pid,
                    'block_start_ns': before_trial, 'block_end_ns': perf_counter_ns()}
        before = {worker: guard.limit_event_count(worker) for worker in identities}
        histories = [model.History() for _ in range(jobs)]
        for history in histories:
            history.accept(history.request(small.document, action='open').revision)
        requests = [history.request(large.document) for history in histories]
        tickets = [planner.submit(large, worker_slot=slot, interactive=True) for slot in range(jobs)]
        results = [_outcome(ticket, small.document, history, request)
                   for ticket, history, request in zip(tickets, histories, requests, strict=True)]
        events = {worker: guard.limit_event_count(worker, wait_ms=25) - before[worker] for worker in identities}
        observed_overlap = (jobs == 2 and all(row['started'] and row['first_attempt_ended_ns'] for row in results) and
                            max(row['started'] for row in results) <
                            min(row['first_attempt_ended_ns'] for row in results))
        recovered = [row for row in results if row['success']]
        typed = [row for row in results if row.get('typed') and 'grens is te laag' in row['message']]
        same_pool = ((scope == 'recoverable_reduction' or bool(recovered)) and planner.healthy
                     and planner._commit_guard is guard and len(planner._retired_slots) == 1
                     and all(row['witness'] == exact for row in recovered))
        same_live_pool = planner.healthy
        probe = d6._offer(planner if same_live_pool else recovery_pool, small)
        next_ok = 'error' not in probe and d6._witness(probe) == small_witness
        peak_bytes = planner.peak_commit_bytes
        cap_enforced = guard.limit_bytes == cap * MIB and any(events.values())
        common = (all(row['zero_partial'] for row in results) and os.getpid() == pid and
                  any(events.values()) and next_ok and cap_enforced)
        passed = common and {
            'single_slot_too_low': len(typed) == 1 and not recovered,
            'recoverable_reduction': same_pool and len(recovered) == 1 and recovered[0]['resource_retries'] == 1,
            'simultaneous_limit': bool(observed_overlap) and all(events.values()) and
                len(typed) + len(recovered) == jobs and (not recovered or same_pool),
        }[scope]
        return {'application_pid': pid, 'application_unchanged': os.getpid() == pid,
                'configured_cap_mib': cap, 'windows_refusals_by_pid': events, 'worker_pids': identities,
                'pool_healthy': planner.healthy, 'same_pool_reduction': same_pool,
                'next_exact_edit_succeeds': next_ok, 'next_edit_in_same_pool': same_live_pool,
                'partial_publications': sum(not row['zero_partial'] for row in results),
                'observed_overlap': bool(observed_overlap), 'typed_low_limit_count': len(typed),
                'peak_commit_mib': peak_bytes / MIB, 'cap_enforced': cap_enforced,
                'windows_high_water_above_setting': peak_bytes > guard.limit_bytes,
                'results': results, 'passed': bool(passed),
                'block_start_ns': before_trial, 'block_end_ns': perf_counter_ns()}


def _summary(rows):
    passed = sum(row.get('passed', False) for row in rows)
    return {'blocks': len(rows), 'passed': passed, 'ci95': wilson(passed, len(rows)),
            'setups_failed': sum('setup_error' in row for row in rows),
            'partial_publications': sum(row.get('partial_publications', 0) for row in rows),
            'typed_low_limit_count': sum(row.get('typed_low_limit_count', 0) for row in rows),
            'overlaps': sum(row.get('observed_overlap', False) for row in rows),
            'two_pids_refused': sum(bool(row.get('windows_refusals_by_pid')) and
                                   len(row['windows_refusals_by_pid']) == 2 and
                                   all(row['windows_refusals_by_pid'].values()) for row in rows),
            'same_pool_reductions': sum(row.get('same_pool_reduction', False) for row in rows),
            'next_exact_edits_succeeded': sum(row.get('next_exact_edit_succeeds', False) for row in rows),
            'application_unchanged': sum(row.get('application_unchanged', False) for row in rows),
            'outcomes': dict(Counter(item.get('class', 'success') for row in rows for item in row.get('results', [])))}


def measurement(options):
    from phase1.allocator_settings import profile_budget_preview
    from .verify_d7_gui import verify

    try:
        interface = {'passed': True, 'observation': verify(options.launcher, None)}
    except Exception as error:
        interface = {'passed': False, 'error_type': type(error).__name__, 'message': str(error)}
    small, large = PartJob(model.new_document(), include_brep=True), PartJob(fixtures.plate(150), include_brep=True)
    controls = []
    for arm in ('a', 'aa'):
        with pool(options.launcher, 2, 512) as p:
            first = p.submit(large, worker_slot=0, interactive=True)
            second = p.submit(large, worker_slot=1, interactive=True)
            values = [ticket.result(timeout=30) for ticket in (first, second)]
            controls.append({'arm': arm, 'peak_mib': p.peak_commit_bytes / MIB,
                             'geometry': [{key: value for key, value in d6._witness(row).items()}
                                          for row in ({**result, 'brep': sha256(result['brep']).hexdigest()}
                                                      for result in values)]})
    exact = controls[0]['geometry'][0]
    if any(witness != exact for arm in controls for witness in arm['geometry']):
        raise RuntimeError('D7 A/A exacte plaatcontrole wijkt af')
    trials = {}
    with pool(options.launcher, 1, 256) as recovery_pool:
        small_control = d6._offer(recovery_pool, small)
        if 'error' in small_control:
            raise RuntimeError(f'D7 recovery control failed: {small_control}')
        for scenario, cap in (('single_slot_too_low', 150), ('recoverable_reduction', 314), ('simultaneous_limit', 314)):
            rows = []
            for index in range(options.trials):
                row = _trial(options.launcher, scenario, cap, small, large, exact,
                             recovery_pool, d6._witness(small_control))
                rows.append({'block': index, **row})
                if (index + 1) % 10 == 0 or index + 1 == options.trials:
                    print(f'D7 {scenario} {index+1}/{options.trials}', flush=True)
            trials[scenario] = {'blocks': rows, 'all_blocks': _summary(rows)}
    return {'catalogue': retrospect(), 'profile_setting': {
                'interface': interface,
                'profiles': {profile: [profile_budget_preview(profile, limit) for limit in (32, 96, 32)]
                             for profile in ('zuinig', 'gebalanceerd', 'snel')}},
            'limit_controls_aa': controls, 'limit_trials': trials,
            'launcher_sha256': sha256(options.launcher.read_bytes()).hexdigest()}


def attach_canary(result, events, _limit):
    canary = Canary(events, json.loads(CRITERIA.read_bytes())['protocol'])
    for arm in result['limit_trials'].values():
        for row in arm['blocks']:
            row['canary'] = canary.classify(row['block_start_ns'], row['block_end_ns'])
        arm['without_late_blocks'] = _summary([row for row in arm['blocks'] if not row['canary']['flagged']])
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--launcher', type=Path)
    parser.add_argument('--catalogue-only', action='store_true')
    parser.add_argument('--trials', type=int, default=100)
    parser.add_argument('--output', type=Path, required=True)
    options = parser.parse_args()
    if not options.catalogue_only:
        if options.launcher is None or not options.launcher.is_file():
            parser.error('Geef het bestaande allocator-opstartprogramma op met --launcher')
        options.launcher = options.launcher.absolute()
    data = retrospect() if options.catalogue_only else measurement(options)
    with options.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(data, stream, indent=2, allow_nan=False)
        stream.write('\n')
