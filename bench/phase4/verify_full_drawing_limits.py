"""Verify the registered drawing deadlines through the paired qualification entry point, without COM."""

from contextlib import nullcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from . import contracts, paired_native as native
from .opus_adapter import _timed


class FullDrawingLimits(unittest.TestCase):
    def test_action_and_protocol_limits_on_both_routes(self):
        task = contracts.DRAWING
        for full, limit in ((False, 180_000), (True, 1_800_000)):
            for elapsed in (limit - 1, limit):
                with self.subTest(full=full, elapsed=elapsed), TemporaryDirectory() as temp:
                    workspace = Path(temp)
                    source = workspace / "source"
                    source.write_bytes(b"fixture")
                    output = workspace / "run"
                    roles = ("drawing", "fixture", "assembly", "bolt", "plan", "drawing_inventory",
                             "drawing_source_binding", "canonical_assembly")

                    def run(actual_limit):
                        with patch("phase4.opus_adapter.perf_counter_ns", side_effect=[0, elapsed * 1_000_000]):
                            _, duration = _timed(lambda cancel: None, actual_limit)
                        return {"duration_ms": duration, "evidence": {}}

                    # The failed native stub ends the run after the real Opus action and receipt.
                    with (patch.object(native, "_native_source_paths", return_value={key: source for key in roles}),
                          patch.object(native, "_drawing_closure", return_value={"closure_sha256": "a" * 64}),
                          patch.object(native, "_stage_opus_source", return_value=source),
                          patch.object(native, "_native_session",
                                       return_value=nullcontext(lambda action: {"status": "failed"})) as session,
                          patch.object(native, "prepare_opus", return_value=nullcontext(run)),
                          patch.object(contracts, "validate", return_value={"equivalent": True})):
                        native.run_paired(task, 1, source, workspace, source, source, output, 900,
                                          qualify_only=True, full_drawing_baseline=full)
                    args, kwargs = session.call_args
                    command = args[0]
                    self.assertEqual(int(command[command.index("-TimeoutMs") + 1]), limit)
                    self.assertEqual(kwargs["action_timeout_ms"], limit)
                    protocol = json.loads((output / "protocol.json").read_bytes())
                    self.assertEqual(protocol["scenarios"][task]["timeout_ms"], limit)
                    self.assertEqual(protocol["inventor_request_watchdog"]["exact_update_limit_ms"], limit)
                    rows = json.loads((output / "qualification.json").read_bytes())["rows"]
                    self.assertEqual(rows["opus"]["timeout_ms"], limit)
                    self.assertEqual(rows["inventor"]["timeout_ms"], limit)
                    self.assertEqual(rows["opus"]["status"], "ok" if elapsed < limit else "timeout")
                    self.assertEqual(rows["opus"]["duration_ms"], elapsed)


if __name__ == "__main__":
    unittest.main()
