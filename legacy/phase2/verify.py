"""Headless native acceptance for the phase 2 assembly workbench."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from hashlib import file_digest
from itertools import combinations
import json
from math import ceil, isclose, pi
import os
from pathlib import Path
from shutil import copyfile
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from phase0.model import kernel_identity
from phase0.verify import machine_info, peak_memory

from . import collision, fixtures, storage
from .collision import CollisionCancelled, CollisionIndex, CollisionLimitExceeded, PlacedBody
from .joints import Coupling, Joint, Pose, solve
from .metrics import ProcessMemory
from .model import Assembly, AssemblyError, Cancelled, Definition, Design, Occurrence


LOCAL_LIMIT_MS = 3000.0
DEFAULT_TRIALS = 60
MIB = 1024 ** 2


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def timed(action):
    start = perf_counter_ns()
    result = action()
    return result, (perf_counter_ns() - start) / 1e6


def summary(samples):
    ordered = sorted(samples)
    return {"n": len(ordered), "min_ms": ordered[0], "max_ms": ordered[-1],
            "p50_ms": median(ordered), "p95_ms": ordered[ceil(.95 * len(ordered)) - 1],
            "samples_ms": samples}


def checksum(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def require_close(actual, expected):
    require(isclose(actual, expected, rel_tol=0, abs_tol=1e-6), f"expected {expected}, got {actual}")


def near_pair(first, second):
    return tuple(sorted((first, second)))


def must_raise(exception_type, operation, label):
    try:
        operation()
    except exception_type as error:
        return str(error)
    raise AssertionError(f"{label} did not reject the operation")


def assert_sled(assembly, x):
    occurrence = assembly.occurrences[fixtures.FIRST_SLED]
    require(occurrence.pose.translation == (x, 20.0, 22.0), "first sled has the wrong world pose")
    return occurrence.definition_id


def verify_measure(assembly, measurement, x):
    identifier = assert_sled(assembly, x)
    bore = assembly.definitions[identifier].bore_radius
    require(measurement["occurrence"] == fixtures.FIRST_SLED and measurement["definition"] == identifier,
            "measurement resolved to a different occurrence")
    for actual, expected in zip(measurement["world_bounds_mm"], (x, 20, 22, x + 40, 100, 32), strict=True):
        require_close(actual, expected)
    require_close(measurement["volume_mm3"], 40 * 80 * 10 - pi * bore * bore * 10)


def verify_local_edit(assembly, edit, target):
    require(edit.revision == assembly.revision and tuple(item.id for item in edit.changed) == (fixtures.FIRST_SLED,),
            "a local edit moved occurrences outside the first sled")
    assert_sled(assembly, 40 + target)


def verify_manifest(path, modes, sample_memory):
    expected_leaves, expected_definitions = modes
    assembly, elapsed = timed(lambda: Assembly(path))
    with assembly:
        require(len(assembly.occurrences) == expected_leaves and len(assembly.definitions) == expected_definitions,
                f"unexpected fixture manifest sizes in {path.name}")
        require(len({item.definition_id for item in assembly.occurrences.values()}) == expected_definitions,
                f"manifest {path.name} has unused definitions")
        require(len(assembly.grounded) == expected_leaves // 10 and assembly.revision == 0,
                f"fixture {path.name} is not the original baseline")
        require(assembly.exact_resident == 0, "manifest open eagerly loaded exact bodies")
        assert_sled(assembly, 45)
        sample_memory()
    return {"occurrences": expected_leaves, "unique_definitions": expected_definitions,
            "headless_manifest_open_ms": elapsed, "exact_resident_at_open": 0}


def verify_edit_timings(path, trials, fresh_trials, sample_memory):
    origins = []
    for _ in range(fresh_trials):
        assembly, open_ms = timed(lambda: Assembly(path))
        with assembly:
            require(assembly.exact_resident == 0, "first measure was performed on a warm body")
            measured, measure_ms = timed(lambda: assembly.measure(fixtures.FIRST_SLED))
            verify_measure(assembly, measured, 45)
            require(assembly.exact_resident == 1, "first measurement loaded too many exact definitions")
        editor, editor_open_ms = timed(lambda: Assembly(path))
        with editor:
            require(editor.exact_resident == 0, "first edit was performed on a warm body")
            edit, edit_ms = timed(lambda: editor.edit_joint(fixtures.FIRST_SLED, fixtures.EDITED_SLIDE))
            verify_local_edit(editor, edit, fixtures.EDITED_SLIDE)
            require(editor.exact_resident == 1, "first edit loaded too many exact definitions")
            origins.append({"measure_open_ms": open_ms, "first_exact_measure_ms": measure_ms,
                            "open_plus_first_measure_ms": open_ms + measure_ms,
                            "edit_open_ms": editor_open_ms, "first_exact_edit_ms": edit_ms,
                            "open_plus_first_edit_ms": editor_open_ms + edit_ms,
                            "first_edit_solved_occurrences": edit.solved_occurrences})
        sample_memory()

    with Assembly(path) as assembly:
        key = assert_sled(assembly, 45)
        assembly.exact_body(key)
        _, index_ms = timed(assembly.collision_index)
        assembly.edit_joint(fixtures.FIRST_SLED, fixtures.EDITED_SLIDE)
        assembly.edit_joint(fixtures.FIRST_SLED, fixtures.INITIAL_SLIDE)
        raw, scopes = [], []
        for _ in range(trials):
            edit, elapsed = timed(lambda: assembly.edit_joint(fixtures.FIRST_SLED, fixtures.EDITED_SLIDE))
            verify_local_edit(assembly, edit, fixtures.EDITED_SLIDE)
            require(edit.solved_occurrences == 1, "warm edit rebuilt nodes outside the dirty placement")
            raw.append(elapsed)
            scopes.append(edit.solved_occurrences)
            assembly.edit_joint(fixtures.FIRST_SLED, fixtures.INITIAL_SLIDE)
        require(assembly.exact_resident == 1, "warm local editing expanded the exact-body cache")
        sample_memory()
    return {"fresh_exact_cache": {"condition": "fresh Assembly, operating-system cache uncontrolled/warm",
                                  "raw": origins},
            "warm_edit": {"scope": "cached sled + prior solve + prepared collision index; 5 to 7 mm",
                          "timing": summary(raw), "solved_occurrences": scopes,
                          "exact_resident": 1, "index_build_ms_outside_sample": index_ms}}


def verify_full_ready(path, count, expected, sample_memory):
    samples = []
    for _ in range(count):
        assembly, open_ms = timed(lambda: Assembly(path))
        with assembly:
            require(assembly.exact_resident == 0, "exact ready trial was preloaded")
            result, load_ms = timed(assembly.load_all)
            require(result == assembly.exact_resident == expected, "not all unique exact definitions are ready")
            measured = assembly.measure(fixtures.FIRST_SLED)
            verify_measure(assembly, measured, 45)
            samples.append({"manifest_open_ms": open_ms, "exact_load_all_ms": load_ms,
                            "open_to_full_exact_ready_ms": open_ms + load_ms,
                            "exact_resident": result, "tracked_body_bytes": assembly.tracked_resident_bytes})
            sample_memory()
    return samples


def expected_contacts(module):
    base = f"{module}:base"
    sled = f"{module}:sled"
    fixed = (role for role, _, _ in fixtures.ROLES if role not in ("base", "sled"))
    return {near_pair(base, f"{module}:{role}") for role in fixed} | {
        near_pair(sled, f"{module}:rail-1"), near_pair(sled, f"{module}:rail-2")}


def require_exact_contact(result):
    require(result.classification == "contact" and result.distance is not None and result.volume == 0.0,
            f"expected exact contact for {result.pair}: {result}")
    require_close(result.distance, 0)


def verify_module_collisions(path, *, full_narrow, sample_memory):
    with Assembly(path) as assembly:
        expected = {pair for module in assembly.grounded for pair in expected_contacts(module)}
        index, index_ms = timed(assembly.collision_index)

        def collect_broad():
            pairs = set()
            total = 0
            for batch in index.candidate_batches(batch_size=256):
                total += len(batch)
                pairs.update(near_pair(*pair) for pair in batch)
            require(total == len(pairs), "broad phase emitted duplicate pairs")
            return pairs

        pairs, broad_ms = timed(collect_broad)
        require(pairs == expected, "BVH candidates do not match independent module geometry")
        modules = sorted(assembly.grounded)
        step = max(1, (len(modules) - 1) // 9)
        sampled_modules = set(modules[::step][:9]) | {modules[-1]}
        sample_ids = {item.id for item in assembly.occurrences.values() if item.module in sampled_modules}
        expected_exact = expected if full_narrow else {pair for pair in expected if pair[0] in sample_ids}

        def exact_pairs():
            results = set()
            for result in assembly.collisions(dirty=None if full_narrow else sample_ids):
                require_exact_contact(result)
                pair = near_pair(*result.pair)
                require(pair not in results, "narrow phase emitted a repeated pair")
                results.add(pair)
            return results

        exact, narrow_ms = timed(exact_pairs)
        require(exact == expected_exact, "narrow phase missed or added an analytical contact")
        edit, edit_ms = timed(lambda: assembly.edit_joint(fixtures.FIRST_SLED, fixtures.EDITED_SLIDE))
        verify_local_edit(assembly, edit, fixtures.EDITED_SLIDE)
        dirty, dirty_ms = timed(lambda: tuple(assembly.collisions(dirty=(fixtures.FIRST_SLED,))))
        require({near_pair(*result.pair) for result in dirty} ==
                {pair for pair in expected_contacts(fixtures.FIRST_MODULE) if fixtures.FIRST_SLED in pair},
                "dirty collision query did not isolate the adjacent rails")
        for result in dirty:
            require_exact_contact(result)
        sample_memory()
        return {"index_ms": index_ms, "broad_ms": broad_ms, "broad_pairs": len(pairs),
                "narrow_scope": "all candidates" if full_narrow else "ten spatially distributed modules",
                "narrow_full": full_narrow, "narrow_exact_pairs": len(exact), "narrow_ms": narrow_ms,
                "shift_ms": edit_ms, "dirty_exact_ms": dirty_ms,
                "dirty_pairs": [asdict(result) for result in dirty], "resident_after": assembly.exact_resident}


def verify_controlled_collisions(directory):
    designs = fixtures.collision_cases()
    designs["indeterminate"] = designs["overlap"]
    expected = {"clearance": (.1, 0), "contact": (0, 0), "overlap": (0, 10),
                "indeterminate": (None, None)}
    results = {}
    for label, (distance, volume) in expected.items():
        path = directory / f"contact-{label}.opusasm"
        missing = (fixtures.COLLISION_B_DEFINITION,) if label == "indeterminate" else ()
        storage.create(path, designs[label], missing=missing)
        with Assembly(path) as assembly:
            before = dict(assembly.occurrences)
            values, elapsed = timed(lambda: tuple(assembly.collisions(clearance=.11)))
            require(len(values) == 1 and values[0].pair == fixtures.COLLISION_PAIR,
                    "controlled fixture did not report the expected occurrence pair")
            result = values[0]
            require(result.classification == label, f"controlled fixture {label}: {result}")
            if label == "indeterminate":
                require(result.distance is None and result.volume is None and fixtures.COLLISION_PAIR[1] in result.error,
                        "missing native body was reported as an exact result")
            else:
                require_close(result.distance, distance)
                require_close(result.volume, volume)
            require(assembly.revision == 0 and assembly.occurrences == before,
                    "collision analysis changed the published model")
            results[label] = {"wall_ms": elapsed, **asdict(result)}
    return results


def verify_flat_contact(directory):
    cube = Definition("cube", "block", (0., 0., 0., 10., 10., 10.))
    ring = Definition("ring", "cylinder", (-5., -5., 0., 5., 5., 10.), 2.)
    narrow_ring = Definition("narrow-ring", ring.kind, ring.bounds, .5)
    plug = Definition("plug", "cylinder", (-1., -1., 0., 1., 1., 10.))
    tilted = (.6, 0., .8, 0., 1., 0., -.8, 0., .6)
    cases = {
        "flat": (cube, cube, Pose((10., 0., 0.)), "contact", 0., 0.),
        "separated": (cube, cube, Pose((10.25, 0., 0.)), "clearance", .25, 0.),
        "overlap": (cube, cube, Pose((9., 0., 0.)), "overlap", 0., 100.),
        "thin-overlap": (cube, cube, Pose((10. - 5e-8, 0., 0.)), "indeterminate", 0., None),
        "thin-gap": (cube, cube, Pose((10. + 5e-8, 0., 0.)), "contact", 0., 0.),
        "hole-clearance": (ring, plug, Pose((0., 0., 10.)), "clearance", 1., 0.),
        "narrow-hole": (narrow_ring, plug, Pose((0., 0., 10.)), "contact", 0., 0.),
        "tilted-edge": (cube, cube, Pose((10., 0., 5.), tilted), "contact", 0., 0.),
        "corner": (cube, cube, Pose((10., 10., 10.)), "contact", 0., 0.),
    }
    expected, occurrences, grounded = {}, [], {}
    for station, station_x in enumerate((0., 35_000.)):
        for index, (label, (first, second, pose, kind, distance, volume)) in enumerate(cases.items()):
            group = f"{station}:{label}"
            pair = f"{group}:a", f"{group}:b"
            x = station_x + 100. * index
            offset_x, offset_y, offset_z = pose.translation
            grounded[group] = Pose()
            occurrences.extend((Occurrence(pair[0], first.id, group, Pose((x, 0., 0.))),
                                Occurrence(pair[1], second.id, group,
                                           Pose((x + offset_x, offset_y, offset_z), pose.rotation))))
            expected[pair] = kind, distance, volume
    design = Design("Analytical planar interference checks", (cube, ring, narrow_ring, plug),
                    tuple(occurrences), grounded, ())
    path = storage.create(directory / "flat-contact.opusasm", design)
    with Assembly(path, parallel=False) as assembly:
        options = {"clearance": .3, "batch_size": 2}
        actual = tuple(assembly.collisions(**options))
        require(len(actual) == len(expected) and {result.pair for result in actual} == set(expected),
                "planar contact test did not exercise each intended pair exactly once")
        for result in actual:
            reference = collision.classify_pair(result.pair, assembly._collision_shape, _use_contact_witness=False)
            require(result == reference, f"planar contact changed the full OCCT result: {result} != {reference}")
            kind, distance, volume = expected[result.pair]
            require(result.classification == kind, f"unexpected analytical contact classification: {result}")
            require_close(result.distance, distance)
            if volume is None:
                require(result.volume is None, f"uncertain overlap reported a volume: {result}")
            else:
                require_close(result.volume, volume)

        with patch.object(collision, "BRepExtrema_DistShapeShape", wraps=collision.BRepExtrema_DistShapeShape) as exact:
            flat = collision.classify_pair(("0:flat:a", "0:flat:b"), assembly._collision_shape)
            require(flat.classification == "contact" and not exact.called,
                    "the supported plane witness still computed the native distance")
            for label in ("hole-clearance", "thin-gap", "thin-overlap", "tilted-edge", "corner"):
                exact.reset_mock()
                pair = f"0:{label}:a", f"0:{label}:b"
                result = collision.classify_pair(pair, assembly._collision_shape)
                require(result.classification == expected[pair][0] and exact.called,
                        f"{label} bypassed the full distance calculation without a plane witness")

        bounded = []
        must_raise(CollisionLimitExceeded, lambda: bounded.extend(assembly.collisions(**options, max_pairs=4)),
                   "planar contact pair limit")
        require(tuple(bounded) == actual[:4], "pair limit lost or reordered planar contact results")
        stopped = False
        scan = assembly.collisions(**options, cancel=lambda: stopped)
        try:
            require((next(scan), next(scan)) == actual[:2], "cancellable scan changed the first exact batch")
            stopped = True
            must_raise(Cancelled, lambda: next(scan), "planar contact cancellation")
        finally:
            scan.close()
        require(assembly.revision == 0, "planar contact verification changed the assembly revision")

    # A small native gap or penetration can disappear when placed at 35 m.
    unit_box = Definition("unit-box", "block", (0., 0., 0., 1., 1., 1.))
    first = collision._world_body(PlacedBody(storage.primitive(unit_box), (35_000., 0., 0.)))
    first_bounds = collision._bounds(first)
    for offset in (0., -1e-12, 1e-12):
        shifted = Definition("shifted-box", "block", (offset, 0., 0., 1. + offset, 1., 1.))
        second = collision._world_body(PlacedBody(storage.primitive(shifted), (35_001., 0., 0.)))
        second_bounds = collision._bounds(second)
        require(first_bounds[3] == second_bounds[0], "rounded bounds must suggest the same contact plane")
        require(collision.flat_contact(first, second, first_bounds, second_bounds) == (offset == 0.),
                "rounded world bounds hid a native gap or penetration")
    return {"pairs": len(expected), "classes": dict(Counter(result.classification for result in actual)),
            "full_kernel_equivalent": True, "plane_witness_and_fallback": True,
            "pair_limit_and_cancellation": True, "native_support_precision": True}


def verify_planned_collisions(directory):
    from phase1.planner import local_plan

    from .planner_jobs import PARALLEL_PAIR_MINIMUM, PARALLEL_PAIR_SLOTS, PARALLEL_PAIRS_PER_JOB, _jobs
    from .service import _collision

    # Use shared definitions with more independent contacts than a small scan.
    path = storage.create(directory / 'collision-plan.opusasm', fixtures.assembly('medium', reused=True))
    group = PARALLEL_PAIR_MINIMUM
    expected_plan = local_plan(group, min_parallel=group, max_slots=PARALLEL_PAIR_SLOTS)
    with Assembly(path, parallel=False) as serial, Assembly(path) as planned:
        # Exercise several full leases and an uneven final batch independently of hardware.
        candidate_count = 2 * group + 1
        candidates = next(planned.collision_index().candidate_batches(batch_size=candidate_count))
        require(len(candidates) == candidate_count, 'The partition fixture must span several leases')
        for slots in (2, PARALLEL_PAIR_SLOTS):
            jobs = tuple(_jobs(planned, candidates, slots, cancel=None))
            require(tuple(pair for job in jobs for pair in job.pairs) == tuple(candidates),
                    'Collision leases skipped, repeated, or reordered candidate pairs')
            require(all(0 < len(job.pairs) <= PARALLEL_PAIRS_PER_JOB for job in jobs),
                    'A collision lease exceeded the foreground scheduling cap')

        options = {'batch_size': group, 'max_pairs': 2 * group + 2}

        def partial(assembly):
            results = []
            try:
                results.extend(assembly.collisions(**options))
            except CollisionLimitExceeded:
                return results
            raise AssertionError('The bounded collision scan did not report its incomplete scope')

        expected = partial(serial)
        _, original_poses = planned.revision, dict(planned.occurrences)
        actual = partial(planned)
        require(len(actual) == options['max_pairs'] and actual == expected,
                'Planned interference changed pair order, contact classification, or exact geometry')
        require(planned.planner_profile['mode'] == expected_plan.mode and
                planned.planner_profile['slots'] == expected_plan.slots,
                'The assembly did not select the expected interference path')
        require(planned.revision == 0 and planned.occurrences == original_poses,
                'A bounded scan changed the authoritative assembly')
        if expected_plan.mode == 'process':
            require(planned.exact_resident <= 4,
                    'Parallel candidate work loaded all exact bodies into the assembly owner')
            require(0 < planned.planner_profile['max_pairs_per_parallel_job'] <= PARALLEL_PAIRS_PER_JOB,
                    'The actual parallel scan exceeded its configured per-lease pair cap')
            hits = planned.planner_profile['contact_memo_hits']
            require(hits > 0 and planned.planner_profile['native_pair_calls'] + hits == len(actual),
                    'Repeated exact contacts were not reused within the bounded scan')
        require(all(result.classification == 'contact' for result in actual),
                'The planned fixture did not retain analytical exact contacts')
        report = _collision(planned, fixtures.FIRST_SLED, 1, cancel=None)
        require(report['counts']['contact'] == 1 and not report['complete'] and
                report['planning']['mode'] == 'inline',
                'The current-occurrence desktop scan lost its one-pair action limit')

    with Assembly(path) as assembly:
        edit = assembly.edit_joint(fixtures.FIRST_SLED, 7)
        verify_local_edit(assembly, edit, 7)
        require(assembly.exact_resident == 1 and assembly.planner_profile['mode'] == 'inline',
                'The first exact local joint edit left the inline route or loaded unrelated bodies')
    return {'mode': expected_plan.mode, 'slots': expected_plan.slots, 'exact_pairs': len(actual),
            'serial_equivalent': True, 'scoped_limit_preserved': True, 'joint_inline': True,
            'parallel_pair_cap': PARALLEL_PAIRS_PER_JOB}


def exhaustive_pairs(bounds, dirty=None):
    pairs = set()
    for first, second in combinations(bounds, 2):
        if dirty is not None and first not in dirty and second not in dirty:
            continue
        a, b = bounds[first], bounds[second]
        if all(max(a[axis], b[axis]) <= min(a[axis + 3], b[axis + 3]) + 1e-6 for axis in range(3)):
            pairs.add(near_pair(first, second))
    return pairs


def flatten_pairs(index, **options):
    pairs = [near_pair(*pair) for batch in index.candidate_batches(**options) for pair in batch]
    require(len(pairs) == len(set(pairs)), "BVH returned repeated pairs")
    return set(pairs)


def verify_dense():
    def box(x):
        return x, 0.0, 0.0, x + 10, 10.0, 10.0

    count = 48
    bounds = {f"dense:{i:03}": box(i * .15) for i in range(count)}
    bounds["transition"] = box(40.0)
    index = CollisionIndex(bounds)
    initial = flatten_pairs(index, batch_size=17)
    require(initial == exhaustive_pairs(bounds) and len(initial) == count * (count - 1) // 2,
            "dense broad phase differs from the exhaustive baseline")
    dirty = {"transition", "dense:000"}
    for name, x in (("transition", 4.0), ("dense:000", 73.0)):
        bounds[name] = box(x)
        index.update(name, bounds[name])
    updated = flatten_pairs(index, batch_size=19)
    incremental = flatten_pairs(index, dirty=dirty, batch_size=19)
    require(updated == exhaustive_pairs(bounds) and incremental == exhaustive_pairs(bounds, dirty),
            "dense refit or dirty scope suffers a false negative")
    require(any("transition" in pair for pair in incremental) and all("dense:000" not in pair for pair in updated),
            "dense transition did not create and remove pairs")
    partial = []

    def read_with_limit():
        for batch in index.candidate_batches(max_pairs=13, batch_size=4):
            partial.extend(batch)

    must_raise(CollisionLimitExceeded, read_with_limit, "dense candidate budget")
    require(len(partial) == 13, "partial dense work exceeded or lost its programmed budget")
    checkpoints = 0

    def cancel():
        nonlocal checkpoints
        checkpoints += 1
        return checkpoints >= 4

    must_raise(CollisionCancelled, lambda: tuple(index.candidate_batches(batch_size=5, cancel=cancel)),
               "dense collision cancellation")
    require(checkpoints == 4, "dense cancellation callback was not respected")

    shape = storage.primitive(Definition("cube", "block", box(0.0)))
    small = {f"exact:{i}": box(i * .2) for i in range(8)}
    small_index = CollisionIndex(small)
    exact = []
    for batch in small_index.scan(lambda name: PlacedBody(shape, (small[name][0], 0, 0)), batch_size=7):
        for result in batch:
            first, second = result.pair
            x = abs(small[first][0] - small[second][0])
            require(result.classification == "overlap", f"dense pair did not overlap: {result}")
            require_close(result.volume, 100 * (10 - x))
            exact.append(near_pair(first, second))
    require(len(exact) == len(set(exact)) and set(exact) == exhaustive_pairs(small),
            "dense exact scan differs from independent exhaustive pairs")
    return {"occurrences": len(bounds), "broad_before": len(initial), "broad_after": len(updated),
            "dirty_after": len(incremental), "dense_small_exact_pairs": len(exact),
            "candidate_budget_partial_pairs": len(partial), "cancellation_checkpoint": checkpoints}


def verify_gate_faults(source, directory):
    results = {}
    for label in ("corrupt", "missing"):
        destination = directory / f"fault-{label}.opusasm"
        copyfile(source, destination)
        with Assembly(destination) as untouched:
            broken = assert_sled(untouched, 45)
            kept = untouched.occurrences[f"{fixtures.FIRST_MODULE}:base"].definition_id
        with closing(sqlite3.connect(destination)) as database, database:
            if label == "corrupt":
                count = database.execute("UPDATE body SET checksum = ? WHERE def_id = ?",
                                         ("0" * 64, broken)).rowcount
            else:
                count = database.execute("DELETE FROM body WHERE def_id = ?", (broken,)).rowcount
        require(count == 1, "fault injection did not change the targeted body")
        damaged_digest = checksum(destination)
        with Assembly(destination) as assembly:
            assembly.exact_body(kept)
            cached_bytes = assembly.tracked_resident_bytes
            before = assembly.revision, dict(assembly.occurrences)
            error_measure = must_raise(AssemblyError, lambda: assembly.measure(fixtures.FIRST_SLED), label)
            error_edit = must_raise(AssemblyError, lambda: assembly.edit_joint(fixtures.FIRST_SLED, 7), label)
            error_all = must_raise(AssemblyError, assembly.load_all, label)
            require((assembly.revision, assembly.occurrences) == before and assembly.exact_resident == 1 and
                    assembly.resident(kept) and assembly.tracked_resident_bytes == cached_bytes,
                    "a failed exact load or edit changed authoritative state or staged cache")
            assembly.save()
        require(checksum(destination) == damaged_digest, "no-op save rewrote a faulted assembly")
        with Assembly(destination) as reopened:
            assert_sled(reopened, 45)
            require(reopened.revision == 0, "failed native operations were persisted")
            reopened.exact_body(kept)
        results[label] = {"measure_error": error_measure, "edit_error": error_edit,
                          "load_all_error": error_all, "old_revision_retained": True, "reopen": True}
    return results


def verify_lifecycle(source, directory):
    destination = directory / "save-reopen.opusasm"
    copyfile(source, destination)
    before_digest = checksum(destination)
    checkpoints = 0

    def cancel():
        nonlocal checkpoints
        checkpoints += 1
        return checkpoints >= 2

    with Assembly(destination) as assembly, Assembly(destination) as stale:
        assembly.exact_body(assert_sled(assembly, 45))
        before = assembly.revision, dict(assembly.occurrences), assembly.exact_resident
        must_raise(Cancelled, lambda: assembly.edit_joint(fixtures.FIRST_SLED, 7, cancel=cancel), "prepublish cancel")
        require(checkpoints == 2 and (assembly.revision, assembly.occurrences, assembly.exact_resident) == before,
                "cancelled local edit partly published a revision")
        must_raise(Cancelled, lambda: assembly.load_all(cancel=lambda: True), "exact readiness cancel")
        require(assembly.exact_resident == before[2], "cancelled readiness changed stable body cache")
        must_raise(AssemblyError, lambda: assembly.edit_joint(fixtures.FIRST_SLED, 1000), "joint travel limit")
        require((assembly.revision, assembly.occurrences, assembly.exact_resident) == before,
                "a conflicting joint changed the authoritative revision")
        assembly.save()
        require(checksum(destination) == before_digest, "save rewrote the unchanged baseline")
        edit = assembly.edit_joint(fixtures.FIRST_SLED, 7)
        verify_local_edit(assembly, edit, 7)
        _, elapsed = timed(assembly.save)
        require(assembly.revision == 1, "edit has the wrong committed revision")

        stale.edit_joint(fixtures.FIRST_SLED, 9)
        stale_reason = must_raise(AssemblyError, stale.save, "stale assembly save")
    with Assembly(destination) as reopened:
        require(reopened.revision == 1 and reopened.joint_for(fixtures.FIRST_SLED).value == 7,
                "reopen missed the committed joint value or revision")
        verify_measure(reopened, reopened.measure(fixtures.FIRST_SLED), 47)
    return {"checkpoint": checkpoints, "cancel_preserves_version": True, "limits_preserve_version": True,
            "stale_rejected": stale_reason, "saved_revision": 1, "save_ms": elapsed,
            "reopened_sled_x_mm": 47}


def verify_shared_definition(source, directory):
    from phase1 import model as part_model, storage as part_storage

    destination = directory / "shared-definition.opusasm"
    part_path = directory / "altered-sled.opus"
    copyfile(source, destination)
    with Assembly(destination) as assembly:
        identifier = assert_sled(assembly, 45)
        before = dict(assembly.occurrences)
        expected_ids = sorted(item.id for item in before.values() if item.definition_id == identifier)
        require(len(expected_ids) > 1, "shared-definition fixture did not actually share a body")
        bore = assembly.definitions[identifier].bore_radius
        part = part_model.Document(
            "Slede 41 × 80 × 10 mm", (("breedte", "41 mm"), ("diepte", "80 mm"), ("hoogte", "10 mm")),
            part_model.rectangle(41, 80), ("A", "B", "C", "D"),
            (part_model.Feature("Extrusie", "extrude", (("height", "hoogte"),)),
             part_model.Feature("Boring", "hole", (("x", "breedte/2"), ("y", "diepte/2"),
                                                   ("diameter", bore * 2), ("depth", None)), "face")),
        )
        part_storage.save(part, part_path)
        assembly.exact_body(identifier)
        original_index = assembly.collision_index()
        edit, elapsed = timed(lambda: assembly.replace_part(identifier, part_path))
        require(sorted(item.id for item in edit.changed) == expected_ids and len(edit.definitions) == 1 and
                assembly.occurrences == before, "shared definition changed unrelated rows or occurrence poses")
        require(not assembly.resident(identifier) and assembly.collision_index() is not original_index,
                "replacement did not invalidate stale exact geometry or bounds")
        measurement = assembly.measure(fixtures.FIRST_SLED)
        require_close(measurement["world_bounds_mm"][3], 86)
        require_close(measurement["volume_mm3"], 41 * 80 * 10 - pi * bore ** 2 * 10)
        assembly.save()
    with Assembly(destination) as reopened:
        require(reopened.revision == 1 and reopened.occurrences == before and
                reopened.measure(fixtures.FIRST_SLED) == measurement,
                "saved shared replacement could not reproduce the same geometry")
    return {"definition": identifier, "scope": expected_ids, "wall_ms": elapsed,
            "new_world_bounds_mm": measurement["world_bounds_mm"], "reopened": True}


def verify_coupled(directory, size, sample_memory):
    design = fixtures.assembly(size, coupled=True)
    path = directory / "coupled.opusasm"
    _, preparation_ms = timed(lambda: storage.create(path, design))
    number = len(design.grounded)
    with Assembly(path) as assembly:
        before = dict(assembly.occurrences)
        edit, elapsed = timed(lambda: assembly.edit_joint(fixtures.FIRST_SLED, 7))
        expected = {f"{module}:sled" for module in design.grounded}
        require({item.id for item in edit.changed} == expected, "coupled edit applied the wrong placement scope")
        for name, current in assembly.occurrences.items():
            old = before[name]
            if name in expected:
                require(current.pose.translation == (old.pose.translation[0] + 2, *old.pose.translation[1:]),
                        f"coupled sled {name} did not move exactly 2 mm")
            else:
                require(current == old, f"fixed occurrence {name} changed in a coupled edit")
        full_design = fixtures.edit_first_slide(design)
        full = solve(full_design.grounded, tuple(reversed(full_design.joints)), tuple(reversed(full_design.couplings)))
        require(full.status == "solved" and all(full.poses[name] == current.pose
                                               for name, current in assembly.occurrences.items()),
                "coupled publication differs from reversed full joint evaluation")
        second, second_ms = timed(lambda: assembly.edit_joint(fixtures.FIRST_SLED, 5))
        require(second.solved_occurrences == number and assembly.occurrences == before,
                "warm coupled update could not restore exactly its original placement scope")
        sample_memory()
    return {"modules": number, "unique_definitions": len(design.definitions), "prepare_ms": preparation_ms,
            "first_drive_ms": elapsed, "first_solved_occurrences": edit.solved_occurrences,
            "changed_sliders": len(expected), "warm_return_ms": second_ms,
            "warm_solved_occurrences": second.solved_occurrences, "full_equivalent": True}


def verify_joint_diagnostics():
    ground = {"ground": Pose()}
    slider = Joint("guide", "ground", "shoe", "slider", limits=(0, 12))
    stop = Joint("stop", "ground", "shoe", offset=(7, 0, 0))
    closure = solve(ground, (slider, stop))
    require(closure.status == "solved" and closure.values == {"guide": 7}, "closed slider did not resolve to 7 mm")
    misaligned = solve(ground, (slider, Joint("stop", "ground", "shoe", offset=(7, 1, 0))), previous=closure)
    require(misaligned.status == "conflict" and misaligned.poses == closure.poses and
            misaligned.diagnostics[0].code == "closure", "closed mechanism accepted an incompatible axis")

    hinge = Joint("hinge", "ground", "door", "hinge", axis=(0, 0, 1), value=90)
    rotation = solve(ground, (hinge,))
    for actual, expected in zip(rotation.poses["door"].point((1, 0, 0)), (0, 1, 0), strict=True):
        require_close(actual, expected)
    references = (Joint("a", "ground", "a", "slider"), Joint("b", "ground", "b", "slider"))
    links = (Coupling("x", "a", "b", 2, 1), Coupling("y", "b", "a", .25, 1))
    coupled = solve(ground, references, links)
    require(coupled.status == "solved" and coupled.values == {"a": 2.5, "b": 6},
            "affine closure did not satisfy both exact equations")
    return {"closed_slider_mm": closure.values["guide"], "hinge_degrees": rotation.values["hinge"],
            "affine_cycle": coupled.values, "closure_conflict": asdict(misaligned.diagnostics[0])}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=Path(__file__).with_name(".fixtures"),
                        help="prepared size-keyed directory with .opusasm files")
    parser.add_argument("--trials", type=int, help="warm edit repetitions (default 60)")
    parser.add_argument("--fresh-trials", type=int, help="fresh exact-cache repetitions (default 3)")
    parser.add_argument("--ready-runs", type=int, default=2, help="full exact readiness repetitions")
    parser.add_argument("--quick", action="store_true", help="run a small functional smoke, no large timing gate")
    parser.add_argument("--large-exact", action="store_true", help="check all 50,000 large narrow-phase candidates")
    parser.add_argument("--output", type=Path, help="write the raw JSON report to this path")
    parser.add_argument("--json", action="store_true", help="emit the raw JSON report on stdout")
    args = parser.parse_args()
    args.trials = args.trials if args.trials is not None else (3 if args.quick else DEFAULT_TRIALS)
    args.fresh_trials = args.fresh_trials if args.fresh_trials is not None else (1 if args.quick else 3)
    if args.trials < (1 if args.quick else DEFAULT_TRIALS) or args.fresh_trials < 1 or args.ready_runs < 1:
        parser.error("Use at least 60 warm edit trials outside --quick and positive counts for other trials")
    return args


def execute(args):
    sizes = {"small": (100, 20), "medium": (5000, 500), "large": (50000, 5000)}
    selected = ("small",) if args.quick else tuple(sizes)
    target = "small" if args.quick else "large"
    all_fixtures = {name: (args.fixtures / f"{name}.opusasm").resolve() for name in sizes}
    fixture_paths = {name: all_fixtures[name] for name in selected}
    if args.output is not None and args.output.resolve() in all_fixtures.values():
        raise ValueError("The output report must not replace a prepared assembly")
    memory = ProcessMemory() if os.name == "nt" else None

    def sample_memory():
        if memory is not None:
            memory.sample()

    try:
        with TemporaryDirectory(prefix="opus-phase2-verification-") as temporary:
            directory = Path(temporary)
            if args.quick and not fixture_paths["small"].is_file():
                fixture_paths["small"] = storage.create(directory / "small.opusasm", fixtures.assembly("small"))
            before = {name: checksum(path) for name, path in fixture_paths.items()}
            sample_memory()
            manifest = {name: verify_manifest(path, sizes[name], sample_memory)
                        for name, path in fixture_paths.items()}
            edits = verify_edit_timings(fixture_paths[target], args.trials, args.fresh_trials, sample_memory)
            ready = verify_full_ready(fixture_paths[target], 1 if args.quick else args.ready_runs,
                                      sizes[target][1], sample_memory)
            module_collisions = {name: verify_module_collisions(path, full_narrow=args.large_exact or name != "large",
                                                                 sample_memory=sample_memory)
                                 for name, path in fixture_paths.items()}
            results = {
                "mode": "quick" if args.quick else "acceptance", "environment": machine_info(),
                "kernel": kernel_identity(), "manifest": manifest, "local_edit_fixture": target,
                "local_edit": edits, "full_exact_readiness": ready,
                "coupled": verify_coupled(directory, "small" if args.quick else "medium", sample_memory),
                "joint_diagnostics": verify_joint_diagnostics(), "module_interference": module_collisions,
                "controlled_interference": verify_controlled_collisions(directory), "dense": verify_dense(),
                "flat_contact_interference": verify_flat_contact(directory),
                "planned_interference": verify_planned_collisions(directory),
                "faults": verify_gate_faults(fixture_paths["small"], directory),
                "lifecycle": verify_lifecycle(fixture_paths["small"], directory),
                "shared_definition_edit": verify_shared_definition(fixture_paths["small"], directory),
            }
            after = {name: checksum(path) for name, path in fixture_paths.items()}
            require(after == before, "benchmark changed a prepared source file")
            results["fixture_sha256"] = before
            results["prepared_fixtures_unchanged"] = True
            sample_memory()
            results["process_peak_memory"] = peak_memory()
            results["process_commit_sampling"] = memory.report() if memory is not None else None
    finally:
        if memory is not None:
            memory.close()

    p95 = results["local_edit"]["warm_edit"]["timing"]["p95_ms"]
    results["warm_local_edit_gate"] = {"verified": not args.quick, "passed": None if args.quick else p95 <= LOCAL_LIMIT_MS,
                                       "p95_ms": p95, "limit_ms": LOCAL_LIMIT_MS}
    return results


def main():
    args = parse_args()
    report = execute(args)
    raw = json.dumps(report, allow_nan=False, indent=2)
    if args.output is not None:
        args.output.write_text(raw + "\n", encoding="utf-8")
    if args.json:
        print(raw)
    else:
        gate = report["warm_local_edit_gate"]
        print(f"{report['mode']}: {args.trials} warm edits on {report['local_edit_fixture']}, p95 {gate['p95_ms']:.2f} ms")
        print("Exact loading, joints, contact, selective refits, fault recovery and durable edits verified")
        for name, scope in report["module_interference"].items():
            print(f"{name}: {scope['broad_pairs']} broad pairs, {scope['narrow_exact_pairs']} exact contacts")
    return 1 if report["warm_local_edit_gate"]["passed"] is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
