"""Publish exact models independently of the detached viewport meshes."""

from concurrent.futures import Future
from dataclasses import asdict, dataclass
from functools import partial
from io import BytesIO
from math import isclose
from multiprocessing import get_context
from queue import Empty, Full
from threading import Lock, Thread
from time import perf_counter_ns

from OCP.BRep import BRep_Builder
from OCP.BRepTools import BRepTools
from OCP.TopAbs import TopAbs_FACE
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS_Shape
from OCP.TopTools import TopTools_FormatVersion

from phase0.geometry import _describe

from .allocator_settings import start_process
from .cancel_protocol import PreparedPart
from .features import planned_hole_batches
from .model import Cancelled, ModelError, Request, evaluate
from .cpu_topology import cache_topology, cpu_pool_sets
from .planner import Planner, PlannerCancelled, PlannerError, PlannerResourceError
from .planner_worker import _part_worker, _serve, is_memory_failure
from .references import capture_reference, provenance
from .view import mesh_from_shape


@dataclass(frozen=True)
class Result:
    revision: int
    measure: dict | None = None
    sketch: dict | None = None
    mesh: object = None
    milliseconds: float | None = None
    error: str = ''
    native_threads: int = 1
    native_batch_builds: int = 0
    reference_bindings: dict | None = None
    resource_error: bool = False


@dataclass(frozen=True)
class DisplayResult:
    revision: int
    mesh: object = None
    milliseconds: float | None = None
    error: str = ''
    resource_error: bool = False


@dataclass(frozen=True)
class _DisplayRequest:
    revision: int
    brep: bytes
    face_count: int
    faces: tuple


@dataclass(frozen=True)
class _RenderCommand:
    revision: int


def _faces(shape):
    explorer = TopExp_Explorer(shape, TopAbs_FACE)
    while explorer.More():
        yield explorer.Current()
        explorer.Next()


def _face_signature(face):
    measured = _describe(face)
    return (*measured['bounds'], *measured['center'], measured['measure'])


def _encode_display(revision, stage):
    names = dict.fromkeys(('face', 'bottom', 'start', 'end', *stage.refs))
    targets = [
        (stage.refs[name][0], name)
        for name in names
        if len(stage.refs.get(name, ())) == 1 and stage.refs[name][0].ShapeType() == TopAbs_FACE
    ]
    faces = tuple(_faces(stage.shape))
    labels = []
    for index, face in enumerate(faces):
        for target, name in targets:
            if face.IsSame(target):
                labels.append((index, name, _face_signature(face)))
                break
    buffer = BytesIO()
    BRepTools.Write_s(stage.shape, buffer, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    data = buffer.getvalue()
    if not data:
        raise RuntimeError('De weergavevorm kon niet worden opgeslagen')
    return _DisplayRequest(revision, data, len(faces), tuple(labels))


def _decode_display(request):
    shape = TopoDS_Shape()
    BRepTools.Read_s(shape, BytesIO(request.brep), BRep_Builder())
    if shape.IsNull():
        raise RuntimeError('De weergavevorm kon niet worden ingelezen')
    faces = tuple(_faces(shape))
    if len(faces) != request.face_count:
        raise RuntimeError('Het aantal vlakken veranderde bij de overdracht naar de weergave')
    labels = []
    for index, name, expected in request.faces:
        face = faces[index]
        if not all(isclose(a, b, rel_tol=1e-10, abs_tol=1e-8) for a, b in zip(_face_signature(face), expected)):
            raise RuntimeError(f'Vlak {name!r} kon niet worden bevestigd na de weergaveoverdracht')
        labels.append((face, name))
    return mesh_from_shape(shape, labels)


def _serve_editor(connection, threads, cpus, *, latest_revision, stopping):
    def prepare(threads):
        evaluate_part = _part_worker(threads)
        previous = None
        candidate = None
        def run(command, announce, *, cancel=None, defer_install=False):
            nonlocal previous, candidate
            if not isinstance(command, (Request, _RenderCommand)):
                return evaluate_part(command, announce, cancel=cancel, defer_install=defer_install)
            started = announce()
            if isinstance(command, _RenderCommand):
                # This command is issued only after History.accept in the editor.
                if candidate is not None and candidate[0] == command.revision and not stopping.is_set():
                    previous, candidate = candidate[1], None
                    try:
                        return {'display_request': _encode_display(command.revision, previous.stage)}
                    except Exception as error:
                        if is_memory_failure(error):
                            raise
                        return {'display_error': str(error) or type(error).__name__}
                return {}

            candidate = None

            def cancelled():
                return (latest_revision.value != command.revision or stopping.is_set()
                        or cancel is not None and cancel())

            pending_candidate = None
            try:
                with planned_hole_batches(threads) as execution:
                    evaluation = evaluate(command.document, None if command.action == 'open' else previous,
                                          cancel=cancelled)
                if cancelled():
                    raise Cancelled
            except Cancelled:
                if defer_install:
                    raise
                result = None
            except (ModelError, ValueError, RuntimeError) as error:
                if is_memory_failure(error):
                    raise
                result = Result(command.revision, error=str(error) or type(error).__name__)
            else:
                solution = evaluation.solution
                sketch = {'status': solution.status, 'rank': solution.rank,
                          'dof': solution.degrees_of_freedom, 'residual': solution.max_residual,
                          'points': solution.points, 'radii': solution.radii,
                          'diagnostics': tuple(asdict(item) for item in solution.diagnostics)}
                reference_bindings = {}
                for name in provenance(evaluation.stage):
                    candidates = evaluation.stage.refs.get(name, ())
                    if len(candidates) == 1:
                        try:
                            reference_bindings[name] = capture_reference(evaluation.stage, name, candidates[0].ShapeType())
                        except RuntimeError:
                            continue
                pending_candidate = command.revision, evaluation
                elapsed = (perf_counter_ns() - started) / 1e6
                result = Result(command.revision, evaluation.measure, sketch, milliseconds=elapsed,
                                native_threads=threads, native_batch_builds=execution.native_builds,
                                reference_bindings=reference_bindings)
            def install():
                nonlocal candidate
                candidate = pending_candidate

            data = {'editor_result': result, 'end_ns': perf_counter_ns()}
            if defer_install:
                if cancelled():
                    raise Cancelled
                return PreparedPart(data, install)
            install()
            return data

        return run

    _serve(connection, threads, cpus, prepare, allow_cancel=True)


def _serve_display(commands, events, revision, stopping):
    from .occt_runtime import IteratorRuntimeMonitor

    runtime = IteratorRuntimeMonitor('weergaveworker')
    runtime.check()
    while not stopping.is_set():
        try:
            request = commands.get(timeout=0.1)
        except Empty:
            continue
        if request.revision != revision.value or stopping.is_set():
            continue
        started = perf_counter_ns()
        try:
            mesh = _decode_display(request)
            runtime.check()
            result = DisplayResult(request.revision, mesh, (perf_counter_ns() - started) / 1e6)
        except Exception as error:
            result = DisplayResult(request.revision, error=str(error) or type(error).__name__)
        if request.revision == revision.value and not stopping.is_set():
            events.put(result)


def _available(events):
    while True:
        try:
            yield events.get_nowait()
        except Empty:
            return


class Worker:
    def __init__(self):
        context = get_context('spawn')
        self._display_commands = context.Queue(maxsize=1)
        self._display_events = context.Queue()
        self._stopping = context.Event()
        # Only the exact worker writes, and there is no cross-process lock a
        # failed display process could leave held.
        self._display_revision = context.RawValue('q', -1)
        self._latest_revision = context.RawValue('q', -1)
        self._closed = False
        self._planner = None
        self._startup_failed = False
        self._startup_lock = Lock()
        self._request = None
        self._ticket = self._render_ticket = None
        self.display_process = context.Process(
            target=_serve_display, args=(self._display_commands, self._display_events, self._display_revision,
                                         self._stopping), daemon=True,
        )
        target = partial(_serve_editor, latest_revision=self._latest_revision, stopping=self._stopping)
        try:
            start_process(self.display_process)
            Thread(target=self._start_planner, args=(target,), name='opus-editor-planner', daemon=True).start()
        except BaseException:
            self.close()
            raise

    def _start_planner(self, target):
        try:
            topology = cache_topology()
            sizes = tuple(map(len, topology.groups))
            threads = min(sizes, default=1)
            slots = sum(size // threads for size in sizes) or 1
            groups = cpu_pool_sets(slots, threads, topology=topology) if sizes else ()
            cpus = tuple(cpu for group in groups for cpu in group) or None
            planner = Planner(slots=slots, threads_per_job=threads, cpus=cpus,
                              worker_target=target, job_timeout=None, allocator_role='part',
                              retry_on_resource_limit=True)
            planner.__enter__()
        except Exception:
            self._startup_failed = True
            return
        with self._startup_lock:
            if not self._closed:
                self._planner = planner
                return
        planner.close(abort_running=True)

    @property
    def healthy(self):
        return not self._startup_failed and (self._planner is None or self._planner.healthy)

    def _dispatch_request(self):
        if self._ticket is None and self._request is not None and self._planner is not None:
            try:
                revision = self._request.revision
                self._ticket = self._planner.submit(
                    self._request, interactive=True, worker_slot=0,
                    cancel=lambda: self._stopping.is_set() or self._latest_revision.value != revision)
            except PlannerResourceError as error:
                self._ticket = Future()
                self._ticket.set_exception(error)
            except (Full, PlannerError):
                # Polling retries a full queue or restarts a failed planner.
                return

    def submit(self, request):
        self.cancel(request.revision)
        self._request = request
        self._dispatch_request()

    def submit_batch(self, part):
        """Share the desktop core budget for an independent exact part job."""
        planner = self._planner
        if planner is None:
            raise PlannerError('De rekenplanner wordt opgestart')
        return planner.submit(part, worker_slot=len(planner.workers) - 1)

    def cancel(self, revision):
        self._latest_revision.value = revision
        if self._ticket is not None:
            self._ticket.cancel()
        self._ticket = self._request = None

    def render(self, revision):
        """Request a viewport projection only after committing the exact revision."""
        def display_failure(error):
            if not self._closed:
                self._display_events.put(DisplayResult(revision, error=str(error), resource_error=isinstance(error, PlannerResourceError)))

        try:
            self._render_ticket = revision, self._planner.submit(_RenderCommand(revision), interactive=True, worker_slot=0)
        except (Full, PlannerError) as error:
            display_failure(error)

    def results(self):
        if self._closed:
            return
        self._dispatch_request()
        if self._ticket is not None and self._ticket.done():
            ticket, request = self._ticket, self._request
            self._ticket = self._request = None
            try:
                result = ticket.result()['editor_result']
            except PlannerCancelled:
                result = None
            except PlannerError as error:
                result = Result(request.revision, error=str(error).strip().split('\n')[-1] or 'Rekenproces gestopt',
                                resource_error=isinstance(error, PlannerResourceError))
            if result is not None:
                yield result
        if self._render_ticket is not None:
            revision, ticket = self._render_ticket
            if ticket.done():
                self._render_ticket = None
                if revision == self._latest_revision.value:
                    try:
                        ready = ticket.result()
                        if request := ready.get('display_request'):
                            self._display_revision.value = revision
                            try:
                                self._display_commands.put_nowait(request)
                            except Full:
                                self._render_ticket = revision, ticket
                        if error := ready.get('display_error'):
                            yield DisplayResult(revision, error=error)
                    except (PlannerError, PlannerCancelled) as error:
                        yield DisplayResult(revision, error=str(error) or type(error).__name__,
                                            resource_error=isinstance(error, PlannerResourceError))
        yield from _available(self._display_events)

    def close(self):
        with self._startup_lock:
            if self._closed:
                return
            self._closed = True
            planner = self._planner
        self._stopping.set()
        if planner is not None:
            planner.close(abort_running=True)
        if self.display_process.pid is not None:
            self.display_process.join(0.35)
            if self.display_process.is_alive():
                self.display_process.terminate()
                self.display_process.join(2)
        self.display_process.close()
        for queue in (self._display_commands, self._display_events):
            queue.cancel_join_thread()
            queue.close()
