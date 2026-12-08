"""Machine-local admission control for Opus CPU cores and estimated scratch memory."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from functools import cache
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3
from tempfile import gettempdir
from threading import Lock
from time import monotonic, perf_counter_ns, sleep
from uuid import uuid4
from weakref import finalize


_MIB = 1024 * 1024
_POLL = .025
_INTERACTIVE_POLL = .005
_INTERACTIVE_LOCK_WAIT = .040
_MAX_IDLE_CONNECTIONS = 8


class BudgetError(RuntimeError):
    """The shared compute budget cannot accommodate the request."""


class BudgetCancelled(BudgetError):
    """The owner revoked a queued request."""


class BudgetTimeout(BudgetError, TimeoutError):
    """No compute resources became available before the deadline."""


class _MemoryStatus(ctypes.Structure):
    _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD),
                ('total_physical', ctypes.c_ulonglong), ('available_physical', ctypes.c_ulonglong),
                ('total_pagefile', ctypes.c_ulonglong), ('available_pagefile', ctypes.c_ulonglong),
                ('total_virtual', ctypes.c_ulonglong), ('available_virtual', ctypes.c_ulonglong),
                ('extended_virtual', ctypes.c_ulonglong)]


@cache
def _kernel():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    functions = {
        'OpenProcess': ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        'WaitForSingleObject': ([wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
        'CloseHandle': ([wintypes.HANDLE], wintypes.BOOL),
        'GetProcessTimes': ([wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
        'GlobalMemoryStatusEx': ([ctypes.POINTER(_MemoryStatus)], wintypes.BOOL),
    }
    for name, (arguments, result) in functions.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
    return kernel


def _process_birth(pid):
    """Return a PID-reuse-safe identity, or None if the process has exited."""
    if os.name == 'nt':
        kernel = _kernel()
        handle = kernel.OpenProcess(0x101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER for an absent PID
                return None
            raise ctypes.WinError(error)
        try:
            state = kernel.WaitForSingleObject(handle, 0)
            if state == 0:
                return None
            if state != 0x102:  # WAIT_TIMEOUT means the process is still running.
                raise ctypes.WinError(ctypes.get_last_error())
            creation, exit_time, kernel_time, user_time = (wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time),
                                          ctypes.byref(kernel_time), ctypes.byref(user_time)):
                raise ctypes.WinError(ctypes.get_last_error())
            return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)

    try:
        stat = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
    except (FileNotFoundError, ProcessLookupError):
        if not Path('/proc/self/stat').is_file():
            raise BudgetError('Procesidentiteit is vereist voor het gedeelde rekenbudget') from None
        return None
    fields = stat[stat.rfind(')') + 2:].split()
    return None if fields[0] in ('Z', 'X') else fields[19]


@dataclass(frozen=True)
class _Resources:
    cpu_slots: int
    memory_bytes: int
    cores: frozenset[str]


def _core_key(cpu):
    pair = (0, cpu) if type(cpu) is int else cpu
    if (not isinstance(pair, (tuple, list)) or len(pair) != 2 or
            any(type(part) is not int or not 0 <= part < 2**31 for part in pair)):
        raise ValueError('Gebruik per core een logische CPU of een paar van processorgroep en CPU')
    return f'{pair[0]}:{pair[1]}'


def _host_memory_budget():
    configured = os.environ.get('OPUS_COMPUTE_RAM_MIB')
    if configured is not None:
        try:
            capacity = int(configured) * _MIB
        except ValueError as error:
            raise BudgetError('OPUS_COMPUTE_RAM_MIB moet een positief aantal MiB zijn') from error
        if not 0 < capacity < 2**63:
            raise BudgetError('OPUS_COMPUTE_RAM_MIB moet een positief aantal MiB zijn')
        return capacity

    try:
        if os.name == 'nt':
            status = _MemoryStatus()
            status.length = ctypes.sizeof(status)
            physical = status.total_physical if _kernel().GlobalMemoryStatusEx(ctypes.byref(status)) else 0
        else:
            physical = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
    except (OSError, ValueError):
        physical = 0
    return physical // 2 if physical > 0 else 2048 * _MIB


def _budget_path(path):
    override = path if path is not None else os.environ.get('OPUS_COMPUTE_BUDGET_PATH')
    if override is not None:
        return Path(override).expanduser().resolve()
    directory = 'Opus' if os.name == 'nt' else f'Opus-{os.getuid()}'
    return Path(gettempdir()) / directory / 'compute-budget-v1.sqlite'


def _busy(error):
    return ((getattr(error, 'sqlite_errorcode', 0) or 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _known_process(pid):
    try:
        return _process_birth(pid)
    except OSError as error:
        raise BudgetError(f'Identiteit van rekenproces {pid} kon niet worden gecontroleerd') from error


def _record(timing, name, amount=1):
    if timing is not None:
        timing[name] = timing.get(name, 0) + amount


@contextmanager
def _measure(timing, name):
    if timing is None:
        yield
        return
    begin = perf_counter_ns()
    try:
        yield
    finally:
        _record(timing, name, perf_counter_ns() - begin)


def _close_connections(owner, idle):
    if os.getpid() == owner:
        while idle:
            db, _ = idle.pop()
            db.close()


def _missing_table(error, name):
    return getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_ERROR and str(error) == f'no such table: {name}'


class Lease:
    """An exclusive set of supplied cores and a share of the scratch-memory budget."""

    def __init__(self, budget, token, cpus, memory_bytes):
        self._budget = budget
        self._token = token
        self._lock = Lock()
        self.cpus = cpus
        self.memory_bytes = memory_bytes

    def release(self, *, timing=None):
        self._budget._check_owner()
        with self._lock:
            if self._token is not None:
                self._budget._remove(self._token, timing=timing)
                self._token = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, error, traceback):
        self.release()


class ComputeBudget:
    """Arbitrate running work across Opus processes using a local SQLite ledger.

    Every caller in the ledger must use the same host-wide capacities. A queued
    request belongs to its caller. After admission it may instead belong to the
    running native process so a coordinator crash does not free active resources.
    """

    def __init__(self, cpu_capacity, memory_capacity=None, *, path=None):
        memory_capacity = _host_memory_budget() if memory_capacity is None else memory_capacity
        if any(type(limit) is not int or not 0 < limit < 2**63 for limit in (cpu_capacity, memory_capacity)):
            raise ValueError('Het CPU- en geheugenbudget moet positief zijn')
        self.cpu_capacity = cpu_capacity
        self.memory_capacity = memory_capacity
        self.path = _budget_path(path)
        self._owner = os.getpid()
        self._idle = []
        self._pool_lock = Lock()
        self._pool_generation = 0
        finalize(self, _close_connections, self._owner, self._idle)
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise BudgetError(f'Map voor gedeeld rekenbudget onbereikbaar: {error}') from error

    def _check_owner(self):
        if os.getpid() != self._owner:
            raise BudgetError('Open het gedeelde rekenbudget opnieuw in het huidige proces')

    def close(self):
        """Close pooled handles without altering leases or preventing later acquisition."""
        self._check_owner()
        with self._pool_lock:
            self._pool_generation += 1
            idle = self._idle[:]
            self._idle.clear()
        _close_connections(self._owner, idle)

    @contextmanager
    def _connection(self, lock_wait=0, timing=None):
        self._check_owner()
        db = None
        reusable = False
        wait_ms = int(lock_wait * 1000)
        try:
            with _measure(timing, 'connection_ns'):
                with self._pool_lock:
                    generation = self._pool_generation
                    if self._idle:
                        db, old_wait_ms = self._idle.pop()
                if db is None:
                    _record(timing, 'connections_opened')
                    db = sqlite3.connect(self.path, timeout=wait_ms / 1000, isolation_level=None,
                                         check_same_thread=False)
                    db.execute('PRAGMA synchronous=NORMAL')
                else:
                    _record(timing, 'connections_reused')
                    if old_wait_ms != wait_ms:
                        db.execute(f'PRAGMA busy_timeout={wait_ms}')
                reusable = True
            yield db
        finally:
            if db is not None:
                if reusable and not db.in_transaction:
                    with self._pool_lock:
                        if generation == self._pool_generation and len(self._idle) < _MAX_IDLE_CONNECTIONS:
                            self._idle.append((db, wait_ms))
                            db = None
                if db is not None:
                    db.close()

    @staticmethod
    @contextmanager
    def _transaction(db, timing=None):
        _record(timing, 'write_attempts')
        with _measure(timing, 'begin_wait_ns'):
            db.execute('BEGIN IMMEDIATE')
        try:
            with _measure(timing, 'decision_ns'):
                yield db
            with _measure(timing, 'commit_ns'):
                db.commit()
        finally:
            if db.in_transaction:
                with _measure(timing, 'rollback_ns'):
                    db.rollback()

    def _configure(self, db):
        try:
            current = db.execute('SELECT cpu_capacity, memory_capacity FROM settings').fetchone()
        except sqlite3.OperationalError as error:
            if not _missing_table(error, 'settings'):
                raise
            db.execute('CREATE TABLE settings (cpu_capacity INT NOT NULL, memory_capacity INT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                position INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE,
                pid INTEGER NOT NULL, birth TEXT NOT NULL, priority INTEGER NOT NULL, granted INTEGER NOT NULL,
                cpu_slots INTEGER NOT NULL, memory_bytes INTEGER NOT NULL, cores TEXT NOT NULL
            )''')
            current = None
        expected = self.cpu_capacity, self.memory_capacity
        if current != expected:
            if db.execute('SELECT 1 FROM jobs LIMIT 1').fetchone():
                raise BudgetError('Actieve werkbanken gebruiken een andere instelling voor het gedeelde rekenbudget')
            db.execute('DELETE FROM settings')
            db.execute('INSERT INTO settings VALUES (?, ?)', expected)

    @staticmethod
    def _stale_owners(db, timing=None):
        with _measure(timing, 'read_ns'):
            try:
                owners = db.execute('SELECT DISTINCT pid, birth FROM jobs').fetchall()
            except sqlite3.OperationalError as error:
                if _missing_table(error, 'jobs'):
                    return ()
                raise
        stale = []
        # A dead PID and its birth time never become a valid owner again. A new
        # lease for a reused PID has a different identity and survives deletion.
        with _measure(timing, 'pid_check_ns'):
            for pid, birth in owners:
                try:
                    if _process_birth(pid) != birth:
                        stale.append((pid, birth))
                except OSError:
                    # A restricted permission cannot prove that a process exited.
                    continue
        return stale

    @staticmethod
    def _reap(db, stale):
        if stale:
            db.executemany('DELETE FROM jobs WHERE pid = ? AND birth = ?', stale)

    def _can_start(self, db, token, need):
        rows = db.execute('''SELECT token, granted, cpu_slots, memory_bytes, cores
                             FROM jobs ORDER BY priority, position''').fetchall()
        active = [_Resources(slots, memory, frozenset(json.loads(cores)))
                  for _, granted, slots, memory, cores in rows if granted]
        held = frozenset().union(*(item.cores for item in active))
        cpu_free = self.cpu_capacity - sum(item.cpu_slots for item in active)
        memory_free = self.memory_capacity - sum(item.memory_bytes for item in active)
        if need.cpu_slots > cpu_free or need.memory_bytes > memory_free or need.cores & held:
            return False

        for other, granted, slots, memory, saved in rows:
            if other == token:
                return True
            if granted:
                continue
            cores = frozenset(json.loads(saved))
            queued_free_slots = len(cores - held) if cores else slots
            # A blocked older claim may be bypassed by compatible work. Reserve
            # the free portion of its CPU set and enough memory for its turn.
            if need.cores & cores or queued_free_slots + need.cpu_slots > cpu_free:
                return False
            if memory + need.memory_bytes > memory_free:
                return False
        raise BudgetError('De aanvraag voor rekenruimte is verdwenen')

    def acquire(self, cpu_slots, memory_bytes=0, *, cpus=None, priority='batch', cancel=None,
                timeout=None, worker_pid=None, timing=None):
        """Queue an atomic reservation and wait until it can run.

        Exact CPU IDs are optional. Integers refer to Windows processor group 0.
        A zero timeout makes one admission attempt. A cancellation predicate is
        polled while waiting and the request is removed before returning. An
        optional timing dict reports wall nanoseconds for the individual SQLite
        calls. Commit time includes possible filesystem synchronization.
        """
        if timing is not None:
            timing['started_ns'] = perf_counter_ns()
        try:
            return self._acquire(cpu_slots, memory_bytes, cpus, priority, cancel, timeout, worker_pid, timing)
        except BaseException as error:
            if timing is not None:
                timing['error_type'] = type(error).__name__
            raise
        finally:
            if timing is not None:
                timing['ended_ns'] = perf_counter_ns()

    def _acquire(self, cpu_slots, memory_bytes, cpus, priority, cancel, timeout, worker_pid, timing):
        self._check_owner()
        if (type(cpu_slots) is not int or not 1 <= cpu_slots <= self.cpu_capacity or
                type(memory_bytes) is not int or not 0 <= memory_bytes <= self.memory_capacity):
            raise BudgetError('De aanvraag past niet in het gedeelde CPU- of geheugenbudget')
        if priority not in ('interactive', 'batch'):
            raise ValueError('Gebruik interactive of batch als prioriteit')
        if timeout is not None and (not isfinite(timeout) or timeout < 0):
            raise ValueError('Gebruik een eindige, niet-negatieve wachttijd')
        if worker_pid is not None and (type(worker_pid) is not int or not 0 < worker_pid < 2**32):
            raise ValueError('Ongeldige proces-ID voor de rekentaak')
        cpus = None if cpus is None else tuple(cpus)
        keys = frozenset() if cpus is None else frozenset(_core_key(cpu) for cpu in cpus)
        if cpus is not None and (len(cpus) != cpu_slots or len(keys) != cpu_slots):
            raise ValueError('Geef één unieke core per gereserveerd slot op')
        need = _Resources(cpu_slots, memory_bytes, keys)
        pid = os.getpid()
        runner = worker_pid if worker_pid is not None else pid
        with _measure(timing, 'pid_check_ns'):
            birth = _known_process(pid)
            runner_birth = birth if runner == pid else _known_process(runner)
        if birth is None or runner_birth is None:
            raise BudgetCancelled('Het rekenproces is al beëindigd')

        token = uuid4().hex
        deadline = None if timeout is None else monotonic() + timeout
        interactive = priority == 'interactive'
        poll = _INTERACTIVE_POLL if interactive else _POLL
        entered = False
        attempted = False
        record_might_exist = False
        try:
            while True:
                if cancel is not None and cancel():
                    raise BudgetCancelled('Aanvraag voor rekenruimte geannuleerd')
                if attempted and deadline is not None and monotonic() >= deadline:
                    raise BudgetTimeout('Wachttijd voor gedeelde rekenruimte overschreden')
                if runner != pid:
                    with _measure(timing, 'pid_check_ns'):
                        if _known_process(runner) != runner_birth:
                            raise BudgetCancelled('Het rekenproces is beëindigd tijdens het wachten')
                attempted = True
                try:
                    grant = False
                    lock_wait = _INTERACTIVE_LOCK_WAIT if interactive else 0
                    if deadline is not None:
                        lock_wait = min(lock_wait, max(0, deadline - monotonic()))
                    with self._connection(lock_wait, timing) as db:
                        stale = self._stale_owners(db, timing)
                        if entered and not stale:
                            _record(timing, 'read_probes')
                            with _measure(timing, 'read_probe_ns'):
                                viable = self._can_start(db, token, need)
                        else:
                            viable = True
                        if viable:
                            # The read-only probe is advisory. After acquiring
                            # the writer lock, recalculate with the actual queue.
                            with self._transaction(db, timing):
                                self._reap(db, stale)
                                if not entered:
                                    self._configure(db)
                                    db.execute('''INSERT INTO jobs
                                       (token, pid, birth, priority, granted, cpu_slots, memory_bytes, cores)
                                       VALUES (?, ?, ?, ?, 0, ?, ?, ?)''',
                                               (token, pid, birth, int(priority == 'batch'), cpu_slots, memory_bytes,
                                                json.dumps(sorted(keys))))
                                    record_might_exist = True
                                grant = self._can_start(db, token, need)
                                if grant:
                                    db.execute('UPDATE jobs SET granted = 1, pid = ?, birth = ? WHERE token = ?',
                                               (runner, runner_birth, token))
                                else:
                                    _record(timing, 'resource_denials')
                            entered = True
                        else:
                            _record(timing, 'resource_denials')
                    if grant:
                        if cancel is not None and cancel():
                            raise BudgetCancelled('Aanvraag voor rekenruimte geannuleerd')
                        if timeout and monotonic() >= deadline:
                            raise BudgetTimeout('Wachttijd voor gedeelde rekenruimte overschreden')
                        return Lease(self, token, cpus, memory_bytes)
                except sqlite3.Error as error:
                    if not _busy(error):
                        raise BudgetError(f'Gedeeld rekenbudget onbereikbaar: {error}') from error
                    _record(timing, 'busy_retries')
                with _measure(timing, 'poll_sleep_ns'):
                    sleep(poll if deadline is None else min(poll, max(0, deadline - monotonic())))
        except BaseException as error:
            if record_might_exist:
                try:
                    self._remove(token, missing_ok=not entered)
                except BudgetError as cleanup_error:
                    error.add_note(str(cleanup_error))
            raise

    def _remove(self, token, *, missing_ok=False, timing=None):
        if timing is not None:
            timing['started_ns'] = perf_counter_ns()
        try:
            # Busy transaction windows are short. Bound cleanup independently
            # so a killed process is still recoverable through its identity.
            with self._connection(3, timing) as db, self._transaction(db, timing):
                if missing_ok and not db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone():
                    return
                db.execute('DELETE FROM jobs WHERE token = ?', (token,))
        except sqlite3.Error as error:
            raise BudgetError(f'Vrijgeven van gedeelde rekenruimte mislukt: {error}') from error
        finally:
            if timing is not None:
                timing['ended_ns'] = perf_counter_ns()

    def snapshot(self):
        """Return current admission counts, reclaiming exited owners first."""
        try:
            with self._connection(3) as db:
                stale = self._stale_owners(db)
                with self._transaction(db):
                    self._reap(db, stale)
                    self._configure(db)
                    running, waiting, interactive, cpu, memory = db.execute('''SELECT
                        COALESCE(SUM(granted), 0), COALESCE(SUM(1-granted), 0),
                        COALESCE(SUM(CASE WHEN granted=0 AND priority=0 THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(cpu_slots * granted), 0), COALESCE(SUM(memory_bytes * granted), 0)
                        FROM jobs''').fetchone()
        except sqlite3.Error as error:
            raise BudgetError(f'Gedeeld rekenbudget onbereikbaar: {error}') from error
        return {'running': running, 'waiting': waiting, 'waiting_interactive': interactive,
                'cpu_slots_used': cpu, 'memory_bytes_reserved': memory}


def shared_budget(cpu_capacity, *, path=None):
    """Get this workstation's common CPU and scratch-memory admission budget."""
    return ComputeBudget(cpu_capacity, path=path)
