"""Isolated native workers for exact part evaluation and the planner benchmark."""

from dataclasses import asdict, dataclass
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
import os
from pathlib import Path
from time import perf_counter_ns
from traceback import format_exc

from OCP.BRepTools import BRepTools
from OCP.OSD import OSD_Parallel, OSD_ThreadPool
from OCP.Standard import Standard_OutOfMemory

from . import features, model, native_cancel
from .cancel_protocol import PreparedPart, serve_part as serve_cancelled_part
from .cpu_topology import cpu_location, set_affinity
from .worker_jobs import StepFeatureJob, WorkerMemory, WorkerStopControl
from .worker_bootstrap import startup_marks


BIND_RESERVE = "bind-reserve-v1"


HOLES = 150
WIDTH_MM = 1201


@dataclass(frozen=True)
class PartJob:
    """Evaluate a part, optionally against a prior document and with exact B-rep output."""

    document: model.Document
    previous_document: model.Document | None = None
    include_brep: bool = False


def _configure(threads, cpus):
    if type(threads) is not int or threads < 1:
        raise ValueError("A worker requires a positive integer thread budget")
    affinity = 'os-default'
    if cpus:
        if len({cpu_location(cpu) for cpu in cpus}) != threads or len(cpus) != threads:
            raise ValueError("A worker requires one distinct logical CPU per budgeted thread")
        affinity = set_affinity(cpus)

    OSD_Parallel.SetUseOcctThreads_s(True)
    pool = OSD_ThreadPool.DefaultPool_s(threads)
    if pool.NbThreads() != threads:
        pool.Init(threads)
    pool.SetNbDefaultThreadsToLaunch(threads)
    settings = {
        "pid": os.getpid(),
        "cpus": tuple(cpus or ()),
        "affinity": affinity,
        "occt_thread_pool": pool.NbThreads(),
        "launcher_limit": pool.NbDefaultThreadsToLaunch(),
        "occt_threads_selected": OSD_Parallel.ToUseOcctThreads_s(),
        "run_parallel": threads > 1,
    }
    if (settings["occt_thread_pool"] != threads or settings["launcher_limit"] != threads
            or not settings["occt_threads_selected"]):
        raise RuntimeError("OCCT did not apply the requested worker thread budget")
    return settings


def _brep(stage):
    stream = BytesIO()
    BRepTools.Write_s(stage.shape, stream)
    value = stream.getvalue()
    if not value:
        raise RuntimeError("OCCT did not serialize the exact part")
    return value


def _digest(stage):
    return sha256(_brep(stage)).hexdigest()


def _part_worker(threads):
    last = None

    def run(payload, announce, *, cancel=None, defer_install=False):
        nonlocal last
        if isinstance(payload, StepFeatureJob):
            from .step_feature_worker import exact_feature

            data = exact_feature(payload, announce)
            data['exact_ns'] = data['end_ns'] = perf_counter_ns()
            return PreparedPart(data, _no_install) if defer_install else data
        if isinstance(payload, (WorkerMemory, WorkerStopControl)):
            bridge = native_cancel.load_bridge()
            if bridge is None:
                raise RuntimeError('De exacte worker heeft geen OCCT-annuleringshelper')
            started = announce()
            if isinstance(payload, WorkerStopControl):
                with native_cancel.phase('positive_control'):
                    bridge.block_positive_control(payload.milliseconds)
                result = {'started_ns': started}
            else:
                result = {'started_ns': started, 'memory': bridge.memory_sample(payload.regions)}
            result['exact_ns'] = result['end_ns'] = perf_counter_ns()
            return PreparedPart(result, _no_install) if defer_install else result
        job = PartJob(payload) if isinstance(payload, model.Document) else payload
        if (not isinstance(job, PartJob) or not isinstance(job.document, model.Document)
                or (job.previous_document is not None and not isinstance(job.previous_document, model.Document))
                or type(job.include_brep) is not bool):
            raise TypeError("Provide an Opus Document or PartJob")

        with features.planned_hole_batches(threads) as execution:
            started = announce()
            previous = None
            if job.previous_document is not None:
                if last is not None and last.document == job.previous_document:
                    previous = last
                else:
                    previous = model.evaluate(job.previous_document, cancel=cancel)
            candidate = model.evaluate(job.document, previous=previous, cancel=cancel)
            exact = perf_counter_ns()

        brep = None
        if job.include_brep:
            with native_cancel.phase('brep_transfer'):
                brep = _brep(candidate.stage)
        result = {
            "started_ns": started,
            "exact_ns": exact,
            "native_builds": execution.native_builds,
            "measure": candidate.measure,
            "parameters": dict(candidate.document.parameters),
            "profile": [asdict(step) for step in candidate.profile],
            "feature_ids": tuple(candidate.features),
            "reference_ancestry": candidate.stage.ancestry.get("references", {}),
            "brep": brep,
            "end_ns": perf_counter_ns(),
        }
        def install():
            nonlocal last
            last = candidate

        if defer_install:
            return PreparedPart(result, install)
        install()
        return result

    return run


def _no_install():
    pass


def _plate_worker(threads):
    from . import fixtures

    document = fixtures.plate(HOLES)
    baseline = model.evaluate(document)
    fixtures.plate_oracle(baseline, HOLES)
    baseline_digest = _digest(baseline.stage)

    def run(width_mm, announce):
        if type(width_mm) is not int or width_mm <= 0:
            raise ValueError("The benchmark plate width must be a positive integer in millimeters")
        if width_mm == fixtures.PLATE_WIDTH:
            raise ValueError("The width edit must change the prepared baseline")
        with features.planned_hole_batches(threads) as execution:
            started = announce()
            edited = model.update_parameter(document, "breedte", f"{width_mm} mm")
            candidate = model.evaluate(edited, previous=baseline)
            exact = perf_counter_ns()

        ancestry = candidate.stage.ancestry
        if execution.native_builds != 1 or ancestry.get("batched_holes") != HOLES:
            raise RuntimeError("The width edit did not produce one qualified native 150-hole cut")
        oracle = fixtures.plate_oracle(candidate, HOLES, width=width_mm)
        if _digest(baseline.stage) != baseline_digest:
            raise RuntimeError("The width edit modified its starting B-rep")
        return {
            "started_ns": started,
            "exact_ns": exact,
            "native_builds": execution.native_builds,
            "witness": {
                "brep_sha256": _digest(candidate.stage),
                "geometry": candidate.measure,
                "reference_ancestry": ancestry["references"],
                "holes_mm": oracle["holes_mm"],
                "feature_ids": tuple(candidate.features),
                "sketch": asdict(candidate.solution),
            },
        }

    return run


def serial_witness(width_mm):
    """Recompute one plate edit in the existing single-threaded OCCT mode."""
    return _plate_worker(1)(width_mm, perf_counter_ns)["witness"]


def is_memory_failure(error):
    while error is not None:
        if isinstance(error, (MemoryError, Standard_OutOfMemory)):
            return True
        error = error.__cause__
    return False


def _serve(connection, threads, cpus, prepare, *, allow_cancel=False, stateless_cancel_errors=()):
    from .occt_runtime import IteratorRuntimeMonitor

    runtime = IteratorRuntimeMonitor('rekenworker')
    try:
        try:
            marks = startup_marks()
            marks['occt_init_start_ns'] = perf_counter_ns()
            settings = _configure(threads, cpus)
            run = prepare(threads)
            marks['occt_init_end_ns'] = perf_counter_ns()
            bridge = native_cancel.load_bridge() if allow_cancel else None
            cancellable = bridge is not None or (bool(stateless_cancel_errors) and os.name == 'nt')
            if cancellable:
                settings['part_cancel_protocol'] = native_cancel.PROTOCOL
                settings['reserve_binding'] = BIND_RESERVE
            if bridge is not None:
                path = Path(bridge.__file__)
                settings['part_cancel_validator'] = {'policy': bridge.policy, 'sha256': sha256(path.read_bytes()).hexdigest()}
            marks['helper_ready_ns'] = perf_counter_ns()
            if bridge is not None and not cpus and hasattr(bridge, 'StepProgress'):
                import_module('.step_feature_worker', __package__)
                marks['step_route_ready_ns'] = perf_counter_ns()
            settings['occt_iterator_runtime'] = runtime.check()
            if bridge is not None:
                from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

                if not bridge.plain_validate(BRepPrimAPI_MakeBox(1.0, 1.0, 1.0).Shape()):
                    raise RuntimeError('Zelftest voor de annuleringshelper geeft ongeldige meetkunde')
            marks['selftest_end_ns'] = perf_counter_ns()
            settings['startup_marks'] = marks
            if proof := os.environ.get('OPUS_ALLOCATOR_PROCESS_PROOF'):
                settings['allocator_runtime'] = {**json.loads(proof),
                                                 'profile': os.environ.get('OPUS_ALLOCATOR_PROFILE_LABEL') or
                                                            os.environ['OPUS_ALLOCATOR_ACTIVE_PROFILE'],
                                                 'strategy': os.environ.get('OPUS_ALLOCATOR_ACTIVE_STRATEGY')}
        except Exception:
            connection.send(("startup_error", format_exc()))
            return
        connection.send(("ready", settings))
        def checked_run(*args, **kwargs):
            stateless = bool(stateless_cancel_errors) and kwargs.pop('defer_install', False)
            result = run(*args, **kwargs)
            runtime.check()
            if stateless:
                result['end_ns'] = perf_counter_ns()
                return PreparedPart(result, _no_install)
            return result

        while (request := connection.recv()) is not None:
            received_ns = perf_counter_ns()
            if cancellable and len(request) == 2 and request[0] == BIND_RESERVE:
                try:
                    bound = _configure(threads, request[1])
                except Exception:
                    connection.send(('bind_error', format_exc()))
                else:
                    connection.send(('bound', {**bound, 'rebound_ns': perf_counter_ns()}))
                continue
            if len(request) == 4 and request[0] == native_cancel.PROTOCOL:
                _, job_id, name, payload = request
                if not cancellable:
                    connection.send(("error", job_id, "De worker adverteerde geen annuleringsprotocol"))
                    continue
                try:
                    startup = {'worker_received_ns': received_ns, 'worker_runtime_started_ns': perf_counter_ns()}
                    runtime.check()
                    startup['worker_runtime_ended_ns'] = perf_counter_ns()
                    serve_cancelled_part(connection, job_id, payload, name, bridge, checked_run,
                                         (native_cancel.Requested, model.Cancelled, *stateless_cancel_errors), startup=startup)
                except Exception as error:
                    status = "resource_error" if is_memory_failure(error) else "error"
                    connection.send((status, job_id, format_exc()))
                continue
            job_id, payload = request

            def announce():
                stamp = perf_counter_ns()
                connection.send(("started", job_id, stamp))
                return stamp

            try:
                runtime.check()
                result = checked_run(payload, announce)
            except Exception as error:
                status = "resource_error" if is_memory_failure(error) else "error"
                failure = {'type': type(error).__name__, 'message': str(error), 'traceback': format_exc()}
                connection.send((status, job_id, failure))
            else:
                result["end_ns"] = perf_counter_ns()
                connection.send(("result", job_id, result))
    except (EOFError, BrokenPipeError):
        pass
    finally:
        connection.close()


def serve(connection, threads, cpus):
    """Serve repeatable plate edits from a prepared baseline."""
    _serve(connection, threads, cpus, _plate_worker)


def serve_part(connection, threads, cpus):
    """Serve exact Opus part jobs from ordinary model documents."""
    _serve(connection, threads, cpus, _part_worker, allow_cancel=True)
