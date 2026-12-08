"""Exercise exact drawing planning, deduplication and cancellation on native bodies."""

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from multiprocessing import freeze_support, get_context
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder

from phase1.planner import PlannerCancelled
from phase2.joints import Pose
from phase2.storage import encode_body

from . import drawing
from .drawing import (Anchor, DimensionSpec, DrawingCancelled, DrawingOccurrence, DrawingSource, Section,
                      ViewSpec, drawing_planner, evaluate_drawing)


def _design():
    shape = BRepPrimAPI_MakeBox(10, 12, 14).Shape()
    placements = (DrawingOccurrence('body', 'box', Pose(), (0, 0, 0, 10, 12, 14)),
                  DrawingOccurrence('occluder', 'box', Pose((5, 4, 3)), (0, 0, 0, 10, 12, 14)))
    source = DrawingSource(1, placements, lambda _: shape)
    views = [ViewSpec(f'view-{index}', direction, (0, 0, 1)) for index, direction in enumerate(
        ((1, 0, 0), (1, 1, 0), (0, 1, 0), (-1, 1, 0), (-1, 0, 0),
         (-1, -1, 0), (0, -1, 0), (1, -1, 0)), 1)]
    views.append(replace(views[0], id='duplicate', origin=(20, 30)))
    views.append(replace(views[0], id='section', section=Section((7, 0, 0), (1, 0, 0))))
    dimensions = (DimensionSpec('width', 'view-3', Anchor('body', 'min_x'), Anchor('body', 'max_x')),)
    return source, tuple(views), dimensions


class _RevokeProjection:
    def __init__(self, planner):
        self.planner = planner

    def map_jobs(self, payloads, *, cancel):
        revoked = False

        def revoke_after_first():
            nonlocal revoked
            yield next(payloads)
            revoked = True

        return self.planner.map_jobs(revoke_after_first(), cancel=lambda: revoked)


class VerifyDrawingPlanner(unittest.TestCase):
    def test_cancel_four_running_hlr_jobs_releases_every_lease_and_slot(self):
        if drawing._projection_plan().slots != 4:
            self.skipTest('Four physical drawing slots are required')
        cylinder = BRepPrimAPI_MakeCylinder(2, 12).Shape()
        encoded = {'cylinder': encode_body(cylinder)}
        grid = tuple(('cylinder', (2.5 * (i % 16), 2.5 * (i // 16), 0), Pose().rotation)
                     for i in range(256))
        view = ViewSpec('isometric', (1, 1, 1), (0, 0, 1))
        basis = drawing._basis(view)
        heavy = grid, encoded, basis, view, .01
        fresh = grid[:1], encoded, basis, view, .01
        expected = drawing._project_exact(grid[:1], lambda _: cylinder, basis, view, .01)

        def wait_until(condition, description):
            deadline = monotonic() + 60
            while not condition():
                self.assertLess(monotonic(), deadline, description)
                sleep(.005)

        with TemporaryDirectory(prefix='opus-four-hlr-') as tmp:
            ledger = Path(tmp) / 'budget.sqlite'
            with patch('phase1.compute_budget._budget_path', return_value=ledger), drawing_planner() as pool:
                # Read the ledger directly so observing it cannot itself reclaim a lease.
                def leases():
                    with closing(sqlite3.connect(ledger)) as db:
                        return db.execute('SELECT count(*), coalesce(sum(cpu_slots),0), '
                                          'coalesce(sum(memory_bytes),0) FROM jobs WHERE granted=1').fetchone()

                revoked, tickets = Event(), []
                submit = pool.submit

                def record(payload, **options):
                    ticket = submit(payload, **options)
                    tickets.append(ticket)
                    return ticket

                with patch.object(pool, 'submit', record), ThreadPoolExecutor(1) as caller:
                    old = caller.submit(pool.map_jobs, [heavy] * 4, cancel=revoked.is_set, interactive=True)
                    try:
                        wait_until(lambda: len(tickets) == 4 and all(
                            t.phase_marks and t.phase_marks[-1][0] == 'drawing_hlr' and not t.phase_marks[-1][3]
                            for t in tickets), 'The four workers did not overlap inside native HLR')
                        occupied = leases()
                        self.assertEqual(occupied[:2], (4, 4))
                        self.assertGreater(occupied[2], 0)
                    finally:
                        revoked.set()
                    with self.assertRaises(PlannerCancelled):
                        old.result(timeout=10)
                    revoked.clear()  # a client may reuse its cancellation flag immediately

                for ticket in tickets:
                    with self.assertRaises(PlannerCancelled):
                        ticket.result(timeout=15)
                wait_until(lambda: leases() == (0, 0, 0), 'Revoked projections retained CPU or memory')
                self.assertTrue(pool.healthy)
                replacements = [submit(fresh, worker_slot=slot, interactive=True, cancel=revoked.is_set)
                                for slot in range(4)]
                results = [ticket.result(timeout=60) for ticket in replacements]
                self.assertEqual([result['worker_slot'] for result in results], list(range(4)))
                self.assertEqual(len({result['worker_pid'] for result in results}), 4)
                for result in results:
                    self.assertEqual(result['lines'], expected)
                self.assertEqual(leases(), (0, 0, 0))
                hard_stops = [t.cancel_report['worker_cleanup'] for t in tickets
                              if t.cancel_report['worker_cleanup'].get('hard')]
                for report in hard_stops:
                    self.assertLessEqual(report['worker_exit_ns'], report['lease_released_ns'])
                    self.assertNotEqual(report['old_pid'], report['new_pid'])
                self.assertTrue(hard_stops, 'The fixture must exercise replacement during native HLR')
                print(f'Four-slot HLR cancellation: leases before={occupied}, after=(0, 0, 0), '
                      f'hard stops={len(hard_stops)}, fresh exact results={len(results)}', flush=True)

    def test_independent_exact_projections_keep_scope_and_revision(self):
        source, views, dimensions = _design()
        serial = evaluate_drawing(source, views, dimensions, planner=False)
        with drawing_planner() as planner:
            if not planner:
                self.skipTest('No process slots available on this hardware')
            planned = evaluate_drawing(source, views, dimensions, planner=planner)
            self.assertEqual(planned.profile['planner_mode'], 'process')
            self.assertEqual(planned.profile['planner_jobs'], 9)
            self.assertEqual(planned.profile['hlr_calls'], 9)
            self.assertEqual(planned.profile['geometry_cache_hits'], 1)
            self.assertEqual(planned.views, serial.views)
            self.assertEqual(planned.dimensions, serial.dimensions)
            self.assertIn('section', {line.kind for line in planned.views['section'].lines})
            updated = evaluate_drawing(replace(source, revision=2), views, dimensions,
                                       previous=planned, planner=planner)
            self.assertEqual(updated.revision, 2)
            self.assertEqual(updated.profile['hlr_calls'], 0)
            self.assertEqual(updated.reused_views, tuple(view.id for view in views))

    def test_cancelled_batch_discards_output_and_can_retry(self):
        source, views, dimensions = _design()
        baseline = evaluate_drawing(source, views, dimensions, planner=False)
        changed = tuple(replace(view, tangent_edges=True) for view in views)
        original = baseline.data()
        with drawing_planner() as planner:
            if not planner:
                self.skipTest('No process slots available on this hardware')
            with self.assertRaises(DrawingCancelled):
                evaluate_drawing(replace(source, revision=2), changed, dimensions, previous=baseline,
                                 planner=_RevokeProjection(planner))
            self.assertEqual(baseline.data(), original)
            retry = evaluate_drawing(replace(source, revision=2), changed, dimensions, previous=baseline,
                                     planner=planner)
            serial = evaluate_drawing(replace(source, revision=2), changed, dimensions, planner=False)
            self.assertEqual(retry.views, serial.views)
            self.assertEqual(retry.dimensions, serial.dimensions)

    def test_daemon_workbench_draws_via_desktop_owned_workers(self):
        from phase1.model import new_document
        from phase1.storage import save
        from . import app
        from .vault import Vault
        from .workbench import DrawingPlan, SheetPlan, prepare_drawing

        slots = app._projection_plan().slots
        if slots < 2:
            self.skipTest('No process slots available on this hardware')
        _, views, _ = _design()
        plan = DrawingPlan('Workstation', (SheetPlan('A01', 'Sheet', views[:-1]),))
        with TemporaryDirectory(prefix='opus-projection-planner-') as folder:
            vault = Vault(Path(folder) / 'vault.sqlite')
            part = save(new_document(), Path(folder) / 'workpiece.opus')
            revision = vault.pin(part, 'Workpiece')
            serial = prepare_drawing(vault, revision, plan, planner=False)
            context = get_context('spawn')
            jobs, answers, requests, responses = (context.Queue() for _ in range(4))
            channels = requests, responses
            latest = context.RawValue('q', 1)
            stopped, started = Event(), Event()

            @contextmanager
            def track_pool():
                with drawing_planner() as planner:
                    if planner:
                        started.set()
                    yield planner

            worker = context.Process(target=app._serve,
                                     args=(vault.path, jobs, answers, latest, channels, slots), daemon=True)
            bridge = Thread(target=app._project_from_desktop, args=(channels, latest, stopped), daemon=True)
            worker.start()
            try:
                with patch.object(app, 'drawing_planner', track_pool):
                    bridge.start()
                    jobs.put((1, 'render', revision, plan, ()))
                    first = answers.get(timeout=20)
                    self.assertEqual(first[:2], (1, 'preview'), first)
                    exact = answers.get(timeout=20)
                    self.assertEqual(exact[:4], (1, 'exact', revision, plan), exact)
                    self.assertTrue(started.is_set())
                    self.assertEqual(exact[4], serial.sheets)
            finally:
                latest.value += 1
                stopped.set()
                jobs.put(None)
                worker.join(3)
                if worker.is_alive():
                    worker.terminate()
                    worker.join(3)
                worker.close()
                bridge.join(3)
                for queue in (jobs, answers, *channels):
                    queue.cancel_join_thread()
                    queue.close()
            self.assertFalse(bridge.is_alive())


if __name__ == '__main__':
    freeze_support()
    unittest.main()
