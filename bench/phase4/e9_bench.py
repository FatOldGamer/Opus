"""Qualify generation revocation, actual stop timing and reserve handover."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import ceil
from multiprocessing import get_context
from pathlib import Path
from statistics import median
from threading import Event
from time import monotonic, perf_counter_ns, sleep
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
MS = 1_000_000
MIN_N = 20


def tail(values, probability):
    return values[ceil(len(values) * probability) - 1]


def quantiles(values):
    values = sorted(values)
    if not values:
        return {'n': 0, 'p50_ms': None, 'p95_ms': None, 'p99_ms': None, 'max_ms': None}
    return {'n': len(values), 'p50_ms': median(values), 'p95_ms': tail(values, .95) if len(values) >= MIN_N else None,
            'p99_ms': tail(values, .99) if len(values) >= MIN_N else None, 'max_ms': values[-1]}


def calibration():
    from phase1.cancel_deadline import Deadline

    durations = defaultdict(list)
    receive, send = get_context('spawn').Pipe()
    try:
        with Deadline() as timer:
            for _ in range(80):
                for interval_ns in (300_000, 550_000, 800_000):
                    begin = perf_counter_ns()
                    if timer.ready(receive, begin + interval_ns):
                        raise RuntimeError('Onverwacht antwoord op een lege annuleringspipe')
                    durations[interval_ns].append((perf_counter_ns() - begin) / MS)
            send.send('ready')
            pipe_ready = timer.ready(receive, perf_counter_ns() + 8 * MS) and receive.recv() == 'ready'
    finally:
        receive.close()
        send.close()
    summaries = {key: quantiles(values) for key, values in durations.items()}
    medians = [summary['p50_ms'] for summary in summaries.values()]
    return {'intervals_ns': summaries, 'pipe_woke': pipe_ready,
            'submillisecond_distinction': pipe_ready and all(a < b and b - a < 1 for a, b in zip(medians, medians[1:]))}


def model_cases(planner, selected, smoke):
    from phase4 import e8_bench as e8

    with ZipFile(ROOT / 'audit/results/e8-worker-traces.zip') as archive:
        prior = json.loads(archive.read('cancellation.json'))
    archived_inputs = {row['id']: row['sha256'] for row in prior['longest_step_baselines'] if 'sha256' in row}
    e8.require(all(archived_inputs[row['id']] == row['sha256'] for _, row in selected),
               'De NIST-werklast wijkt af van de E8-bronhashes')
    grouped = {family: [] for family in ('small', 'plate150', 'phase50_heaviest20')}
    baselines = []
    part_parity = {}
    for family in ('small', 'plate150'):
        variants = e8.variants(family == 'plate150')
        part_parity[family] = e8.qualified_part_parity(planner, variants[0])
        for index, variant in enumerate(variants):
            baselines.append(e8.baseline(planner, variant, {'id': f'{family}-{index}', 'family': family}))
        phases = ([(0, 'cut'), (1, 'fillet_validation')] if smoke else
                  [(int(row['id'].rsplit('-', 1)[1]), row['intended']) for row in prior['groups'][family]])
        for case, phase in phases:
            result = e8._offer(planner, variants[case], phase)
            grouped[family].append({'id': f'{family}-{case}', **result})

    for payload, info in selected:
        baselines.append(e8.baseline(planner, payload, info))
        main_phase = 'cut' if payload.operation == 'boolean' else payload.operation
        phases = (main_phase,) if smoke else [row['intended'] for row in prior['groups']['phase50_heaviest20']
                                               if row['id'] == info['id']]
        for phase in phases:
            result = e8._offer(planner, payload, phase)
            grouped['phase50_heaviest20'].append({'id': info['id'], **result})

    finish = monotonic() + 20
    while monotonic() < finish:
        if len(planner.reserve_pids) == len(planner.workers):
            break
        sleep(.020)
    return {'groups': grouped, 'longest_step_baselines': baselines, 'part_parity': part_parity,
            'archived_offer_count': sum(map(len, prior['groups'].values())),
            'end_ready_reserves': len(planner.reserve_pids)}


def late_result_probe(cpus):
    from phase1.planner import Planner
    from phase1.worker_jobs import WorkerLateResultControl
    from phase4 import e8_bench as e8

    captured, let_exit = Event(), Event()

    class ObservedPlanner(Planner):
        def _finish_retirement(self, index, slot, endpoint, lease, unused, report):
            # Delay ending ONLY the injected old process. This creates a real
            # late pipe reply while its old budget entry is still live.
            until = monotonic() + 1
            try:
                while monotonic() < until and endpoint.connection.poll(max(0, until - monotonic())):
                    kind, identifier, data = endpoint.connection.recv()
                    if kind == 'prepared' and data.get('injected_late_result_sent_ns'):
                        report['injected_old_packet'] = {'identifier': identifier,
                            'sha256': sha256(data['brep']).hexdigest(), 'width': data['parameters']['breedte'],
                            'sent_ns': data['injected_late_result_sent_ns'], 'received_ns': perf_counter_ns()}
                        break
            finally:
                captured.set()
                # The isolated positive control holds this old worker until
                # the replacement's genuine next job has acquired its lease.
                let_exit.wait(5)
                super()._finish_retirement(index, slot, endpoint, lease, unused, report)

    with ObservedPlanner(slots=1, threads_per_job=1, cpus=cpus[:1]) as planner:
        old = e8.variants(False)[0]
        next_payload = e8.variants(True)[1]
        stock = planner.submit(old).result(timeout=30)
        row = e8._offer(planner, WorkerLateResultControl(old), 'injected_late_result', worker_slot=0)
        if row.get('route') != 'hard' or not row['trace']['worker_cleanup']['warm']:
            return {'passed': False, 'reason': 'Geen warme intrekking voor de late injectie', 'offer': row}
        recovery = row['trace']['worker_cleanup']
        following = planner.submit(next_payload, interactive=True, worker_slot=0)
        try:
            following_started = following.started.result(timeout=4)
            eof = captured.wait(1)
            with planner._budget._transaction(.2) as ledger:
                pid_rows = ledger.execute('SELECT pid, cores, memory_bytes FROM jobs WHERE granted = 1 AND pid IN (?, ?)',
                                          (recovery['old_pid'], recovery['new_pid'])).fetchall()
        finally:
            let_exit.set()
        fresh = following.result(timeout=30)
    old_packet = recovery.get('injected_old_packet') or {}
    distinct_leases = len(pid_rows) == 2 and len({entry[1] for entry in pid_rows}) == 2
    passed = (eof and old_packet.get('identifier') == row['trace']['job_id']
              and old_packet.get('sha256') == sha256(stock['brep']).hexdigest()
              and recovery['revoked_ns'] < old_packet.get('sent_ns', 0)
              and following_started < recovery['worker_exit_ns'] <= recovery['lease_released_ns']
              and distinct_leases and not row['published_after_observed_revocation']
              and fresh['measure']['valid'] and stock['parameters']['breedte'] != fresh['parameters']['breedte'])
    return {'passed': passed, 'offer': row, 'leases_while_both_processes_live': pid_rows,
            'next_generation_start_ns': following_started, 'next_width': fresh['parameters']['breedte']}


def stop_stages(rows):
    endpoints = [row['trace']['worker_cleanup'] for row in rows if row.get('route') == 'hard']
    milestones = {'signal_to_stop_command': ('requested_ns', 'stop_command_ns'),
                  'stop_call': ('stop_command_ns', 'stop_command_return_ns'),
                  'wait_for_exit': ('stop_command_return_ns', 'worker_exit_ns'),
                  'close_endpoint_handles': ('worker_exit_ns', 'endpoint_handles_closed_ns'),
                  'release_ledger_lease': ('endpoint_handles_closed_ns', 'lease_released_ns'),
                  'stop_to_exit': ('stop_command_ns', 'worker_exit_ns')}
    summary = {phase: quantiles((entry[last] - entry[first]) / MS for entry in endpoints
                                if first in entry and last in entry) for phase, (first, last) in milestones.items()}
    values = [(entry['stop_command_ns'] - entry['requested_ns']) / MS for entry in endpoints
              if entry.get('terminate_job_object')]
    nearest = [delay for delay in values if abs(delay - 15.625 * round(delay / 15.625)) <= 1]
    return {'counts': {'hard': len(endpoints), 'windows_job_stop': len(values)}, 'timing': summary,
            'near_15_625_ms_multiples': len(nearest), 'windows_multiple_window_ms': 1,
            'exit_codes': Counter(str(entry.get('worker_exit_code')) for entry in endpoints),
            'reserve_depth_at_revocation': Counter(entry['ready_reserves'] for entry in endpoints)}


def startup_stages(startups):
    keys = {'operating_system_process': ('parent_start_ns', 'process_created_ns'),
            'interpreter_and_spawn_bootstrap': ('process_created_ns', 'interpreter_ready_ns'),
            'ocp_import': ('ocp_import_start_ns', 'ocp_import_end_ns'),
            'python_worker_modules': ('ocp_import_end_ns', 'worker_module_ready_ns'),
            'occt_initialization': ('occt_init_start_ns', 'occt_init_end_ns'),
            'helper_load_and_attestation': ('occt_init_end_ns', 'helper_ready_ns'),
            'self_test': ('helper_ready_ns', 'selftest_end_ns'),
            'ready_transport_and_private_job_assignment': ('selftest_end_ns', 'private_job_assigned_ns'),
            'total_startup': ('parent_start_ns', 'private_job_assigned_ns')}
    return {'stages': {name: quantiles((row[end] - row[begin]) / MS for row in startups
                                       if begin in row and end in row and (name != 'ocp_import' or not row['ocp_preloaded']))
                       for name, (begin, end) in keys.items()},
            'ocp_preloaded': sum(row['ocp_preloaded'] for row in startups)}


def summarize(groups):
    result = {}
    for family, rows in groups.items():
        delivered = [row for row in rows if row['delivered']]
        soft = [row for row in delivered if row['route'] == 'soft']
        hard = [row for row in delivered if row['route'] == 'hard']
        warm = [row for row in hard if row['trace']['worker_cleanup']['warm']]
        wait = [row for row in hard if not row['trace']['worker_cleanup']['warm']]
        hard_traces = [row['trace']['worker_cleanup'] for row in hard]
        traces = [row['trace']['worker_cleanup'] for row in wait]
        observed = defaultdict(list)
        for row in [*soft, *warm]:
            observed[row['observed_phase']].append(row['from_owner_request_ms'])
        result[family] = {
            'planned': len(rows), 'delivered': len(delivered), 'no_available_reserve': len(wait),
            'available': quantiles(row['from_owner_request_ms'] for row in [*soft, *warm]),
            'soft': quantiles(row['from_owner_request_ms'] for row in soft),
            'hard_warm': quantiles(row['from_owner_request_ms'] for row in warm),
            'hard_without_reserve_revocation': quantiles(row['from_owner_request_ms'] for row in wait),
            'wait_until_slot_available': quantiles((entry['pool_full_ns'] - entry['requested_ns']) / MS
                                                   for entry in traces if 'pool_full_ns' in entry),
            'per_observed_phase': {phase: quantiles(values) for phase, values in observed.items()},
            'invalid_publications': sum(row['published_after_observed_revocation'] for row in rows),
            'hard_per_family': len(hard), 'ready_fraction_among_hard': len(warm) / len(hard) if hard else None,
            'restart_stop_to_exit': quantiles((entry['worker_exit_ns'] - entry['stop_command_ns']) / MS
                                             for entry in hard_traces if 'stop_command_ns' in entry),
            'restart_exit_to_reserve': quantiles((entry['reserve_ready_ns'] - entry['worker_exit_ns']) / MS
                                                 for entry in hard_traces if 'reserve_ready_ns' in entry),
        }
    return result


def with_host_canary(report, late_events, limit_ns):
    """The wrapper can attach canary-clean distributions to the same raw results."""
    fraction = report['registered_protocol']['canary_flag_above_block_fraction']
    late = sorted((due, woke) for due, woke in late_events if woke - due > limit_ns)
    def eligible(row):
        begin, end = row['block_start_ns'], row['block_end_ns']
        elapsed = end - begin
        cost = sum(max(0, min(woke, end) - max(due, begin)) for due, woke in late if due < end and woke > begin)
        return elapsed > 0 and cost <= elapsed * fraction
    clean = {family: [row for row in rows if eligible(row)] for family, rows in report['cancellation']['groups'].items()}
    report['without_flagged_blocks'] = summarize(clean)
    return report


def main():
    from phase1 import native_cancel
    from phase1.cpu_topology import physical_cpus
    from phase1.planner import Planner
    from phase1.worker_jobs import WorkerStopControl
    from phase4 import e8_bench as e8

    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--nist', type=Path, default=ROOT / '.cache/phase50-nist')
    parser.add_argument('--protocol', type=Path, default=ROOT / 'audit/criteria/ronde-e9-f53.json')
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--smoke', action='store_true')
    args = parser.parse_args()
    protocol = json.loads(args.protocol.read_bytes())
    rule = protocol['e9']
    args.evidence.mkdir(exist_ok=False)
    bridge = native_cancel.load_bridge()
    e8.require(bridge is not None, 'Bouw de geïnstalleerde OCCT-annuleringshelper')
    cpus = tuple(cpu for cpu in physical_cpus() if cpu.group != 0 or cpu.logical_index != 15)
    slots = min(4, len(cpus) // 2)
    e8.require(slots > 0, 'Minstens twee fysieke cores nodig voor onafhankelijke leases')
    selected = e8.nist_selection(args.nist.resolve(), rule['heavy_models'])
    if args.smoke:
        selected = [selected[0], selected[13]]

    print('E9 deadline calibration and injected late result', flush=True)
    timer = calibration()
    injection = late_result_probe(cpus)
    print('E9 same workload families', flush=True)
    with Planner(slots=slots, threads_per_job=1, cpus=cpus[:slots]) as planner:
        grace = planner.cancel_grace_ms
        initial = {'active': planner.workers, 'warm': tuple(planner.reserve_pids)}
        control = e8._offer(planner, WorkerStopControl(), 'positive_control', worker_slot=0)
        cancellation = model_cases(planner, selected, args.smoke)
    startup = list(planner.reserve_startups)
    rows = [row for values in cancellation['groups'].values() for row in values]
    families = summarize(cancellation['groups'])
    stops = stop_stages(rows)
    (args.evidence / 'cancellation.json').write_text(json.dumps(cancellation, indent=2), encoding='utf-8')
    print('E9 normal editor and C4 stock parity', flush=True)
    try:
        editor = e8.editor_smoke()
    except Exception as error:
        editor = {'passed': False, 'error_type': type(error).__name__, 'error': str(error)}
    parity = e8.c4_parity(bridge, rule['stock_parity_cases'])
    observed = {row['id'] for row in cancellation['groups']['phase50_heaviest20'] if row['delivered']}
    deadline_p99 = stops['timing']['signal_to_stop_command']['p99_ms']
    shell14 = any(row['id'] == 'nist-14' and row.get('observed_phase') == 'shell'
                  for row in cancellation['groups']['phase50_heaviest20'])
    required = {'timer_resolution': timer['submillisecond_distinction'],
                'p99_stop_at_most_T_plus_3': (grace == rule['default_deadline_ms'] and deadline_p99 is not None
                                            and deadline_p99 <= grace + rule['p99_signal_to_stop_above_deadline_ms']),
                'no_coarse_timer_multiple_cluster': stops['counts']['windows_job_stop'] > 0
                and stops['near_15_625_ms_multiples'] < .05 * stops['counts']['windows_job_stop'],
                'warm_gate_each_family': all(scope['available']['p95_ms'] is not None
                                            and scope['available']['p95_ms'] <= rule['warm_reserve_p95_ms']
                                            and scope['available']['max_ms'] <= rule['warm_reserve_max_ms']
                                            for scope in families.values()),
                'all_20_nist': len(observed) == rule['heavy_models'] and shell14, 'parity_48_of_48': parity['passed'],
                'no_partial_publications': injection['passed'] and editor['passed']
                and not sum(item['invalid_publications'] for item in families.values())}
    result = {'registered_protocol': protocol['protocol'], 'registered_rule': protocol['e9'], 'smoke': args.smoke,
              'logical_cpus': cpus, 'initial_pool': initial, 'same_nist_inputs': [details for _, details in selected],
              'configured_T_ms': grace, 'timer': timer, 'injection': injection, 'hard_stop_control': control,
              'cancellation': cancellation, 'families': families, 'stop_stages': stops, 'startup_marks': startup,
              'reserve_startup': startup_stages(startup), 'editor': editor, 'parity': parity, 'acceptance': required}
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(result, output, indent=2, allow_nan=False)
        output.write('\n')
    print(json.dumps(required), flush=True)


if __name__ == '__main__':
    main()
