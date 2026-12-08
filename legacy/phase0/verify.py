"""Herhaalbare acceptatieproeven voor het headless CAD-prototype."""

import argparse
import json
import math
import multiprocessing
import os
import platform
import random
import statistics
import threading
import time
from collections import Counter
from dataclasses import replace
from io import BytesIO


WORKER_COUNTS = (1, 8, 16)
DEFAULT_RUNS = 1_000
DEFAULT_SEED = 1729


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def positive_int(value):
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("waarde moet groter dan nul zijn")
    return number


def worker_schedule(total, rng):
    """Verdeel runs zo gelijk mogelijk en meng de volgorde reproduceerbaar."""
    base, remainder = divmod(total, len(WORKER_COUNTS))
    schedule = [count for i, count in enumerate(WORKER_COUNTS)
                for _ in range(base + (i < remainder))]
    rng.shuffle(schedule)
    return schedule


def measure(action):
    start = time.perf_counter_ns()
    value = action()
    return (time.perf_counter_ns() - start) / 1_000_000, value


def timing_summary(samples):
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "median_ms": statistics.median(ordered),
        "min_ms": ordered[0],
        "max_ms": ordered[-1],
    }


def kill_before_commit(worker, worker_args, timeout):
    """Beëindig een afzonderlijk proces op zijn expliciete precommitpunt."""
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    process = context.Process(target=worker, args=(*worker_args, ready))
    process.start()
    try:
        check(ready.wait(timeout), "het kernelproces bereikte de precommit niet")
        check(process.is_alive(), "het kernelproces eindigde vóór de interventie")
        process.kill()
        process.join(timeout)
        check(not process.is_alive(), "het kernelproces eindigde niet na de interventie")
        check(process.exitcode != 0, "procesinterventie gaf onverwacht exitcode 0")
        return {"checkpoint": "precommit", "exit_code": process.exitcode}
    finally:
        if process.is_alive():
            process.kill()
            process.join(timeout)
        if not process.is_alive():
            process.close()


def machine_info():
    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "logical_cpus": os.cpu_count(),
        "clock": time.get_clock_info("perf_counter").implementation,
    }


def peak_memory():
    if os.name != "nt":
        return None

    import ctypes
    from ctypes import wintypes

    class MemoryCounters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("page_faults", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "peak_working_set", "working_set", "peak_paged_pool", "paged_pool",
                "peak_nonpaged_pool", "nonpaged_pool", "commit", "peak_commit", "private_usage",
            )
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    current_process = kernel.GetCurrentProcess
    current_process.restype = wintypes.HANDLE
    process_memory_info = kernel.K32GetProcessMemoryInfo
    process_memory_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(MemoryCounters), wintypes.DWORD)
    process_memory_info.restype = wintypes.BOOL
    counters = MemoryCounters(cb=ctypes.sizeof(MemoryCounters))
    if not process_memory_info(current_process(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {"scope": "harness process, including worker threads",
            "peak_working_set_bytes": counters.peak_working_set,
            "peak_private_commit_bytes": counters.peak_commit}


def close(actual, expected):
    return math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-6)


def verify_geometry(measure, params):
    """Bereken eenvoudige maat- en geometrie-orakels onafhankelijk van OCCT."""
    hole = 0 < params.hole_x < params.width
    expected_volume = params.width * (240 - params.radius ** 2 * (1 - math.pi / 4))
    if hole:
        expected_volume -= 40 * math.pi
    check(measure["valid"], "ongeldige B-rep")
    check(measure["solids"] == 1 + params.split, "onverwacht aantal solids")
    check(close(measure["volume"], expected_volume),
          f"volume {measure['volume']} wijkt af van analytisch {expected_volume}")
    check(all(close(actual, expected) for actual, expected in zip(
        measure["bounds"], (0, 0, 0, params.width, 24, 10), strict=True
    )), "onverwachte buitenmaten")

    references = measure["references"]
    faces, edges = references["face"], references["edge"]
    check(len(faces) == len(edges) == 1 + params.split,
          "verwacht één eenduidige of twee ambigue vlakken en randen")
    check(all(face["type"] == "face" for face in faces) and
          all(edge["type"] == "edge" for edge in edges), "anker verwijst naar verkeerd type")
    expected_area = params.width * (24 - params.radius) - (4 * math.pi if hole else 0)
    check(close(sum(face["measure"] for face in faces), expected_area), "verkeerd topvlakoppervlak")
    check(close(sum(edge["measure"] for edge in edges), params.width), "verkeerde randlengte")
    check(all(close(face["center"][2], 10) for face in faces), "anker ligt buiten het topvlak")
    check(all(close(edge["center"][1], 0) and close(edge["center"][2], 0) for edge in edges),
          "randanker ligt buiten y=z=0")
    if params.split:
        for anchors in (faces, edges):
            x_positions = sorted(anchor["center"][0] for anchor in anchors)
            check(close(x_positions[0], params.width / 4) and
                  close(x_positions[1], 3 * params.width / 4), "verkeerde helft na splitsing")


def key(snapshot):
    return snapshot.revision, snapshot.params, snapshot.measure


def native_brep(stage):
    from OCP.BRepTools import BRepTools

    stream = BytesIO()
    BRepTools.Write_s(stage.shape, stream)
    return stream.getvalue()


def native_stages(candidate):
    return {name: native_brep(stage) for name, (_, stage) in candidate._stages.items()}


def audit_native_reuse(Workspace, evaluate, cases):
    from phase0 import geometry

    original = Workspace().current
    original_bytes = native_stages(original._result)
    edits = ("breedte", "gat", "fillet", "split")
    for name in edits:
        params = cases[name][0]
        incremental = evaluate(params, previous=original)
        complete = evaluate(params)
        check(native_stages(original._result) == original_bytes,
              f"{name}: een gedeeld native tussenresultaat is gemuteerd")
        stage = "split" if params.split else "fillet"
        check(native_brep(incremental._stages[stage][1]) == native_brep(complete._stages[stage][1]),
              f"{name}: native eindvorm wijkt af bij volledige evaluatie")

    with_hole = Workspace(cases["gat"][0]).current
    shared_prism = with_hole._result._stages["extrude"][1]
    with_hole_bytes = native_stages(with_hole._result)
    cut_without_overlap = geometry.cut(shared_prism, original.params.hole_x)
    check(native_stages(with_hole._result) == with_hole_bytes,
          "booleaan zonder overlap muteert de gedeelde native invoer")
    check(geometry.measure(cut_without_overlap)["valid"], "booleaan zonder overlap leverde ongeldige vorm")
    return {"incrementele_voor_en_na": list(edits), "gelijke_native_eindvormen": len(edits),
            "booleaan_zonder_overlap_is_geisoleerd": True}


def fixtures(Workspace, evaluate):
    workspace = Workspace()
    base = workspace.current
    verify_geometry(base.measure, base.params)
    cases = {
        "breedte": (replace(base.params, width=44.0), "committed", ("extrude", "cut", "fillet")),
        "gat": (replace(base.params, hole_x=10.0), "committed", ("cut", "fillet")),
        "fillet": (replace(base.params, radius=1.5), "committed", ("fillet",)),
        "split": (replace(base.params, split=True), "ambiguous", ("split",)),
        "kernfout": (replace(base.params, width=1e-10), "geometry_error", ()),
        "annulering": (replace(base.params, width=44.0), "cancelled", ()),
    }
    full = {}
    for name, (params, status, _) in cases.items():
        if status in ("committed", "ambiguous"):
            candidate = evaluate(params)
            verify_geometry(candidate.measure, params)
            full[name] = candidate.measure

    return cases, full


def verify_case(Workspace, case, full_measure, *, full=False):
    params, status, recomputed = case
    workspace = Workspace()
    before = key(workspace.current)
    cancellation = threading.Event() if status == "cancelled" else None
    cancel = cancellation.is_set if cancellation is not None else None
    before_commit = cancellation.set if cancellation is not None else None
    outcome = workspace.apply(params, full=full, cancel=cancel, before_commit=before_commit)
    check(outcome.status == status, f"{outcome.status} ontvangen, {status} verwacht")
    check(key(outcome.snapshot) == key(workspace.current), "uitkomst meldt een verouderde snapshot")
    if full_measure is not None:
        check(outcome.candidate is not None, "berekend kandidaatresultaat ontbreekt")
        check(outcome.candidate.params == params, "kandidaat heeft verkeerde parameters")
        check(outcome.candidate.measure == full_measure, "kandidaat wijkt af van volledige evaluatie")
        if not full:
            check(tuple(outcome.candidate.recomputed) == recomputed, "onverwachte herberekeningsscope")
    if status == "committed":
        after = key(workspace.current)
        check(after == (before[0] + 1, params, full_measure), "foutieve exacte publicatie")
    else:
        check(key(workspace.current) == before, f"{status} heeft de vorige snapshot gewijzigd")
    if status == "cancelled":
        check(cancellation.is_set() and outcome.candidate is not None,
              "annulering heeft de precommit niet bereikt")
    if status == "geometry_error":
        check(outcome.detail.startswith("Extrusion failed:"), "geen afgevangen kernfout in extrusie")


def verify_late_commit(Workspace, evaluate, cases):
    workspace = Workspace()
    earlier = cases["breedte"][0]
    update = workspace.begin(earlier)
    candidate = evaluate(earlier, previous=workspace.current)
    latest = workspace.apply(cases["fillet"][0])
    check(latest.status == "committed", "de recentere bewerking is niet gepubliceerd")
    snapshot = key(workspace.current)
    stale = workspace.commit(update, candidate)
    check(stale.status == "superseded", "verouderde werkgeneratie werd niet verworpen")
    check(key(workspace.current) == snapshot, "verouderd resultaat heeft de actuele versie overschreven")


def kernel_child(params, ready):
    from phase0.model import evaluate

    candidate = evaluate(params)
    verify_geometry(candidate.measure, params)
    ready.set()
    threading.Event().wait()


def recovery_child(params, connection):
    from phase0.model import evaluate

    with connection:
        connection.send(evaluate(params).measure)


def verify_process_recovery(Workspace, case, full_measure, timeout):
    workspace = Workspace()
    previous = key(workspace.current)
    params = case[0]
    workspace.begin(params)
    result = kill_before_commit(kernel_child, (params,), timeout)
    check(key(workspace.current) == previous, "workerstop veranderde de gepubliceerde snapshot")

    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    restart = context.Process(target=recovery_child, args=(params, sender))
    with receiver, sender:
        restart.start()
        try:
            sender.close()
            check(receiver.poll(timeout), "herstart kernelproces gaf geen kandidaat")
            check(receiver.recv() == full_measure, "kandidaat van nieuw kernelproces wijkt af")
            restart.join(timeout)
            check(restart.exitcode == 0, "herstart kernelproces eindigde niet normaal")
            result["restart_exit_code"] = restart.exitcode
        finally:
            if restart.is_alive():
                restart.kill()
                restart.join(timeout)
            if not restart.is_alive():
                restart.close()

    retry = workspace.apply(params)
    check(retry.status == "committed" and key(workspace.current) ==
          (previous[0] + 1, params, full_measure), "rekenpad herstelde niet na workerstop")
    result["recovered"] = True
    return result


def verify_batch(candidates, expected):
    actual = tuple((candidate.params, candidate.measure) for candidate in candidates)
    check(actual == expected, "batch verschilt van volledige evaluatie of invoervolgorde")


def run_timing(Workspace, evaluate, evaluate_batch, widths, expected, cases, trial_count, rng):
    trials = {count: [] for count in WORKER_COUNTS}
    for count in WORKER_COUNTS:
        verify_batch(evaluate_batch(widths, count, rng.randrange(2**32)), expected)
    for _ in range(trial_count):
        order = list(WORKER_COUNTS)
        rng.shuffle(order)
        for count in order:
            seed = rng.randrange(2**32)
            elapsed, candidates = measure(lambda: evaluate_batch(widths, count, seed))
            verify_batch(candidates, expected)
            trials[count].append(elapsed)

    baseline = Workspace().current
    serial = {}
    for scenario in ("breedte", "gat", "fillet"):
        params = cases[scenario][0]
        samples = {"incrementeel": [], "volledig": []}
        previous_by_mode = {"incrementeel": baseline, "volledig": None}
        exact = evaluate(params).measure
        check(evaluate(params, previous=baseline).measure == exact, "warming levert andere geometrie op")
        for _ in range(trial_count):
            order = list(samples)
            rng.shuffle(order)
            for mode in order:
                elapsed, candidate = measure(lambda: evaluate(params, previous=previous_by_mode[mode]))
                check(candidate.measure == exact, "tijdproef levert andere geometrie op")
                samples[mode].append(elapsed)
        serial[scenario] = {mode: timing_summary(times) for mode, times in samples.items()}

    return {
        "onafhankelijke_batch_ms": {count: timing_summary(samples) for count, samples in trials.items()},
        "versnelling_tov_1_worker": {count: statistics.median(trials[1]) / statistics.median(samples)
                                      for count, samples in trials.items()},
        "seriele_featureketen_ms": serial,
    }


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=positive_int, default=DEFAULT_RUNS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--timing-trials", type=positive_int, default=9)
    parser.add_argument("--timeout", type=positive_int, default=60, help="procesdeadline in seconden")
    parser.add_argument("--json", action="store_true", help="druk het resultaat af als JSON")
    return parser.parse_args()


def main():
    args = parse_args()
    from phase0.model import Params, Workspace, evaluate, evaluate_batch, kernel_identity

    rng = random.Random(args.seed)
    cases, full = fixtures(Workspace, evaluate)
    for name, full_measure in full.items():
        verify_case(Workspace, cases[name], full_measure, full=True)
    native_audit = audit_native_reuse(Workspace, evaluate, cases)

    widths = tuple(40.0 + step for step in range(1, 9))
    params_by_width = tuple(Params(width=width, hole_x=10.0) for width in widths)
    full_batch = tuple(evaluate(params) for params in params_by_width)
    for candidate in full_batch:
        verify_geometry(candidate.measure, candidate.params)
    expected = tuple((candidate.params, candidate.measure) for candidate in full_batch)

    schedule = worker_schedule(args.runs, rng)
    labels = tuple(cases)
    case_counts = Counter()
    shuffle_seeds = set()
    for index, count in enumerate(schedule):
        label = labels[index % len(labels)]
        seed = rng.randrange(2**32)
        shuffle_seeds.add(seed)
        try:
            verify_batch(evaluate_batch(widths, count, seed), expected)
            verify_case(Workspace, cases[label], full.get(label))
        except AssertionError as error:
            raise AssertionError(f"run {index + 1}, {count} worker(s), {label}, seed {seed}: {error}") from error
        case_counts[label] += 1

    verify_late_commit(Workspace, evaluate, cases)
    process = verify_process_recovery(Workspace, cases["gat"], full["gat"], args.timeout)
    timing = run_timing(Workspace, evaluate, evaluate_batch, widths, expected, cases,
                        args.timing_trials, rng)
    result = {
        "omgeving": machine_info(),
        "kern": kernel_identity(),
        "seed": args.seed,
        "runs": args.runs,
        "runs_per_workers": dict(sorted(Counter(schedule).items())),
        "runs_per_scenario": dict(case_counts),
        "batch_bodies_per_run": len(widths),
        "verschillende_volgorde_seeds": len(shuffle_seeds),
        "gemengde_of_stille_fouten": 0,
        "native_serialisatieaudit": native_audit,
        "verouderde_publicatie_geweigerd": True,
        "procesinterventie": process,
        "tijden": timing,
        "geheugen": peak_memory(),
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    print(f"{args.runs} herhalingen geslaagd; werkersverdeling {result['runs_per_workers']}")
    print(f"Scenario's {dict(case_counts)}; elke batch bevat {len(widths)} bodies")
    print("Native serialisatieaudit geslaagd, inclusief booleaan zonder overlap")
    print(f"Verouderd resultaat geweigerd; kernelproces beëindigd en hersteld (exit {process['exit_code']})")
    for count, sample in timing["onafhankelijke_batch_ms"].items():
        speedup = timing["versnelling_tov_1_worker"][count]
        print(f"{count:2d} worker(s), batchmediaan {sample['median_ms']:8.2f} ms, versnelling {speedup:.2f}×")
    for label, modes in timing["seriele_featureketen_ms"].items():
        print(f"{label}: incrementeel {modes['incrementeel']['median_ms']:.2f} ms, "
              f"volledig {modes['volledig']['median_ms']:.2f} ms (mediaan)")


if __name__ == "__main__":
    main()
