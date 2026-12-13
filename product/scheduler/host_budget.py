"""Launch one Rust worker under one externally supplied machine-wide reservation."""

from concurrent.futures import CancelledError
from contextlib import contextmanager
from math import isfinite
import os
from subprocess import Popen, TimeoutExpired
from threading import Event, Thread
from time import monotonic


@contextmanager
def budgeted_process(budget, command, cpu_slots, *, memory_bytes=0, cpus=None,
                     priority="batch", cancel=None, timeout=None, run_timeout=None,
                     env=None, **popen_options):
    """Lease slots once for the lifetime of a single direct, non-forking worker.

    The host budget has ComputeBudget's all-or-nothing acquire protocol. The
    parent owns the lease. Call this from the coordinator, outside any other
    lease for this work. CPU IDs reserve slots but do not set process affinity.
    The child may serve multiple requests. Finish its protocol inside the
    context. Any surviving child is stopped and reaped before releasing slots.

    timeout bounds admission. run_timeout bounds worker lifetime after spawn.
    A cancellation predicate must also be callable on a monitoring thread.
    """
    if run_timeout is not None and (not isfinite(run_timeout) or run_timeout < 0):
        raise ValueError("Invalid run_timeout")
    if popen_options.get("shell"):
        raise ValueError("Launch the worker directly")
    with budget.acquire(cpu_slots, memory_bytes, cpus=cpus, priority=priority,
                        cancel=cancel, timeout=timeout):
        # A grant reserves exactly cpu_slots, including the calling Rust thread.
        child_env = dict(os.environ if env is None else env)
        child_env["OPUS_COMPUTE_SLOTS"] = str(cpu_slots)
        if cancel is not None and cancel():
            raise CancelledError()
        with Popen(command, env=child_env, **popen_options) as child:
            started = monotonic()
            done = Event()
            interrupted = []

            def monitor():
                try:
                    while child.poll() is None:
                        if cancel is not None and cancel():
                            raise CancelledError()
                        interval = 0.02
                        if run_timeout is not None:
                            remaining = run_timeout - (monotonic() - started)
                            if remaining <= 0:
                                raise TimeoutExpired(command, run_timeout)
                            interval = min(interval, remaining)
                        if done.wait(interval):
                            return
                except BaseException as error:
                    interrupted.append(error)
                    child.kill()

            watcher = None
            try:
                if cancel is not None or run_timeout is not None:
                    thread = Thread(target=monitor, name="opus-worker-watch")
                    thread.start()
                    watcher = thread
                yield child
            finally:
                done.set()
                if watcher is not None:
                    watcher.join()
                if child.poll() is None:
                    child.kill()
                child.wait()
            if interrupted:
                raise interrupted[0]
