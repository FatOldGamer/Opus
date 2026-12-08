"""Pair the experimental eight-thread plate update with native Inventor."""

from argparse import ArgumentParser
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch

from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.OSD import OSD_Parallel, OSD_ThreadPool

from phase1 import features
from . import benchmark, contracts
from .feature_threading import HOLES
from .verify_plate_optimization import require


THREADS = 8


def _run_pair(output, trials):
    OSD_Parallel.SetUseOcctThreads_s(True)
    pool = OSD_ThreadPool.DefaultPool_s(THREADS)
    if pool.NbThreads() != THREADS:
        pool.Init(THREADS)
    pool.SetNbDefaultThreadsToLaunch(THREADS)
    configuration = {"occt_thread_pool": pool.NbThreads(), "launcher_limit": pool.NbDefaultThreadsToLaunch(),
                     "occt_threads_selected": OSD_Parallel.ToUseOcctThreads_s(), "ocp": version("cadquery-ocp-novtk")}
    require(configuration["occt_thread_pool"] == configuration["launcher_limit"] == THREADS
            and configuration["occt_threads_selected"], "Could not set the eight-thread OCCT mode")
    prepare_opus = benchmark.prepare_opus
    cut_through_holes = features.cut_through_holes

    @contextmanager
    def prepare(*args, **kwargs):
        with prepare_opus(*args, **kwargs) as run:
            def parallel_action(timeout_ms):
                builds = 0

                class ParallelCut(BRepAlgoAPI_Cut):
                    def SetRunParallel(self, enabled):
                        require(not enabled, "The production Boolean baseline is already parallel")
                        super().SetRunParallel(True)

                    def Build(self):
                        nonlocal builds
                        require(self.RunParallel(), "The native Boolean declined parallel mode")
                        builds += 1
                        super().Build()

                def parallel_batch(stage, holes, top, height):
                    require(len(holes) == HOLES, "Unexpected plate batch size")
                    with patch.object(features, "BRepAlgoAPI_Cut", ParallelCut):
                        return cut_through_holes(stage, holes, top, height)

                with patch.object(features, "cut_through_holes", parallel_batch):
                    result = run(timeout_ms)
                diagnostics = result["diagnostics"]
                require(builds == 1 and diagnostics["batched_holes"] == HOLES,
                        "The exact update did not materialize one parallel 150-hole cut")
                diagnostics["parallel_plate_cut"] = {**configuration, "native_builds": builds, "run_parallel": True}
                return result

            yield parallel_action

    fixture = benchmark.ROOT / "phase4/live-fixtures/plate-150.ipt"
    with patch.object(benchmark, "prepare_opus", prepare):
        return benchmark.collect_plate_pair(contracts.PLATE, trials, output, fixture, persistent=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--trials", type=int, default=60)
    options = parser.parse_args()
    if options.trials < 1 or options.output.exists():
        parser.error("Use a positive trial count and a fresh output directory.")
    return 0 if _run_pair(options.output, options.trials) else 1


if __name__ == "__main__":
    raise SystemExit(main())
