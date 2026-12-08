"""Profile the registered Opus drawing action under ordinary and shared-core load."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import sha256
import json
from multiprocessing import freeze_support, get_context
from os import environ
from pathlib import Path
from random import Random
from statistics import median
from subprocess import check_output
from time import perf_counter_ns, process_time_ns
from unittest.mock import patch
from zipfile import ZipFile

from phase1.cpu_topology import set_affinity
from phase1.planner import Planner
from phase1.planner_worker import _serve
from phase3 import drawing, workbench
from .benchmark import _measure
from .contracts import DRAWING, canonical_json
from .opus_adapter import prepare_opus
from .run_inventor_full_baseline import ROOT, SOURCE, clean_commit, save, sha
from .statistics import percentile


SEED = 1729
RESAMPLES = 5000
REFERENCE = ROOT / 'audit/results/inventor-drawing-baseline-r19.zip'
REPLAY_SOURCES = ('phase4/diagnose_drawing_workers.py', 'phase4/opus_adapter.py', 'phase4/benchmark.py',
                  'phase4/contracts.py', 'phase3/workbench.py', 'phase3/drawing.py',
                  'phase1/planner.py', 'phase1/planner_worker.py', 'phase1/compute_budget.py')


def _worker_probe(threads):
    work = drawing._projection_worker(threads)

    def run(payload, announce, *, cancel=None):
        phases = {'decode_ms': 0.0, 'hlr_ms': 0.0}

        def timed(operation, phase):
            def invoke(*args, **kwargs):
                started = perf_counter_ns()
                result = operation(*args, **kwargs)
                phases[phase] += (perf_counter_ns() - started) / 1e6
                return result
            return invoke

        def begin():
            phases['project_started_ns'] = announce()
            phases['cpu_started_ns'] = process_time_ns()
            return phases['project_started_ns']

        with (patch.object(drawing, 'decode_body', timed(drawing.decode_body, 'decode_ms')),
              patch.object(drawing, '_hlr', timed(drawing._hlr, 'hlr_ms'))):
            result = work(payload, begin, cancel=cancel)
            phases['worker_cpu_ms'] = (process_time_ns() - phases.pop('cpu_started_ns')) / 1e6
        return {**result, **phases, 'probe_view': payload[3].id}

    return run


def _serve_probe(connection, threads, cpus):
    _serve(connection, threads, cpus, _worker_probe, stateless_cancel_errors=(drawing.DrawingCancelled,))


def _contender(connection, stop, cpu):
    binding = set_affinity((cpu,))
    connection.send(binding)
    while connection.recv():
        started = perf_counter_ns()
        cpu_started = process_time_ns()
        connection.send(started)
        deadline = started + 15_000_000_000
        state = iterations = 0
        while not stop.is_set() and perf_counter_ns() < deadline:
            for _ in range(4096):
                state = (state * 1664525 + 1013904223) & 0xFFFFFFFF
            iterations += 4096
        connection.send({'started_ns': started, 'ended_ns': perf_counter_ns(),
                         'cpu_ms': (process_time_ns() - cpu_started) / 1e6, 'iterations': iterations})


def _receipt(connection):
    if not connection.poll(10):
        raise TimeoutError('No response from the bounded diagnostic contender')
    return connection.recv()


def _qualify_load(load, start_ns, duration_ms):
    end_ns = start_ns + round(duration_ms * 1e6)
    overlap_ms = max(0, min(end_ns, load['ended_ns']) - max(start_ns, load['started_ns'])) / 1e6
    outside_ms = (load['ended_ns'] - load['started_ns']) / 1e6 - overlap_ms
    # One single-threaded contender cannot accrue more CPU time than wall time
    # outside the action. Subtract all of it to bound CPU work inside the action.
    cpu_floor_ms = load['cpu_ms'] - outside_ms
    if overlap_ms < duration_ms * .98 or load['iterations'] <= 0 or cpu_floor_ms <= 0:
        raise ValueError('The contender did not demonstrate CPU work during the timed action')
    return overlap_ms, cpu_floor_ms


def _defender():
    shell = Path(environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    command = ('$s=Get-MpComputerStatus -ErrorAction Stop; '
               '[pscustomobject]@{realtime=[bool]$s.RealTimeProtectionEnabled;'
               'tamper=[bool]$s.IsTamperProtected}|ConvertTo-Json -Compress')
    status = json.loads(check_output([str(shell), '-NoProfile', '-NonInteractive', '-Command', command],
                                     text=True, timeout=60))
    if status['realtime'] is not True:
        raise RuntimeError('This Opus-only diagnostic runs with real-time protection enabled')
    return {'utc': datetime.now(timezone.utc).isoformat(), **status}


def _interval(values):
    rng = Random(SEED)
    draws = [median(rng.choices(values, k=len(values))) for _ in range(RESAMPLES)]
    return {'median': median(values), 'interval_95': [percentile(draws, .025), percentile(draws, .975)]}


def _metrics(row, batch, start, tickets):
    jobs = [{k: v for k, v in job.items() if k != 'lines'} for job in batch['jobs']]
    if len(jobs) != 24 or row['diagnostics']['planner_slots'] != 4:
        raise ValueError('The registered four-slot, 24-projection path was not exercised')
    for job in jobs:
        attempts = tickets[job['submitted_ns']].startup_attempts
        job['startup_attempts'] = attempts
        job['queue_ms'] = (job['dispatched_ns'] - job['submitted_ns']) / 1e6
        job['dispatch_to_compute_ms'] = (job['project_started_ns'] - job['dispatched_ns']) / 1e6
        job['return_ms'] = (job['received_ns'] - job['end_ns']) / 1e6
    return {'action_start_ns': start, 'wall_ms': row['duration_ms'], 'exact_ms': row['diagnostics']['exact_ms'],
            'layout_ms': row['diagnostics']['layout_ms'], 'projection_batch_ms': batch['wall_ms'],
            'body_encode_ms': batch['body_encode_ms'],
            'worker_span_ms': (max(j['end_ns'] for j in jobs) - min(j['project_started_ns'] for j in jobs)) / 1e6,
            'worker_wall_sum_ms': sum(j['projection_ms'] for j in jobs),
            'worker_cpu_sum_ms': sum(j['worker_cpu_ms'] for j in jobs),
            'worker_hlr_sum_ms': sum(j['hlr_ms'] for j in jobs),
            'worker_decode_sum_ms': sum(j['decode_ms'] for j in jobs),
            'median_budget_wait_ms': median(j['resource_wait_ms'] for j in jobs),
            'median_dispatch_to_compute_ms': median(j['dispatch_to_compute_ms'] for j in jobs),
            'median_return_ms': median(j['return_ms'] for j in jobs),
            'max_budget_wait_ms': max(j['resource_wait_ms'] for j in jobs),
            'diagnostics': row['diagnostics'], 'evidence_sha256': row['evidence_sha256'], 'jobs': jobs}


def _run(output, blocks):
    commit = clean_commit()
    protection_start = _defender()
    output.mkdir()
    fixture_sha = sha(SOURCE)
    seals = {'git_commit': commit, 'dirty': False, 'fixture_sha256': fixture_sha,
             'reference_zip_sha256': sha(REFERENCE), 'source_sha256': {s: sha(ROOT / s) for s in REPLAY_SOURCES}}
    with ZipFile(REFERENCE) as reference:
        qualification = json.loads(reference.read('proof/qualification.json'))
        witness = json.loads(reference.read('proof/opus-qualification-witness.json'))
    recorded = qualification['rows']['opus']
    if fixture_sha != recorded['fixture_sha256']:
        raise ValueError('The Opus assembly differs from r19')
    edited = {key: value for key, value in witness.items() if key != 'baseline'}
    edited_sha = sha256(canonical_json(edited).encode('utf-8')).hexdigest()
    settings = drawing._projection_plan()
    if settings.slots != 4 or len(settings.cpus) != 4:
        raise ValueError('The host does not provide the registered four drawing slots')
    context = get_context('spawn')
    stop = context.Event()
    connections = []
    processes = []
    project = drawing._projection_results
    encode = drawing.encode_body
    submit = Planner.submit
    update = workbench.prepare_open_drawing
    batches = []
    tickets = {}
    measured = []
    mode = ''
    action_start = None

    def start_action():
        nonlocal action_start
        batches.clear()
        tickets.clear()
        if mode == 'B':
            stop.clear()
            for connection in connections:
                connection.send(True)
            for connection in connections:
                _receipt(connection)
        action_start = perf_counter_ns()
        return action_start

    def finish_action(*args, **kwargs):
        try:
            return update(*args, **kwargs)
        finally:
            stop.set()

    def projections(jobs, load_shape, planner, cancel):
        if planner and len(jobs) == 24:
            assigned = {cpu for worker in planner.workers for cpu in worker['assigned_cpus']}
            if assigned != set(settings.cpus):
                raise ValueError('The drawing pool is not bound to the CPUs used by the experiment')
        body_encode_ns = 0

        def encode_probe(*args, **kwargs):
            nonlocal body_encode_ns
            entered = perf_counter_ns()
            result = encode(*args, **kwargs)
            body_encode_ns += perf_counter_ns() - entered
            return result

        start = perf_counter_ns()
        with patch.object(drawing, 'encode_body', encode_probe):
            results, slots = project(jobs, load_shape, planner, cancel)
        batches.append({'wall_ms': (perf_counter_ns() - start) / 1e6, 'body_encode_ms': body_encode_ns / 1e6,
                        'jobs': list(results.values())})
        return results, slots

    def submit_probe(planner, payload, **kwargs):
        ticket = submit(planner, payload, **kwargs)
        tickets[ticket.submitted_ns] = ticket
        return ticket

    rng = Random(SEED)
    try:
        for cpu in settings.cpus:
            connection, child = context.Pipe()
            process = context.Process(target=_contender, args=(child, stop, cpu), daemon=True)
            processes.append(process)
            connections.append(connection)
            try:
                process.start()
            finally:
                child.close()
            if _receipt(connection) != 'process-mask':
                raise ValueError('The diagnostic contender did not pin to the drawing worker CPU')

        with ExitStack() as stack:
            stack.enter_context(patch.object(drawing, '_serve_projections', _serve_probe))
            stack.enter_context(patch.object(drawing, '_projection_results', projections))
            stack.enter_context(patch.object(Planner, 'submit', submit_probe))
            stack.enter_context(patch.object(workbench, 'prepare_open_drawing', finish_action))
            run = stack.enter_context(prepare_opus(DRAWING, output, SOURCE, sample_memory=True,
                                                   qualify_baseline=True, replay_changed_source=True,
                                                   action_gate=start_action))
            warm, _ = _measure(DRAWING, run, 0, 0, fixture_sha)
            if warm['status'] != 'ok' or warm['evidence_sha256'] != recorded['evidence_sha256']:
                raise ValueError(f'The exact warmup differs from r19: {warm.get("notes")}')
            for block in range(1, blocks + 1):
                order = ('A0', 'B', 'B', 'A1') if rng.randrange(2) else ('B', 'A0', 'A1', 'B')
                rows = []
                for position, mode in enumerate(order):
                    row, _ = _measure(DRAWING, run, block, position, fixture_sha)
                    if row['status'] != 'ok' or row['evidence_sha256'] != edited_sha:
                        raise ValueError(f'The exact action differs from r19: {row.get("notes")}')
                    batch, = batches
                    observation = {'arm': mode, **_metrics(row, batch, action_start, tickets)}
                    if mode == 'B':
                        load = [_receipt(connection) for connection in connections]
                        qualified = [_qualify_load(item, action_start, row['duration_ms']) for item in load]
                        observation.update(contenders=load, contender_overlap_ms=[x[0] for x in qualified],
                                           contender_cpu_inside_floor_ms=[x[1] for x in qualified])
                    rows.append(observation)
                if clean_commit() != commit:
                    raise RuntimeError('Worktree changed before the block was sealed')
                observed = {**seals, 'block': block, 'trials': rows}
                save(output / f'block-{block:02d}.json', observed)
                measured.append(observed)
                print(block, [(r['arm'], round(r['wall_ms'], 2)) for r in rows], flush=True)
    finally:
        stop.set()
        for connection in connections:
            try:
                connection.send(False)
            except (OSError, EOFError):
                pass
            connection.close()
        for process in processes:
            if process.pid is None:
                continue
            process.join(12)
            if process.is_alive():
                process.terminate()
                process.join()

    fields = ('wall_ms', 'exact_ms', 'projection_batch_ms', 'body_encode_ms', 'worker_span_ms', 'worker_wall_sum_ms',
              'worker_cpu_sum_ms', 'worker_hlr_sum_ms', 'worker_decode_sum_ms', 'median_budget_wait_ms',
              'median_dispatch_to_compute_ms', 'median_return_ms', 'max_budget_wait_ms')
    comparison = {}
    for field in fields:
        groups = [([r[field] for r in b['trials'] if r['arm'] != 'B'],
                   [r[field] for r in b['trials'] if r['arm'] == 'B']) for b in measured]
        comparison[field] = {'A_median': median(x for first, _ in groups for x in first),
                             'B_median': median(x for _, second in groups for x in second),
                             'B_minus_A': _interval([median(second) - median(first) for first, second in groups]),
                             'A1_minus_A0': _interval([a[1] - a[0] for a, _ in groups])}
    if clean_commit() != commit:
        raise RuntimeError('The worktree changed during the diagnostic')
    result = {**seals, 'edited_evidence_sha256': edited_sha,
              'defender_start': protection_start, 'defender_finish': _defender(),
              'cpu_targets': [cpu._asdict() for cpu in settings.cpus],
              'seed': SEED, 'bootstrap_resamples': RESAMPLES, 'blocks': measured, 'comparison': comparison}
    save(output / 'drawing-worker-probe.json', result)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--out', required=True, type=Path)
    cli.add_argument('--blocks', default=10, type=int, choices=range(1, 21))
    args = cli.parse_args()
    _run(args.out.resolve(), args.blocks)


if __name__ == '__main__':
    freeze_support()
    main()
