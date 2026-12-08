"""Verify exact Planner cancellation, native termination, and fresh commit drift."""

from argparse import ArgumentParser
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from gzip import open as gzip_open
from hashlib import sha256
from io import BytesIO
import json
from math import ceil
from pathlib import Path
from random import Random
from statistics import median
from struct import iter_unpack
from subprocess import check_output
import sys
from threading import Event
from time import perf_counter_ns, sleep
from zipfile import ZipFile

from OCP.BRep import BRep_Builder
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepTools import BRepTools
from OCP.TopoDS import TopoDS_Shape

from phase0.rust_e6.verify import fits
from phase1 import fixtures, model, native_cancel
from phase1.cpu_topology import physical_cpus
from phase1.planner import Planner, PlannerCancelled, PlannerError
from phase1.planner_worker import PartJob
from phase1.worker_jobs import StepFeatureJob, WorkerMemory, WorkerStopControl
from phase2.metrics import ProcessMemory


ROOT = Path(__file__).resolve().parents[1]
CRITERIA = ROOT / 'audit/criteria/ronde-a10-e8.json'
ARCHIVE = ROOT / 'audit/results'
MIB = 1024**2
MS = 1_000_000
PART_PHASES = ('extrusion', 'hole_copy', 'cut', 'hole_validation', 'cut_history',
               'fillet', 'fillet_validation', 'result_validation', 'brep_transfer')


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def distribution(values, minimum):
    values = sorted(values)
    if not values:
        return {'n': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None}
    return {'n': len(values), 'p50_ms': median(values),
            'p95_ms': values[ceil(.95 * len(values)) - 1] if len(values) >= minimum else None,
            'max_ms': values[-1]}


def _decode_brep(payload):
    shape = TopoDS_Shape()
    BRepTools.Read_s(shape, BytesIO(payload), BRep_Builder())
    require(not shape.IsNull(), 'Null decoded independent C4 body')
    return shape


def c4_parity(bridge, count):
    manifest = json.loads((ROOT / 'phase0/native-c4-results.json').read_bytes())['validation']['corpus']
    outcomes = []
    with ZipFile(ARCHIVE / 'e7-native-traces.zip') as archive:
        for saved in manifest:
            path = f"{saved['fixture']}-{saved['slot']}"
            if saved['damage']:
                path += '-' + saved['damage']
            payload = archive.read(f'c4-corpus/{path}.brep')
            require(sha256(payload).hexdigest() == saved['sha256'], f'C4 receipt changed for {path}')
            start = perf_counter_ns()
            stock = BRepCheck_Analyzer(_decode_brep(payload)).IsValid()
            derived = bridge.plain_validate(_decode_brep(payload))
            outcomes.append({'case': path, 'sha256': saved['sha256'], 'stock': stock, 'derived': derived,
                             'prior_stock': saved['accepted']['full'],
                             'block_start_ns': start, 'block_end_ns': perf_counter_ns()})
    differences = [row['case'] for row in outcomes if not row['stock'] == row['derived'] == row['prior_stock']]
    return {'cases': outcomes, 'mismatches': differences, 'passed': len(outcomes) == count and not differences}


def archived_fillet():
    with ZipFile(ARCHIVE / 'e7-native-traces.zip') as evidence, evidence.open('memory/trace.ndjson') as source:
        cases = (json.loads(row) for row in source if b'"kind":"job"' in row)
        record = max((row for row in cases if row['status'] == 'cancelled'),
                     key=lambda row: row['received_ns'] - row['state'][2])
    state = record['state']
    request = state[2]
    require(state[3] == 7, 'The worst recorded E7 latency was not in the fillet')
    phase_end = state[25]
    received = record['received_ns']
    with gzip_open(ARCHIVE / 'round-e7.canary.bin.gz', 'rb') as stream:
        late = [(expected, actual) for expected, actual in iter_unpack('<QQ', stream.read())
                if actual - expected > 3 * MS and expected <= received and actual >= request]
    return {'historical': True, 'job_id': record['id'], 'phase': 'fillet',
            'request_to_receive_ms': (received - request) / MS,
            'request_until_uninterruptible_occt_return_ms': (phase_end - request) / MS,
            'native_return_until_worker_result_ms': (record['returned_ns'] - phase_end) / MS,
            'worker_result_to_owner_receive_ms': (received - record['returned_ns']) / MS,
            'overlapping_late_canary_wakes': late, 'host_causal_attribution_possible': False}


def nist_selection(root, count):
    archive = json.loads((ARCHIVE / 'phase50.json').read_bytes())
    entries = {}
    for model_row in archive['models']:
        steps = [step for step in model_row['records'] if step.get('operation') and (step.get('ms') or 0) > 0]
        if not steps or not any(row.get('import_status') == 'success' for row in model_row['records']):
            continue
        total = sum(step['ms'] for step in steps)
        digest = model_row['sha256']
        if digest in entries and entries[digest][0] >= total:
            continue
        entries[digest] = (total, model_row, max(steps, key=lambda row: row['ms']))
    rows = sorted(entries.values(), key=lambda row: (-row[0], row[1]['path']))[:count]
    require(len(rows) == count, 'The actual F5.0 receipt has too few distinct imported solids')
    selected = []
    for rank, (total, entry, step) in enumerate(rows, 1):
        body = (root / entry['path']).resolve()
        require(body.is_relative_to(root) and body.is_file(), f"Missing NIST source {entry['path']}")
        require(sha256(body.read_bytes()).hexdigest() == entry['sha256'], f"Changed NIST source {entry['path']}")
        payload = StepFeatureJob(str(body), entry['sha256'], step['operation'], step['group'])
        selected.append((payload, {'id': f'nist-{rank:02}', 'file': entry['path'], 'sha256': entry['sha256'],
                                    'operation': step['operation'], 'group': step['group'],
                                    'f50_summed_measured_build_ms': total, 'f50_longest_group_ms': step['ms'],
                                    'f50_worker_failure_censored': entry['worker_failure']}))
    return selected


def variants(heavy):
    base = fixtures.plate(150) if heavy else model.new_document()
    if heavy:
        base = replace(base, features=(*base.features, model.Feature('Afronding', 'fillet', (('radius', '2 mm'),), 'rear_top')))
    return tuple(PartJob(model.update_parameter(base, 'breedte', f'{width} mm'), include_brep=True)
                 for width in ((1200, 1201, 1202, 1203) if heavy else (120, 122, 124, 126)))


def native_steps(marks):
    pending = {}
    result = []
    for name, interruptible, stamp, finished in marks:
        if finished and name in pending:
            start = pending.pop(name)
            result.append({'phase': name, 'interruptible': interruptible, 'ms': (stamp - start) / MS})
        elif not finished:
            pending[name] = stamp
    return result


def baseline(planner, payload, description, *, worker_slot=None):
    started = perf_counter_ns()
    ticket = planner.submit(payload, cancel=lambda: False, worker_slot=worker_slot)
    try:
        value = ticket.result(timeout=90)
        status = value.get('status', 'ok')
    except PlannerError as error:
        status = f'{type(error).__name__}: {error}'
    steps = native_steps(ticket.phase_marks)
    longest = max((step for step in steps if not step['interruptible']), key=lambda step: step['ms'], default=None)
    return {**description, 'result_status': status, 'steps': steps, 'longest_uninterruptible': longest,
            'block_start_ns': started, 'block_end_ns': perf_counter_ns()}


def qualified_part_parity(planner, payload):
    stock = planner.submit(payload).result(timeout=90)
    planned = planner.submit(payload, cancel=lambda: False).result(timeout=90)
    digest = sha256(stock['brep']).hexdigest()
    require(stock['measure'] == planned['measure'] and stock['reference_ancestry'] == planned['reference_ancestry']
            and stock['brep'] == planned['brep'], 'The native validation route changed exact geometry or reference history')
    return {'brep_sha256': digest, 'measured_geometry_equal': True, 'reference_ancestry_equal': True}


def _active_phase(ticket):
    if ticket.phase_marks:
        name, _, _, finished = ticket.phase_marks[-1]
        if not finished:
            return name


def _offer(planner, payload, target, *, worker_slot=None):
    stop = Event()
    started = perf_counter_ns()
    ticket = planner.submit(payload, interactive=True, cancel=stop.is_set, worker_slot=worker_slot)
    offered = None
    while not ticket.done():
        if _active_phase(ticket) == target:
            offered = perf_counter_ns()
            stop.set()
            break
        if perf_counter_ns() - started > 60_000 * MS:
            break
        sleep(.0005)
    status = 'completed'
    try:
        value = ticket.result(timeout=45)
    except PlannerCancelled:
        value = None
        status = 'cancelled'
    except PlannerError as error:
        value = None
        status = f'{type(error).__name__}: {error}'
    trace = ticket.cancel_report
    ended = perf_counter_ns()
    if trace is not None and offered is not None:
        ack = trace['received_ns']
        cleanup = trace['worker_cleanup']
        phase = trace['requested_phase']
        route = 'hard' if cleanup.get('hard') else 'soft'
        return {'intended': target, 'observed_phase': phase[0] if phase else 'between_native_steps',
                'status': status, 'offered': True, 'delivered': True,
                'from_owner_request_ms': (ack - offered) / MS,
                'from_token_signal_ms': (ack - trace['requested_ns']) / MS,
                'published_after_observed_revocation': value is not None,
                'route': route, 'trace': trace, 'block_start_ns': started, 'block_end_ns': ended}
    committed = value.get('cancel_commit_decision_ns') if value is not None else None
    stale = bool(offered is not None and committed is not None and offered < committed)
    return {'intended': target, 'status': status, 'offered': offered is not None,
            'delivered': False, 'published_after_observed_revocation': stale,
            'reference_committed_before_offered_revocation': bool(offered and committed and committed < offered),
            'steps_at_return': native_steps(ticket.phase_marks),
            'block_start_ns': started, 'block_end_ns': ended}


def cancellation_summary(rows, minimum):
    received = [row for row in rows if row['delivered']]
    groups = defaultdict(list)
    for row in received:
        groups[row['observed_phase']].append(row['from_owner_request_ms'])
    recovery = [row['trace']['worker_cleanup'] for row in received if row['route'] == 'hard']
    return {
        'planned': len(rows), 'requested': sum(row['offered'] for row in rows), 'delivered': len(received),
        'invalid_publications': sum(row['published_after_observed_revocation'] for row in rows),
        'unmatched': Counter(row['status'] for row in rows if not row['delivered']),
        'all_phases': distribution([row['from_owner_request_ms'] for row in received], minimum),
        'per_phase': {phase: distribution(groups[phase], minimum)
                      for phase in sorted(groups.keys() | {row['intended'] for row in rows})},
        'hard_recoveries': len(recovery), 'warm_promotions': sum(row['warm'] for row in recovery),
        'native_job_exits': sum(row['terminate_job_object'] for row in recovery),
        'pool_full_ms': distribution([(row['pool_full_ns'] - row['requested_ns']) / MS for row in recovery], minimum),
        'reserve_full_ms': distribution([(row['reserve_ready_ns'] - row['requested_ns']) / MS
                                         for row in recovery if row.get('reserve_ready_ns')], minimum),
    }


def cancel_cohort(launch, selected, protocol, smoke):
    minimum = protocol['min_offers_for_p95']
    grouped = {'small': [], 'plate150': [], 'phase50_heaviest20': []}
    stock, positives, variant_parity = [], {}, {}
    with launch() as planner:
        require(all(worker['part_cancel_protocol'] == native_cancel.PROTOCOL for worker in planner.workers),
                'This Planner did not run its standard cancellation-enabled worker route')
        require(len(planner.reserve_pids) == len(planner.workers), 'Missing initial warm reserve')
        blocked = _offer(planner, WorkerStopControl(), 'positive_control', worker_slot=0)
        require(blocked.get('route') == 'hard' and blocked['trace']['worker_cleanup']['warm']
                and blocked['trace']['worker_cleanup']['terminate_job_object'],
                'Known uncooperative OCCT boundary did not trigger a warm stop')
        small_cases = variants(False)
        replacement = blocked['trace']['worker_cleanup']['new_pid']
        recovered = baseline(planner, small_cases[0], {'id': 'post-hard-stop-known-valid',
                                                        'expected_replacement_pid': replacement}, worker_slot=0)
        require(recovered['result_status'] == 'ok' and planner.workers[0]['pid'] == replacement,
                'The promoted warm replacement could not evaluate the next actual operation')
        positives = {'planned_uninterruptible_ns': WorkerStopControl().milliseconds * MS, 'hard_control': blocked,
                     'next_geometry_job': recovered}
        warm_before = tuple(planner.reserve_pids)

        for family in ('small', 'plate150'):
            parts = variants(family == 'plate150')
            variant_parity[family] = qualified_part_parity(planner, parts[0])
            for index, part in enumerate(parts):
                stock.append(baseline(planner, part, {'id': f'{family}-{index}', 'family': family}))
            if smoke:
                intentions = ('cut', 'fillet_validation')
            else:
                intentions = list(PART_PHASES) * 24
                Random(protocol['seed']).shuffle(intentions)
            for index, phase in enumerate(intentions):
                case = index % len(parts)
                result = _offer(planner, parts[case], phase)
                grouped[family].append({'id': f'{family}-{case}', **result})

        for payload, info in selected:
            result = baseline(planner, payload, info)
            stock.append(result)
            main_phase = 'cut' if payload.operation == 'boolean' else payload.operation
            targets = (main_phase,) if smoke else ('step_read', 'step_transfer', 'step_solid_selection',
                                                   'step_input_validation', main_phase, main_phase,
                                                   'step_result_validation')
            longest = result['longest_uninterruptible']
            if not smoke and longest is not None and longest['phase'] not in targets:
                targets = (*targets, longest['phase'])
            for phase in targets:
                measured = _offer(planner, payload, phase)
                grouped['phase50_heaviest20'].append({'id': info['id'], **measured})
        pool = {'initial_pids': warm_before, 'final_active': [worker['pid'] for worker in planner.workers],
                'final_reserve': planner.reserve_pids, 'recovery_events': list(planner.cancel_recoveries)}
    comparisons = {row['id']: row['longest_uninterruptible'] for row in stock}
    for cases in grouped.values():
        for row in cases:
            row['longest_uninterruptible_measurement'] = comparisons[row['id']]
    complete = [row for values in grouped.values() for row in values]
    return {'groups': grouped, 'longest_step_baselines': stock,
            'summary': cancellation_summary(complete, minimum),
            'by_family': {family: cancellation_summary(items, minimum) for family, items in grouped.items()},
            'positive_control': positives, 'pool': pool, 'part_parity': variant_parity}


def _memory_job(planner, payload, slot):
    ticket = planner.submit(payload, worker_slot=slot, cancel=lambda: False)
    result = ticket.result(timeout=45)
    require(result['measure']['valid'] and all(not item['reused'] for item in result['profile']),
            'The fresh production Planner sample reused an earlier result or returned invalid geometry')
    require(any(not mark[3] and mark[0] == 'extrusion' for mark in ticket.phase_marks),
            'The evaluated sequence omitted an actual native extrusion')
    return 'ok'


def _worker_memory(planner, bridge, evaluation):
    start = perf_counter_ns()
    targets = [i for i in range(len(planner.workers)) if i not in planner._retired_slots]
    samples = [planner.submit(WorkerMemory(), worker_slot=i) for i in targets]
    active = [sample.result(timeout=30)['memory'] for sample in samples]
    reserves = planner.reserve_pids
    # ProcessMemory includes the owner. Its per-process commit is also captured
    # below with the same segment detector so only spare deltas are residual.
    memory = ProcessMemory(*reserves)
    try:
        owner_and_reserve = memory.sample()
    finally:
        memory.close()
    owner = bridge.memory_sample()
    all_samples = [*active, owner]
    return {'evaluations': evaluation, 'bytes': owner_and_reserve + sum(row[1] for row in active),
            'allocated_heap': sum(row[2] for row in all_samples),
            'heap_committed': sum(row[3] for row in all_samples),
            'workers': active, 'owner': owner, 'reserve_pids': reserves,
            'reserve_and_owner_commit': owner_and_reserve, 'block_start_ns': start, 'block_end_ns': perf_counter_ns()}


def mem_assessment(samples, count, protocol, rule):
    half = [row for row in samples if row['evaluations'] >= count // 2]
    if len(half) < protocol['min_offers_for_p95']:
        return {'samples': len(samples), 'passed': False, 'not_enough_samples': True}
    series = ['bytes', 'allocated_heap', 'heap_committed']
    estimates = fits(half, [[row[key] for row in half] for key in series], protocol['seed'],
                     protocol['bootstrap_repetitions'])
    slopes = {}
    for label, estimate in zip(series, estimates, strict=True):
        slopes[label] = {'estimate_bytes_per_evaluation': estimate['slope_bytes_per_500'] / 500,
                         'ci95_bytes_per_evaluation': [value / 500 for value in estimate['ci95_bytes_per_500']]}
    jumps = []
    limit = rule['segment_commit_capture_above_mib'] * MIB
    for before, after in zip(samples, samples[1:]):
        if after.get('previous_evaluation') != before['evaluations']:
            continue
        difference = after['bytes'] - before['bytes']
        if difference <= limit:
            continue
        ids = {row[0] for row in before['workers']} | {before['owner'][0]}
        changed_process = [row[0] for row in [*after['workers'], after['owner']] if row[0] not in ids]
        fresh = [row for row in [*after['workers'], after['owner']] if row[0] in ids and row[9][13]]
        same_pid_heap_segments = sum(row[9][6] for row in fresh)
        known_stack_pages = sum(row[9][7] for row in fresh)
        other_private_pages = sum(row[9][5] for row in fresh)
        jumps.append({'evaluation': after['evaluations'], 'step_private_commit_bytes': difference,
                      'same_pid_heap_segment_delta_bytes': same_pid_heap_segments,
                      'same_pid_stack_delta_bytes': known_stack_pages,
                      'same_pid_other_private_delta_bytes': other_private_pages,
                      'unaccounted_by_known_heap_segments_bytes': difference - same_pid_heap_segments,
                      'new_worker_identities': changed_process,
                      'reserve_pids_changed': before['reserve_pids'] != after['reserve_pids']})
    point = slopes['bytes']['estimate_bytes_per_evaluation']
    upper = slopes['bytes']['ci95_bytes_per_evaluation'][1]
    return {'samples': len(samples), 'second_half_samples': len(half), 'slopes': slopes, 'steps_above_limit': jumps,
            'point_within_cap': point <= rule['max_commit_slope_bytes_per_evaluation'],
            'passed': upper <= rule['max_commit_slope_bytes_per_evaluation']}


def memory_control():
    payload = 'import json; from phase1.native_cancel import load_bridge; print(json.dumps(load_bridge().memory_positive_control()))'
    ran, heap_valid, heap, virtual_valid, virtual = json.loads(check_output([sys.executable, '-B', '-c', payload], cwd=ROOT))
    return {'opened': ran, 'heap_segment_delta_bytes': heap, 'other_private_delta_bytes': virtual,
            'passed': bool(ran and heap_valid and virtual_valid and heap >= 2 * MIB and virtual >= 8 * MIB)}


def memory_series(launch, bridge, count, protocol, rule, directory, smoke):
    parts = tuple(replace(part, include_brep=False) for part in variants(False))
    outcomes = Counter()
    trace = directory / 'memory-samples.ndjson'
    with launch() as planner:
        n = len(planner.workers)
        with (ThreadPoolExecutor(n) as drivers, (directory / 'memory-outcomes.ndjson').open('x') as raw,
              trace.open('x') as observations):
            def batch(first, last, measured):
                local = []
                def lane(slot):
                    return [(index, _memory_job(planner, parts[index % len(parts)], slot))
                            for index in range(first + slot, last, n)]
                for rows in drivers.map(lane, range(n)):
                    local.extend(rows)
                if measured:
                    for index, outcome in sorted(local):
                        outcomes[outcome] += 1
                        raw.write(json.dumps({'id': index, 'outcome': outcome}) + '\n')
            batch(0, 24 if smoke else 128, False)
            observations.write(json.dumps(_worker_memory(planner, bridge, 0)) + '\n')
            width = 8 if smoke else 20
            for first in range(0, count, width):
                start = perf_counter_ns()
                last = min(count, first + width)
                batch(first, last, True)
                sample = _worker_memory(planner, bridge, last)
                sample['block_start_ns'] = start
                sample['previous_evaluation'] = first
                observations.write(json.dumps(sample) + '\n')
                observations.flush()
                raw.flush()
                if last % 1000 == 0:
                    print(f'E8 production evaluations {last:,}/{count:,}', flush=True)
    completed = outcomes['ok']
    require(completed == count and sum(outcomes.values()) == count,
            'The production cohort did not complete the requested full model evaluations')
    with trace.open() as observations:
        samples = [json.loads(row) for row in observations]
    return {'evaluation_count': completed, 'completed_full_evaluations': completed,
            'requested_full_evaluations': count, 'actual_geometry_work': True, 'status_counts': outcomes,
            'samples': samples, 'full': mem_assessment(samples, count, protocol, rule)}


def editor_smoke():
    from phase1.worker import DisplayResult, Worker

    heavy = variants(True)[0].document
    small = variants(False)[0].document
    worker = Worker()
    try:
        expires = perf_counter_ns() + 40_000 * MS
        while worker._planner is None and worker.healthy and perf_counter_ns() < expires:
            sleep(.01)
        require(worker._planner is not None and worker.healthy, 'De normale editor kon zijn rekenpool niet starten')
        worker.submit(model.Request(1, heavy, 'open', 0))
        old = worker._ticket
        require(old is not None, 'De editor heeft geen eerste model gestart')
        while not old.done() and perf_counter_ns() < expires:
            if _active_phase(old) == 'cut':
                break
            sleep(.0005)
        require(not old.done(), 'Het te annuleren editormodel was al klaar')
        started = perf_counter_ns()
        worker.submit(model.Request(2, small, 'open', 0))
        seen_result, seen_display = [], []
        while perf_counter_ns() < expires and not seen_display:
            for message in worker.results():
                if isinstance(message, DisplayResult):
                    seen_display.append(message)
                else:
                    seen_result.append(message)
                    if message.revision == 2 and not message.error:
                        worker.render(message.revision)
            sleep(.002)
        require(old.cancel_report is not None and old.done() and [r.revision for r in seen_result] == [2]
                and actual_viewport(seen_display),
                'De editor kon annulering of het viewportresultaat van de volgende revisie niet bevestigen')
        return {'passed': True, 'prior_generation_published': False, 'new_generation_measure': seen_result[0].measure,
                'normal_editor_display_revision': seen_display[0].revision,
                'revoked_generation': old.cancel_report, 'block_start_ns': started, 'block_end_ns': perf_counter_ns()}
    finally:
        worker.close()


def actual_viewport(events):
    return len(events) > 0 and events[0].revision == 2 and not events[0].error and events[0].mesh is not None


def with_host_canary(report, wakes, threshold):
    late = sorted((start, end) for start, end in wakes if end - start > threshold)
    starts = [start for start, _ in late]
    largest_end = []
    for _, end in late:
        largest_end.append(max(end, largest_end[-1] if largest_end else end))
    fraction = report['registered_protocol']['canary_flag_above_block_fraction']

    def clean(row):
        begin, end = row['block_start_ns'], row['block_end_ns']
        if begin >= end:
            return True
        relevant = late[bisect_right(largest_end, begin):bisect_left(starts, end)]
        burden = sum(max(0, min(woke, end) - max(expected, begin)) for expected, woke in relevant if woke > begin)
        return burden <= (end - begin) * fraction

    protocol, rule = report['registered_protocol'], report['registered_rule']
    cancellation = report['cancellation']
    controlled = [row for values in cancellation['groups'].values() for row in values if clean(row)]
    cancellation['without_flagged_blocks'] = cancellation_summary(controlled, protocol['min_offers_for_p95'])
    memory = report['memory']
    samples = [row for row in memory['samples'] if clean(row)]
    memory['without_flagged_blocks'] = mem_assessment(samples, memory['evaluation_count'], protocol, rule)
    return report


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--nist', type=Path, default=ROOT / '.cache/phase50-nist')
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--smoke', action='store_true')
    args = parser.parse_args()
    criteria = json.loads(CRITERIA.read_bytes())
    protocol, rule = criteria['protocol'], criteria['e8']
    bridge = native_cancel.load_bridge()
    require(bridge is not None, 'Bouw eerst phase0/worker_cancel/build.ps1 voor het vaste uitvoerbare pad')
    evidence = args.evidence.resolve()
    evidence.mkdir()
    cpus = tuple(item for item in physical_cpus() if item.group != 0 or item.logical_index != 15)[:4]
    require(cpus, 'Geen fysieke cores beschikbaar voor de echte rekenpool')

    def launch():
        return Planner(slots=len(cpus), threads_per_job=1, cpus=cpus)

    selected = nist_selection(args.nist.resolve(), rule['heaviest_body_count'])
    if args.smoke:
        selected = selected[:1]
    outlier = archived_fillet()
    print('E8 real Planner cancellations and hard-stop control', flush=True)
    cancellation = cancel_cohort(launch, selected, protocol, args.smoke)
    (evidence / 'cancellation.json').write_text(json.dumps(cancellation, indent=2), encoding='utf-8')
    print('E8 editor cancellation', flush=True)
    try:
        editor = editor_smoke()
    except Exception as error:
        if args.smoke:
            raise
        editor = {'passed': False, 'error_type': type(error).__name__, 'error': str(error)}
    print('E8 C4 exact parity', flush=True)
    parity = c4_parity(bridge, rule['stock_parity_cases']) if not args.smoke else None
    (evidence / 'geometry-proof.json').write_text(json.dumps({'editor': editor, 'parity': parity}, indent=2),
                                                encoding='utf-8')
    print('E8 fresh production Planner commitment', flush=True)
    memory_probe = memory_control()
    memory = memory_series(launch, bridge, 32 if args.smoke else rule['fresh_evaluations'], protocol, rule, evidence, args.smoke)
    memory['positive_control'] = memory_probe
    latency = cancellation['summary']['all_phases']
    received = [row for row in cancellation['groups']['phase50_heaviest20'] if row['delivered']]
    result = {'registered_rule': rule, 'registered_protocol': protocol, 'smoke': args.smoke,
              'logical_cpus': cpus, 'cancellation': cancellation, 'editor': editor, 'parity': parity,
              'memory': memory, 'archived_e7_outlier': outlier,
              'acceptance': {
                  'all_20_heavy_models_observed': len({row['id'] for row in received}) == rule['heaviest_body_count'],
                  'p95_at_most_50ms': latency['p95_ms'] is not None and latency['p95_ms'] <= rule['max_p95_ms'],
                  'max_at_most_100ms': latency['max_ms'] is not None and latency['max_ms'] <= rule['max_observed_ms'],
                  'exact_stock_parity': parity is not None and parity['passed'],
                  'no_partial_publications': (not cancellation['summary']['invalid_publications']
                                              and editor['passed'] and not editor['prior_generation_published']),
                  'fresh_planner_commitment': (memory['completed_full_evaluations'] == rule['fresh_evaluations']
                                               and memory['full']['passed'] and memory_probe['passed']),
              }}
    args.output.parent.mkdir(exist_ok=True, parents=True)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(result['acceptance']), flush=True)


if __name__ == '__main__':
    main()
