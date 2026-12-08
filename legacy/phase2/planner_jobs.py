"""Process-safe exact interference jobs built from immutable assembly snapshots."""

from collections import OrderedDict
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from multiprocessing import current_process

from phase1.planner import DEFAULT_SCRATCH_BYTES, Planner, PlannerCancelled, local_plan

from phase1.planner_worker import _serve

from .collision import CollisionCancelled, CollisionResult, PlacedBody, classify_pair
from .model import IDENTITY, AssemblyError, checkpoint
from .storage import decode_body


# Below this count, the local exact checks avoid duplicating B-reps and process startup.
PARALLEL_PAIR_MINIMUM = 128
PARALLEL_PAIR_SLOTS = 4
# A queued editor can take over a core at the next exact job boundary.
PARALLEL_PAIRS_PER_JOB = 16
CONTACT_MEMO_CAPACITY = 16_384
# Reserve a wide numerical margin relative to OCCT's contact precision.
CONTACT_MEMO_MAX_COORDINATE = 1 << 24


@dataclass(frozen=True)
class CollisionJob:
    pairs: tuple
    poses: dict
    payloads: dict
    contact_frames: dict
    resident_bytes: int
    cache_bytes: int


def _prepare_worker(threads):
    def run(job, announce):
        announce()
        shapes = OrderedDict()
        cached_size = 0

        def body_for(identifier):
            nonlocal cached_size
            definition, pose = job.poses[identifier]
            if definition in shapes:
                shapes.move_to_end(definition)
                shape, _ = shapes[definition]
            else:
                body = job.payloads[definition]
                shape, size = None, 0
                if body is not None:
                    try:
                        candidate, cost = decode_body(*body)
                        if cost <= job.resident_bytes:
                            shape, size = candidate, cost
                    except AssemblyError:
                        pass
                if size <= job.cache_bytes:
                    while cached_size + size > job.cache_bytes:
                        _, (_, removed) = shapes.popitem(last=False)
                        cached_size -= removed
                    shapes[definition] = (shape, size)
                    cached_size += size
            return PlacedBody(shape, pose.translation, pose.rotation) if shape is not None else None

        # Several pairs can refer to the same placed solid. Keep only its validity
        # and exact bounds for this immutable job, without retaining another B-rep.
        body_checks = {}
        certified = set()
        results = tuple(classify_pair(pair, body_for, _body_checks=body_checks,
                                      _contact_frame=job.contact_frames.get(pair), _certified=certified)
                        for pair in job.pairs)
        return {'pairs': results, 'certified': certified}

    return run


def serve_collision(connection, threads, cpus):
    """Use one private OCCT context per planner slot."""
    _serve(connection, threads, cpus, _prepare_worker)


def _scratch_bytes(job):
    packed = sum(len(body[0]) for body in job.payloads.values() if body is not None)
    return DEFAULT_SCRATCH_BYTES + packed + min(job.cache_bytes, 8 * packed)


def _batch_inputs(assembly, candidates, cancel):
    poses = {}
    payloads = {}
    for pair in candidates:
        for identifier in pair:
            if identifier in poses:
                continue
            checkpoint(cancel)
            item = assembly.occurrences[identifier]
            definition = item.definition_id
            poses[identifier] = (definition, item.pose)
            if definition not in payloads:
                try:
                    payloads[definition] = assembly._body_payload(definition)
                except AssemblyError:
                    payloads[definition] = None
    return poses, payloads


def _contact_keys(candidates, poses, payloads, cancel):
    """Key only exact translation congruences with identical stored B-reps."""
    fingerprints = {}
    keys = {}
    for pair in candidates:
        checkpoint(cancel)
        definition_a, a = poses[pair[0]]
        definition_b, b = poses[pair[1]]
        if a.rotation != IDENTITY or b.rotation != IDENTITY:
            continue
        if not all(-CONTACT_MEMO_MAX_COORDINATE <= value <= CONTACT_MEMO_MAX_COORDINATE
                   and value == int(value) for value in (*a.translation, *b.translation)):
            continue
        for definition in (definition_a, definition_b):
            if definition in fingerprints:
                continue
            body = payloads[definition]
            # A recorded checksum alone can also occur in a corrupt row. Include
            # the actual packed bytes in the identity used before decoding.
            fingerprints[definition] = ((sha256(body[0]).digest(), body[1]) if body is not None
                                        and isinstance(body[0], bytes) and isinstance(body[1], str) else None)
        first, second = fingerprints[definition_a], fingerprints[definition_b]
        if first is not None and second is not None:
            delta = tuple(int(end) - int(start) for start, end in zip(a.translation, b.translation, strict=True))
            keys[pair] = first, second, delta
    return keys


def _jobs(assembly, candidates, slots, cancel, *, inputs=None, contact_keys=None):
    poses, payloads = _batch_inputs(assembly, candidates, cancel) if inputs is None else inputs
    contact_keys = {} if contact_keys is None else contact_keys
    size = min(PARALLEL_PAIRS_PER_JOB, (len(candidates) + slots - 1) // slots)
    for offset in range(0, len(candidates), size):
        checkpoint(cancel)
        partition = candidates[offset:offset + size]
        job_poses = {identifier: poses[identifier] for pair in partition for identifier in pair}
        job_payloads = {definition: payloads[definition] for definition, _ in job_poses.values()}
        frames = {pair: contact_keys[pair][2] for pair in partition if pair in contact_keys}
        yield CollisionJob(partition, job_poses, job_payloads, frames, assembly._resident_budget,
                           assembly._resident_budget // slots)


def collision_batches(assembly, *, dirty, clearance, batch_size, max_pairs, cancel):
    index = assembly.collision_index()
    batches = index.candidate_batches(dirty=dirty, clearance=clearance, batch_size=batch_size,
                                      max_pairs=max_pairs, cancel=cancel)
    profile = {'operation': 'collision', 'mode': 'inline', 'job_count': 0,
               'slots': 1, 'threads_per_job': 1, 'max_pairs_per_parallel_job': 0,
               'native_pair_calls': 0, 'contact_memo_hits': 0, 'contact_memo_peak_entries': 0}
    assembly.planner_profile = profile
    parallel = assembly._parallel and not current_process().daemon
    certificates = OrderedDict()
    revision = assembly.revision
    with ExitStack() as stack:
        planner = None
        for candidates in batches:
            checkpoint(cancel)
            if assembly.revision != revision:
                raise AssemblyError('Samenstelling gewijzigd tijdens botsingsonderzoek')
            plan = (local_plan(len(candidates), min_parallel=PARALLEL_PAIR_MINIMUM, max_slots=PARALLEL_PAIR_SLOTS)
                    if parallel else None)
            if plan is not None and plan.mode == 'process':
                if planner is None:
                    planner = stack.enter_context(Planner(slots=plan.slots, threads_per_job=plan.threads_per_job,
                                                          cpus=plan.cpus, worker_target=serve_collision,
                                                          scratch_bytes=_scratch_bytes))
                    profile.update(mode=plan.mode, slots=len(planner.workers), threads_per_job=plan.threads_per_job)
                inputs = _batch_inputs(assembly, candidates, cancel)
                keys = _contact_keys(candidates, *inputs, cancel)
                known, pending = {}, []
                for pair in candidates:
                    key = keys.get(pair)
                    if key in certificates:
                        certificates.move_to_end(key)
                        known[pair] = CollisionResult(pair, 'contact', distance=0.0, volume=0.0)
                    else:
                        pending.append(pair)
                profile['contact_memo_hits'] += len(known)
                if pending:
                    jobs = tuple(_jobs(assembly, tuple(pending), len(planner.workers), cancel,
                                       inputs=inputs, contact_keys=keys))
                    profile['max_pairs_per_parallel_job'] = max(profile['max_pairs_per_parallel_job'],
                                                               max(len(job.pairs) for job in jobs))
                    try:
                        results = planner.map_jobs(jobs, cancel=cancel)
                    except PlannerCancelled as error:
                        raise CollisionCancelled from error
                    for item in results:
                        for outcome in item['pairs']:
                            known[outcome.pair] = outcome
                            if outcome.pair in item['certified']:
                                key = keys[outcome.pair]
                                certificates[key] = None
                                certificates.move_to_end(key)
                                if len(certificates) > CONTACT_MEMO_CAPACITY:
                                    certificates.popitem(last=False)
                    profile['contact_memo_peak_entries'] = max(profile['contact_memo_peak_entries'], len(certificates))
                    profile['job_count'] += len(jobs)
                    profile['native_pair_calls'] += len(pending)
                result = tuple(known[pair] for pair in candidates)
            else:
                classified = []
                for pair in candidates:
                    checkpoint(cancel)
                    classified.append(classify_pair(pair, assembly._collision_shape))
                result = tuple(classified)
                profile['job_count'] += 1
                profile['native_pair_calls'] += len(candidates)
            checkpoint(cancel)
            yield result
