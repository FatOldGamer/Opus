"""Benchmark a loaded Opus planner against one-thread plate witnesses."""

from argparse import ArgumentParser
from contextlib import ExitStack
from hashlib import sha256
from importlib.metadata import version
import json
from multiprocessing import freeze_support
from pathlib import Path
import platform
from random import Random
from statistics import median

from phase1.planner import Planner, available_physical_cpus
from phase1.planner_worker import HOLES, serial_witness, serve

from .statistics import percentile


ARMS = ((1, 8), (2, 4), (4, 2), (8, 1))
SEED = 1729
INTERACTIVE_WIDTH = 1201
TIMEOUT_SECONDS = 60
TIMESTAMPS = ("submitted_ns", "dispatched_ns", "started_ns", "exact_ns", "end_ns", "received_ns")


def _milliseconds(start, finish):
    return (finish - start) / 1_000_000


def _digest(value):
    output = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return sha256(output.encode("utf-8")).hexdigest()


def _evidence(width):
    expected = serial_witness(width)
    return expected, {"brep_sha256": expected["brep_sha256"], "semantic_sha256": _digest(expected)}


def _job(ticket, width, expected, digests):
    result = ticket.result(timeout=TIMEOUT_SECONDS)
    if result["native_builds"] != 1:
        raise RuntimeError(f"Plate {width} mm did not perform one qualified native Boolean")
    actual = result["witness"]
    if actual != expected:
        fields = sorted(key for key in set(actual) | set(expected) if actual.get(key) != expected.get(key))
        raise RuntimeError(f"Plate {width} mm differs from its serial witness in {', '.join(fields)}")
    timestamps = {key: result[key] for key in TIMESTAMPS}
    clocks = tuple(timestamps.values())
    if any(earlier > later for earlier, later in zip(clocks, clocks[1:])):
        raise RuntimeError(f"Planner and worker clocks disagree for plate {width} mm")
    return {"width_mm": width, "worker_slot": result["worker_slot"], "priority": result["priority"],
            "native_builds": result["native_builds"], **timestamps, **digests}


def _warm(planner, slots, warmups, reference):
    expected, digests = reference
    for _ in range(warmups):
        tickets = [planner.submit(INTERACTIVE_WIDTH) for _ in range(slots)]
        jobs = [_job(ticket, INTERACTIVE_WIDTH, expected, digests) for ticket in tickets]
        if len({job["worker_slot"] for job in jobs}) != slots:
            raise RuntimeError("The warmup did not exercise every available worker slot")


def _trial(planner, slots, widths, references):
    batch = [(width, planner.submit(width)) for width in widths]
    for _, ticket in batch[:slots]:
        ticket.started.result(timeout=TIMEOUT_SECONDS)
    foreground = planner.submit(INTERACTIVE_WIDTH, interactive=True)

    # Reading the futures in submission order does not affect the recorded clocks.
    interactive = _job(foreground, INTERACTIVE_WIDTH, *references[INTERACTIVE_WIDTH])
    batch_jobs = [_job(ticket, width, *references[width]) for width, ticket in batch]
    submit = interactive["submitted_ns"]
    active = [job for job in batch_jobs if job["started_ns"] <= submit < job["exact_ns"]]
    if len(active) != slots or len({job["worker_slot"] for job in active}) != slots:
        raise RuntimeError(f"Interactive offer saw {len(active)} running exact jobs, expected {slots}")
    if any(job["dispatched_ns"] < interactive["dispatched_ns"] for job in batch_jobs[slots:]):
        raise RuntimeError("A queued batch job overtook the interactive edit")

    batch_start = batch_jobs[0]["submitted_ns"]
    exact_end = max(job["exact_ns"] for job in batch_jobs)
    delivered_end = max(job["received_ns"] for job in batch_jobs)
    return {"batch_jobs": batch_jobs, "interactive_job": interactive, "active_at_offer": len(active),
            "pending_batch_at_offer": sum(job["dispatched_ns"] >= submit for job in batch_jobs),
            "batch_exact_jobs_per_s": len(batch_jobs) * 1e9 / (exact_end - batch_start),
            "batch_delivered_jobs_per_s": len(batch_jobs) * 1e9 / (delivered_end - batch_start),
            "interactive_queue_ms": _milliseconds(submit, interactive["dispatched_ns"]),
            "interactive_start_ms": _milliseconds(submit, interactive["started_ns"]),
            "interactive_exact_ms": _milliseconds(submit, interactive["exact_ns"]),
            "interactive_delivered_ms": _milliseconds(submit, interactive["received_ns"]),
            "interactive_service_ms": _milliseconds(interactive["started_ns"], interactive["exact_ns"])}


def _summary(rows, batch_jobs):
    metrics = ("batch_exact_jobs_per_s", "batch_delivered_jobs_per_s", "interactive_queue_ms",
               "interactive_start_ms", "interactive_exact_ms", "interactive_delivered_ms", "interactive_service_ms")
    summary = {}
    for slots, threads in ARMS:
        arm = f"{slots}x{threads}"
        selected = [row for row in rows if row["arm"] == arm]
        result = {"blocks": len(selected), "validated_batch_jobs": len(selected) * batch_jobs,
                  "validated_interactive_jobs": len(selected)}
        for metric in metrics:
            values = [row[metric] for row in selected]
            result[metric] = {"p50": median(values), "p95": percentile(values, .95)}
            if metric.endswith("_per_s"):
                result[metric]["p05"] = percentile(values, .05)
        summary[arm] = result
    return summary


def run(*, blocks, batch_jobs, warmups, cpus):
    widths = list(range(INTERACTIVE_WIDTH + 1, INTERACTIVE_WIDTH + batch_jobs + 1))
    references = {width: _evidence(width) for width in (INTERACTIVE_WIDTH, *widths)}
    rows = []
    controls = {}
    random = Random(SEED)
    with ExitStack() as stack:
        planners = {}
        for slots, threads in ARMS:
            planner = stack.enter_context(Planner(slots=slots, threads_per_job=threads, cpus=tuple(cpus),
                                                  worker_target=serve, max_pending=max(256, batch_jobs)))
            planners[slots, threads] = planner
            controls[f"{slots}x{threads}"] = planner.workers
            _warm(planner, slots, warmups, references[INTERACTIVE_WIDTH])
        for block in range(1, blocks + 1):
            order = list(ARMS)
            batch = list(widths)
            random.shuffle(order)
            random.shuffle(batch)
            for position, (slots, threads) in enumerate(order, 1):
                arm = f"{slots}x{threads}"
                try:
                    result = _trial(planners[slots, threads], slots, batch, references)
                except Exception as error:
                    raise RuntimeError(f"Block {block}, planner {arm}: {error}") from error
                rows.append({"block": block, "position": position, "arm": arm, **result})
            print(f"{block}/{blocks} meetblokken gevalideerd", flush=True)

    return {"schema": "opus.phase4.planner-benchmark.v1",
            "host": {"os": platform.platform(), "processor": platform.processor(),
                     "physical_core_cpus": cpus, "ocp": version("cadquery-ocp-novtk")},
            "protocol": {"blocks": blocks, "warmups_per_slot": warmups, "seed": SEED,
                         "batch_jobs_per_block": batch_jobs, "holes_per_plate": HOLES,
                         "initial_plate_width_mm": 1200, "batch_widths_mm": widths,
                         "interactive_width_mm": INTERACTIVE_WIDTH,
                         "order": "shuffled arms and a shared shuffled batch order within each block",
                         "saturation": "all slots in exact computation at submission; queued batch work overtaken",
                         "batch_scope": "first batch submission to last batch exact or validated-delivery timestamp",
                         "interactive_scope": "priority submission to dispatch, worker start, exact result and validated delivery",
                         "validation": "every job matches one fresh one-thread analytical, B-rep and reference witness",
                         "percentiles": "median p50 and nearest rank p05 and p95"},
            "controls": controls, "serial_witness_digests": {width: digests for width, (_, digests) in references.items()},
            "summary": _summary(rows, batch_jobs), "rows": rows}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=20)
    parser.add_argument("--batch-jobs", type=int, default=16)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    if options.blocks < 1 or options.warmups < 1 or options.batch_jobs < 16 or options.batch_jobs % 8:
        parser.error("Use positive block and warmup counts and a batch multiple of eight of at least 16.")
    if options.output.exists():
        parser.error("Use a fresh output path.")
    cpus = available_physical_cpus()[:8]
    if len(cpus) != 8:
        parser.error("The four-arm benchmark requires eight available physical cores.")
    result = run(blocks=options.blocks, batch_jobs=options.batch_jobs, warmups=options.warmups, cpus=cpus)
    with options.output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    freeze_support()
    main()
