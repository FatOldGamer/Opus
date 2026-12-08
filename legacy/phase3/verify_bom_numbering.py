"""Reopen a single pinned STEP assembly across independent Python hash seeds."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from phase2.joints import Pose
from .drawing import ViewSpec
from .step import StepInstance, StepModel, StepProduct, write_step
from .vault import Vault
from .workbench import BalloonPlan, DrawingPlan, SheetPlan, prepare_drawing


def reopened_sheet(catalogue, revision):
    view = ViewSpec('top', (0, 0, -1), (0, 1, 0), origin=(60, 60))
    balloons = tuple(BalloonPlan(view.id, f'ROOT/{instance}', (25 + i*30, 95))
                     for i, instance in enumerate(('right', 'left', 'spare')))
    plan = DrawingPlan('Parts', (SheetPlan('sheet', 'Parts', (view,), balloons=balloons),))
    sheet, = prepare_drawing(Vault(catalogue), revision, plan, planner=False).sheets
    return {'rows': [(r.item, r.part_number, r.description, r.quantity) for r in sheet.bom],
            'balloons': [item.label for item in sheet.balloons]}


class StableBomNumbering(unittest.TestCase):
    def test_same_step_descriptions_across_process_starts(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'parts.step'
            catalogue = path.with_suffix('.db')
            model = StepModel((
                StepProduct('B', BRepPrimAPI_MakeBox(2., 3., 4.).Shape(), 'Montageplaat'),
                StepProduct('A', BRepPrimAPI_MakeBox(3., 3., 4.).Shape(), 'Montageplaat'),
                StepProduct('ROOT', children=(
                    StepInstance('right', 'B', Pose((12., 0., 0.))), StepInstance('left', 'A'),
                    StepInstance('spare', 'A', Pose((24., 0., 0.))))),
            ), ('ROOT',))
            write_step(path, model)
            revision = Vault(catalogue).pin(path, 'assembly')
            expected = {'rows': [['1', 'A', 'Montageplaat', 2], ['2', 'B', 'Montageplaat', 1]],
                        'balloons': ['2', '1', '1']}
            for seed in ('1', '4'):
                with self.subTest(seed=seed):
                    output = subprocess.check_output(
                        [sys.executable, '-B', '-m', 'phase3.verify_bom_numbering', '--reopen',
                         str(catalogue), str(revision.id)], cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, 'PYTHONHASHSEED': seed}, timeout=60, text=True)
                    self.assertEqual(json.loads(output.splitlines()[-1]), expected)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--reopen']:
        print(json.dumps(reopened_sheet(Path(sys.argv[2]), int(sys.argv[3]))))
    else:
        unittest.main()
