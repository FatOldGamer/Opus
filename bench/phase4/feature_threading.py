"""Measure native thread scaling of one production 150-hole cut on Windows."""

import argparse
from collections import Counter
from importlib.metadata import version
import json
from math import ceil
from multiprocessing import freeze_support, get_context
from pathlib import Path
import platform
from random import Random
from statistics import median
from time import perf_counter_ns, process_time_ns
from traceback import format_exc
from unittest.mock import patch

from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.OSD import OSD_Parallel, OSD_ThreadPool

from phase0.scaling import _set_process_mask, _topology
from phase1 import features, fixtures, model
from .verify_plate_optimization import compare_evaluation, native_digest, require


THREAD_COUNTS = (1, 2, 4, 8)
HOLES = 150
WIDTH_MM = 1201
SEED = 1729


def _sample(document, reference, native_parallel):
    builds = []
    batches = []
    cut_through_holes = features.cut_through_holes

    class TimedCut(BRepAlgoAPI_Cut):
        def SetRunParallel(self, enabled):
            require(not enabled, "The production baseline no longer runs serial Boolean cuts")
            super().SetRunParallel(native_parallel)

        def Build(self):
            require(self.RunParallel() == native_parallel, "OCCT refused the requested parallel mode")
            wall_started, cpu_started = perf_counter_ns(), process_time_ns()
            super().Build()
            cpu_elapsed = process_time_ns() - cpu_started
            builds.append(((perf_counter_ns() - wall_started) / 1e6, cpu_elapsed / 1e6))

    def timed_batch(stage, holes, top, height):
        require(len(holes) == HOLES, "Expected the registered batch of 150 hole tools")
        before = native_digest(stage)
        started = perf_counter_ns()
        result = cut_through_holes(stage, holes, top, height)
        batches.append((perf_counter_ns() - started) / 1e6)
        require(native_digest(stage) == before, "The Boolean modified the input extrusion")
        return result

    with patch.object(features, "BRepAlgoAPI_Cut", TimedCut), patch.object(features, "cut_through_holes", timed_batch):
        candidate = model.evaluate(document)

    require(len(builds) == len(batches) == 1, "Expected exactly one native Build and no sequential fallback")
    require(candidate.stage.ancestry.get("batched_holes") == HOLES, "Did not obtain the certified 150-tool result")
    compare_evaluation(candidate, reference)
    require(candidate.stage.ancestry["references"] == reference.stage.ancestry["references"],
            "Native ancestry of the named references changed")
    fixtures.plate_oracle(candidate, HOLES, width=WIDTH_MM)
    (wall_ms, cpu_ms), = builds
    return {"build_wall_ms": wall_ms, "build_cpu_ms": cpu_ms, "feature_wall_ms": batches[0],
            "brep_sha256": native_digest(candidate.stage)}


def _worker(connection, threads, cpu_mask, warmups):
    try:
        _set_process_mask(cpu_mask)
        OSD_Parallel.SetUseOcctThreads_s(True)
        pool = OSD_ThreadPool.DefaultPool_s(threads)
        if pool.NbThreads() != threads:
            pool.Init(threads)
        pool.SetNbDefaultThreadsToLaunch(threads)
        controls = {"occt_thread_pool": pool.NbThreads(), "launcher_limit": pool.NbDefaultThreadsToLaunch(),
                    "occt_threads_selected": OSD_Parallel.ToUseOcctThreads_s(), "run_parallel": threads > 1}
        require(controls["occt_thread_pool"] == controls["launcher_limit"] == threads
                and controls["occt_threads_selected"], "Could not configure the native OCCT thread pool")
        document = fixtures.plate_cases(HOLES)["early_width"]
        reference = model.evaluate(document)
        fixtures.plate_oracle(reference, HOLES, width=WIDTH_MM)
        for _ in range(warmups):
            _sample(document, reference, threads > 1)
        connection.send((True, controls))
        while connection.recv():
            connection.send((True, _sample(document, reference, threads > 1)))
    except EOFError:
        pass
    except Exception:
        connection.send((False, format_exc()))
    finally:
        connection.close()


def _receive(connection):
    if not connection.poll(60):
        raise TimeoutError("The single-feature benchmark worker exceeded 60 seconds")
    ok, result = connection.recv()
    if not ok:
        raise RuntimeError(result)
    return result


def _run(blocks, warmups, cpus):
    context = get_context("spawn")
    mask = sum(1 << index for index in cpus)
    workers, controls, rows = {}, {}, []
    random = Random(SEED)
    try:
        initialization = list(THREAD_COUNTS)
        random.shuffle(initialization)
        for threads in initialization:
            connection, child = context.Pipe()
            process = context.Process(target=_worker, args=(child, threads, mask, warmups))
            process.start()
            child.close()
            workers[threads] = process, connection
            controls[str(threads)] = _receive(connection)
        for block in range(1, blocks + 1):
            order = list(THREAD_COUNTS)
            random.shuffle(order)
            for position, threads in enumerate(order, 1):
                _, connection = workers[threads]
                connection.send(True)
                rows.append({"block": block, "position": position, "threads": threads, **_receive(connection)})
            if block % 10 == 0 or block == blocks:
                print(f"{block}/{blocks} meetblokken gevalideerd", flush=True)
    finally:
        for process, connection in workers.values():
            if process.is_alive():
                try:
                    connection.send(False)
                except (BrokenPipeError, OSError):
                    pass
            connection.close()
        for process, _ in workers.values():
            process.join(2)
            if process.is_alive():
                process.terminate()
                process.join(5)
    return controls, rows


def _p95(values):
    return sorted(values)[ceil(.95 * len(values)) - 1]


def _interval(reference, samples):
    random = Random(SEED)
    count = len(reference)
    ratios = []
    for _ in range(5000):
        indices = random.choices(range(count), k=count)
        ratios.append(median(reference[i] for i in indices) / median(samples[i] for i in indices))
    ratios.sort()
    return [ratios[125], ratios[4874]]


def _summary(rows):
    grouped = {threads: [row for row in rows if row["threads"] == threads] for threads in THREAD_COUNTS}
    baseline = {key: [row[key] for row in grouped[1]] for key in ("build_wall_ms", "feature_wall_ms")}
    summary = {}
    for threads, samples in grouped.items():
        timing = {}
        for key, reference in baseline.items():
            measured = [sample[key] for sample in samples]
            timing[key] = {"p50": median(measured), "p95": _p95(measured), "speedup": median(reference) / median(measured),
                           "speedup_paired_95_percent": _interval(reference, measured)}
        summary[str(threads)] = {
            **timing, "samples": len(samples), "median_build_cpu_ms": median(row["build_cpu_ms"] for row in samples),
            "median_build_cpu_wall_ratio": median(row["build_cpu_ms"] / row["build_wall_ms"] for row in samples),
            "brep_sha256_counts": dict(Counter(row["brep_sha256"] for row in samples)),
        }
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=60)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if min(options.blocks, options.warmups) < 1:
        parser.error("Use at least one warmup and one complete block.")
    if options.output is not None and options.output.exists():
        parser.error("Use a fresh output path.")
    topology = _topology()
    cpus = topology["selected_logical_cpus"]
    require(len(cpus) == max(THREAD_COUNTS), "Eight available physical cores are required for this comparison")
    controls, rows = _run(options.blocks, options.warmups, cpus)
    summary = _summary(rows)
    result = {"schema": "opus.phase4.single-cut-threading.v1", "fixture": {"width_mm": WIDTH_MM, "hole_count": HOLES},
              "host": {"os": platform.platform(), "processor": platform.processor(), "physical_core_cpus": cpus,
                       "ocp": version("cadquery-ocp-novtk")},
              "protocol": {"blocks": options.blocks, "warmups_per_arm": options.warmups, "seed": SEED,
                           "order": "one active worker at a time, seeded random order within each block",
                           "native_build_scope": "BRepAlgoAPI_Cut.Build only",
                           "feature_scope": "tool creation, input isolation, one Boolean, reference forwarding and native validation",
                           "oracle": "input geometry immutability, serial feature/geometry/reference witness, analytical hole oracle"},
              "controls": controls, "summary": summary, "rows": rows}
    if options.output is not None:
        with options.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, allow_nan=False)
            stream.write("\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    freeze_support()
    main()
