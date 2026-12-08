"""Verify machine-wide admission without an exact-geometry workload."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from math import ceil
from multiprocessing import freeze_support, get_context
from pathlib import Path
from random import Random
import sqlite3
from statistics import median
from subprocess import check_output
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, perf_counter_ns, sleep
from types import ModuleType
import unittest
from unittest.mock import patch

from .compute_budget import BudgetCancelled, BudgetError, BudgetTimeout, ComputeBudget


TIMEOUT = 10


def _wait_for(predicate):
    deadline = monotonic() + TIMEOUT
    while not predicate():
        if monotonic() >= deadline:
            raise TimeoutError('The budget verifier did not reach the expected checkpoint')
        sleep(.015)


def _request(path, name, priority, ready, finish, worker_pid=None):
    budget = ComputeBudget(2, 10, path=path)
    try:
        with budget.acquire(1, 5, cpus=(0,), priority=priority, timeout=TIMEOUT, worker_pid=worker_pid):
            ready.put(name)
            finish.wait(TIMEOUT)
    finally:
        budget.close()


def _park():
    sleep(TIMEOUT)


def _hold_process(finish):
    finish.wait(60)


def _join(process):
    process.join(2)
    if process.is_alive():
        process.terminate()
        process.join(TIMEOUT)


class VerifyComputeBudget(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.path = Path(temporary) / 'budget.sqlite'
        self.budget = ComputeBudget(2, 10, path=self.path)
        self.addCleanup(self.budget.close)
        self.context = get_context('spawn')

    def test_processor_group_identity_and_memory_are_independent_limits(self):
        with self.budget.acquire(1, 8, cpus=((1, 3),)) as first:
            self.assertEqual(first.cpus, ((1, 3),))
            with self.assertRaises(BudgetTimeout):
                self.budget.acquire(1, 0, cpus=((1, 3),), timeout=0)
            with self.assertRaises(BudgetTimeout):
                self.budget.acquire(1, 3, cpus=(3,), timeout=0)
            with self.budget.acquire(1, 2, cpus=(3,), timeout=0):
                self.assertEqual(self.budget.snapshot()['memory_bytes_reserved'], 10)
                self.assertEqual(self.budget.snapshot()['cpu_slots_used'], 2)
            with self.assertRaises(ValueError):
                self.budget.acquire(2, cpus=(3, (0, 3)), timeout=0)
            different = ComputeBudget(3, 10, path=self.path)
            self.addCleanup(different.close)
            with self.assertRaises(BudgetError):
                different.acquire(1, cpus=(5,), timeout=0)
        first.release()
        self.assertEqual(self.budget.snapshot()['running'], 0)

    def test_interactive_goes_before_queued_batch_in_other_processes(self):
        ready = self.context.Queue()
        clients = []
        try:
            with self.budget.acquire(1, 5, cpus=(0,)):
                for number, (name, priority) in enumerate((('batch-1', 'batch'), ('batch-2', 'batch'),
                                                           ('foreground', 'interactive')), 1):
                    finish = self.context.Event()
                    process = self.context.Process(target=_request, args=(self.path, name, priority, ready, finish))
                    process.start()
                    clients.append((name, process, finish))
                    _wait_for(lambda: self.budget.snapshot()['waiting'] == number)
                self.assertEqual(self.budget.snapshot()['waiting_interactive'], 1)
                # The blocked requests for core 0 leave disjoint core 1 usable.
                with self.budget.acquire(1, cpus=(1,), timeout=1):
                    self.assertEqual(self.budget.snapshot()['running'], 2)
            gates = {name: finish for name, _, finish in clients}
            for expected in ('foreground', 'batch-1', 'batch-2'):
                received = ready.get(timeout=TIMEOUT)
                self.assertEqual(received, expected)
                gates[received].set()
        finally:
            for _, process, finish in clients:
                finish.set()
                _join(process)
            ready.close()
            ready.join_thread()
        self.assertTrue(all(process.exitcode == 0 for _, process, _ in clients))
        self.assertEqual(self.budget.snapshot()['running'], 0)

    def test_cancelled_waiter_drops_its_request(self):
        cancelled = Event()
        with self.budget.acquire(1, cpus=(0,)), ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.budget.acquire, 1, cpus=((0, 0),), cancel=cancelled.is_set,
                                     timeout=TIMEOUT)
            try:
                _wait_for(lambda: self.budget.snapshot()['waiting'] == 1)
            finally:
                cancelled.set()
            with self.assertRaises(BudgetCancelled):
                pending.result(TIMEOUT)
            self.assertEqual(self.budget.snapshot()['waiting'], 0)

    def test_exited_waiter_cannot_block_the_next_request(self):
        ready, finish = self.context.Queue(), self.context.Event()
        with self.budget.acquire(1, cpus=(0,)):
            abandoned = self.context.Process(target=_request, args=(self.path, 'abandoned', 'interactive', ready,
                                                                    finish))
            abandoned.start()
            try:
                _wait_for(lambda: self.budget.snapshot()['waiting_interactive'] == 1)
                abandoned.terminate()
                abandoned.join(TIMEOUT)
                self.assertEqual(self.budget.snapshot()['waiting'], 0)
            finally:
                finish.set()
                _join(abandoned)
                ready.close()
                ready.join_thread()
        with self.budget.acquire(1, cpus=(0,), timeout=1):
            self.assertEqual(self.budget.snapshot()['running'], 1)

    def test_granted_resources_follow_live_native_process_after_owner_exits(self):
        ready = self.context.Queue()
        finish_owner = self.context.Event()
        runner = self.context.Process(target=_park)
        runner.start()
        owner = self.context.Process(target=_request, args=(self.path, 'started', 'batch', ready,
                                                            finish_owner, runner.pid))
        owner.start()
        try:
            self.assertEqual(ready.get(timeout=TIMEOUT), 'started')
            owner.terminate()
            owner.join(TIMEOUT)
            self.assertEqual(self.budget.snapshot()['running'], 1)
            with self.assertRaises(BudgetTimeout):
                self.budget.acquire(1, cpus=(0,), timeout=0)
            runner.terminate()
            runner.join(TIMEOUT)
            with self.budget.acquire(1, 5, cpus=(0,), timeout=1):
                self.assertEqual(self.budget.snapshot()['running'], 1)
        finally:
            if owner.is_alive():
                finish_owner.set()
            for process in (owner, runner):
                _join(process)
            ready.close()
            ready.join_thread()
        self.assertEqual(self.budget.snapshot()['running'], 0)

    def test_waiting_request_reuses_read_only_probes_and_records_its_grant(self):
        timing, released = {}, {}
        hold = self.budget.acquire(1, cpus=(0,))
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(self.budget.acquire, 1, cpus=(0,), priority='interactive',
                                     timeout=TIMEOUT, timing=timing)
            try:
                _wait_for(lambda: timing.get('read_probes', 0) >= 3)
                self.assertEqual(timing['write_attempts'], 1)
                self.assertGreater(timing['connections_reused'], 0)
            finally:
                hold.release()
            lease = pending.result(TIMEOUT)
            lease.release(timing=released)
        self.assertEqual(timing['write_attempts'], 2)
        self.assertGreaterEqual(timing['resource_denials'], 4)
        self.assertGreater(timing['commit_ns'], 0)
        self.assertGreater(timing['begin_wait_ns'], 0)
        self.assertGreater(timing['poll_sleep_ns'], 0)
        self.assertGreater(timing['ended_ns'], timing['started_ns'])
        self.assertEqual(released['write_attempts'], 1)
        self.assertGreater(released['commit_ns'], 0)
        self.assertGreater(released['ended_ns'], released['started_ns'])

    def test_closing_cached_handles_preserves_active_claims(self):
        other = ComputeBudget(2, 10, path=self.path)
        self.addCleanup(other.close)
        with self.budget.acquire(1, 5, cpus=(0,)):
            self.budget.close()
            self.assertEqual(other.snapshot()['running'], 1)
            with self.assertRaises(BudgetTimeout):
                other.acquire(1, cpus=(0,), timeout=0)
        self.assertEqual(other.snapshot()['running'], 0)
        with self.budget.acquire(1, cpus=(0,)):
            self.assertEqual(other.snapshot()['running'], 1)

    def test_inherited_owner_does_not_use_pooled_handles_or_release_a_lease(self):
        with self.budget.acquire(1, cpus=(0,)) as lease:
            with patch.object(self.budget, '_owner', 0):
                for operation in (lease.release, self.budget.snapshot, self.budget.close):
                    with self.assertRaisesRegex(BudgetError, 'huidige proces'):
                        operation()
            self.assertEqual(self.budget.snapshot()['running'], 1)
        self.assertEqual(self.budget.snapshot()['running'], 0)

    def test_writer_contention_is_reported_separately_from_resource_wait(self):
        timing = {}
        self.budget.snapshot()
        blocker = sqlite3.connect(self.path, isolation_level=None)
        try:
            blocker.execute('BEGIN IMMEDIATE')
            with ThreadPoolExecutor(max_workers=1) as workers:
                pending = workers.submit(self.budget.acquire, 1, cpus=(0,), priority='interactive',
                                         timeout=TIMEOUT, timing=timing)
                try:
                    _wait_for(lambda: timing.get('busy_retries', 0) >= 1)
                    self.assertGreater(timing['begin_wait_ns'], 0)
                    self.assertNotIn('commit_ns', timing)
                finally:
                    blocker.rollback()
                pending.result(TIMEOUT).release()
        finally:
            blocker.close()
        self.assertNotIn('resource_denials', timing)
        self.assertGreater(timing['commit_ns'], 0)


def _summarize(values):
    ordered = sorted(values)
    return {'samples': len(ordered), 'p50_ms': median(ordered) / 1e6,
            'p95_ms': ordered[ceil(.95 * len(ordered)) - 1] / 1e6}


def _paired_block_comparisons(rows, blocks):
    result = {}
    for arm in ('aa', 'candidate'):
        comparison = {}
        for key in ('grant_ns', 'release_ns', 'total_ns'):
            pairs = []
            for block in range(1, blocks + 1):
                reference, other = (median(row[key] for row in rows if row['block'] == block and row['arm'] == name)
                                    / 1e6 for name in ('a', arm))
                pairs.append({'block': block, 'reference_ms': reference, 'other_ms': other})
            changes = [pair['other_ms'] - pair['reference_ms'] for pair in pairs]
            random = Random(1729)
            boot = sorted(median(random.choices(changes, k=blocks)) for _ in range(5000))
            comparison[key] = {'paired_median_delta_ms': median(changes), 'interval95_ms': [boot[125], boot[4874]],
                               'block_medians': pairs}
        result[f'{arm}_minus_a'] = comparison
    return result


def _benchmark(baseline_revision, blocks, jobs):
    repository = Path(__file__).resolve().parents[1]
    commit = check_output(('git', 'rev-parse', '--verify', f'{baseline_revision}^{{commit}}'),
                          cwd=repository, text=True).strip()
    original = check_output(('git', 'show', f'{commit}:phase1/compute_budget.py'), cwd=repository)
    old_module = ModuleType('_opus_baseline_compute_budget')
    sys.modules[old_module.__name__] = old_module
    exec(compile(original, f'{commit}:phase1/compute_budget.py', 'exec'), old_module.__dict__)
    current = (repository / 'phase1/compute_budget.py').read_bytes()
    context = get_context('spawn')
    finish = context.Event()
    workers = [context.Process(target=_hold_process, args=(finish,)) for _ in range(2)]
    random = Random(1729)
    rows = []
    try:
        for process in workers:
            process.start()
        with TemporaryDirectory(prefix='opus-ledger-benchmark-') as directory:
            locations = {arm: Path(directory) / f'{arm}.sqlite' for arm in ('a', 'aa', 'candidate')}
            budgets = {arm: (ComputeBudget if arm == 'candidate' else old_module.ComputeBudget)(
                           8, 512 * 1024**2, path=path) for arm, path in locations.items()}
            try:
                # Check the prior client against the new client on the same ledger.
                legacy = old_module.ComputeBudget(8, 512 * 1024**2, path=locations['candidate'])
                with legacy.acquire(1, cpus=(0,), worker_pid=workers[0].pid):
                    with budgets['candidate'].acquire(1, cpus=(1,), worker_pid=workers[1].pid):
                        if legacy.snapshot()['cpu_slots_used'] != 2:
                            raise AssertionError('The two ledger versions did not report both live owners')
                for budget in budgets.values():
                    with budget.acquire(4, 8 * 1024**2, cpus=(0, 1, 2, 3), worker_pid=workers[0].pid):
                        pass
                for block in range(1, blocks + 1):
                    order = list(budgets)
                    random.shuffle(order)
                    for arm in order:
                        budget = budgets[arm]
                        for sample in range(jobs):
                            acquire, release = {}, {}
                            timing = {'timing': acquire} if arm == 'candidate' else {}
                            began = perf_counter_ns()
                            lease = budget.acquire(4, 8 * 1024**2, cpus=(0, 1, 2, 3), priority='interactive',
                                                   worker_pid=workers[sample % 2].pid, timeout=TIMEOUT, **timing)
                            acquired = perf_counter_ns()
                            if arm == 'candidate':
                                lease.release(timing=release)
                            else:
                                lease.release()
                            ended = perf_counter_ns()
                            rows.append({'block': block, 'arm': arm, 'sample': sample, 'grant_ns': acquired - began,
                                         'release_ns': ended - acquired, 'total_ns': ended - began,
                                         'grant_trace': acquire, 'release_trace': release})
                for budget in budgets.values():
                    if budget.snapshot()['cpu_slots_used']:
                        raise AssertionError('The benchmark left a live lease')
            finally:
                budgets['candidate'].close()
    finally:
        finish.set()
        for process in workers:
            if process.pid is not None:
                _join(process)
    overview = {arm: {key: _summarize(row[key] for row in rows if row['arm'] == arm)
                      for key in ('grant_ns', 'release_ns', 'total_ns')} for arm in locations}
    stages = {}
    for phase in ('grant_trace', 'release_trace'):
        traces = [row[phase] for row in rows if row['arm'] == 'candidate']
        stages[phase] = {key: _summarize(trace.get(key, 0) for trace in traces)
                         for key in ('connection_ns', 'read_ns', 'pid_check_ns', 'begin_wait_ns',
                                     'decision_ns', 'commit_ns', 'poll_sleep_ns')}
    return {'baseline_revision': commit, 'baseline_sha256': sha256(original).hexdigest(),
            'candidate_sha256': sha256(current).hexdigest(), 'sqlite': sqlite3.sqlite_version,
            'blocks': blocks, 'jobs_per_arm_per_block': jobs, 'seed': 1729,
            'mixed_legacy_and_candidate_ledger': True, 'summary': overview, 'candidate_stages': stages,
            'paired_block_comparisons': _paired_block_comparisons(rows, blocks), 'rows': rows}


def _benchmark_cli():
    from argparse import ArgumentParser

    parser = ArgumentParser(description='Measure the machine-local budget path with a baseline A/A control')
    parser.add_argument('--benchmark', required=True, metavar='BASELINE_GIT_REF')
    parser.add_argument('--blocks', type=int, default=24)
    parser.add_argument('--jobs', type=int, default=8)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if min(args.blocks, args.jobs) < 1:
        parser.error('Use positive block and job counts')
    if args.output is not None and args.output.exists():
        parser.error('Use a fresh output path')
    result = _benchmark(args.benchmark, args.blocks, args.jobs)
    if args.output is not None:
        with args.output.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(result, stream, indent=2)
            stream.write('\n')
    print(json.dumps({key: value for key, value in result.items() if key not in ('rows', 'paired_block_comparisons')},
                     indent=2))


if __name__ == '__main__':
    freeze_support()
    if any(arg == '--benchmark' or arg.startswith('--benchmark=') for arg in sys.argv[1:]):
        _benchmark_cli()
    else:
        unittest.main()
