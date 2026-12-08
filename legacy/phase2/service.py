"""Own exact assembly state in a worker process shared across desktop commands."""

from dataclasses import asdict, dataclass
from multiprocessing import get_context
from phase1.allocator_settings import start_process
from pathlib import Path
from queue import Empty
from time import perf_counter_ns

from .model import Assembly, Cancelled, checkpoint


_MUTATIONS = frozenset(('edit', 'import_part', 'place', 'replace_part', 'save'))
_COLLISION_CLASSES = ('clearance', 'contact', 'overlap', 'indeterminate')


@dataclass(frozen=True, slots=True)
class JobResult:
    token: int
    command: str
    value: object = None
    error: str = ''
    milliseconds: float | None = None
    exact_resident: int = 0


@dataclass(frozen=True, slots=True)
class _Job:
    token: int
    command: str
    args: tuple


def _milliseconds(started):
    return (perf_counter_ns() - started) / 1e6


def _collision(assembly, occurrence=None, max_pairs=512, clearance=0.0, *, cancel):
    from .collision import CollisionLimitExceeded
    from .planner_jobs import PARALLEL_PAIR_MINIMUM

    counts = dict.fromkeys(_COLLISION_CLASSES, 0)
    samples = []
    dirty = None if occurrence is None else (occurrence,)
    complete = True
    batch_size = PARALLEL_PAIR_MINIMUM if dirty is None else 32
    try:
        for result in assembly.collisions(dirty=dirty, clearance=clearance, batch_size=batch_size,
                                          max_pairs=max_pairs, cancel=cancel):
            counts[result.classification] += 1
            if counts[result.classification] <= 4:
                example = asdict(result)
                example['error'] = example['error'][:300]
                samples.append(example)
    except CollisionLimitExceeded:
        complete = False
    return {'counts': counts, 'examined': sum(counts.values()), 'samples': samples,
            'complete': complete, 'limit': max_pairs, 'scope': occurrence, 'planning': assembly.planner_profile}


def _place(method, args, cancel):
    source, occurrence, module, offset, kind, *optional = args
    if len(optional) > 1 or (optional and not isinstance(optional[0], dict)):
        raise ValueError('Gebruik één optionele plaatsingsconfiguratie')
    options = optional[0] if optional else {}
    if options.keys() - {'parent', 'axis'}:
        raise ValueError('Plaatsingsopties mogen alleen parent en axis bevatten')
    return method(source, occurrence, module, offset, kind=kind, cancel=cancel, **options)


def _execute(assembly, command, args, cancel):
    checkpoint(cancel)
    match command:
        case 'measure':
            return assembly.measure(*args)
        case 'mesh':
            from phase1.view import mesh_from_shape

            occurrence, = args
            definition = assembly.occurrences[occurrence].definition_id
            shape = assembly.exact_body(definition)
            checkpoint(cancel)
            return [definition, mesh_from_shape(shape)]
        case 'edit':
            return assembly.edit_joint(*args, cancel=cancel)
        case 'import_part' | 'replace_part':
            from phase1.model import Cancelled as PartCancelled

            try:
                if command == 'replace_part':
                    return assembly.replace_part(*args, cancel=cancel)
                return _place(assembly.import_part, args, cancel)
            except PartCancelled as error:
                raise Cancelled('Bewerking geannuleerd') from error
        case 'place':
            return _place(assembly.place_existing, args, cancel)
        case 'collision':
            return _collision(assembly, *args, cancel=cancel)
        case 'load_all':
            if args:
                raise ValueError('Volledig laden heeft geen invoer')
            return assembly.load_all(cancel=cancel)
        case 'save':
            if args:
                raise ValueError('Opslaan heeft geen invoer')
            assembly.save()
            return {'path': str(assembly.path), 'revision': assembly.revision}
        case 'joint':
            return assembly.joint_for(*args)
        case _:
            raise ValueError(f'Onbekende samenstellingsopdracht {command!r}')


def _serve(path, commands, events, latest):
    from phase1.occt_runtime import IteratorRuntimeMonitor

    runtime = IteratorRuntimeMonitor('samenstellingsworker')
    started = perf_counter_ns()
    try:
        assembly = Assembly(path)
        runtime.check()
    except Exception as error:
        events.put(JobResult(0, 'ready', error=str(error) or type(error).__name__, milliseconds=_milliseconds(started)))
        return

    with assembly:
        events.put(JobResult(0, 'ready', {
            'title': assembly.title, 'revision': assembly.revision,
            'occurrences': len(assembly.occurrences), 'definitions': len(assembly.definitions),
            'modules': len(assembly.grounded),
        }, milliseconds=_milliseconds(started), exact_resident=assembly.exact_resident))
        while (job := commands.get()) is not None:
            def cancelled():
                return job.token != latest.value

            started = perf_counter_ns()
            mutation = job.command in _MUTATIONS
            value, failure = None, ''
            try:
                value = _execute(assembly, job.command, job.args, cancelled)
                runtime.check()
            except Cancelled:
                if not mutation:
                    continue
                failure = 'Bewerking geannuleerd'
            except Exception as error:
                failure = str(error) or type(error).__name__
            # The UI needs a terminal outcome for every mutation. A committed
            # success stays authoritative even if a newer token arrived after it.
            if mutation or not cancelled():
                events.put(JobResult(job.token, job.command, value, failure, _milliseconds(started),
                                     assembly.exact_resident))


class Worker:
    """Run exact work off the UI thread and cooperatively cancel obsolete work."""

    def __init__(self, path):
        context = get_context('spawn')
        self._latest = context.RawValue('q', 0)
        self._commands = context.Queue()
        self._events = context.Queue()
        self._closed = False
        self.process = context.Process(
            target=_serve, args=(Path(path).resolve(), self._commands, self._events, self._latest),
        )
        try:
            start_process(self.process)
        except BaseException:
            self.close()
            raise

    def request(self, command, *args) -> int:
        if self._closed:
            raise RuntimeError('De samenstellingswerker is gesloten')
        token = self.cancel()
        self._commands.put(_Job(token, command, args))
        return token

    def cancel(self) -> int:
        """Advance the token; work already committed is still reported."""

        if not self._closed:
            self._latest.value += 1
        return self._latest.value

    def results(self):
        while not self._closed:
            try:
                result = self._events.get_nowait()
            except Empty:
                return
            if result.token in (0, self._latest.value) or result.command in _MUTATIONS:
                yield result

    def close(self):
        if self._closed:
            return
        self.cancel()
        self._closed = True
        if self.process.pid is not None:
            if self.process.is_alive():
                self._commands.put(None)
            self.process.join(2)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(2)
        self.process.close()
        for queue in (self._commands, self._events):
            queue.cancel_join_thread()
            queue.close()
