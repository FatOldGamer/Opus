"""Verify that a failed balloon publication leaves the same desktop worker usable."""

from dataclasses import replace
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from phase1.allocator_settings import start_process
from phase2.fixtures import COLLISION_PAIR, collision_case
from phase2.storage import create
from .app import _serve
from .drawing import ViewSpec
from .vault import Vault
from .workbench import BalloonPlan, DrawingPlan, SheetPlan


class DrawingWorkerRecovery(unittest.TestCase):
    def test_removed_occurrence_then_valid_publication_in_same_process(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'blocks.opusasm'
            create(path, collision_case(35.))
            vault = Vault(path.with_suffix('.db'))
            revision = vault.pin(path, 'blocks')
            view = ViewSpec('top', (0, 0, -1), (0, 1, 0), origin=(55, 55))
            valid = BalloonPlan(view.id, COLLISION_PAIR[0], (85, 80))
            sheet = SheetPlan('detail', 'Detail', (view,), balloons=(valid,))
            wrong = replace(sheet, balloons=(replace(valid, occurrence='removed-occurrence'),))
            ctx = get_context('spawn')
            latest = ctx.RawValue('q', 1)
            jobs, answers = ctx.Queue(), ctx.Queue()
            worker = ctx.Process(target=_serve, args=(vault.path, jobs, answers, latest), daemon=True)
            try:
                start_process(worker)
                pid = worker.pid
                jobs.put((1, 'publish', revision, DrawingPlan('Blocks', (wrong,)), ('invalid', False, None)))
                token, status, rev, detail, sheets = answers.get(timeout=30)
                self.assertEqual((token, status, rev, sheets), (1, 'error', revision, None))
                for identity in (sheet.id, view.id, 'removed-occurrence'):
                    self.assertIn(repr(identity), detail)
                self.assertIsNone(vault.lookup('invalid'))
                self.assertTrue(worker.is_alive())

                latest.value = 2
                jobs.put((2, 'publish', revision, DrawingPlan('Blocks', (sheet,)), ('valid', False, None)))
                self.assertEqual(answers.get(timeout=30), (2, 'published', revision, 'valid', None))
                token, status, rev, _, sheets = answers.get(timeout=30)
                self.assertEqual((token, status, rev), (2, 'exact', revision))
                self.assertEqual(sheets[0].balloons[0].label, '1')
                self.assertTrue(vault.lookup('valid'))
                self.assertEqual(worker.pid, pid)
                jobs.put(None)
                worker.join(10)
                self.assertEqual(worker.exitcode, 0)
            finally:
                if worker.pid is not None and worker.is_alive():
                    worker.terminate()
                    worker.join(5)
                for channel in (jobs, answers):
                    channel.close()
                    channel.join_thread()


if __name__ == '__main__':
    unittest.main()
