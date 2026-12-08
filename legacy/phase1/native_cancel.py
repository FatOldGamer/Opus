"""Cooperative cancellation around native operations of one exact worker job."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from functools import cache
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
from time import perf_counter_ns
from uuid import uuid4

from OCP.BRepCheck import BRepCheck_Analyzer


PROTOCOL = 'part-cancel-v1'
POLICY = 'occt-8.0.1-opus-e6-native-cancel-v1'
_NAME = '_opus_cancellable_validation'
_ACTIVE = ContextVar('active_part_cancellation', default=None)


class Requested(Exception):
    """The owner requested cancellation of this exact generation."""


def bridge_path():
    if sys.platform == 'win32':
        directory = Path(sys.executable).absolute().parent
        return next((directory / (_NAME + suffix) for suffix in EXTENSION_SUFFIXES
                     if (directory / (_NAME + suffix)).is_file()), None)


def load_bridge():
    path = bridge_path()
    if path is None:
        return None
    module = sys.modules.get(_NAME)
    if module is None:
        spec = spec_from_file_location(_NAME, path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[_NAME] = module
    if not Path(module.__file__).samefile(path) or module.policy != POLICY:
        raise RuntimeError('Het rekenproces laadde een andere OCCT-validatieroute')
    return module


@cache
def _event_api():
    api = ctypes.WinDLL('kernel32.dll', use_last_error=True)
    api.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    api.CreateEventW.restype = wintypes.HANDLE
    api.SetEvent.argtypes = (wintypes.HANDLE,)
    api.SetEvent.restype = wintypes.BOOL
    api.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    api.OpenEventW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.CloseHandle.restype = wintypes.BOOL
    return api


class ParentEvent:
    """Manual-reset event owned for exactly one dispatched part generation."""

    def __init__(self):
        self.name = f'Local\\OpusPartCancel-{uuid4().hex}'
        self._api = api = _event_api()
        self._handle = api.CreateEventW(None, True, False, self.name)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.requested = False

    def request(self):
        if self.requested:
            return
        if not self._api.SetEvent(self._handle):
            raise ctypes.WinError(ctypes.get_last_error())
        self.requested = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._api.CloseHandle(self._handle)


class _WorkerToken:
    """Observe the named event for operations with Python checkpoints and no native helper."""

    def __init__(self, name):
        self.api = _event_api()
        self.handle = self.api.OpenEventW(0x00100000, False, name)  # SYNCHRONIZE
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def requested(self):
        result = self.api.WaitForSingleObject(self.handle, 0)
        if result == 0xFFFFFFFF:
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 0

    def observation(self):
        return {'event_signalled': self.requested()}

    def close(self):
        self.api.CloseHandle(self.handle)


@dataclass(frozen=True)
class WorkerEvent:
    bridge: object
    token: object
    announce_phase: object

    def requested(self):
        return self.token.requested()

    def checkpoint(self):
        if self.requested():
            raise Requested

    def accept(self, result):
        if result == self.bridge.Outcome.cancelled:
            raise Requested
        return result == self.bridge.Outcome.ok

    @contextmanager
    def phase(self, label, interruptible):
        self.checkpoint()
        self.announce_phase(label, interruptible, perf_counter_ns(), False)
        try:
            yield
        finally:
            self.announce_phase(label, interruptible, perf_counter_ns(), True)
        self.checkpoint()


@contextmanager
def worker_event(bridge, name, announce_phase):
    token = _WorkerToken(name) if bridge is None else bridge.Token(name)
    scope = WorkerEvent(bridge, token, announce_phase)
    reset = _ACTIVE.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE.reset(reset)
        scope.token.close()


def phase(label, *, interruptible=False):
    scope = _ACTIVE.get()
    return scope.phase(label, interruptible) if scope is not None else nullcontext()


def checkpoint():
    scope = _ACTIVE.get()
    if scope is not None:
        scope.checkpoint()


@contextmanager
def step_progress(label):
    """Keep the native progress scope alive for the duration of a STEP operation."""
    scope = _ACTIVE.get()
    if scope is None or not hasattr(scope.bridge, 'StepProgress'):
        with phase(label):
            yield None
        return
    with scope.phase(label, True):
        progress = scope.bridge.StepProgress(scope.token)
        try:
            yield progress.range()
        except Exception:
            scope.checkpoint()
            raise


def supports_step_properties():
    scope = _ACTIVE.get()
    return scope is not None and hasattr(scope.bridge, 'step_bounds')


def step_property(operation, shape, fallback):
    scope = _ACTIVE.get()
    calculate = None if scope is None else getattr(scope.bridge, operation, None)
    if calculate is None:
        return fallback(shape)
    result = calculate(scope.token, shape)
    if result is None:
        raise Requested
    return result


def valid(shape, label='validation'):
    scope = _ACTIVE.get()
    if scope is None:
        return BRepCheck_Analyzer(shape).IsValid()
    with scope.phase(label, True):
        return scope.accept(scope.bridge.validate(scope.token, shape))


def build_cut(operation, label='cut'):
    scope = _ACTIVE.get()
    if scope is None:
        operation.Build()
    else:
        with scope.phase(label, True):
            scope.accept(scope.bridge.build_cut(scope.token, operation))
