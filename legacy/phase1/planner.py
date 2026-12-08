"""Schedule isolated exact Opus jobs within a fixed physical-core budget."""

from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from functools import cache, partial
from itertools import count
from multiprocessing import get_context
from pickle import PicklingError
from queue import Full
import sys
from threading import Barrier, Condition, Event, Lock, Thread, current_thread
from time import monotonic, perf_counter_ns

from .allocator_settings import MIB, AllocatorCommitLimit, select_allocator, start_process
from .commit_admission import CommitAdmission, CommitAdmissionCancelled, CommitAdmissionDenied, forecast_bytes
from .cpu_topology import CpuTarget, core_identity, cpu_pool_sets, host_core_capacity, physical_cpus


DEFAULT_SCRATCH_BYTES = 128 * 1024**2
DEFAULT_CANCEL_GRACE_MS = 25


class PlannerError(RuntimeError):
    """The exact model or its scheduled worker failed."""


class PlannerResourceError(PlannerError):
    """Exact work could not be committed safely under the memory limit."""

    def __init__(self, message, *, attempts=()):
        super().__init__(message)
        self.attempts = tuple(attempts)


class PlannerCancelled(Exception):
    """The owner revoked a group of independent jobs before publication."""


@dataclass(frozen=True)
class LocalPlan:
    mode: str
    slots: int
    threads_per_job: int
    cpus: tuple[CpuTarget, ...]


@cache
def available_physical_cpus():
    try:
        return physical_cpus()
    except (OSError, RuntimeError):
        return ()


def local_plan(job_count, *, min_parallel=2, max_slots=None, prefer_last=False):
    """Spend independent physical cores only when enough work can run concurrently."""
    if (type(job_count) is not int or job_count < 0 or type(min_parallel) is not int or min_parallel < 2
            or (max_slots is not None and (type(max_slots) is not int or max_slots < 1))):
        raise ValueError('Ongeldige taakverdeling')
    if job_count >= min_parallel:
        available = available_physical_cpus()
        width = min(job_count, max_slots if max_slots is not None else len(available), len(available))
        if width > 1:
            groups = cpu_pool_sets(width, 1, cpus=available, prefer_last=prefer_last)
            return LocalPlan('process', len(groups), 1, tuple(group[0] for group in groups))
    return LocalPlan('inline', 1, 1, ())


class Ticket(Future):
    """A pending result and the timestamp at which its exact work starts."""

    def __init__(self):
        super().__init__()
        self.started = Future()
        self.first_attempt_ended_ns = None
        self.phase_marks = []
        self.cancel_report = None
        self.submitted_ns = None
        self.startup_attempts = []
        self.failed_attempts = []
        self.commit_admission = None

    def cancel(self):
        cancelled = super().cancel()
        if cancelled:
            self.started.cancel()
        return cancelled


@dataclass(frozen=True)
class _Job:
    identifier: int
    payload: object
    priority: str
    submitted_ns: int
    ticket: Ticket
    worker_slot: int | None
    cancel: object
    retries: int = 0


@dataclass
class _Slot:
    process: object
    connection: object
    dispatcher: Thread | None = None
    stop_job: object = None
    ready: dict | None = None
    restoring: dict | None = None
    limit_fault: bool = False


@dataclass(frozen=True)
class _CommitProcess:
    pid: int
    process: object

    def is_alive(self):
        try:
            return self.process.is_alive()
        except ValueError:
            # Admission may hold the preceding snapshot during endpoint disposal.
            return False


def _receive(connection, deadline):
    if deadline is not None and not connection.poll(max(0, deadline - monotonic())):
        raise TimeoutError('De rekentaak overschreed de tijdslimiet')
    return connection.recv()


def _reject(ticket, error):
    if not ticket.started.done():
        ticket.started.set_exception(error)
    ticket.set_exception(error)


class Planner:
    """Run exact parts headless, prioritizing interactive jobs at task boundaries.

    Supply one logical CPU per physical core. A slot owns a disjoint slice of
    that core list and runs at most one job with its assigned OCCT thread cap.
    Submitted part snapshots must be immutable. The caller owns publication.
    """

    def __init__(self, *, slots, threads_per_job, cpus=None, worker_target=None, max_pending=256,
                 job_timeout=60, budget=None, scratch_bytes=DEFAULT_SCRATCH_BYTES, allocator_role=None,
                 retry_on_resource_limit=None, allow_smt=False, cancel_grace_ms=DEFAULT_CANCEL_GRACE_MS,
                 reserve_depth=None):
        cpus = None if cpus is None else tuple(cpus)
        if (any(type(value) is not int or value < 1 for value in (slots, threads_per_job, max_pending))
                or (job_timeout is not None and job_timeout <= 0)):
            raise ValueError('Configureer unieke cores en positieve grenzen voor slots, wachtrij en rekentijd')
        if type(cancel_grace_ms) is not int or not 1 <= cancel_grace_ms <= 500:
            raise ValueError('Gebruik een gehele annuleringsgrens van 1 tot 500 ms')
        target = worker_target.func if isinstance(worker_target, partial) else worker_target
        kind = (getattr(target, '__module__', ''), getattr(target, '__name__', ''))
        ordinary_part = target is None or kind in ((f'{__package__}.planner_worker', 'serve_part'),
                                                   (f'{__package__}.worker', '_serve_editor'))
        if reserve_depth is None:
            reserve_depth = 1 if ordinary_part else 0
        if type(reserve_depth) is not int or not 0 <= reserve_depth <= 4:
            raise ValueError('Gebruik een reservediepte van 0 tot 4')
        role = allocator_role or ('part' if worker_target is None else 'worker')
        self.allocator = select_allocator(slots, threads_per_job, role)
        self.reserve_depth = reserve_depth if role == 'part' and sys.platform == 'win32' else 0
        self._use_commit_guard = (sys.platform == 'win32'
                                  and (ordinary_part or self.reserve_depth or self.allocator.launcher is not None))
        if allow_smt and budget is not False:
            raise ValueError('SMT vereist een expliciet afzonderlijk rekenbudget')
        if cpus is None and (slots, threads_per_job) == (1, 1):
            self._core_sets = ((),)
        else:
            self._core_sets = cpu_pool_sets(self.allocator.slots, threads_per_job, cpus=cpus, allow_smt=allow_smt)
        self._commit_guard = None
        self._commit_admission = None
        self._processes = {}
        self._peak_commit_bytes = None
        if worker_target is None:
            from .planner_worker import serve_part
            worker_target = serve_part
        self._target = worker_target
        self._retry_limits = (role == 'part' if retry_on_resource_limit is None else retry_on_resource_limit)
        self._threads_per_job = threads_per_job
        self._core_keys = tuple(tuple(core_identity(cpu) for cpu in group) for group in self._core_sets)
        if budget is not False and len({key for group in self._core_keys for key in group}) != sum(map(len, self._core_sets)):
            raise ValueError('Geef één logische processor per verschillende fysieke core op')
        self._max_pending = max_pending
        self._job_timeout = job_timeout
        self.cancel_grace_ms = cancel_grace_ms
        self._owns_budget = budget is None
        self._budget = budget
        self._scratch_bytes = scratch_bytes
        self._abort = Event()
        self._condition = Condition()
        self._close_lock = Lock()
        self._queues = {'interactive': deque(), 'batch': deque()}
        self._ids = count(1)
        self._slots = []
        self._retired_slots = set()
        self.limit_recoveries = []
        self.cancel_recoveries = deque(maxlen=256)
        self.reserve_startups = deque(maxlen=256)
        self._stop_pool = None
        self._refill_pool = None
        self._warming = set()
        self._launching = set()
        self._reserves = deque()
        self._state = 'new'
        self._failure = None
        self._failure_resource = False
        self.workers = ()

    def __enter__(self):
        if self._state != 'new':
            raise PlannerError('De planner kan één keer worden gestart')
        self._state = 'starting'
        context = get_context('spawn')
        try:
            if self._use_commit_guard:
                count = len(self._core_sets) + self.reserve_depth
                limit = (count * self.allocator.base_mib + self.allocator.extra_mib) * MIB
                self._commit_guard = AllocatorCommitLimit(self.allocator, limit_bytes=limit)
                self._commit_admission = CommitAdmission(self._commit_processes, limit)
            if self._budget is None:
                from .compute_budget import shared_budget

                self._budget = shared_budget(host_core_capacity())
            for cpus in self._core_sets:
                connection, child = context.Pipe()
                process = context.Process(target=self._target, args=(child, self._threads_per_job, cpus), daemon=True)
                self._slots.append(_Slot(process, connection))
                try:
                    self._start_endpoint(process)
                finally:
                    child.close()
            ready = []
            deadline = monotonic() + (self._job_timeout or 60)
            for index, (slot, cpus) in enumerate(zip(self._slots, self._core_sets)):
                status, metadata = _receive(slot.connection, deadline)
                if status != 'ready' or not isinstance(metadata, dict):
                    raise PlannerError(f'Rekenproces {index + 1} kon niet starten: {metadata}')
                slot.ready = {**metadata, 'worker_slot': index, 'assigned_cpus': cpus}
                ready.append(slot.ready)
                if metadata.get('part_cancel_protocol'):
                    from .cancel_worker_job import WorkerStopJob

                    slot.stop_job = WorkerStopJob(slot.process.pid, self._commit_guard)
            self.workers = tuple(ready)
            stopping_slots = [i for i, slot in enumerate(self._slots) if slot.stop_job is not None]
            if stopping_slots:
                self._refill_pool = ThreadPoolExecutor(max(1, self.reserve_depth), thread_name_prefix='opus-reserve')
                # Stop handling and bootstrap never share a thread pool.
                width = len(stopping_slots) * 2
                self._stop_pool = ThreadPoolExecutor(width, thread_name_prefix='opus-stop')
                barrier = Barrier(width + 1)
                for _ in range(width):
                    self._stop_pool.submit(barrier.wait)
                barrier.wait()
            if self.allocator.requested != 'zuinig':
                print(f'Opus allocator: {self.allocator.profile}, {len(ready)} exacte rekenprocessen, '
                      f'{self.allocator.extra_mib} MiB extra gereserveerd.', file=sys.stderr)
            self._state = 'open'
            for index, slot in enumerate(self._slots):
                slot.dispatcher = Thread(target=self._dispatch, args=(index, slot),
                                         name=f'opus-planner-{index + 1}', daemon=True)
                slot.dispatcher.start()
            self._schedule_refill()
        except BaseException:
            self.close(cancel_pending=True)
            raise
        return self

    @property
    def healthy(self):
        with self._condition:
            return self._state == 'open' and any(
                slot.restoring is not None or slot.process is not None and slot.process.is_alive()
                for index, slot in enumerate(self._slots) if index not in self._retired_slots)

    @property
    def reserve_pids(self):
        with self._condition:
            return tuple(item.process.pid for item in self._reserves if item.process.is_alive())

    def _commit_processes(self):
        with self._condition:
            return tuple(self._processes.values())

    def _register_endpoint(self, process, launch):
        with self._condition:
            if process.pid is not None:
                self._processes[process.pid] = _CommitProcess(process.pid, process)
            self._launching.discard(launch)

    def _start_endpoint(self, process, launch=None, admit_pid=None):
        try:
            start_process(process, self.allocator, self._commit_guard)
        finally:
            if admit_pid is not None and process.pid is not None:
                admit_pid(process.pid, lambda: self._register_endpoint(process, launch))
            else:
                self._register_endpoint(process, launch)

    def _warm_endpoint(self, launch):
        from .cancel_worker_job import WorkerStopJob
        from .native_cancel import PROTOCOL
        from .planner_worker import BIND_RESERVE
        from .worker_bootstrap import serve_observed

        context = get_context('spawn')
        requested = perf_counter_ns()
        cancelled = lambda: self._abort.is_set() or self._state != 'open'
        deadline = monotonic() + (self._job_timeout or 60)
        admission = self._commit_admission
        policy = (admission.reserve_startup(self.allocator.base_mib * MIB, cancelled, deadline)
                  if admission is not None else nullcontext())
        with policy as admit_pid:
            with self._condition:
                if cancelled():
                    raise CommitAdmissionCancelled
                retiring = tuple(slot.restoring['old_pid'] for slot in self._slots
                                 if slot.restoring is not None and 'worker_exit_ns' not in slot.restoring)
            parent, child = context.Pipe()
            startup_gate = context.Event() if admit_pid is not None else None
            call = self._target if isinstance(self._target, partial) else partial(self._target)
            target = call.func.__module__, call.func.__name__, call.args, call.keywords
            process = context.Process(target=serve_observed, args=(child, self._threads_per_job, (), *target),
                                      kwargs={'startup_gate': startup_gate}, daemon=True)
            endpoint = _Slot(process, parent)
            began = perf_counter_ns()
            try:
                try:
                    self._start_endpoint(process, launch, admit_pid)
                    if startup_gate is not None:
                        startup_gate.set()
                finally:
                    child.close()
                spawn_returned = perf_counter_ns()
                status, details = _receive(parent, monotonic() + (self._job_timeout or 60))
                ready_received = perf_counter_ns()
                if (status != 'ready' or not isinstance(details, dict)
                        or details.get('part_cancel_protocol') != PROTOCOL
                        or details.get('reserve_binding') != BIND_RESERVE or details.get('cpus')):
                    raise PlannerError('De reserve heeft geen compatibel vrij plaatsingsprotocol')
                endpoint.stop_job = WorkerStopJob(process.pid, self._commit_guard)
                startup = {**details.get('startup_marks', {}), 'parent_start_ns': began,
                           'startup_admission_wait_ns': began - requested,
                           'retiring_pids_at_start': retiring, 'pid': process.pid,
                           'spawn_returned_ns': spawn_returned, 'ready_received_ns': ready_received,
                           'private_job_assigned_ns': perf_counter_ns()}
                endpoint.ready = {**details, 'assigned_cpus': (), 'startup_marks': startup}
                return endpoint
            except BaseException:
                self._dispose_endpoint(endpoint)
                raise

    def _dispose_endpoint(self, endpoint):
        if endpoint is None:
            return
        process = endpoint.process
        if process is not None:
            self._terminate(process)
            with self._condition:
                self._processes.pop(process.pid, None)
            process.close()
        if endpoint.connection is not None:
            endpoint.connection.close()
        if endpoint.stop_job is not None:
            endpoint.stop_job.close()

    def _ready_reserve(self):
        while self._reserves:
            endpoint = self._reserves.popleft()
            if endpoint.process.is_alive():
                return endpoint
            self._dispose_endpoint(endpoint)
        return None

    def _send_rebind(self, index, endpoint, report):
        from .planner_worker import BIND_RESERVE

        endpoint.connection.send((BIND_RESERVE, self._core_sets[index]))
        report['rebind_sent_ns'] = perf_counter_ns()

    def _rebind(self, index, endpoint, report):
        cpus = self._core_sets[index]
        installed = False
        try:
            if 'rebind_sent_ns' not in report:
                self._send_rebind(index, endpoint, report)
            status, detail = _receive(endpoint.connection, monotonic() + (self._job_timeout or 60))
            report['rebind_acknowledged_ns'] = perf_counter_ns()
            if status != 'bound' or not isinstance(detail, dict) or tuple(detail.get('cpus', ())) != cpus:
                raise PlannerError(f'De reserve kon de vrijgekomen cores niet bevestigen: {detail}')
            with self._condition:
                slot = self._slots[index]
                if self._state == 'open' and slot.restoring is report:
                    slot.process, slot.connection, slot.stop_job = endpoint.process, endpoint.connection, endpoint.stop_job
                    slot.ready = {**endpoint.ready, **detail, 'worker_slot': index, 'assigned_cpus': cpus}
                    slot.restoring = None
                    slot.limit_fault = False
                    self.workers = tuple(item.ready for item in self._slots)
                    report.update({'new_pid': slot.process.pid, 'pool_full_ns': perf_counter_ns(),
                                   'new_cpus': cpus, 'native_affinity': detail['affinity'],
                                   'rebound_ns': detail['rebound_ns']})
                    installed = True
                    self._condition.notify_all()
        except (OSError, EOFError, PlannerError, TimeoutError) as error:
            report['reserve_failure'] = str(error)
            with self._condition:
                report.pop('rebind_request_ns', None)
                report.pop('rebind_sent_ns', None)
        finally:
            if not installed:
                self._dispose_endpoint(endpoint)
        return installed

    def _cancel_hard(self, index, marks, relinquish):
        slot = self._slots[index]
        with self._condition:
            old = _Slot(slot.process, slot.connection, stop_job=slot.stop_job, ready=slot.ready)
            eligible = self.reserve_pids if self._state == 'open' else ()
            report = {'hard': True, 'old_pid': old.process.pid, 'old_cpus': old.ready['assigned_cpus'],
                      'requested_ns': marks['requested_ns'], 'revoked_ns': perf_counter_ns(),
                      'warm': False, 'ready_reserves': len(eligible), 'eligible_reserve_pids': eligible}
            standby = self._ready_reserve() if eligible else None
            if standby is not None:
                report.update({'warm': True, 'selected_reserve_pid': standby.process.pid,
                               'reserve_startup': standby.ready['startup_marks']})
            # The revoked pipe can never publish into the new generation.
            slot.process = slot.connection = slot.stop_job = None
            slot.restoring = report
            self.cancel_recoveries.append(report)
            reservations = relinquish()
            self._stop_pool.submit(self._finish_retirement, index, slot, old, reservations, standby, report)
        if standby is None:
            self._schedule_refill()
        return report

    def _finish_retirement(self, index, slot, endpoint, reservations, standby, report):
        old = endpoint.process
        try:
            clock_before = endpoint.stop_job.clock_sample()
        except OSError as error:
            clock_before = None
            report['worker_exit_clock_error'] = str(error)
        alive_ns = None
        try:
            observation = None
            probe_started = perf_counter_ns()
            if old.is_alive():
                alive_ns = probe_started
                try:
                    observation = endpoint.stop_job.terminate_and_wait_observed()
                except (OSError, RuntimeError) as error:
                    report['worker_stop_native_error'] = str(error)
                if observation is None:
                    report['stop_command_ns'] = perf_counter_ns()
                    endpoint.stop_job.terminate()
                report['terminate_job_object'] = True
            else:
                report['terminate_job_object'] = False
            if observation is None:
                report['stop_command_return_ns'] = perf_counter_ns()
                report['worker_wait_started_ns'] = perf_counter_ns()
                try:
                    observation = endpoint.stop_job.wait_observed()
                except (OSError, RuntimeError) as error:
                    report['worker_wait_native_error'] = str(error)
            else:
                report['stop_command_ns'] = observation['worker_stop_native_command_started_ns']
                report['stop_command_return_ns'] = observation['worker_stop_native_command_returned_ns']
                report['worker_wait_started_ns'] = observation['worker_wait_native_started_ns']
                report['worker_stop_and_wait_combined'] = True
            if observation is not None:
                report.update(observation)
            # A native WAIT_OBJECT_0 has already confirmed the same process
            # object. The zero-time join only updates multiprocessing ownership.
            old.join(0 if observation and observation['worker_wait_native_status'] == 0 else None)
        except Exception as error:
            report['stop_error'] = str(error)
            self._terminate(old)
            report['worker_wait_started_ns'] = perf_counter_ns()
            old.join()
        finally:
            report['worker_wait_returned_ns'] = perf_counter_ns()
        report.update({'worker_exit_ns': report['worker_wait_returned_ns'], 'worker_exit_code': old.exitcode})
        with self._condition:
            usable = self._state == 'open' and slot.restoring is report
            if usable and standby is not None:
                report['rebind_request_ns'] = perf_counter_ns()
        failed_prepare = False
        if usable and standby is not None:
            try:
                # Bind only after the join, but keep the endpoint unavailable
                # to dispatch until the old leases are released and it confirms.
                self._send_rebind(index, standby, report)
                report['rebind_prepared_during_cleanup'] = True
            except (OSError, EOFError) as error:
                failed_prepare = True
                report['reserve_prepare_failure'] = str(error)
        try:
            try:
                try:
                    report.update(endpoint.stop_job.exit_receipt(clock_before, report['worker_wait_returned_ns'], alive_ns))
                except OSError as error:
                    report['worker_exit_clock_error'] = str(error)
                self._dispose_endpoint(endpoint)
                report['endpoint_handles_closed_ns'] = perf_counter_ns()
            finally:
                # Neither the CPU lease nor the forecast reservation can move to a new PID.
                report['lease_release_started_ns'] = perf_counter_ns()
                reservations.close()
        except Exception as error:
            report['retirement_cleanup_failure'] = f'{type(error).__name__}: {error}'
            try:
                self._dispose_endpoint(standby)
            finally:
                self._broken('Rekenbudget van beëindigde worker kon niet veilig worden vrijgegeven')
            return
        released_ns = perf_counter_ns()
        if failed_prepare:
            try:
                self._dispose_endpoint(standby)
            except Exception as error:
                report['retirement_cleanup_failure'] = f'{type(error).__name__}: {error}'
                self._broken('Geweigerde reserve kon niet veilig worden opgeruimd')
                return
            standby = None
        with self._condition:
            report['lease_released_ns'] = released_ns
            usable = self._state == 'open' and slot.restoring is report
            if usable:
                standby = standby or self._ready_reserve()
                if standby is not None and 'rebind_sent_ns' not in report:
                    report['rebind_request_ns'] = perf_counter_ns()
                elif standby is None:
                    report.pop('rebind_request_ns', None)
        if usable and standby is not None:
            self._rebind(index, standby, report)
        elif standby is not None:
            self._dispose_endpoint(standby)
        self._schedule_refill()

    def _waiting_slots(self):
        return [(index, slot.restoring) for index, slot in enumerate(self._slots)
                if slot.restoring is not None and 'lease_released_ns' in slot.restoring
                and 'rebind_request_ns' not in slot.restoring]

    def _waiting_for_reserve(self):
        return min(self._waiting_slots(), key=lambda item: item[1]['revoked_ns'], default=None)

    def _schedule_refill(self):
        with self._condition:
            if self._state != 'open' or self._refill_pool is None:
                return
            self._reserves = deque(endpoint for endpoint in self._reserves if self._reserve_alive(endpoint))
            warming = len(self._warming)
            deficit = self.reserve_depth + len(self._waiting_slots()) - len(self._reserves) - warming
            # Children count from the startup ticket until their PID is registered. A
            # retiring endpoint also counts until Windows has confirmed its exit.
            room = len(self._slots) + self.reserve_depth - len(self._processes) - len(self._launching)
            parallel_room = max(1, self.reserve_depth) - warming
            for _ in range(max(0, min(deficit, room, parallel_room))):
                launch = object()
                self._warming.add(launch)
                self._launching.add(launch)
                self._refill_pool.submit(self._refill, launch)

    def _reserve_alive(self, endpoint):
        if endpoint.process.is_alive():
            return True
        self._dispose_endpoint(endpoint)
        return False

    def _refill(self, launch):
        try:
            endpoint = self._warm_endpoint(launch)
        except Exception as error:
            with self._condition:
                self._launching.discard(launch)
                self._warming.discard(launch)
                waiting = self._waiting_for_reserve()
                failed_recovery = waiting is not None and not self._warming and self._state == 'open'
                if waiting is not None and self._state == 'open':
                    waiting[1]['reserve_failure'] = str(error)
            if failed_recovery:
                self._broken('Geannuleerde worker kon niet worden vervangen',
                             resource_limit=isinstance(error, CommitAdmissionDenied))
            return
        with self._condition:
            self._warming.remove(launch)
            opened = self._state == 'open'
            waiting = self._waiting_for_reserve() if opened else None
            if opened:
                self.reserve_startups.append(endpoint.ready['startup_marks'])
                if waiting is None:
                    self._reserves.append(endpoint)
                else:
                    waiting[1].update({'reserve_ready_ns': perf_counter_ns(),
                                       'reserve_pid': endpoint.process.pid,
                                       'reserve_startup': endpoint.ready['startup_marks'],
                                       'rebind_request_ns': perf_counter_ns()})
        if not opened:
            self._dispose_endpoint(endpoint)
        elif waiting is not None and not self._rebind(waiting[0], endpoint, waiting[1]):
            self._broken('Vervangende worker kon zijn cores niet bevestigen')
        self._schedule_refill()

    @property
    def peak_commit_bytes(self):
        return self._commit_guard.peak_bytes() if self._commit_guard is not None else self._peak_commit_bytes

    def submit(self, payload, *, interactive=False, worker_slot=None, cancel=None):
        """Queue a snapshot, optionally beside native state already held by one worker."""
        if worker_slot is not None and (type(worker_slot) is not int or not 0 <= worker_slot < len(self._core_sets)):
            raise ValueError('Onbekend rekenslot')
        submitted_ns = perf_counter_ns()
        priority = 'interactive' if interactive else 'batch'
        ticket = Ticket()
        ticket.submitted_ns = submitted_ns
        with self._condition:
            if self._state != 'open':
                raise self._unavailable()
            pending = self._queues[priority]
            if len(pending) >= self._max_pending:
                pending = deque(job for job in pending if not job.ticket.cancelled())
                self._queues[priority] = pending
            if len(pending) >= self._max_pending:
                raise Full(f'De wachtrij voor {priority} is vol')
            pending.append(_Job(next(self._ids), payload, priority, submitted_ns, ticket, worker_slot, cancel))
            if worker_slot is None:
                self._condition.notify()
            else:
                self._condition.notify_all()
        return ticket

    def _take_job(self, index):
        with self._condition:
            while True:
                if self._slots[index].process is not None:
                    for pending in self._queues.values():
                        for position, job in enumerate(pending):
                            if job.worker_slot is None or job.worker_slot == index or job.worker_slot in self._retired_slots:
                                del pending[position]
                                return job, perf_counter_ns()
                if self._state != 'open':
                    return None
                self._condition.wait()

    def map_jobs(self, payloads, *, cancel=None, interactive=False):
        """Return independent results in input order with a bounded in-flight window."""
        with self._condition:
            if self._state != 'open':
                raise self._unavailable()
            window = min(len(self._slots) - len(self._retired_slots), self._max_pending)
        source = iter(payloads)
        pending = {}
        results = []
        exhausted = False
        abandoned = False

        def revoked():
            return abandoned or cancel()

        # A caller may advance its generation or reuse its flag as soon as we
        # return. In-flight workers must continue to see the old cancellation.
        job_cancel = revoked if cancel is not None else None
        try:
            while pending or not exhausted:
                if cancel is not None and cancel():
                    raise PlannerCancelled
                while not exhausted and len(pending) < window:
                    if cancel is not None and cancel():
                        raise PlannerCancelled
                    try:
                        payload = next(source)
                    except StopIteration:
                        exhausted = True
                        break
                    ticket = self.submit(payload, interactive=interactive, cancel=job_cancel)
                    pending[ticket] = len(results)
                    results.append(None)
                if pending:
                    completed, remaining = wait(pending, timeout=.02, return_when=FIRST_COMPLETED)
                    for ticket in completed | {item for item in remaining if item.cancelled()}:
                        results[pending.pop(ticket)] = ticket.result()
            if cancel is not None and cancel():
                raise PlannerCancelled
            return results
        finally:
            abandoned = True
            for ticket in pending:
                ticket.cancel()

    def _drain(self):
        jobs = [job for pending in self._queues.values() for job in pending]
        for pending in self._queues.values():
            pending.clear()
        return jobs

    def _unavailable(self, job=None):
        if self._failure_resource:
            return self._limit_error(job)
        return PlannerError(self._failure or 'De planner neemt geen taken aan')

    @staticmethod
    def _limit_error(job):
        return PlannerResourceError('De commitgrens is te laag voor deze bewerking',
                                    attempts=job.ticket.failed_attempts if job is not None else ())

    @staticmethod
    def _attempt_failed(job, pid, error, **evidence):
        job.ticket.failed_attempts.append({'pid': pid, 'type': type(error).__name__,
                                           'message': str(error), **evidence})

    def _reject_cancelled(self, job):
        if self._abort.is_set() and self._failure_resource:
            _reject(job.ticket, self._unavailable(job))
        else:
            _reject(job.ticket, PlannerCancelled())

    def _broken(self, message, *, resource_limit=False):
        with self._condition:
            if self._state != 'open':
                return
            self._failure = message
            self._failure_resource = resource_limit
            self._state = 'broken'
            self._abort.set()
            jobs = self._drain()
            self._condition.notify_all()
        for job in jobs:
            if job.retries or job.ticket.set_running_or_notify_cancel():
                _reject(job.ticket, self._unavailable(job))

    def _run_job(self, index, slot, job, dispatched_ns, startup):
        deadline = None if self._job_timeout is None else monotonic() + self._job_timeout

        def cancelled():
            return self._abort.is_set() or (job.cancel is not None and job.cancel())

        if cancelled():
            self._reject_cancelled(job)
            return
        process = slot.process
        with ExitStack() as reservations:
            if self._commit_admission is not None:
                try:
                    forecast = forecast_bytes(job.payload)
                    offered_ns = startup['commit_offered_ns'] = perf_counter_ns()
                    receipt = reservations.enter_context(self._commit_admission.reserve(process.pid, forecast,
                                                                                       cancelled, deadline))
                    admitted_ns = startup['commit_admitted_ns'] = perf_counter_ns()
                    job.ticket.commit_admission = {**receipt, 'offered_ns': offered_ns, 'admitted_ns': admitted_ns}
                except CommitAdmissionDenied as error:
                    self._attempt_failed(job, process.pid, error, origin='admission')
                    _reject(job.ticket, PlannerResourceError(str(error), attempts=job.ticket.failed_attempts))
                    return
                except CommitAdmissionCancelled:
                    self._reject_cancelled(job)
                    return
            memory = 0
            if self._budget is not False:
                from .compute_budget import BudgetCancelled, BudgetError, ComputeBudget

                observed_budget = isinstance(self._budget, ComputeBudget)
                acquisition = {}
                if observed_budget:
                    startup['compute_budget'] = acquisition['timing'] = {}
                try:
                    memory = self._scratch_bytes(job.payload) if callable(self._scratch_bytes) else self._scratch_bytes
                    startup['compute_budget_started_ns'] = perf_counter_ns()
                    lease = self._budget.acquire(self._threads_per_job, memory, cpus=self._core_keys[index] or None,
                                                 priority=job.priority, cancel=cancelled,
                                                 timeout=None if deadline is None else max(0, deadline - monotonic()),
                                                 worker_pid=process.pid, **acquisition)
                except BudgetCancelled as error:
                    if not cancelled() and not process.is_alive():
                        raise PlannerError('Het rekenproces is beëindigd vóór uitvoering') from error
                    self._reject_cancelled(job)
                    return
                except (ValueError, BudgetError) as error:
                    _reject(job.ticket, PlannerError(str(error)))
                    return
                finally:
                    if 'compute_budget_started_ns' in startup:
                        startup['compute_budget_ended_ns'] = perf_counter_ns()
                if observed_budget:
                    startup['compute_budget_release'] = {}
                    reservations.callback(lease.release, timing=startup['compute_budget_release'])
                else:
                    reservations.callback(lease.release)
            if cancelled():
                self._reject_cancelled(job)
                return
            budget_wait_ms = (perf_counter_ns() - dispatched_ns) / 1e6 if self._budget is not False else 0
            try:
                return self._exchange(index, slot.connection, job, dispatched_ns, deadline,
                                      budget_wait_ms, memory, reservations.pop_all, startup)
            except PlannerResourceError:
                raise
            except Exception:
                # Preserve both reservations until an unresponsive worker is stopped.
                if slot.process is process:
                    self._terminate(process)
                raise

    def _exchange(self, index, connection, job, dispatched_ns, deadline, budget_wait_ms, memory, relinquish, startup):
        guard = self._commit_guard
        pid = self._slots[index].process.pid
        prior_limits = guard.limit_event_count(pid) if guard else 0
        scoped = job.cancel is not None and self._slots[index].stop_job is not None

        def announce(data):
            startup['worker_announced_ns'] = data
            startup['announce_received_ns'] = perf_counter_ns()
            if not job.ticket.started.done():
                job.ticket.started.set_result(data)

        def reject_prepared():
            if (guard is not None and self._replay_safe(job) and not job.retries
                    and len(self._slots) - len(self._retired_slots) > 1
                    and guard.limit_event_count(pid) > prior_limits):
                return 'Commitgrens geraakt tijdens de exacte bewerking'

        try:
            if scoped:
                from .cancel_protocol import exchange

                status, data, trace = exchange(
                    connection, job.identifier, job.payload, announce,
                    lambda: self._abort.is_set() or job.cancel(), deadline,
                    lambda marks: self._cancel_hard(index, marks, relinquish), reject_prepared, job.ticket.phase_marks,
                    self.cancel_grace_ms * 1_000_000, startup=startup,
                )
                identifier = job.identifier
            else:
                startup['send_started_ns'] = perf_counter_ns()
                connection.send((job.identifier, job.payload))
                startup['send_ended_ns'] = perf_counter_ns()
                status, identifier, data = _receive(connection, deadline)
                if status == 'started' and identifier == job.identifier:
                    announce(data)
                    status, identifier, data = _receive(connection, deadline)
        except (PicklingError, TypeError, AttributeError) as error:
            if job.retries:
                self._attempt_failed(job, pid, error, origin='serialize_retry')
                _reject(job.ticket, self._limit_error(job))
            else:
                _reject(job.ticket, PlannerError(str(error)))
            return
        received_ns = perf_counter_ns()
        if not job.retries:
            job.ticket.first_attempt_ended_ns = received_ns
        if identifier != job.identifier:
            raise PlannerError('Het rekenproces antwoordde op een andere taak')
        if status == 'cancelled' and scoped:
            trace.update({'worker_cleanup': data, 'received_ns': received_ns, 'old_pid': pid})
            job.ticket.cancel_report = trace
            _reject(job.ticket, PlannerCancelled())
        elif status in ('error', 'resource_error'):
            exceeded = (guard is not None and status != 'resource_error' and
                        guard.limit_event_count(pid, wait_ms=20) > prior_limits)
            if exceeded or status == 'resource_error':
                error = PlannerResourceError('Onvoldoende geheugen binnen de ingestelde rekenlimiet')
                error.worker_failure = data if isinstance(data, dict) else {'message': str(data)}
                raise error
            self._slots[index].limit_fault = False
            failure = data if isinstance(data, dict) else {'type': 'PlannerError', 'message': str(data)}
            error = PlannerError(failure.get('traceback') or failure['message'])
            if job.retries:
                self._attempt_failed(job, pid, error, origin='worker_retry', worker_failure=failure)
                _reject(job.ticket, self._limit_error(job))
            else:
                _reject(job.ticket, error)
        elif status == 'result' and job.ticket.started.done():
            if (not scoped and guard is not None and self._replay_safe(job) and not job.retries
                    and len(self._slots) - len(self._retired_slots) > 1
                    and guard.limit_event_count(pid) > prior_limits):
                # The allocator may have retried internally. Checkpoint the
                # same immutable request at lower concurrency before publishing.
                raise PlannerResourceError('Commitgrens geraakt tijdens de exacte bewerking')
            if scoped:
                data['cancel_commit_decision_ns'] = trace.get('commit_decision_ns')
            self._slots[index].limit_fault = False
            return {**data, 'commit_admission': job.ticket.commit_admission, 'submitted_ns': job.submitted_ns,
                    'dispatched_ns': dispatched_ns, 'received_ns': received_ns, 'priority': job.priority,
                    'worker_slot': index, 'worker_pid': pid, 'resource_retries': job.retries,
                    'resource_wait_ms': budget_wait_ms, 'reserved_scratch_bytes': memory}
        else:
            raise PlannerError(f'Onbekend bericht van het rekenproces: {status}')

    @staticmethod
    def _terminate(process):
        if process.pid is not None and process.is_alive():
            process.terminate()
            process.join(1)
            if process.is_alive():
                process.kill()
                process.join()

    def _replay_safe(self, job):
        if not self._retry_limits:
            return False
        from .model import Document, Request
        from .planner_worker import PartJob

        return isinstance(job.payload, (Document, PartJob, Request))

    def _after_limit(self, index, slot, job):
        guard = self._commit_guard
        if guard is None or not self._replay_safe(job):
            return False
        with self._condition:
            survivors = [i for i, other in enumerate(self._slots) if i != index
                         and i not in self._retired_slots and other.process is not None and other.process.is_alive()]
            if not survivors or job.retries or self._state != 'open':
                return False
            self._retired_slots.add(index)
        # Release the failed process's commit before making the job eligible.
        self._terminate(slot.process)
        slot.process.join()
        with self._condition:
            self._processes.pop(slot.process.pid, None)
            if self._state != 'open':
                return False
            self.limit_recoveries.append({'job': job.identifier, 'retired_pid': slot.process.pid,
                                          'survivor_pids': [self._slots[i].process.pid for i in survivors],
                                          'pool': guard.name, 'limit_bytes': guard.limit_bytes})
            retry = replace(job, worker_slot=survivors[0], retries=job.retries + 1)
            self._queues[job.priority].appendleft(retry)
            self._condition.notify_all()
        self._schedule_refill()
        return True

    def _dispatch(self, index, slot):
        try:
            while (selected := self._take_job(index)) is not None:
                job, dispatched_ns = selected
                startup = {'dispatched_ns': dispatched_ns, 'worker_pid': slot.process.pid}
                job.ticket.startup_attempts.append(startup)
                if not job.retries and not job.ticket.set_running_or_notify_cancel():
                    continue
                process = slot.process
                previous_limits = 0
                try:
                    previous_limits = self._commit_guard.limit_event_count(process.pid) if self._commit_guard else 0
                    result = self._run_job(index, slot, job, dispatched_ns, startup)
                    if result is not None:
                        job.ticket.set_result(result)
                except Exception as error:
                    if not job.retries and job.ticket.first_attempt_ended_ns is None:
                        job.ticket.first_attempt_ended_ns = perf_counter_ns()
                    message = f'Rekenproces {index + 1} gestopt: {error or type(error).__name__}'
                    guard = self._commit_guard
                    noted = guard.limit_event_count(process.pid, wait_ms=100) - previous_limits if guard else 0
                    status = process.exitcode
                    windows_error = getattr(error, 'winerror', None)
                    memory_exit = status is not None and (status & 0xFFFFFFFF) in {8, 14, 1455, 0xC0000017, 0xC000012D}
                    transport = isinstance(error, (EOFError, BrokenPipeError, OSError))
                    exceeded = (isinstance(error, (PlannerResourceError, MemoryError)) or noted > 0 or memory_exit or
                                windows_error in {8, 14, 1455} or transport and slot.limit_fault)
                    self._attempt_failed(job, process.pid, error, origin='dispatch', windows_events=noted,
                                         process_exit=status, windows_error=windows_error,
                                         worker_failure=getattr(error, 'worker_failure', None))
                    if exceeded:
                        slot.limit_fault = True
                        if self._after_limit(index, slot, job):
                            break
                        _reject(job.ticket, self._limit_error(job))
                        if process.is_alive():
                            continue
                    self._broken(message, resource_limit=exceeded)
                    if not exceeded and not job.ticket.done():
                        _reject(job.ticket, self._limit_error(job) if job.retries else PlannerError(message))
                    break
        finally:
            try:
                if slot.connection is not None:
                    slot.connection.send(None)
            except (BrokenPipeError, EOFError, OSError):
                pass

    def close(self, *, cancel_pending=False, abort_running=False):
        with self._close_lock:
            with self._condition:
                if self._state == 'closed':
                    return
                self._state = 'closing'
                cancelled = self._drain() if cancel_pending or abort_running else ()
                self._condition.notify_all()
            for job in cancelled:
                if job.retries:
                    _reject(job.ticket, PlannerCancelled())
                else:
                    job.ticket.cancel()
            if abort_running:
                self._abort.set()
                for slot in self._slots:
                    if slot.process is not None:
                        self._terminate(slot.process)
            try:
                for slot in self._slots:
                    if slot.dispatcher is not None and slot.dispatcher.ident is not None:
                        slot.dispatcher.join()
                if self._stop_pool is not None:
                    self._stop_pool.shutdown()
                if self._refill_pool is not None:
                    self._refill_pool.shutdown()
                with self._condition:
                    leftover = self._drain()
                for job in leftover:
                    if job.retries:
                        _reject(job.ticket, PlannerCancelled())
                    else:
                        job.ticket.cancel()
                for slot in self._slots:
                    if slot.connection is not None:
                        slot.connection.close()
                    if slot.process is not None:
                        if slot.process.pid is not None:
                            slot.process.join(1)
                            self._terminate(slot.process)
                        slot.process.close()
                    if slot.stop_job is not None:
                        slot.stop_job.close()
                for endpoint in self._reserves:
                    self._dispose_endpoint(endpoint)
                self._reserves.clear()
                self._processes.clear()
            finally:
                self._state = 'closed'
                try:
                    if self._owns_budget and self._budget is not None:
                        self._budget.close()
                finally:
                    if self._commit_guard is not None:
                        guard, self._commit_guard = self._commit_guard, None
                        try:
                            self._peak_commit_bytes = guard.peak_bytes()
                        finally:
                            guard.close()

    def __exit__(self, exc_type, exc, traceback):
        self.close(abort_running=exc_type is not None)
