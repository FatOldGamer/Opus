"""Measure prediction error and admission waits on the ordinary exact planner."""

import argparse
from collections import Counter, defaultdict
import ctypes
from hashlib import file_digest, sha256
import json
from math import ceil
from pathlib import Path
from random import Random
from statistics import median
from threading import Event, Thread
from time import perf_counter_ns


ROOT = Path(__file__).resolve().parents[1]
CRITERIA = json.loads((ROOT / 'audit/criteria/ronde-e10-d9.json').read_bytes())
RULE = CRITERIA['d9']
PROTOCOL = CRITERIA['protocol']
MIB = 1024**2
BUFFER = RULE['buffer_mib'] * MIB
SEED = PROTOCOL['seed']
SOURCE_RECEIPTS = {
    'e9': 'f1edb794a7b13fe78ece82728d4c90ddecdbd74e1219cec66b8840a6ed44dc78',
    'phase52': 'ae253f23dabab1b1ad3151879d2fbd0b497f121f033e38183833b2bf96be34e8',
}


def _sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def _receipt(path, name):
    if _sha(path) != SOURCE_RECEIPTS[name]:
        raise ValueError(f'Gewijzigde formele {name}-bron: {path}')
    data = json.loads(path.read_bytes())
    if data['audit_step'] != name or data['dirty'] is not False:
        raise ValueError(f'Ongeldige formele {name}-bron: {path}')
    return data


def _source(base, relative, digest):
    path = (base / relative).resolve()
    if not path.is_relative_to(base.resolve()) or _sha(path) != digest:
        raise ValueError(f'Gewijzigd of ongeldig STEP-bronbestand: {path}')
    return str(path)


def plan_cases(nist_root, voron_root, e9_receipt, f52_receipt):
    nist = _receipt(e9_receipt, 'e9')['same_nist_inputs']
    voron = _receipt(f52_receipt, 'phase52')['mechanical_corpus']
    if len(nist) != RULE['heavy_models'] or len({row['sha256'] for row in nist}) != len(nist):
        raise ValueError('De oorspronkelijke twintig NIST-lichamen ontbreken')
    cases = []
    for family in ('small', 'plate150'):
        cases.extend({'id': f'{family}-{i + 1:02}', 'family': family, 'variant': i % 4,
                      'cluster': f'{family}-{i % 4}'} for i in range(64))
    cases.extend({'id': row['id'], 'family': 'nist', 'cluster': row['sha256'],
                  'source': _source(nist_root, row['file'], row['sha256']), 'sha256': row['sha256'],
                  'operation': row['operation'], 'group': row['group']} for row in nist)
    # Admission here is the old F5.2 import/identity screen, not an outcome
    # of the D9 operation. Take the seeded ordering in advance without substitutes.
    candidates = sorted((row for row in voron['inventory'] if row.get('admission') == 'admitted'),
                        key=lambda row: row['document']['sha256'])
    if len(candidates) != 121 or len({row['document']['sha256'] for row in candidates}) != 121:
        raise ValueError('F5.2 mist de 121 onderscheiden toegelaten bronmodellen')
    Random(SEED).shuffle(candidates)
    for index, row in enumerate(candidates[:80], 1):
        doc = row['document']
        digest = doc['sha256']
        cases.append({'id': f'voron-{index:02}', 'family': 'voron', 'sha256': digest,
                      'cluster': doc['product_family'], 'source': _source(voron_root, doc['local_file'], digest),
                      'source_path': doc['path'], 'licence': doc['licence'], 'operation': 'boolean', 'group': 0})
    Random(SEED).shuffle(cases)
    return cases


class CommitSamples:
    """Use the admission ledger's own members and the existing process handles."""

    def __init__(self, members):
        from phase2.metrics import ProcessMemory

        self.members = members
        self.sensor = ProcessMemory()
        self.rows = []
        self.missing = []
        self.stop = Event()
        self.thread = Thread(target=self._poll, name='opus-d9-commit-samples')

    def read(self):
        from phase2.metrics import _Memory

        values = {}
        for process in self.members():
            pid = process.pid
            if pid is None or not process.is_alive():
                continue
            try:
                self.sensor.add(pid)
                data = _Memory(size=ctypes.sizeof(_Memory))
                success = self.sensor._kernel.K32GetProcessMemoryInfo(self.sensor._handles[pid], ctypes.byref(data), data.size)
                if not success:
                    raise ctypes.WinError()
            except OSError as error:
                self.missing.append({'pid': pid, 'type': type(error).__name__, 'message': str(error),
                                     'ns': perf_counter_ns()})
                continue
            values[pid] = {'private_bytes': data.private_usage, 'lifetime_peak_bytes': data.peak_commit}
        return {'ns': perf_counter_ns(), 'processes': values}

    def _poll(self):
        while not self.stop.wait(.001):
            self.rows.append(self.read())

    def __enter__(self):
        self.rows.append(self.read())
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()
        self.rows.append(self.read())
        self.sensor.close()


def peak_bounds(samples, pid, start_ns, end_ns, baseline_bytes):
    observed = [(row['ns'], row['processes'][pid]) for row in samples if pid in row['processes']]
    before = next((data for stamp, data in reversed(observed) if stamp <= start_ns), None)
    after = next((data for stamp, data in observed if stamp >= end_ns), None)
    inside = [data for stamp, data in observed if start_ns <= stamp <= end_ns]
    if before is None or after is None:
        return None
    high = after['lifetime_peak_bytes']
    new_watermark = high > before['lifetime_peak_bytes']
    low = high if new_watermark else max((row['private_bytes'] for row in inside), default=baseline_bytes)
    low = max(baseline_bytes, low, after['private_bytes'])
    return {'samples_in_window': len(inside), 'private_peak_lower_bound_bytes': low,
            'private_peak_upper_bound_bytes': max(low, high), 'new_lifetime_watermark': new_watermark,
            'growth_lower_bytes': low - baseline_bytes, 'growth_upper_bytes': max(low, high) - baseline_bytes}


def _payloads(plan):
    from phase1.worker_jobs import StepFeatureJob
    from phase4.e8_bench import variants

    by_family = {'small': variants(False), 'plate150': variants(True)}
    return [by_family[row['family']][row['variant']] if row['family'] in by_family else
            StepFeatureJob(row['source'], row['sha256'], row['operation'], row['group']) for row in plan]


def _failed_worker_window(ticket, slot, before, after):
    """Keep a failed kernel evaluation only if a single worker acknowledged it."""
    attempts = ticket.startup_attempts
    admission = ticket.commit_admission
    if len(attempts) != 1 or ticket.failed_attempts or not admission or not 0 <= slot < min(len(before), len(after)):
        return {}
    attempt = attempts[0]
    pid = attempt['worker_pid']
    begin = attempt.get('worker_announced_ns')
    end = ticket.first_attempt_ended_ns
    if pid != before[slot]['pid'] or pid != after[slot]['pid'] or begin is None or end is None:
        return {}
    dispatch = attempt['dispatched_ns']
    if not ticket.submitted_ns <= dispatch <= admission['offered_ns'] <= admission['admitted_ns'] <= begin <= end:
        return {}
    return {'worker_slot': slot, 'worker_pid': pid, 'worker_attribution_confirmed': True,
            'dispatched_ns': dispatch, 'received_ns': end, 'started_ns': begin, 'resource_retries': 0}


def _evaluate_wave(planner, cases, payloads, offset, timeout):
    from phase1.commit_admission import forecast_bytes
    from phase1.planner import PlannerResourceError

    initial_workers = planner.workers
    outcome = []
    with CommitSamples(planner._commit_admission._processes) as monitor:
        start = perf_counter_ns()
        tickets = [planner.submit(payload, worker_slot=index) for index, payload in enumerate(payloads)]
        for requested_slot, (case, payload, ticket) in enumerate(zip(cases, payloads, tickets, strict=True)):
            record = {'id': case['id'], 'family': case['family'], 'cluster': case['cluster'],
                      'estimated_growth_bytes': forecast_bytes(payload), 'requested_slot': requested_slot,
                      'submitted_ns': ticket.submitted_ns}
            try:
                value = ticket.result(timeout=timeout)
            except Exception as error:
                record.update({'outcome': 'resource_error' if isinstance(error, PlannerResourceError) else 'error',
                               'error_type': type(error).__name__, 'message': str(error),
                               'failed_attempts': list(ticket.failed_attempts),
                               'admission': ticket.commit_admission})
                record.update(_failed_worker_window(ticket, requested_slot, initial_workers, planner.workers))
            else:
                index = value['worker_slot']
                current = planner.workers[index]['pid']
                original = initial_workers[index]['pid']
                actual = value['worker_pid']
                record.update({'outcome': 'completed', 'worker_slot': index, 'worker_pid': actual,
                               'worker_attribution_confirmed': original == actual == current and requested_slot == index
                               and not value['resource_retries'], 'admission': value['commit_admission'],
                               'kernel_status': value.get('status', 'ok'), 'dispatched_ns': value['dispatched_ns'],
                               'received_ns': value['received_ns'], 'started_ns': ticket.started.result(timeout=0),
                               'resource_retries': value['resource_retries']})
            outcome.append(record)
        end = perf_counter_ns()
    for row in outcome:
        admission = row.get('admission')
        if row.get('worker_attribution_confirmed') and admission:
            if row['estimated_growth_bytes'] != admission['estimated_bytes']:
                raise RuntimeError(f"De gebruikte voorspelling wijkt af voor {row['id']}")
            begin = admission.get('offered_ns', row['dispatched_ns'])
            row['peak'] = peak_bounds(monitor.rows, row['worker_pid'], begin, row['received_ns'],
                                      admission['baseline_bytes'])
        else:
            row['peak'] = None
    return {'offset': offset, 'block_start_ns': start, 'block_end_ns': end, 'cases': outcome,
            'samples': monitor.rows, 'sample_errors': monitor.missing}


def _mark_waits(block, cap):
    """Conservative replay at the first admission attempt, with no limit changes."""
    for row in block['cases']:
        admission = row.get('admission')
        if not admission or not admission['wait_count']:
            continue
        row['counterfactual_wait'] = 'unknown'
        if 'offered_ns' not in admission or not row['peak'] or block['sample_errors']:
            continue
        offered = admission['offered_ns']
        before = next((sample for sample in reversed(block['samples']) if sample['ns'] <= offered), None)
        after = next((sample for sample in block['samples'] if sample['ns'] >= offered), None)
        if not before or not after or before['processes'].keys() != after['processes'].keys():
            continue
        pids = before['processes'].keys()
        if any(sample['processes'].keys() != pids for sample in block['samples']):
            continue
        # An idle or booting reserve can also grow while the two offers overlap.
        bounds = {pid: max(sample['processes'][pid]['lifetime_peak_bytes'] for sample in block['samples'])
                  for pid in pids}
        overlaps = [case for case in block['cases'] if case is row or case.get('admission') and
                    case['admission'].get('admitted_ns', offered + 1) <= offered <= case.get('received_ns', offered)]
        if any(not case['peak'] or case['worker_pid'] not in bounds for case in overlaps):
            continue
        for case in overlaps:
            pid = case['worker_pid']
            bounds[pid] = max(bounds[pid], case['peak']['private_peak_upper_bound_bytes'])
        projected = sum(bounds.values()) + BUFFER
        row['counterfactual_projected_upper_bytes'] = projected
        if projected <= cap:
            row['counterfactual_wait'] = 'avoidable_under_observed_peak_bounds'


def _distribution(rows, key):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['cluster']].append((row['peak'][key] - row['estimated_growth_bytes']) / MIB)
    values = sorted(value for group in grouped.values() for value in group)
    if not values:
        return {'n': 0}
    groups = list(grouped.values())
    rng = Random(SEED)
    repetitions = PROTOCOL['bootstrap_repetitions']
    resampled = sorted(median(value for group in rng.choices(groups, k=len(groups)) for value in group)
                       for _ in range(repetitions)) if len(groups) > 1 else []
    tail = repetitions // 40
    p95 = values[ceil(.95 * len(values)) - 1] if len(values) >= PROTOCOL['min_offers_for_p95'] else None
    return {'n': len(values), 'clusters': len(groups), 'min_mib': values[0], 'p50_mib': median(values),
            'p95_mib': p95, 'max_mib': values[-1],
            'p50_cluster_ci95_mib': [resampled[tail], resampled[-tail - 1]] if resampled else None}


def _summary(rows):
    known = [row for row in rows if row['peak']]
    waits = [row for row in rows if row.get('admission') and row['admission']['wait_count']]
    definite = [row['id'] for row in known if row['peak']['growth_lower_bytes'] > row['estimated_growth_bytes'] + BUFFER]
    possible = [row['id'] for row in known if row['id'] not in definite and
                row['peak']['growth_upper_bytes'] > row['estimated_growth_bytes'] + BUFFER]
    return {'offered': len(rows), 'evaluated_with_peak_bounds': len(known), 'without_peak_bounds': len(rows) - len(known),
            'failed_evaluations_with_peak_bounds': [row['id'] for row in known if row['outcome'] != 'completed'],
            'exact_new_watermark': sum(row['peak']['new_lifetime_watermark'] for row in known),
            'result_counts': dict(Counter(row['outcome'] for row in rows)),
            'signed_error_actual_minus_forecast_lower': _distribution(known, 'growth_lower_bytes'),
            'signed_error_actual_minus_forecast_upper': _distribution(known, 'growth_upper_bytes'),
            'confirmed_underestimates_above_buffer': definite, 'unresolved_underestimates_above_buffer': possible,
            'waited_on_admission': len(waits),
            'avoidable_waits_under_observed_peak_bounds': [row['id'] for row in waits if
                row.get('counterfactual_wait') == 'avoidable_under_observed_peak_bounds'],
            'unresolved_waits': [row['id'] for row in waits if
                row.get('counterfactual_wait') != 'avoidable_under_observed_peak_bounds']}


def measure(plan, timeout):
    from phase1.cpu_topology import cache_topology, cpu_pool_sets
    from phase1.planner import Planner

    topology = cache_topology()
    group_sizes = tuple(map(len, topology.groups))
    threads = min(group_sizes, default=1)
    slots = sum(size // threads for size in group_sizes) or 1
    cpus = tuple(cpu for group in cpu_pool_sets(slots, threads, topology=topology) for cpu in group)
    blocks = []
    payloads = _payloads(plan)
    with Planner(slots=slots, threads_per_job=threads, cpus=cpus, allocator_role='part') as planner:
        guard, admission = planner._commit_guard, planner._commit_admission
        if guard is None or admission is None or admission.headroom_bytes != BUFFER:
            raise RuntimeError('D9 vereist de gewone geïntegreerde Windows-route met de bestaande 8 MiB-buffer')
        count = len(planner.workers)
        for offset in range(0, len(plan), count):
            block = _evaluate_wave(planner, plan[offset:offset + count], payloads[offset:offset + count], offset, timeout)
            _mark_waits(block, guard.limit_bytes)
            blocks.append(block)
            if (offset // count + 1) % 10 == 0:
                print(f'D9 {min(offset + count, len(plan))}/{len(plan)}', flush=True)
        limits = guard.limit_event_count(wait_ms=25)
        cap = guard.limit_bytes
        profile = {'requested': planner.allocator.requested, 'active': planner.allocator.profile,
                   'strategy': planner.allocator.strategy, 'worker_slots': count, 'threads': threads}
    rows = [row for block in blocks for row in block['cases']]
    eligible = Counter(row['family'] for row in rows if row['peak'])
    return {'plan': plan, 'blocks': blocks, 'acceptance': {'at_least_200_evaluated': sum(eligible.values()) >= RULE['min_evaluations'],
                'all_nist20_evaluated': eligible['nist'] == RULE['heavy_models'],
                'at_least_50_distinct_voron_evaluated': eligible['voron'] >= RULE['min_voron_parts'],
                'ordinary_zero_windows_refusals': limits <= RULE['max_normal_windows_refusals']}, 'windows_limit_events': limits,
            'windows_limit_bytes': cap, 'buffer_bytes': BUFFER, 'allocator': profile,
            'summary': _summary(rows), 'by_family': {family: _summary([row for row in rows if row['family'] == family])
                for family in ('small', 'plate150', 'nist', 'voron')},
            'peak_scope': 'per-worker private commit, measured interval with Windows process watermark bounds',
            'wait_scope': 'replay the first admission attempt with bracketing samples and full per-job upper bounds'}


def _qualified_e10(path, commit):
    if path is None or not path.is_file():
        raise ValueError('Een formeel E10-resultaat voor de gewone route is verplicht')
    receipt_bytes = path.read_bytes()
    receipt = json.loads(receipt_bytes)
    if (receipt.get('audit_step') != 'e10' or receipt.get('dirty') is not False
            or receipt.get('git_commit') != commit
            or receipt.get('acceptance', {}).get('ordinary_route_qualified') is not True):
        raise ValueError('D9 start pas na kwalificatie van de gewone E10-route op dezelfde schone commit')
    return {'path': str(path.resolve()), 'sha256': sha256(receipt_bytes).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--nist', type=Path, required=True)
    parser.add_argument('--voron', type=Path, required=True)
    parser.add_argument('--e9', type=Path, default=ROOT / 'audit/results/e9.json')
    parser.add_argument('--phase52', type=Path, default=ROOT / 'audit/results/phase52.json')
    parser.add_argument('--e10-qualification', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=float, default=90.)
    parser.add_argument('--plan-only', action='store_true')
    options = parser.parse_args()
    if options.output.exists() or options.timeout <= 0:
        parser.error('Kies een nieuw uitvoerbestand en een positieve wachttijd')
    if options.plan_only:
        result = {'plan': plan_cases(options.nist, options.voron, options.e9, options.phase52), 'planned_only': True}
    else:
        from audit.formal import clean_commit

        commit = clean_commit()
        prerequisite = _qualified_e10(options.e10_qualification, commit)
        plan = plan_cases(options.nist, options.voron, options.e9, options.phase52)
        result = measure(plan, options.timeout)
        if commit != clean_commit() or prerequisite != _qualified_e10(options.e10_qualification, commit):
            raise RuntimeError('De werkboom of E10-herkomst veranderde tijdens de D9-proef')
        result.update({'git_commit': commit, 'dirty': False, 'audit_step': 'd9', 'e10_qualification': prerequisite})
    result.update({'run_id': options.run_id, 'source_receipt_sha256': SOURCE_RECEIPTS})
    with options.output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
