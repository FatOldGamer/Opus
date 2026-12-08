"""The Opus phase 0 feature chain and its publication boundary."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from importlib.metadata import version
from math import isfinite
from random import Random
from threading import Lock
from types import MappingProxyType

import OCP

from . import geometry


class Cancelled(Exception):
    pass


@dataclass(frozen=True)
class Params:
    width: float = 40.0
    hole_x: float = -8.0
    radius: float = 2.0
    split: bool = False


@dataclass(frozen=True)
class Candidate:
    params: Params
    recomputed: tuple[str, ...]
    _stages: dict = field(repr=False, compare=False)
    _measure: dict = field(repr=False)
    _base: 'Snapshot | None' = field(repr=False, compare=False)

    @property
    def measure(self):
        return deepcopy(self._measure)

    @property
    def ancestry(self):
        return {name: deepcopy(stage.ancestry) for name, (_, stage) in self._stages.items()}


@dataclass(frozen=True)
class Snapshot:
    revision: int
    _result: Candidate = field(repr=False)

    @property
    def params(self):
        return self._result.params

    @property
    def measure(self):
        return self._result.measure


@dataclass(frozen=True)
class Update:
    params: Params
    base: Snapshot


@dataclass(frozen=True)
class Outcome:
    status: str
    snapshot: Snapshot
    candidate: Candidate | None = None
    detail: str = ''


def _checkpoint(cancel):
    if cancel is not None and cancel():
        raise Cancelled


def kernel_identity():
    return {
        'occt': '.'.join(OCP.__version__.split('.')[:3]),
        'ocp': OCP.__version__,
        'binding': 'cadquery-ocp-novtk',
        'binding_version': version('cadquery-ocp-novtk'),
        'internal_boolean_parallelism': False,
    }


def evaluate(params, previous=None, cancel=None):
    """Evaluate a candidate using the longest valid prefix of a committed chain."""
    _checkpoint(cancel)
    if not all(isfinite(value) for value in (params.width, params.hole_x, params.radius)):
        raise geometry.GeometryError('Non-finite sketch or feature parameter')
    if params.width <= 0 or params.radius <= 0:
        raise geometry.GeometryError('Width and fillet radius must be positive')

    old = previous._result._stages if previous is not None else {}
    stages = {}
    recomputed = []

    def stage(name, key, operation, *inputs):
        _checkpoint(cancel)
        stored = old.get(name)
        if stored is not None and stored[0] == key:
            value = stored[1]
        else:
            value = operation(*inputs)
            recomputed.append(name)
        stages[name] = (key, value)
        return value

    profile_key = (params.width,)
    prism = stage('extrude', profile_key, geometry.extrude, params.width)
    cut_key = (*profile_key, params.hole_x)
    cut = stage('cut', cut_key, geometry.cut, prism, params.hole_x)
    fillet_key = (*cut_key, params.radius)
    final = stage('fillet', fillet_key, geometry.fillet, cut, params.radius)
    if params.split:
        final = stage('split', fillet_key, geometry.split, final, params.width)
    _checkpoint(cancel)
    measured = geometry.measure(final)
    if not measured['valid'] or measured['solids'] == 0:
        raise geometry.GeometryError('Candidate is not a valid solid result')
    _checkpoint(cancel)
    return Candidate(params, tuple(recomputed), MappingProxyType(stages), measured, previous)


class Workspace:
    """One authoritative in-memory version, with a separate candidate per edit."""

    def __init__(self, params=Params()):
        candidate = evaluate(params)
        if self._reference_status(candidate) != 'committed':
            raise geometry.GeometryError('Initial snapshot must have resolved references')
        self._current = Snapshot(0, candidate)
        self._pending = None
        self._lock = Lock()

    @property
    def current(self):
        with self._lock:
            return self._current

    def begin(self, params):
        with self._lock:
            update = Update(params, self._current)
            self._pending = update
            return update

    @staticmethod
    def _reference_status(candidate):
        refs = candidate._measure['references']
        counts = [len(refs[name]) for name in ('face', 'edge')]
        if 0 in counts:
            return 'unresolved'
        if any(count > 1 for count in counts):
            return 'ambiguous'
        return 'committed'

    def _abort(self, update, status, detail=''):
        with self._lock:
            if self._pending is not update:
                return Outcome('superseded', self._current)
            self._pending = None
            return Outcome(status, self._current, detail=detail)

    def commit(self, update, candidate, cancel=None):
        """Only the latest edit on its original base may publish exact output."""
        with self._lock:
            if self._pending is not update or self._current is not update.base:
                return Outcome('superseded', self._current, candidate)
            if candidate.params != update.params or (
                candidate._base is not None and candidate._base is not update.base
            ):
                raise ValueError('Candidate does not belong to this update')
            self._pending = None
            if cancel is not None and cancel():
                return Outcome('cancelled', self._current, candidate)
            status = self._reference_status(candidate)
            if status == 'committed':
                committed = Candidate(candidate.params, candidate.recomputed,
                                      candidate._stages, candidate._measure, None)
                self._current = Snapshot(update.base.revision + 1, committed)
            return Outcome(status, self._current, candidate)

    def apply(self, params, *, full=False, cancel=None, before_commit=None):
        update = self.begin(params)
        try:
            candidate = evaluate(params, previous=None if full else update.base, cancel=cancel)
        except Cancelled:
            return self._abort(update, 'cancelled')
        except geometry.GeometryError as error:
            return self._abort(update, 'geometry_error', str(error))
        if before_commit is not None:
            before_commit()
        return self.commit(update, candidate, cancel=cancel)


def evaluate_batch(widths, workers, seed=1729):
    """Evaluate independent bodies with kernel-internal parallelism disabled."""
    if workers < 1:
        raise ValueError('workers must be at least one')
    order = list(range(len(widths)))
    Random(seed).shuffle(order)
    results = [None] * len(widths)

    if workers == 1:
        for index in order:
            results[index] = evaluate(Params(width=widths[index], hole_x=10.0))
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            jobs = {
                index: pool.submit(evaluate, Params(width=widths[index], hole_x=10.0))
                for index in order
            }
            for index, job in jobs.items():
                results[index] = job.result()
    return tuple(results)
