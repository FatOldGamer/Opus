"""Qualify E10 on the merged editor, cancellation and admission paths."""

from argparse import ArgumentParser
from collections import Counter
from concurrent.futures import CancelledError, TimeoutError, wait
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
import json
from math import ceil
from multiprocessing import get_context
import os
from pathlib import Path
from random import Random
from threading import Event
from time import monotonic, perf_counter_ns, sleep
from unittest.mock import patch

from phase4.e9_bench import quantiles, startup_stages


ROOT = Path(__file__).resolve().parents[1]
MS = 1_000_000
MIB = 1024**2
FAMILIES = ('small', 'plate150', 'phase50_heaviest20')
CADENCES_MS = (100, 250, 500, 1000)
DEPTHS = (1, 2, 3, 4)


@dataclass
class Offer:
    fixture: str
    ingress_ns: int
    reserves: tuple
    ticket: object
    revoke: Event
    displaced_ns: int | None = None


def _wait_until(deadline_ns):
    while (remaining := deadline_ns - perf_counter_ns()) > 0:
        sleep(remaining / 1e9)


def _first_phase(ticket):
    return next(({'phase': phase, 'interruptible': flag, 'ns': stamp}
                 for phase, flag, stamp, finished in ticket.phase_marks if not finished), None)


def _outcome(ticket, timeout=60):
    from phase1.planner import PlannerCancelled, PlannerResourceError

    try:
        value = ticket.result(timeout=timeout)
    except (PlannerCancelled, CancelledError):
        return {'status': 'cancelled'}, None
    except Exception as error:
        category = ('resource_error' if isinstance(error, PlannerResourceError) else
                    'measurement_timeout' if isinstance(error, TimeoutError) else 'untyped_error')
        return {'status': category, 'type': type(error).__name__, 'message': str(error)}, None
    return {'status': value.get('status', 'ok'), 'slot': value.get('worker_slot'),
            'received_ns': value.get('received_ns'), 'commit_decision_ns': value.get('cancel_commit_decision_ns'),
            'resource_retries': value.get('resource_retries')}, value


def _cleanup(ticket):
    report = ticket.cancel_report or {}
    return report.get('worker_cleanup') or report.get('hard_stop') or {}


def _offered(planner, identifier, payload, previous=None, slot=0):
    ingress = perf_counter_ns()
    ready = tuple(planner.reserve_pids)
    if previous is not None:
        previous.displaced_ns = ingress
        previous.revoke.set()
    revoke = Event()
    ticket = planner.submit(payload, interactive=True, worker_slot=slot, cancel=revoke.is_set)
    return Offer(identifier, ingress, ready, ticket, revoke)


def _offer_receipt(item):
    outcome, value = _outcome(item.ticket)
    model_profile = [step for step in (value or {}).get('profile', ()) if step['name'] in ('parameters', 'sketch')]
    phase = _first_phase(item.ticket)
    elapsed = (phase['ns'] - item.ingress_ns) / MS if phase and phase['ns'] >= item.ingress_ns else None
    cleanup = _cleanup(item.ticket)
    candidates = cleanup.get('eligible_reserve_pids')
    reserve_eligible = bool(candidates) if candidates is not None else bool(cleanup.get('ready_reserves'))
    reserve = cleanup.get('selected_reserve_pid')
    used = reserve if reserve is not None and reserve == cleanup.get('new_pid') and cleanup.get('rebound_ns') else None
    late_commit = (item.displaced_ns is not None and outcome['commit_decision_ns'] > item.displaced_ns
                   if outcome.get('commit_decision_ns') is not None else False)
    return {'fixture': item.fixture, 'ingress_ns': item.ingress_ns, 'block_start_ns': item.ingress_ns,
            'block_end_ns': item.ingress_ns + 1 if elapsed is None else max(item.ingress_ns + 1, phase['ns']),
            'newer_edit_ns': item.displaced_ns, 'ready_reserve_pids_at_ingress': item.reserves,
            'worker_first_native_step': phase, 'ingress_to_first_native_step_ms': elapsed,
            'ready_at_hard_revoke': reserve_eligible if cleanup.get('hard') else None,
            'used_ready_reserve_pid': used, 'ready_hard_revoke_waited_cold': bool(cleanup.get('hard') and reserve_eligible and not used),
            'newer_edit_before_old_recorded_commit': late_commit, 'outcome': outcome,
            'cancel_report': deepcopy(item.ticket.cancel_report),
            'startup_timing': {'submitted_ns': item.ticket.submitted_ns,
                               'attempts': deepcopy(item.ticket.startup_attempts),
                               'model_profile': model_profile}}


def _reserve_ready(planner, depth, timeout=60):
    until = monotonic() + timeout
    while len(planner.reserve_pids) < depth and monotonic() < until:
        if not planner.healthy:
            break
        sleep(.025)
    return tuple(planner.reserve_pids)


def _row_summary(rows, min_n, rule):
    available = [row for row in rows if row['ready_reserve_pids_at_ingress']]
    excluded = [row for row in rows if not row['ready_reserve_pids_at_ingress']]

    def summary(group):
        values = [row['ingress_to_first_native_step_ms'] for row in group if row['ingress_to_first_native_step_ms'] is not None]
        result = quantiles(values)
        if len(values) < min_n:
            result.update(p95_ms=None, p99_ms=None)
        elif result['p95_ms'] is not None:
            rng = Random(rule['seed'])
            samples = sorted(sorted(rng.choices(values, k=len(values)))[ceil(.95 * len(values)) - 1]
                             for _ in range(rule['bootstrap_repetitions']))
            result['p95_ci95_ms'] = [samples[len(samples) // 40], samples[-len(samples) // 40 - 1]]
        return {'offered': len(group), 'no_observed_native_step': len(group) - len(values), **result}

    warm = summary(available)
    qualified = (warm['p95_ms'] is not None and warm['p95_ms'] <= rule['warm_p95_ms']
                 and warm['max_ms'] <= rule['warm_max_ms'] and not warm['no_observed_native_step'])
    return {'all': summary(rows), 'reserve_ready_at_ingress': warm,
            'without_reserve_at_ingress': summary(excluded),
            'without_reserve_fraction': len(excluded) / len(rows) if rows else None,
            'max_without_reserve_included_in_same_row': True,
            'outcomes': Counter(row['outcome']['status'] for row in rows),
            'hard_revoke_ready_but_waited_cold': sum(row['ready_hard_revoke_waited_cold'] for row in rows),
            'old_commit_after_newer_ingress': sum(row['newer_edit_before_old_recorded_commit'] for row in rows),
            'warm_gate': 'gehaald' if qualified else ('niet vast te stellen' if warm['p95_ms'] is None else 'niet gehaald')}


def _cell(planner, schedule, cadence_ms):
    # Start with a real predecessor at the same cadence. The first sampled edit is
    # also a replacement, and subsequent inputs arrive without waiting on exact work.
    predecessor = _offered(planner, 'predecessor', schedule[-1][1])
    previous = predecessor
    offers = []
    for label, payload in schedule:
        _wait_until(previous.ingress_ns + cadence_ms * MS)
        current = _offered(planner, label, payload, previous)
        offers.append((current, (current.ingress_ns - previous.ingress_ns) / MS))
        previous = current
    wait([predecessor.ticket, *(offer.ticket for offer, _ in offers)], timeout=65)
    rows = [{**_offer_receipt(offer), 'previous_edit_interval_ms': interval} for offer, interval in offers]
    return rows, _offer_receipt(predecessor)


def _matrix(settings, cpus, nist, minimum, smoke):
    from phase1.cpu_topology import cache_topology, cpu_pool_sets
    from phase1.planner import Planner
    from phase1.worker_jobs import WorkerStopControl
    from phase4.e8_bench import _offer, variants

    small = [(f'small-{i}', part) for i, part in enumerate(variants(False))]
    plate = [(f'plate150-{i}', part) for i, part in enumerate(variants(True))]
    families = {'small': small, 'plate150': plate, 'phase50_heaviest20': [(row['id'], payload) for payload, row in nist]}
    topology = cache_topology()
    sizes = tuple(map(len, topology.groups))
    threads = min(sizes, default=1)
    slots = sum(size // threads for size in sizes) or 1
    groups = cpu_pool_sets(slots, threads, cpus=cpus, topology=topology)
    ordered_cpus = tuple(cpu for group in groups for cpu in group)
    all_cells, starts, pools = [], [], []
    random = Random(settings['seed'])
    depths = settings['reserve_depths'] if not smoke else (settings['reserve_depths'][0], settings['reserve_depths'][-1])
    cadences = settings['cadences_ms'] if not smoke else (settings['cadences_ms'][0],)
    for depth in depths:
        with Planner(slots=slots, threads_per_job=threads, cpus=ordered_cpus, reserve_depth=depth) as planner:
            initial = _reserve_ready(planner, depth)
            windows_guard = planner._commit_guard
            ordinary_limit_before = windows_guard.limit_event_count() if windows_guard is not None else None
            interchange = []
            for slot in reversed(range(slots)):
                ready_pids = _reserve_ready(planner, depth)
                evidence = _offer(planner, WorkerStopControl(), 'positive_control', worker_slot=slot)
                handover = (evidence.get('trace') or {}).get('worker_cleanup', {})
                following, restored = _outcome(planner.submit(small[0][1], interactive=True, worker_slot=slot,
                                                               cancel=lambda: False))
                selected = handover.get('selected_reserve_pid')
                interchange.append({'slot': slot, 'ready_pids_before_hard_control': ready_pids,
                                    'selected_ready_pid': selected, 'following_real_job': following,
                                    'following_worker_pid': restored.get('worker_pid') if restored is not None else None,
                                    'selected_from_shared_ready_pool': (selected in ready_pids and restored is not None
                                                                       and restored.get('worker_pid') == selected),
                                    'hard_cancellation': evidence})
            for cadence in cadences:
                for family in FAMILIES:
                    available = families[family]
                    schedule = [available[index % len(available)]
                                for index in range(2 if smoke else max(settings['offers_per_cell'], len(available)))]
                    random.shuffle(schedule)
                    rows, predecessor = _cell(planner, schedule, cadence)
                    cell = {'family': family, 'reserve_depth': depth, 'cadence_ms': cadence, 'rows': rows,
                            'predecessor': predecessor, 'summary': _row_summary(rows, minimum, settings)}
                    all_cells.append(cell)
                    print(f'E10 {family} {cadence} ms, reserve {depth}: '
                          f"{cell['summary']['reserve_ready_at_ingress']['n']}/{len(rows)} warm gestart", flush=True)
            pools.append({'reserve_depth': depth, 'configured_active_slots': slots, 'threads_per_slot': threads,
                          'initial_reserve_pids': initial,
                          'shared_reserve_interchange_controls': interchange,
                          'end_reserve_pids': tuple(planner.reserve_pids), 'windows_refusals': None if windows_guard is None else
                          windows_guard.limit_event_count() - ordinary_limit_before})
            starts.extend(planner.reserve_startups)
    return {'cells': all_cells, 'pools': pools, 'startup_marks': starts, 'reserve_startup': startup_stages(starts)}


def _witness(result):
    return {'brep_sha256': sha256(result['brep']).hexdigest(), 'measure': result['measure'],
            'reference_ancestry': sha256(json.dumps(result['reference_ancestry'], sort_keys=True,
                                                    allow_nan=False).encode()).hexdigest()}


def _qualify_ordinary(smoke, parity_cases):
    from phase1 import model
    from phase1.planner_worker import PartJob, _part_worker
    from phase1.worker import DisplayResult, Worker
    from phase4.e8_bench import _active_phase, variants

    small, heavy = variants(False)[0].document, variants(True)[0].document
    configured_environment = {name: os.environ[name] for name in (
        'OPUS_ALLOCATOR_PROFILE', 'OPUS_ALLOCATOR_EXTRA_MIB', 'OPUS_ALLOCATOR_BASE_MIB',
        'OPUS_ALLOCATOR_PROFILE_LAUNCHER', 'OPUS_ALLOCATOR_CATALOG',
    ) if name in os.environ}
    begin = perf_counter_ns()
    worker = Worker()
    try:
        until = monotonic() + 60
        while worker._planner is None and worker.healthy and monotonic() < until:
            sleep(.010)
        if worker._planner is None:
            raise RuntimeError('Het gewone Worker()-pad opende geen planner')
        planner = worker._planner
        guard = planner._commit_guard
        before = None if guard is None else guard.limit_event_count()
        worker.submit(model.Request(1, heavy, 'open', 0))
        old = worker._ticket
        until = monotonic() + 30
        while old is not None and not old.done() and monotonic() < until:
            if _active_phase(old) == 'cut':
                break
            sleep(.0005)
        superseded_during_cut = old is not None and not old.done() and _active_phase(old) == 'cut'
        next_offer_ns = perf_counter_ns()
        worker.submit(model.Request(2, small, 'open', 0))
        next_ticket = worker._ticket
        editor, display = [], []
        until = monotonic() + 55
        while not display and monotonic() < until:
            for message in worker.results():
                if isinstance(message, DisplayResult):
                    display.append({'revision': message.revision, 'error': message.error,
                                    'has_mesh': message.mesh is not None})
                else:
                    editor.append({'revision': message.revision, 'error': message.error,
                                   'resource_error': message.resource_error, 'measure': message.measure})
                    if message.revision == 2 and not message.error:
                        worker.render(message.revision)
            sleep(.002)
        # Direct same-thread OCCT recomputation is independent of reserve handover,
        # IPC and planner publication. Byte-level and named-reference parity are separate witnesses.
        direct = _part_worker(planner._threads_per_job)
        parity = []
        for index in range(2 if smoke else parity_cases):
            source = heavy if index % 2 else small
            width = (1200 if index % 2 else 120) + index // 2
            doc = model.update_parameter(source, 'breedte', f'{width} mm')
            job = PartJob(doc, include_brep=True)
            reference = _witness(direct(job, perf_counter_ns))
            offered_ns = perf_counter_ns()
            outcome, value = _outcome(worker.submit_batch(job))
            actual = _witness(value) if value is not None else None
            parity.append({'index': index, 'family': 'plate150' if index % 2 else 'small', 'width_mm': width,
                           'expected': reference, 'actual': actual, 'exact': reference == actual, 'outcome': outcome,
                           'block_start_ns': offered_ns, 'block_end_ns': perf_counter_ns()})
        scene = (len(editor) == 1 and editor[0]['revision'] == 2 and not editor[0]['error'] and len(display) == 1
                 and display[0] == {'revision': 2, 'error': '', 'has_mesh': True})
        return {'normal_no_env_changes': not configured_environment, 'allocator_env_overrides': configured_environment,
                'normal_worker_start': True, 'part_parity': parity,
                'equal': sum(row['exact'] for row in parity), 'published_editor': editor, 'published_viewport': display,
                'stale_publications': sum(entry['revision'] != 2 for entry in [*editor, *display]),
                'editor_cut_superseded': bool(superseded_during_cut), 'editor_path_passed': bool(scene),
                'first_replacement_step': _first_phase(next_ticket) if next_ticket is not None else None,
                'replacement_ingress_ns': next_offer_ns, 'old_generation_cleanup': _cleanup(old) if old is not None else None,
                'windows_refusals': None if guard is None else guard.limit_event_count() - before,
                'untyped': sum(row['outcome']['status'] == 'untyped_error' for row in parity)
                + sum(bool(entry['error']) and not entry['resource_error'] for entry in editor),
                'commit_limit_bytes': None if guard is None else guard.limit_bytes,
                'starting_worker_count': len(planner.workers), 'allocator': planner.allocator.profile,
                'reserve_pids': planner.reserve_pids, 'block_start_ns': begin, 'block_end_ns': perf_counter_ns()}
    finally:
        worker.close()


def _virtual_alloc_failure(control, guard_name):
    import ctypes as ctypes
    from ctypes import wintypes
    import os

    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenJobObjectW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    api.OpenJobObjectW.restype = wintypes.HANDLE
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.IsProcessInJob.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
    api.IsProcessInJob.restype = wintypes.BOOL
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.VirtualAlloc.argtypes = (wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD)
    api.VirtualAlloc.restype = wintypes.LPVOID
    api.VirtualFree.argtypes = (wintypes.LPVOID, ctypes.c_size_t, wintypes.DWORD)
    api.VirtualFree.restype = wintypes.BOOL
    with guard_name.get_lock():
        name = guard_name.get_obj().value
    handle = api.OpenJobObjectW(0x0004, False, name)
    if not handle:
        raise RuntimeError('De positieve controle kon het echte Job Object niet openen')
    try:
        member = wintypes.BOOL()
        if not api.IsProcessInJob(api.GetCurrentProcess(), handle, ctypes.byref(member)) or not member.value:
            raise RuntimeError('De positieve controle is nooit lid van de opgegeven commitgrens geweest')
    finally:
        api.CloseHandle(handle)

    request = control[1] + 4096
    entered = perf_counter_ns()
    address = api.VirtualAlloc(None, request, 0x3000, 0x04)
    code = 0 if address else ctypes.get_last_error()
    returned = perf_counter_ns()
    if address:
        api.VirtualFree(address, 0, 0x8000)
    with control.get_lock():
        control[2:8] = [os.getpid(), entered, returned, code, bool(address), request]
    if address:
        raise RuntimeError('De positieve controle had een Windows-commitweigering moeten krijgen')
    raise MemoryError(f'E10: VirtualAlloc door Windows geweigerd vóór publicatie ({code})')


def _fault_worker(connection, threads, cpus, *, control, guard_name):
    from phase1 import native_cancel
    from phase1.planner_worker import serve_part

    original = native_cancel.WorkerEvent.phase

    @contextmanager
    def observed(scope, label, interruptible):
        with original(scope, label, interruptible):
            yield
            if label == 'brep_transfer':
                with control.get_lock():
                    take = bool(control[0])
                    if take:
                        control[0] = 0
                if take:
                    # The complete real native 150-hole edit and B-rep copy occurred.
                    # Fail before the phase leaves and any prepared result can be sent.
                    _virtual_alloc_failure(control, guard_name)

    with patch.object(native_cancel.WorkerEvent, 'phase', observed):
        serve_part(connection, threads, cpus)


def _forced_limit(cpus):
    from phase1.planner import Planner
    from phase4.e8_bench import variants

    context = get_context('spawn')
    control = context.Array('Q', 8)
    guard_name = context.Array('u', 128)
    target = partial(_fault_worker, control=control, guard_name=guard_name)
    document = variants(True)[0]
    started = perf_counter_ns()
    result = {'exercise': False, 'type': 'not_exercised'}
    # Isolated fault injection on the real worker path. The ordinary test above
    # uses Worker() without replacing planner targets or resource checks.
    try:
        with Planner(slots=1, threads_per_job=1, cpus=cpus[:1], reserve_depth=1,
                     worker_target=target, allocator_role='part') as planner:
            guard = planner._commit_guard
            if guard is None:
                return {**result, 'reason': 'De geïntegreerde planner heeft geen actieve gewone commitgrens',
                        'block_start_ns': started, 'block_end_ns': perf_counter_ns()}
            clean_before = planner.submit(document, cancel=lambda: False).result(timeout=60)
            before = guard.limit_event_count()
            with guard_name.get_lock():
                guard_name.get_obj().value = guard.name
            control[1] = guard.limit_bytes
            control[0] = 1
            bad = planner.submit(document, cancel=lambda: False)
            rejected, rejected_value = _outcome(bad)
            os_refusals = guard.limit_event_count(wait_ms=100) - before
            proof = dict(zip(('worker_pid', 'entered_ns', 'returned_ns', 'windows_error', 'allocated', 'requested_bytes'),
                             list(control)[2:], strict=True))
            result = {'exercise': bool(proof['windows_error'] and not proof['allocated'] and os_refusals),
                      'actual_windows_proof': proof, 'windows_refusals': os_refusals, 'terminal': rejected,
                      'preserved_error_events': list(getattr(bad, 'failed_attempts', ())),
                      'faulting_accepted_a_result': rejected_value is not None and rejected.get('resource_retries') != 1,
                      'phase_marks': list(bad.phase_marks), 'commit_limit_bytes': guard.limit_bytes}
            good = planner.submit(document, cancel=lambda: False)
            recovery, fresh = _outcome(good)
            result['following_exact'] = fresh is not None and _witness(fresh) == _witness(clean_before)
            result['following'] = recovery
            result['same_pool_object'] = True
            result['passed'] = bool(result['exercise'] and rejected['status'] in {'resource_error', 'ok'}
                                    and not result['faulting_accepted_a_result'] and result['following_exact'])
    except Exception as error:
        result.update(passed=False, error_type=type(error).__name__, message=str(error))
    result.update(block_start_ns=started, block_end_ns=perf_counter_ns())
    return result


def _available_cpus():
    from phase1.cpu_topology import physical_cpus

    return tuple(cpu for cpu in physical_cpus() if cpu.group != 0 or cpu.logical_index != 15)


def _find_previous_e9():
    for path in (ROOT / 'audit/results/e9.json', ROOT / '.cache/round-e9.json'):
        if path.is_file():
            return path
    raise FileNotFoundError('De officiële eerdere E9-meetbon met de 20 STEP-hashes is vereist')


def with_host_canary(report, wakes, threshold):
    from phase1.output_port_canary_a10 import Canary

    protocol = report['registered_protocol']
    if threshold != protocol['canary_late_above_ns']:
        raise ValueError('Ontvangstcriterium en canarydrempel verschillen')
    detector = Canary(wakes, protocol)
    for cell in report['matrix']['cells']:
        for row in cell['rows']:
            row['canary'] = detector.classify(row['block_start_ns'], row['block_end_ns'])
        clean = [row for row in cell['rows'] if not row['canary']['flagged']]
        cell['without_flagged'] = _row_summary(clean, protocol['min_offers_for_p95'], report['registered_rule'])
    return report


def main():
    from phase1 import native_cancel
    from phase4.e8_bench import c4_parity, nist_selection

    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--protocol', type=Path, required=True)
    parser.add_argument('--nist', type=Path, default=ROOT / '.cache/phase50-nist')
    parser.add_argument('--previous-e9', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument('--smoke', action='store_true')
    scope.add_argument('--ordinary-only', action='store_true',
                       help='Qualify ordinary startup for D9 without the separate latency matrix')
    args = parser.parse_args()
    specification = json.loads(args.protocol.read_bytes())
    protocol, rule = specification['protocol'], specification['e10']
    minimum, heavy_models = protocol['min_offers_for_p95'], rule.get('heavy_models', 20)
    settings = {'seed': protocol['seed'], 'bootstrap_repetitions': protocol['bootstrap_repetitions'],
                'offers_per_cell': rule.get('offers_per_cell', minimum),
                'cadences_ms': tuple(rule.get('cadences_ms', CADENCES_MS)),
                'reserve_depths': tuple(rule.get('reserve_depths', DEPTHS)),
                'warm_p95_ms': rule.get('warm_p95_ms', 50), 'warm_max_ms': rule.get('warm_max_ms', 100)}
    parity_count = rule.get('parity_cases', rule.get('stock_parity_cases', 48))
    if args.output.exists():
        raise FileExistsError(args.output)
    cpus = _available_cpus()
    if not cpus:
        raise RuntimeError('Geen beschikbare fysieke core voor de normale planner')
    bridge = native_cancel.load_bridge()
    if bridge is None:
        raise RuntimeError('De gewone OCCT-annuleringshelper ontbreekt bij de gebruikte Python')
    candidates = nist_selection(args.nist.resolve(), heavy_models)
    old_path = args.previous_e9 or _find_previous_e9()
    old = json.loads(old_path.read_bytes())
    signed = {row['id']: row['sha256'] for row in old['same_nist_inputs']}
    if {row['id']: row['sha256'] for _, row in candidates} != signed:
        raise RuntimeError('De oorspronkelijke twintig E9-NIST-hashes zijn niet exact behouden')
    if args.smoke:
        candidates = [item for item in candidates if item[1]['id'] in {'nist-01', 'nist-14'}]
    print('E10 gewone editorroute en geometrie-/referentiepariteit', flush=True)
    ordinary = _qualify_ordinary(args.smoke, parity_count)
    classic_c4 = c4_parity(bridge, parity_count)
    print('E10 echte gecontroleerde Windows-commitweigering', flush=True)
    forced = _forced_limit(cpus)
    if args.ordinary_only:
        matrix = {'cells': [], 'pools': [], 'startup_marks': []}
    else:
        print('E10 ingangs-naar-native matrix', flush=True)
        matrix = _matrix(settings, cpus, candidates, minimum, args.smoke)
    ready_wait = sum(cell['summary']['hard_revoke_ready_but_waited_cold']
                     + cell['predecessor']['ready_hard_revoke_waited_cold'] for cell in matrix['cells'])
    late_commit = sum(cell['summary']['old_commit_after_newer_ingress']
                      + cell['predecessor']['newer_edit_before_old_recorded_commit'] for cell in matrix['cells'])
    qualified = {'ordinary_48_exact_brep_and_references': ordinary['equal'] == parity_count,
                 'ordinary_route_qualified': (all((ordinary['normal_no_env_changes'], ordinary['normal_worker_start'],
                                                  ordinary['editor_path_passed'], ordinary['editor_cut_superseded']))
                                              and ordinary['equal'] == parity_count and ordinary['stale_publications'] == 0
                                              and ordinary['untyped'] == 0 and ordinary['windows_refusals'] == 0),
                 'legacy_48_c4_validation_parity': classic_c4['passed'], 'no_stale_or_partial_publications':
                 ordinary['editor_path_passed'] and ordinary['editor_cut_superseded']
                 and not ordinary['stale_publications'] and not late_commit,
                 'zero_untypeable_ordinary_errors': ordinary['untyped'] == 0 and not any(
                     cell['summary']['outcomes'].get('untyped_error') for cell in matrix['cells']),
                 'zero_windows_refusals_on_ordinary_route': ordinary['windows_refusals'] == 0
                 and all(pool['windows_refusals'] == 0 for pool in matrix['pools']),
                 'real_forced_refusal_passed': bool(forced.get('passed')),
                 'no_ready_reserve_bypassed': ready_wait == 0,
                 'shared_reserve_controls': all(control['selected_from_shared_ready_pool'] and
                                                control['hard_cancellation'].get('route') == 'hard'
                                                for pool in matrix['pools'] for control in pool['shared_reserve_interchange_controls']),
                 'all_48_warm_cells': len(matrix['cells']) == 48 and all(cell['summary']['warm_gate'] == 'gehaald'
                                                                           for cell in matrix['cells'])}
    not_run = ['C7 reserve occupancy and batch A/A', 'OCP import decomposition']
    if args.ordinary_only:
        not_run.append('48-cell E10 latency matrix and reserve interchange controls')
        for key in ('no_ready_reserve_bypassed', 'shared_reserve_controls', 'all_48_warm_cells'):
            qualified[key] = None
    result = {'registered_protocol': protocol, 'registered_rule': {**rule, **settings}, 'smoke': args.smoke,
              'measurement_scope': 'ordinary-route' if args.ordinary_only else 'full-matrix',
              'native_cancel_binary_sha256': sha256(native_cancel.bridge_path().read_bytes()).hexdigest(),
              'same_nist_inputs': [details for _, details in candidates], 'previous_e9_path': str(old_path),
              'previous_e9_sha256': sha256(old_path.read_bytes()).hexdigest(), 'editor_and_parity': ordinary,
              'legacy_validation_parity': classic_c4, 'forced_refusal': forced, 'matrix': matrix,
              'ready_but_waited': ready_wait, 'older_commit_observed_after_new_ingress': late_commit,
              'acceptance': qualified, 'not_run_by_this_harness': not_run}
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with args.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(qualified), flush=True)


if __name__ == '__main__':
    main()
