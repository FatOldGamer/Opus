"""Verify planner priority, failure handling and exact part execution."""

from contextlib import ExitStack
from multiprocessing import freeze_support
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter_ns, sleep
import unittest

from .planner import Planner, PlannerCancelled, PlannerError, available_physical_cpus, local_plan


RESULT_TIMEOUT = 15


def _stub_worker(connection, threads, cpus):
    with connection:
        connection.send(('ready', {'threads': threads, 'cpus': cpus}))
        while (request := connection.recv()) is not None:
            identifier, (action, value) = request
            if action == 'error':
                connection.send(('error', identifier, 'controlled job failure'))
                continue

            started = perf_counter_ns()
            connection.send(('started', identifier, started))
            if action in ('hold', 'crash'):
                deadline = monotonic() + RESULT_TIMEOUT
                while not Path(value).is_file():
                    if monotonic() >= deadline:
                        connection.send(('error', identifier, 'controlled worker gate timed out'))
                        break
                    sleep(.005)
                else:
                    if action == 'crash':
                        os._exit(7)
                    connection.send(('result', identifier, {'value': value}))
                continue
            connection.send(('result', identifier, {'value': value}))


def _startup_error(connection, threads, cpus):
    with connection:
        connection.send(('startup_error', 'controlled startup failure'))


def _planner(target=_stub_worker):
    return Planner(slots=1, threads_per_job=1, cpus=(0,), worker_target=target,
                   job_timeout=RESULT_TIMEOUT, budget=False)


class VerifyPlanner(unittest.TestCase):
    def test_distinct_planners_share_resources_and_cancel_before_worker_start(self):
        from threading import Event

        from .compute_budget import ComputeBudget

        with TemporaryDirectory() as directory, ExitStack() as cleanup:
            folder = Path(directory)
            budget = ComputeBudget(2, 64, path=folder / 'shared.sqlite')
            cleanup.callback(budget.close)
            cpus = available_physical_cpus()
            first_cpu, second_cpu = cpus[:2] if len(cpus) >= 2 else (0, 2)
            with (
                Planner(slots=1, threads_per_job=1, cpus=(first_cpu,), worker_target=_stub_worker,
                        budget=budget, scratch_bytes=48, job_timeout=RESULT_TIMEOUT) as first,
                Planner(slots=1, threads_per_job=1, cpus=(second_cpu,), worker_target=_stub_worker,
                        budget=budget, scratch_bytes=48, job_timeout=RESULT_TIMEOUT) as second,
            ):
                gate = folder / 'release'
                running = first.submit(('hold', str(gate)))
                running.started.result(timeout=RESULT_TIMEOUT)
                try:
                    cancelled = Event()
                    waiting = second.submit(('return', 2), interactive=True, cancel=cancelled.is_set)
                    expires = monotonic() + RESULT_TIMEOUT
                    while not (snapshot := budget.snapshot())['waiting_interactive'] and monotonic() < expires:
                        sleep(.01)
                    self.assertEqual(snapshot['memory_bytes_reserved'], 48)
                    self.assertEqual(snapshot['cpu_slots_used'], 1)
                    self.assertEqual(snapshot['waiting_interactive'], 1)
                    self.assertFalse(waiting.started.done())
                    cancelled.set()
                    with self.assertRaises(PlannerCancelled):
                        waiting.result(timeout=RESULT_TIMEOUT)
                finally:
                    gate.touch()
                running.result(timeout=RESULT_TIMEOUT)
                self.assertEqual(second.submit(('return', 3)).result(timeout=RESULT_TIMEOUT)['value'], 3)
            self.assertEqual(budget.snapshot()['memory_bytes_reserved'], 0)

    def test_one_job_stays_inline_and_a_map_returns_input_order(self):
        self.assertEqual(local_plan(1).mode, 'inline')
        with Planner(slots=2, threads_per_job=1, cpus=available_physical_cpus()[:2],
                     worker_target=_stub_worker, budget=False) as planner:
            mapped = planner.map_jobs(('return', number) for number in range(9))
            self.assertEqual([item['value'] for item in mapped], list(range(9)))

    def test_cancelled_map_cannot_return_a_partial_result(self):
        with TemporaryDirectory() as directory, Planner(
            slots=2, threads_per_job=1, cpus=available_physical_cpus()[:2],
            worker_target=_stub_worker, job_timeout=None, budget=False,
        ) as planner:
            gate = Path(directory) / 'release'
            expires = monotonic() + .10
            try:
                with self.assertRaises(PlannerCancelled):
                    planner.map_jobs((('hold', str(gate)), ('return', 2)), cancel=lambda: monotonic() >= expires)
            finally:
                gate.touch()
            self.assertEqual(planner.map_jobs((('return', 3),))[0]['value'], 3)

    def test_slot_affinity_and_cancelled_queue_capacity(self):
        with TemporaryDirectory() as directory, Planner(
            slots=2, threads_per_job=1, cpus=available_physical_cpus()[:2], worker_target=_stub_worker,
            max_pending=1, job_timeout=RESULT_TIMEOUT, budget=False,
        ) as planner:
            gate = Path(directory) / 'release'
            running = planner.submit(('hold', str(gate)), worker_slot=0)
            try:
                running.started.result(timeout=RESULT_TIMEOUT)
                obsolete = planner.submit(('return', 'obsolete'), interactive=True, worker_slot=0)
                self.assertTrue(obsolete.cancel())
                foreground = planner.submit(('return', 'foreground'), interactive=True, worker_slot=0)
                batch = planner.submit(('return', 'batch'), worker_slot=1)
                self.assertEqual(batch.result(timeout=RESULT_TIMEOUT)['worker_slot'], 1)
                self.assertFalse(foreground.started.done())
            finally:
                gate.touch()
            self.assertEqual(foreground.result(timeout=RESULT_TIMEOUT)['worker_slot'], 0)

    def test_abort_running_releases_an_unbounded_slot(self):
        with TemporaryDirectory() as directory, Planner(
            slots=1, threads_per_job=1, cpus=(0,), worker_target=_stub_worker, job_timeout=None,
        ) as planner:
            gate = Path(directory) / 'release'
            running = planner.submit(('hold', str(gate)))
            running.started.result(timeout=RESULT_TIMEOUT)
            planner.close(abort_running=True)
            self.assertFalse(planner.healthy)
            with self.assertRaises(PlannerError):
                running.result(timeout=RESULT_TIMEOUT)

    def test_foreground_passes_batch_and_pending_work_can_be_cancelled(self):
        with TemporaryDirectory() as directory, _planner() as planner:
            gate = Path(directory) / 'release'
            running = planner.submit(('hold', str(gate)))
            try:
                running.started.result(timeout=RESULT_TIMEOUT)
                batch = planner.submit(('return', 'batch'))
                cancelled = planner.submit(('return', 'cancelled'))
                foreground = planner.submit(('return', 'foreground'), interactive=True)
                self.assertTrue(cancelled.cancel())
                self.assertTrue(cancelled.started.cancelled())
                self.assertFalse(running.cancel())
                self.assertFalse(foreground.started.done())
            finally:
                gate.touch()

            first = running.result(timeout=RESULT_TIMEOUT)
            priority = foreground.result(timeout=RESULT_TIMEOUT)
            later = batch.result(timeout=RESULT_TIMEOUT)
            self.assertTrue(cancelled.cancelled())
            self.assertEqual(priority['priority'], 'interactive')
            self.assertEqual(priority['value'], 'foreground')
            self.assertEqual(later['value'], 'batch')
            self.assertLessEqual(first['received_ns'], priority['dispatched_ns'])
            self.assertLessEqual(priority['received_ns'], later['dispatched_ns'])

    def test_an_ordinary_job_error_leaves_the_planner_available(self):
        with _planner() as planner:
            failed = planner.submit(('error', None))
            valid = planner.submit(('return', 173))
            with self.assertRaisesRegex(PlannerError, 'controlled job failure'):
                failed.result(timeout=RESULT_TIMEOUT)
            with self.assertRaisesRegex(PlannerError, 'controlled job failure'):
                failed.started.result(timeout=RESULT_TIMEOUT)
            self.assertEqual(valid.result(timeout=RESULT_TIMEOUT)['value'], 173)

    def test_worker_exit_fails_active_and_pending_tickets(self):
        with TemporaryDirectory() as directory, _planner() as planner:
            gate = Path(directory) / 'release'
            running = planner.submit(('crash', str(gate)))
            try:
                running.started.result(timeout=RESULT_TIMEOUT)
                pending = (planner.submit(('return', 'batch')),
                           planner.submit(('return', 'foreground'), interactive=True))
            finally:
                gate.touch()

            for ticket in (running, *pending):
                with self.assertRaisesRegex(PlannerError, 'gestopt'):
                    ticket.result(timeout=RESULT_TIMEOUT)
            for ticket in pending:
                with self.assertRaisesRegex(PlannerError, 'gestopt'):
                    ticket.started.result(timeout=RESULT_TIMEOUT)
            with self.assertRaisesRegex(PlannerError, 'gestopt'):
                planner.submit(('return', 'after crash'))

    def test_startup_failure_rejects_new_jobs(self):
        planner = _planner(_startup_error)
        with self.assertRaisesRegex(PlannerError, 'controlled startup failure'):
            with planner:
                self.fail('The planner accepted a worker that failed to start')
        with self.assertRaises(PlannerError):
            planner.submit(('return', None))

    def test_default_worker_matches_direct_and_incremental_part(self):
        from . import fixtures, model
        from .planner_worker import PartJob, _brep

        cases = fixtures.plate_cases(3)
        original, edited = cases['baseline'], cases['early_width']
        direct = model.evaluate(edited)
        fixtures.plate_oracle(direct, 3, width=1201)
        with Planner(slots=1, threads_per_job=1, cpus=available_physical_cpus()[:1] or None) as planner:
            planner.submit(original).result(timeout=RESULT_TIMEOUT)
            incremental = planner.submit(PartJob(edited, previous_document=original, include_brep=True),
                                         interactive=True).result(timeout=RESULT_TIMEOUT)
            fresh = planner.submit(PartJob(edited, include_brep=True)).result(timeout=RESULT_TIMEOUT)
        for result in (incremental, fresh):
            self.assertEqual(result['measure'], direct.measure)
            self.assertEqual(result['brep'], _brep(direct.stage))
            self.assertEqual(result['reference_ancestry'], direct.stage.ancestry['references'])


if __name__ == '__main__':
    freeze_support()
    unittest.main()
