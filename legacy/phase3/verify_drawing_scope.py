"""Verify that inherited occurrence selections reach preview and released drawings."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from phase2.fixtures import COLLISION_PAIR, collision_case
from phase2.storage import create

from .drawing import ViewSpec
from .vault import ReleaseError, Vault
from .workbench import BalloonPlan, DrawingPlan, SheetPlan, preview, release


class VerifyDrawingScope(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / 'blocks.opusasm'
        create(path, collision_case(35.0))
        self.vault = Vault(root / 'catalogue.db')
        self.revision = self.vault.pin(path, 'blocks')
        a, b = COLLISION_PAIR
        base = ViewSpec('base', (0, 0, -1), (0, 1, 0), scope=(a,), origin=(25, 30))
        child = replace(base, id='child', parent=base.id, scope=None, origin=(60, 30))
        grandchild = replace(child, id='grandchild', parent=child.id, origin=(100, 30))
        other = replace(base, id='other', scope=(b,), origin=(200, 30))
        self.detail = SheetPlan('detail', 'Detail', (grandchild, child),
                                balloons=(BalloonPlan(grandchild.id, a, (115, 55)),))
        self.overview = SheetPlan('overview', 'Overview', (base, other))
        # Parents may be declared later in the plan or on another sheet.
        self.plan = DrawingPlan('Blocks', (self.detail, self.overview))

    def test_release_and_preview_match_explicit_selection(self):
        explicit_views = tuple(replace(view, scope=(COLLISION_PAIR[0],)) for view in self.detail.views)
        explicit = replace(self.plan, sheets=(replace(self.detail, views=explicit_views), self.overview))
        expected_preview = preview(self.vault, self.revision, explicit)
        actual_preview = preview(self.vault, self.revision, self.plan)
        self.assertEqual(len(actual_preview[0].lines), 2)
        self.assertEqual(actual_preview, expected_preview)

        release(self.vault, 'explicit', self.revision, explicit, planner=False)
        _, prepared = release(self.vault, 'inherited', self.revision, self.plan, planner=False)
        self.assertEqual(prepared.drawing.views['grandchild'].scope, (COLLISION_PAIR[0],))
        self.assertEqual(prepared.sheets[0].balloons[0].label, '1')
        bom = json.loads(self.vault.artifact('inherited', 'bom.json'))['sheets']
        self.assertEqual([(r['part_number'], r['quantity']) for r in bom['detail']], [('test:block-a', 1)])
        self.assertEqual({r['part_number'] for r in bom['overview']}, {'test:block-a', 'test:block-b'})
        for artifact in ('bom.json', 'drawing-data.json', 'drawing.pdf', 'dxf/detail.dxf', 'dxf/overview.dxf'):
            with self.subTest(artifact=artifact):
                self.assertEqual(self.vault.artifact('inherited', artifact), self.vault.artifact('explicit', artifact))

    def test_balloon_must_belong_to_inherited_view_even_if_visible_elsewhere_on_sheet(self):
        # B belongs to the sheet BOM via another view. It is still outside the child's selection.
        child = self.detail.views[1]
        sheet = replace(self.overview, views=(*self.overview.views, child))
        for excluded in (COLLISION_PAIR[1], 'removed-occurrence'):
            with self.subTest(excluded=excluded):
                candidate = replace(sheet, balloons=(BalloonPlan(child.id, excluded, (115, 55)),))
                plan = replace(self.plan, sheets=(candidate,))
                with self.assertRaises(ReleaseError):
                    release(self.vault, 'invalid', self.revision, plan, planner=False)
                self.assertIsNone(self.vault.lookup('invalid'))

    def test_entire_assembly_root_and_explicit_empty_selection(self):
        root = replace(self.overview.views[0], scope=None)
        empty = replace(self.detail.views[1], scope=())
        grandchild = self.detail.views[0]
        plan = replace(self.plan, sheets=(replace(self.overview, views=(root,)),
                                          replace(self.detail, views=(empty, grandchild), balloons=())))
        self.assertEqual([len(sheet.lines) for sheet in preview(self.vault, self.revision, plan)], [2, 0])
        _, prepared = release(self.vault, 'empty-detail', self.revision, plan, planner=False)
        self.assertEqual(prepared.drawing.views[root.id].scope, COLLISION_PAIR)
        self.assertEqual(prepared.drawing.views[grandchild.id].scope, ())
        bom = json.loads(self.vault.artifact('empty-detail', 'bom.json'))['sheets']
        self.assertEqual(len(bom['overview']), 2)
        self.assertEqual(bom['detail'], [])


if __name__ == '__main__':
    unittest.main()
