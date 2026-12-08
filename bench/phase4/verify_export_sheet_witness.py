"""Verify the drawing qualification against the exact objects sent to PDF/DXF."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from phase2.fixtures import assembly
from phase2.model import Assembly
from phase2.storage import create
from phase3 import workbench
from phase3.fixtures import scoped_plan
from phase3.vault import Vault

from .contracts import DRAWING
from .opus_adapter import _balloon_targets, _drawing_witness, _export_sheets_sha256, prepare_opus


class ExportSheetWitnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name)
        cls.source = cls.directory / "fixture.opusasm"
        create(cls.source, assembly("small"))
        with Assembly(cls.source) as model:
            cls.plan = scoped_plan(model, ("m00000", "m00001"))
            cls.targets = _balloon_targets(model, cls.plan)
        vault = Vault(cls.directory / "vault")
        cls.prepared = workbench.prepare_drawing(vault, vault.pin(cls.source, "fixture"), cls.plan, planner=False)

    def test_each_export_mutation_is_rejected(self):
        sheets = self.prepared.sheets
        first, second = sheets
        original_digest = _export_sheets_sha256(sheets)
        witness = _drawing_witness(self.prepared, self.plan, self.targets)
        self.assertEqual(len(witness["views"]), 12)
        for sheet in sheets:
            self.assertEqual(witness["dimensions_mm"][sheet.dimensions[0].id], sheet.dimensions[0].value)
        balloon, = first.balloons
        dimension, = first.dimensions
        other_item = next(row.item for row in first.bom if row.item != balloon.label)
        mutations = {
            "missing sheet": (first,),
            "sheet order": (second, first),
            "sheet identity": (replace(first, id=second.id), second),
            "empty linework": (replace(first, lines=()), second),
            "extra line": (replace(first, lines=first.lines + first.lines[:1]), second),
            "wrong layer": (replace(first, lines=(replace(first.lines[0], kind="changed"), *first.lines[1:])), second),
            "empty dimensions": (replace(first, dimensions=()), second),
            "wrong dimension endpoint": (replace(first, dimensions=(replace(dimension, first=(900, 900)),)), second),
            "dimension from another sheet": (replace(first, dimensions=second.dimensions), second),
            "wrong dimension text": (replace(first, dimensions=(replace(dimension, label="wrong"),)), second),
            "missing view labels": (replace(first, view_labels=()), second),
            "wrong dimension frame": (replace(first, view_bounds={}), second),
            "displaced view label": (replace(first, view_labels=(replace(first.view_labels[0], position=(0, 0)),
                                                                 *first.view_labels[1:])), second),
            "missing balloon": (replace(first, balloons=()), second),
            "wrong balloon anchor": (replace(first, balloons=(replace(balloon, anchor=(900, 900)),)), second),
            "wrong balloon position": (replace(first, balloons=(replace(balloon, position=(900, 900)),)), second),
            "wrong balloon part": (replace(first, balloons=(replace(balloon, label=other_item),)), second),
        }
        for name, changed in mutations.items():
            with self.subTest(name=name):
                self.assertNotEqual(_export_sheets_sha256(changed), original_digest)
                with self.assertRaises(ValueError):
                    _drawing_witness(replace(self.prepared, sheets=changed), self.plan, self.targets)

    def test_benchmark_rejects_an_empty_export_sheet_before_publication(self):
        prepare_open = workbench.prepare_open_drawing

        def drop_lines(*args, **kwargs):
            result = prepare_open(*args, **kwargs)
            first, *rest = result.sheets
            return replace(result, sheets=(replace(first, lines=()), *rest))

        with (patch.object(workbench, "prepare_open_drawing", side_effect=drop_lines),
              prepare_opus(DRAWING, self.directory, self.source, parallel=False, qualify_baseline=True) as run):
            with self.assertRaisesRegex(ValueError, "Exportlijnen"):
                run(180_000)


if __name__ == "__main__":
    unittest.main()
