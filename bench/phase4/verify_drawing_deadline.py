"""Verify the paired drawing deadline with synthetic native events and no COM."""

from collections import deque
from pathlib import Path
from queue import Empty
from unittest.mock import patch

from . import contracts, paired_native as native


LIMIT_MS = 180_000
TERMINAL = '{"request":"warm","status":"ok"}\n'


def require(condition, message):
    if not condition:
        raise AssertionError(message)


class ScheduledResponses:
    def __init__(self, frames):
        self.now = 0
        self.frames = deque(frames)

    def get(self, *, timeout):
        until = self.now + timeout
        if self.frames and self.frames[0][0] <= until:
            self.now, line = self.frames.popleft()
            return line
        self.now = until
        raise Empty


def audit(detail):
    return f"{native.NATIVE_AUDIT_PROGRESS} {detail}\n"


def clock(event, milliseconds):
    return f"{native.NATIVE_ACTION_CLOCK} {event} {milliseconds}\n"


def receive(frames):
    responses = ScheduledResponses(frames)
    notices = []
    with patch.object(native, "monotonic", lambda: responses.now), patch("builtins.print"):
        terminal, state = native._drawing_response(
            responses, 0, 120, LIMIT_MS,
            lambda notice: notices.append((responses.now, notice)),
        )
    require(terminal == TERMINAL, "The watcher did not consume the terminal receipt.")
    require(state["cleanup_acknowledged"], "The watcher lost the cleanup acknowledgement.")
    return state, notices


def verify_preparation_and_cleanup():
    state, notices = receive([
        (90, audit("preparation progress")), (180, audit("preparation progress")),
        (245, clock("action_started", LIMIT_MS)), (270, clock("action_finished", 25_000)),
        (300, audit("native cleanup start")), (380, audit("cleanup progress")),
        (460, audit("cleanup progress")), (495, audit("native cleanup complete")), (500, TERMINAL),
    ])
    require(not notices and not state["host_action_timeout"] and not state["action_timed_out"],
            "Preparation or cleanup incorrectly consumed the action budget.")
    require(state["native_action_elapsed_ms"] == 25_000 and state["cleanup_elapsed_ms"] == 195_000,
            "The action and cleanup intervals were not kept separate.")


def admit(state, elapsed):
    # Model CAD evidence as already validated to exercise the real receipt, timing and cleanup gates.
    digest = "a" * 64
    sources = {"drawing": digest}
    module_count = contracts.manifest(contracts.ASSEMBLY)["fixture"]["modules"]
    inventory = {
        "verification_reused": False,
        "warm_native_direct_witness_sha256": digest,
        "native_direct_descriptor_count": module_count,
        "live_selected_native_direct_links": module_count,
    }
    evidence = {"baseline": {"direct_top_inventory": inventory}}
    receipt = {
        "status": "ok", "case": "drawing", "source_sha256": sources, "process_instance": digest,
        "baseline_witness_sha256": digest, "warm_native_direct_witness_sha256": digest,
        "action_transport": {**state, "request_number": 0},
        "report": {"baseline_witness_sha256": digest, "baseline_witness_reused": False},
    }
    decoded = elapsed, evidence, {}, {"native_top_inventory": inventory}
    with (patch.object(native, "_native_trial", return_value=decoded),
          patch.object(native.contracts, "validate", return_value={"equivalent": True}),
          patch.object(native, "_write_json") as write):
        row, accepted = native._native_row(
            contracts.DRAWING, lambda _: receipt, "warm", Path("."), 0, 1, sources,
            action_clock=True,
        )
    records = {call.args[0].name: call.args[1] for call in write.call_args_list}
    return row, accepted, records


def verify_exact_equality():
    state, notices = receive([
        (40, clock("action_started", LIMIT_MS)), (219, clock("action_finished", LIMIT_MS)),
        (221, audit("native cleanup start")), (222, audit("native cleanup complete")), (223, TERMINAL),
    ])
    require(len(notices) == 1 and notices[0][0] == 219 and
            notices[0][1]["deadline_source"] == "native_stopwatch",
            "The actual stopwatch boundary did not emit an immediate notice.")
    require(not state["host_action_timeout"] and state["action_timed_out"],
            "An action lasting exactly 180,000 ms was not classified as timed out.")
    row, accepted, records = admit(state, LIMIT_MS)
    require(row["status"] == "timeout" and row["duration_ms"] == LIMIT_MS and accepted is None,
            "A clean late receipt incorrectly admitted the action.")
    require("native-rejection-0.json" in records, "The native timeout lost its raw receipt.")


def verify_delayed_marker_resolution():
    native_elapsed = 179_900
    state, notices = receive([
        (20, clock("action_started", LIMIT_MS)), (160, audit("action still active")),
        (201, clock("action_finished", native_elapsed)), (202, audit("native cleanup start")),
        (204, audit("native cleanup complete")), (205, TERMINAL),
    ])
    require(len(notices) == 1 and notices[0][0] == 200 and
            notices[0][1]["deadline_source"] == "host_action_clock" and
            not notices[0][1]["cleanup_acknowledged"],
            "The host notice was not emitted at the limit before the delayed receipt.")
    require(state["host_action_timeout"] and not state["action_timed_out"],
            "A delayed host marker incorrectly overruled the timely native stopwatch.")
    row, accepted, records = admit(state, native_elapsed)
    require(row["status"] == "ok" and row["duration_ms"] == native_elapsed and accepted is not None,
            "The trusted timely receipt did not resolve the provisional host notice.")
    require(records["native-action-deadline-000000-resolution.json"]["status"] == "native_action_on_time",
            "The resolution of the provisional host notice was not recorded.")


def main():
    require(native.TIMEOUT_MS[contracts.DRAWING] == LIMIT_MS, "The registered deadline changed.")
    verify_preparation_and_cleanup()
    verify_exact_equality()
    verify_delayed_marker_resolution()
    print("Drawing deadline verification passed without COM.")


if __name__ == "__main__":
    main()
