"""Exercise the commit admission and Windows limit fallback across fresh Opus pools."""

import argparse
from collections import Counter
from concurrent.futures import CancelledError, Future, wait
from contextlib import contextmanager
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
import json
from multiprocessing import get_context
import os
from pathlib import Path
from queue import Queue
from subprocess import run
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from phase1 import fixtures, model
from phase1.allocator_settings import AllocatorSelection, MIB, PROFILES, add_allocator_options, profile_budget
from phase1.commit_admission import forecast_bytes
from phase1.cpu_topology import cpu_location, cpu_pool_sets, physical_cpus
from phase1.output_port_canary_a10 import Canary
from phase1.planner import Planner, PlannerError, PlannerResourceError
from phase1.planner_worker import PartJob, _part_worker, _serve
from phase1.worker import Worker
from .qualify_d7 import wilson
from .verify_d7_gui import verify as verify_gui


ROOT = Path(__file__).resolve().parents[2]
CRITERIA = ROOT / 'audit/criteria/ronde-e9-f53.json'
FOLLOWUP_DETAIL = 'D8 doelbewuste fout van de vervolgaanvraag'
MODES = ('resource_reply', 'memory_exit', 'pipe_after_refusal')
SCENARIOS = ('single_slot_too_low', 'recoverable_reduction', 'simultaneous_limit')
FALLBACK_CAP_MIB = 384


@dataclass(frozen=True)
class ProbePart(PartJob):
    origin: int = 0
    disposition: str = 'resource_reply'
    fail_replay: bool = False


def _probe_worker(connection, threads, cpus, placement, records, before, after):
    slot = placement.index(cpu_location(cpus[0])[1])
    virtual = C.WinDLL('kernel32', use_last_error=True)
    alloc = virtual.VirtualAlloc
    alloc.argtypes = (W.LPVOID, C.c_size_t, W.DWORD, W.DWORD)
    alloc.restype = W.LPVOID
    free = virtual.VirtualFree
    free.argtypes = (W.LPVOID, C.c_size_t, W.DWORD)
    free.restype = W.BOOL

    def prepare(count):
        evaluate = _part_worker(count)

        def exact(payload, announce):
            if not isinstance(payload, ProbePart) or slot != payload.origin:
                if isinstance(payload, ProbePart) and payload.fail_replay:
                    announce()
                    raise ValueError(FOLLOWUP_DETAIL)
                return evaluate(payload, announce)
            started = announce()
            before.wait(timeout=10)
            entered = perf_counter_ns()
            address = alloc(None, (FALLBACK_CAP_MIB + 1) * MIB, 0x3000, 0x04)
            denial = 0 if address else C.get_last_error()
            ended = perf_counter_ns()
            with records.get_lock():
                records[slot * 6:slot * 6 + 6] = [os.getpid(), started, entered, ended, denial, bool(address)]
            if address:
                free(address, 0, 0x8000)
            after.wait(timeout=10)
            if address:
                raise RuntimeError('D8 control expected a Windows refusal')
            if payload.disposition == 'memory_exit':
                os._exit(8)
            if payload.disposition == 'pipe_after_refusal':
                os._exit(97)
            raise MemoryError(f'VirtualAlloc geweigerd ({denial})')

        return exact

    _serve(connection, threads, cpus, prepare)


@contextmanager
def _pool(launcher, slots, cap, target=None):
    groups = cpu_pool_sets(slots, 4, cpus=physical_cpus(slots * 4))
    cpus = tuple(cpu for group in groups for cpu in group)
    if len(cpus) != slots * 4 or cap % slots:
        raise ValueError('D8 requires two disjoint physical placements and an even cap')
    selection = AllocatorSelection('snel', 'snel', slots, 0, cap // slots, launcher, 'default')
    with patch('phase1.planner.select_allocator', return_value=selection):
        planner = Planner(slots=slots, threads_per_job=4, cpus=cpus, worker_target=target,
                          allocator_role='part', budget=None if target is None else False, job_timeout=20)
    with planner:
        yield planner


def _witness(result):
    return {'brep_sha256': sha256(result['brep']).hexdigest(), 'measure': result['measure'],
            'reference_ancestry': result['reference_ancestry']}


def _outcome(ticket, expected):
    try:
        result = ticket.result(timeout=30)
    except Exception as error:
        return {'success': False, 'typed': isinstance(error, PlannerResourceError), 'type': type(error).__name__,
                'message': str(error), 'attempts': list(getattr(error, 'attempts', ticket.failed_attempts)),
                'started': ticket.started.done() and not ticket.started.cancelled() and ticket.started.exception() is None}
    return {'success': True, 'exact': _witness(result) == expected, 'attempts': list(ticket.failed_attempts),
            'slot': result['worker_slot'], 'retries': result['resource_retries'],
            'admission': result['commit_admission'], 'started': True}


def _forced(launcher, name, index, small, expected):
    slots = 1 if name == 'single_slot_too_low' else 2
    offers = 2 if name == 'simultaneous_limit' else 1
    parents = cpu_pool_sets(slots, 4, cpus=physical_cpus(slots * 4))
    where = tuple(cpu_location(group[0])[1] for group in parents)
    context = get_context('spawn')
    records = context.Array('Q', slots * 6)
    target = partial(_probe_worker, placement=where, records=records,
                     before=context.Barrier(offers), after=context.Barrier(offers))
    beginning = perf_counter_ns()
    modes = [MODES[(index + n) % len(MODES)] for n in range(offers)]
    fail_replay = name == 'recoverable_reduction' and index % 4 == 0
    with _pool(launcher, slots, FALLBACK_CAP_MIB, target) as planner:
        # Audit-only fixture bypasses admission explicitly to test the OS fallback.
        planner._commit_admission = None
        guard = planner._commit_guard
        pids = [worker['pid'] for worker in planner.workers]
        original = {pid: guard.limit_event_count(pid) for pid in pids}
        requests = [ProbePart(small.document, include_brep=True, origin=slot,
                              disposition=modes[slot], fail_replay=fail_replay) for slot in range(offers)]
        tickets = [planner.submit(job, worker_slot=slot) for slot, job in enumerate(requests)]
        outcomes = [_outcome(ticket, expected) for ticket in tickets]
        during = {pid: guard.limit_event_count(pid, wait_ms=25) - original[pid] for pid in pids}
        columns = ('pid', 'announced_ns', 'entered_alloc_ns', 'ended_alloc_ns', 'windows_error', 'allocated')
        allocs = [dict(zip(columns, records[slot * 6:slot * 6 + 6], strict=True)) for slot in range(offers)]
        barrier = all(row['announced_ns'] for row in allocs) and max(row['announced_ns'] for row in allocs) <= min(
            row['entered_alloc_ns'] for row in allocs)
        exercised = bool(barrier and all(row['pid'] == pids[slot] and row['windows_error'] and not row['allocated']
                                        and during[row['pid']] > 0 for slot, row in enumerate(allocs)))
        untyped = [row for row in outcomes if not row['success'] and not row['typed']]
        terminal = [row for row in outcomes if row['success'] and row['exact'] or not row['success'] and row['typed']]
        replay_receipt = [event for row in outcomes for event in row['attempts'] if event.get('origin') == 'worker_retry']
        replay_captured = not fail_replay or any(event['worker_failure']['type'] == 'ValueError' and
                                                event['worker_failure']['message'] == FOLLOWUP_DETAIL
                                                for event in replay_receipt)
        try:
            next_small = _outcome(planner.submit(small), expected)
        except PlannerError as error:
            next_small = {'type': type(error).__name__, 'message': str(error),
                          'typed': isinstance(error, PlannerResourceError)}
        qualified_next = bool(next_small and (next_small.get('success') and next_small.get('exact')
                                              or next_small.get('typed') and next_small.get('message')))
        some_recovered = any(row.get('retries') == 1 for row in outcomes)
        passed = exercised and not untyped and len(terminal) == offers and replay_captured and qualified_next
        if name == 'recoverable_reduction' and not fail_replay:
            passed = passed and some_recovered
        if fail_replay:
            passed = passed and bool(replay_receipt) and not any(row['success'] for row in outcomes)
        return {'block_start_ns': beginning, 'block_end_ns': perf_counter_ns(), 'index': index, 'exercised': exercised,
                'passed': bool(passed), 'placement': where, 'worker_pids': pids, 'allocations': allocs,
                'both_barrier_participants': bool(barrier), 'os_refusal_delta': during, 'modes': modes,
                'untyped': len(untyped), 'replay_fail_requested': fail_replay, 'replay_captured': replay_captured,
                'application_pid': os.getpid(), 'peak_bytes': planner.peak_commit_bytes,
                'job_limit_bytes': guard.limit_bytes, 'outcomes': outcomes, 'next_request': next_small}


def _summarize(rows):
    qualified = [row for row in rows if row['exercised']]
    passed = sum(row['passed'] for row in qualified)
    return {'exercised': len(qualified), 'unexercised': len(rows) - len(qualified), 'passed': passed,
            'pass_ci95': wilson(passed, len(qualified)), 'untyped_errors': sum(row['untyped'] for row in qualified),
            'followup_injections': sum(row['replay_fail_requested'] for row in qualified),
            'followup_failures_with_type_message': sum(row['replay_fail_requested'] and row['replay_captured'] for row in qualified),
            'terminal_error_types': dict(Counter(outcome['type'] for row in qualified for outcome in row['outcomes']
                                                 if not outcome['success']))}


def _ordinary(launcher, samples, small, small_exact):
    plate = PartJob(fixtures.plate(150), include_brep=True)
    native = _part_worker(1)
    plate_exact = _witness(native(plate, perf_counter_ns))
    rows = []
    pending = max(2, samples // 2)
    with _pool(launcher, 2, 448) as planner:
        warm = [_outcome(planner.submit(small, worker_slot=slot), small_exact) for slot in (0, 1)]
        # Two simultaneous offers share the same production admission and OS cap.
        for index in range(pending):
            start = perf_counter_ns()
            pair = (plate, plate) if index % 2 == 0 else (small, plate)
            tickets = [planner.submit(job, worker_slot=slot) for slot, job in enumerate(pair)]
            wait(tickets, timeout=30)
            results = [_outcome(ticket, plate_exact if job is plate else small_exact)
                       for ticket, job in zip(tickets, pair, strict=True)]
            rows.append({'block_start_ns': start, 'block_end_ns': perf_counter_ns(), 'results': results,
                         'fixtures': ['plate150' if job is plate else 'small' for job in pair]})
        oversized = PartJob(fixtures.plate(2000), include_brep=True)
        predicted = _outcome(planner.submit(oversized), None)
        followup = _outcome(planner.submit(small), small_exact)
        windows = planner._commit_guard.limit_event_count(wait_ms=25)
        peak = planner.peak_commit_bytes
        cap = planner._commit_guard.limit_bytes
    outcomes = [out for row in rows for out in row['results']]
    admitted = [out['admission'] for out in outcomes if out['success']]
    normal_correct = all(out['success'] and out['exact'] for out in outcomes + warm)
    rejected_before_worker = (predicted.get('typed') and not predicted['started'] and
                              any(item['origin'] == 'admission' for item in predicted['attempts']))
    had_wait = sum(bool(offer and offer['wait_count']) for offer in admitted)
    passes = (normal_correct and rejected_before_worker and followup.get('exact') and windows == 0 and peak <= cap
              and all(offer and offer['projected_bytes'] <= cap for offer in admitted) and had_wait > 0)
    return {'windows_refusals': windows, 'total_offers': len(outcomes), 'offers_with_wait': had_wait,
            'correct_geometry_and_references': normal_correct, 'oversized_job': predicted,
            'following_small_job': followup, 'oversized_forecast_bytes': forecast_bytes(oversized),
            'rejected_before_worker': bool(rejected_before_worker), 'peak_bytes': peak, 'limit_bytes': cap,
            'all_within_estimate': all(offer and offer['projected_bytes'] <= cap for offer in admitted),
            'passed': bool(passes), 'blocks': rows}


def _c_controls(executable):
    rows = []
    for cap in (16, 32, 64):
        for request in (1, 2, 4, 8):
            for repeat in range(3):
                args = [str(executable), str(cap)]
                if request != 1:
                    args.append(str(request))
                raw = run(args, capture_output=True, check=True, text=True, timeout=10)
                row = json.loads(raw.stdout)
                row['last_requested_mib'] = request
                row['repeat'] = repeat
                row['os_peak_minus_limit_bytes'] = row['peak_after_failed_bytes'] - row['limit_bytes']
                row['refusal_peak_delta_bytes'] = row['peak_after_failed_bytes'] - row['peak_before_failed_bytes']
                rows.append(row)
    return {'program_sha256': sha256(executable.read_bytes()).hexdigest(), 'step_mib': 1, 'samples': rows,
            'all_have_limit_event': all(row['pid_limit_messages'] > 0 for row in rows),
            'private_unchanged': sum(row['private_before_failed_bytes'] == row['private_after_failed_bytes'] for row in rows),
            'peak_rose_on_refusal': sum(row['refusal_peak_delta_bytes'] > 0 for row in rows),
            'min_peak_minus_limit_bytes': min(row['os_peak_minus_limit_bytes'] for row in rows),
            'max_peak_minus_limit_bytes': max(row['os_peak_minus_limit_bytes'] for row in rows)}


def _publication_error_paths():
    detail = 'De commitgrens is te laag voor de verwachte bewerking'
    request_result, render_result = Future(), Future()
    app_worker = SimpleNamespace(_closed=False, _display_events=Queue(), _ticket=request_result,
                                 _request=SimpleNamespace(revision=17), _dispatch_request=lambda: None,
                                 _planner=SimpleNamespace(submit=lambda *_args, **_kwargs: render_result))
    request_result.set_exception(PlannerResourceError(detail))
    [part] = list(Worker.results(app_worker))
    Worker.render(app_worker, 17)
    render_result.set_exception(PlannerResourceError(detail))
    viewport = app_worker._display_events.get_nowait()
    passed = (part.resource_error and viewport.resource_error and part.error == viewport.error == detail
              and part.revision == viewport.revision == 17)
    return {'passed': bool(passed), 'part_error': part.error, 'part_error_typed': part.resource_error,
            'viewport_error': viewport.error, 'viewport_error_typed': viewport.resource_error, 'revision': viewport.revision}


def _save(path, value):
    temporary = path.with_suffix(path.suffix + '.tmp')
    with temporary.open('w', encoding='utf-8', newline='\n') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')
    temporary.replace(path)


def measurement(options):
    small = PartJob(model.new_document(), include_brep=True)
    exact = _witness(_part_worker(1)(small, perf_counter_ns))
    cli = argparse.ArgumentParser()
    add_allocator_options(cli)
    aliases = {'cli': cli.parse_args(['--allocator', 'gebalanceerd']).allocator}
    with patch.dict(os.environ, {'OPUS_ALLOCATOR_PROFILE': 'gebalanceerd'}):
        aliases['legacy_environment'] = profile_budget()[0]
    interface = {'profiles': PROFILES, 'legacy_aliases': aliases, 'error_paths': _publication_error_paths(),
                 'gui': verify_gui(options.launcher, None)}
    interface['passed'] = (PROFILES == ('zuinig', 'snel') and all(value == 'zuinig' for value in aliases.values())
                           and interface['error_paths']['passed'])
    trials = {}
    result = {'ordinary': _ordinary(options.launcher, options.trials, small, exact),
              'c_probe': _c_controls(options.c_probe), 'interface': interface, 'forced': trials,
              'launcher_sha256': sha256(options.launcher.read_bytes()).hexdigest()}
    target = options.trials
    for name in SCENARIOS:
        rows = []
        count = 0
        for index in range(target + max(target // 4, 2)):
            try:
                row = _forced(options.launcher, name, index, small, exact)
            except (PlannerError, OSError, TimeoutError, CancelledError) as error:
                end = perf_counter_ns()
                row = {'index': index, 'exercised': False, 'untyped': 0, 'passed': False, 'type': type(error).__name__,
                       'message': str(error), 'block_start_ns': end, 'block_end_ns': end}
            rows.append(row)
            count += row['exercised']
            if index == 0 or count == target or (index + 1) % 10 == 0:
                print(f'D8 {name}: {count}/{target} geoefend, {index + 1} pogingen', flush=True)
                if options.checkpoint:
                    trials[name] = {'blocks': rows, 'all_blocks': _summarize(rows)}
                    _save(options.checkpoint, result)
            if count == target:
                break
        trials[name] = {'blocks': rows, 'all_blocks': _summarize(rows)}
    result['passed'] = (result['c_probe']['all_have_limit_event'] and interface['passed'] and result['ordinary']['passed'] and
                        all(arm['all_blocks']['passed'] >= target and not arm['all_blocks']['untyped_errors']
                            for arm in trials.values()))
    return result


def attach_canary(result, events, _limit):
    schema = json.loads(CRITERIA.read_bytes())['protocol']
    canary = Canary(events, schema)
    for arm in result['forced'].values():
        for block in arm['blocks']:
            block['canary'] = canary.classify(block['block_start_ns'], block['block_end_ns'])
        arm['without_late_blocks'] = _summarize([row for row in arm['blocks'] if not row['canary']['flagged']])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--launcher', type=Path, required=True)
    parser.add_argument('--c-probe', type=Path, required=True)
    parser.add_argument('--checkpoint', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    criteria = json.loads(CRITERIA.read_bytes())['d8']
    parser.add_argument('--trials', type=int, default=criteria['exercised_trials_per_scenario'])
    options = parser.parse_args()
    options.launcher = options.launcher.absolute()
    options.c_probe = options.c_probe.absolute()
    if not options.launcher.is_file() or not options.c_probe.is_file():
        parser.error('Geef de bestaande allocator-launcher en C-proef op')
    if options.output.exists() or options.checkpoint and options.checkpoint.exists() or options.trials < 1:
        parser.error('Kies nieuwe bewijsbestanden en een positief aantal proeven')
    result = measurement(options)
    _save(options.output, result)


if __name__ == '__main__':
    main()
