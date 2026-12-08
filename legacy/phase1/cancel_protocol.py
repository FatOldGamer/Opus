"""Transfer a body through a generation-scoped, cancellable worker transaction."""

from dataclasses import dataclass
from time import monotonic, perf_counter_ns, sleep

from .cancel_deadline import Deadline
from .native_cancel import ParentEvent, PROTOCOL, Requested, worker_event
from .worker_jobs import WorkerLateResultControl


DEFAULT_GRACE_MS = 25
_REVOCATION_OBSERVER_NS = 750_000


@dataclass(frozen=True)
class PreparedPart:
    data: dict
    install: object


class _NoCancellationAck(Exception):
    pass


def _request_if_revoked(revoked, token, telemetry):
    if not token.requested and revoked():
        stamp = perf_counter_ns()
        token.request()
        telemetry['requested_ns'] = stamp
        last = telemetry['phase_marks'][-1] if telemetry['phase_marks'] else None
        telemetry['requested_phase'] = last if last is not None and not last[3] else None


def _wait(connection, deadline, revoked, token, telemetry, timer, grace_ns):
    while True:
        _request_if_revoked(revoked, token, telemetry)
        now = perf_counter_ns()
        wake_ns = now + _REVOCATION_OBSERVER_NS
        if token.requested:
            wake_ns = telemetry['requested_ns'] + grace_ns
            if wake_ns <= now:
                # The retired endpoint may be blocked writing a large result.
                # Never attempt a synchronous pipe read after the deadline.
                raise _NoCancellationAck
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError('De exacte onderdeeltaak overschreed de tijdslimiet')
            wake_ns = min(wake_ns, now + round(remaining * 1e9))
        if timer.ready(connection, wake_ns):
            if token.requested and perf_counter_ns() >= telemetry['requested_ns'] + grace_ns:
                raise _NoCancellationAck
            reply = connection.recv()
            if (token.requested and reply[0] == 'cancelled'
                    and reply[2]['cleaned_ns'] > telemetry['requested_ns'] + grace_ns):
                raise _NoCancellationAck
            return reply


def exchange(connection, identifier, payload, started, revoked, deadline, hard_stop, reject_prepared=lambda: None,
             phase_marks=None, grace_ns=DEFAULT_GRACE_MS * 1_000_000, *, startup=None):
    """Return one terminal result and preserve both request and cleanup evidence."""
    telemetry = {'phase_marks': [] if phase_marks is None else phase_marks, 'job_id': identifier}
    with ParentEvent() as token, Deadline() as timer:
        if startup is not None:
            startup['send_started_ns'] = perf_counter_ns()
        connection.send((PROTOCOL, identifier, token.name, payload))
        if startup is not None:
            startup['send_ended_ns'] = perf_counter_ns()
        try:
            while True:
                status, response_id, data = _wait(connection, deadline, revoked, token, telemetry, timer, grace_ns)
                if response_id != identifier:
                    raise RuntimeError('Het exacte onderdeelproces antwoordde op de verkeerde generatie')
                if status == 'started':
                    if isinstance(data, dict):
                        if startup is not None:
                            startup.update(data)
                        data = data['worker_announced_ns']
                    started(data)
                elif status == 'phase':
                    telemetry['phase_marks'].append(data)
                else:
                    break
            if status != 'prepared':
                if token.requested and status in ('cancelled', 'error'):
                    data = data if status == 'cancelled' else {'worker_error_after_request': data}
                    return 'cancelled', data, telemetry
                return status, data, telemetry

            _request_if_revoked(revoked, token, telemetry)
            rejection = None if token.requested else reject_prepared()
            _request_if_revoked(revoked, token, telemetry)
            accept = not token.requested and rejection is None
            if accept:
                telemetry['commit_decision_ns'] = perf_counter_ns()
            connection.send(('commit' if accept else 'rollback', identifier))
            # The positive commit decision is the worker-side linearization
            # point. The editor still checks the model generation on publication.
            status, response_id, final = _wait(connection, deadline, lambda: False, token, telemetry, timer, grace_ns)
            if response_id != identifier or status != ('committed' if accept else 'cancelled'):
                raise RuntimeError('Het exacte onderdeelproces mist een eindbevestiging')
            if accept:
                return 'result', data, telemetry
            if rejection is not None:
                return 'resource_error', rejection, telemetry
            return 'cancelled', final, telemetry
        except _NoCancellationAck:
            telemetry['hard_stop_at_ns'] = perf_counter_ns()
            return 'cancelled', hard_stop(telemetry), telemetry


def serve_part(connection, identifier, payload, name, bridge, run, cancelled_types, *, startup=None):
    """Unwind before terminal ACK and install a prepared result only by ID."""
    observation = None
    prepared = None
    cancelled = False
    late_control = payload if isinstance(payload, WorkerLateResultControl) else None
    if late_control is not None:
        payload = late_control.job

    def announce():
        stamp = perf_counter_ns()
        if startup is not None:
            startup['worker_announced_ns'] = stamp
        connection.send(('started', identifier, stamp if startup is None else startup))
        return stamp

    def mark(label, interruptible, stamp, finished):
        connection.send(('phase', identifier, (label, interruptible, stamp, finished)))

    try:
        with worker_event(bridge, name, mark) as scope:
            try:
                prepared = run(payload, announce, cancel=scope.requested, defer_install=True)
                if not isinstance(prepared, PreparedPart):
                    raise TypeError('Het rekenproces verwacht een onuitgegeven onderdeel')
                if late_control is None:
                    scope.checkpoint()
                else:
                    if not 1 <= late_control.delay_ms <= 250:
                        raise ValueError('Ongeldige wachttijd voor de laatresultaatproef')
                    mark('injected_late_result', False, perf_counter_ns(), False)
                    expires = monotonic() + 3
                    while not scope.requested() and monotonic() < expires:
                        sleep(.0005)
                    if scope.requested():
                        sleep(late_control.delay_ms / 1000)
                    prepared.data['injected_late_result_sent_ns'] = perf_counter_ns()
                connection.send(('prepared', identifier, prepared.data))
                decision, response_id = connection.recv()
                if response_id != identifier or decision not in ('commit', 'rollback'):
                    raise RuntimeError('Besluit voor verkeerde onderdeelgeneratie')
                if decision == 'rollback':
                    raise Requested
                prepared.install()
                prepared = None
            except cancelled_types:
                observation = scope.token.observation()
                raise
    except cancelled_types:
        prepared = None
        cancelled = True
    if cancelled:
        connection.send(('cancelled', identifier, {
            'cleaned_ns': perf_counter_ns(), 'native_cancel_observation': observation,
        }))
    else:
        connection.send(('committed', identifier, perf_counter_ns()))
