"""Verify the startup budget and shape-list traversal without a clock assumption."""

import unittest
from contextlib import redirect_stderr
from importlib.machinery import ExtensionFileLoader, ModuleSpec
from io import StringIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

from OCP.collections import List_TopoDS_Shape
from OCP.TopoDS import TopoDS_Shape

from phase0.occt_collections import shape_list_members
from . import occt_runtime


def _assert_bounded(test, action):
    from .benchmark_occt_runtime import _instrument_iterators

    result, report = _instrument_iterators(action)
    sites = ', '.join(f"{row['site']} ({row['exhausted']}×, {row['end_ns'] / 1000:.1f} µs)"
                      for row in report['rows'] if row['exhausted'])
    test.assertEqual(report['exhausted'], 0, f'Uitgeputte OCCT-iteratoren: {sites}')
    return result


class VerifyOcctRuntime(unittest.TestCase):
    def test_self_test_fails_above_100_us(self):
        with patch.object(occt_runtime, 'iterator_end_us', return_value=100.01):
            with self.assertRaises(occt_runtime.IteratorLatencyError):
                occt_runtime.verify_iterator_runtime()
        with patch.object(occt_runtime, 'iterator_end_us', return_value=100):
            self.assertEqual(occt_runtime.verify_iterator_runtime(), 100)

    def test_sized_traversal_never_requests_end(self):
        class Values:
            def __init__(self, total):
                self.remaining = total

            def Size(self):
                return self.remaining

            def __iter__(self):
                return self

            def __next__(self):
                if self.remaining == 0:
                    raise AssertionError('The iterator end was requested')
                self.remaining -= 1
                return self.remaining

        self.assertEqual(shape_list_members(Values(4)), (3, 2, 1, 0))
        self.assertEqual(shape_list_members(Values(0)), ())
        native = List_TopoDS_Shape()
        native.Append(TopoDS_Shape())
        self.assertTrue(shape_list_members(native)[0].IsNull())

    def test_live_probe_reports_measurement(self):
        self.assertGreater(occt_runtime.iterator_end_us(), 0)

    def test_hot_geometry_paths_do_not_exhaust_ocp_iterators(self):
        from phase0.model import Params, evaluate
        from . import features, fixtures, model, verify_query

        def exact_parts():
            fixtures.feature_smoke()
            verify_query.verify_cutoff()
            verify_query.verify_bound_batch()
            part = model.new_document()
            previous = model.evaluate(part)
            model.evaluate(model.update_parameter(part, 'breedte', '126 mm'), previous)
            with features.planned_hole_batches(1):
                scenarios = fixtures.plate_cases(150)
                previous = model.evaluate(scenarios['baseline'])
                for name in ('early_width', 'late_radius'):
                    model.evaluate(scenarios[name], previous)
            for split in (False, True):
                evaluate(Params(width=44, hole_x=10, split=split))

        _assert_bounded(self, exact_parts)

    def test_hot_path_guard_rejects_an_unbounded_ocp_loop(self):
        with self.assertRaisesRegex(AssertionError, r'Uitgeputte OCCT-iteratoren.*1×'):
            _assert_bounded(self, lambda: tuple(List_TopoDS_Shape()))

    def test_exact_collision_and_drawing_paths_do_not_exhaust_ocp_iterators(self):
        from phase2 import fixtures, storage
        from phase2.verify import verify_controlled_collisions
        from phase3.vault import Vault
        from phase3.verify import verify_analytical

        with TemporaryDirectory(prefix='opus-occt-iteration-') as name:
            folder = Path(name)
            _assert_bounded(self, lambda: verify_controlled_collisions(folder))
            source = storage.create(folder / 'drawing-source.opusasm', fixtures.assembly('small'))
            vault = Vault(folder / 'drawing.opusvault')
            _assert_bounded(self, lambda: verify_analytical(vault, source, folder))

    def test_monitor_reports_pid_and_checks_after_a_native_import(self):
        monitor = occt_runtime.IteratorRuntimeMonitor('testworker')
        name = '_opus_test_extension_import'
        module = ModuleType(name)
        module.__spec__ = ModuleSpec(name, ExtensionFileLoader(name, name + '.pyd'))
        with redirect_stderr(StringIO()) as log, patch.object(occt_runtime, 'iterator_end_us', side_effect=(540., 12.)):
            with self.assertRaises(occt_runtime.IteratorLatencyError):
                monitor.check()
            first = monitor.report
            self.assertFalse(first['passes'])
            self.assertEqual(first['pid'], os.getpid())
            with self.assertRaises(occt_runtime.IteratorLatencyError):
                monitor.check()
            with patch.dict(sys.modules, {name: module}):
                second = monitor.check()
                self.assertTrue(second['passes'])
            self.assertIn(f'PID {os.getpid()}', log.getvalue())
            self.assertIn('12.0', log.getvalue())

    def test_audited_geometry_and_static_collection_scopes(self):
        from phase2 import fixtures, storage
        from .qualify_b6 import _scan_paths

        with TemporaryDirectory(prefix='opus-occt-scope-') as name:
            folder = Path(name)
            source = storage.create(folder / 'source.opusasm', fixtures.assembly('small'))
            report = _scan_paths(folder, source)
        self.assertEqual(report['hot_path_exhaustions'], 0, report['scopes'])
        self.assertEqual(report['static_production']['findings'], [])
        self.assertTrue(report['positive_dynamic_passes'])
        self.assertTrue(report['positive_static_passes'])


if __name__ == '__main__':
    unittest.main()
