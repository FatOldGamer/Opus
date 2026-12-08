"""Limit exact output comparisons to useful points in an invalidated chain."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from math import hypot
from zlib import crc32

from .query import PortDecision


_mode = ContextVar('output_gate_mode', default='kind')
_DEFINITE_DIFFERENT = (PortDecision.DIFFERENT_EXACT, PortDecision.BYPASSED_DIFFERENT)
# These operations can only construct the first body. Their rejection when a
# body already exists is exercised by the A10 exclusion-registry verifier.
_NON_RECONVERGENCE_TESTS = {
    'extrude': 'extrude_rejects_existing_body',
    'revolve': 'revolve_rejects_existing_body',
}
_EXPLORATION_PERIOD = 32


@contextmanager
def output_gate_mode(mode):
    """Select an experimental or control policy for a qualification."""
    if mode not in ('chain', 'adaptive', 'eager', 'fixed', 'kind'):
        raise ValueError(f'Unknown output gate mode {mode!r}')
    token = _mode.set(mode)
    try:
        yield
    finally:
        _mode.reset(token)


@dataclass(frozen=True, slots=True)
class GateEstimate:
    visits: int = 0
    probes: int = 0
    hit_rate: float = 0.
    comparison_ms: float = 0.

    def observe(self, matched, elapsed_ms):
        weight = 1 / min(8, self.probes + 1)
        return GateEstimate(self.visits, self.probes + 1, self.hit_rate + weight * (matched - self.hit_rate),
                            self.comparison_ms + weight * (elapsed_ms - self.comparison_ms))


_EMPTY_ESTIMATE = GateEstimate()


@dataclass(frozen=True, slots=True)
class GateEvent:
    feature: str
    context: str
    decision: str
    elapsed_ms: float = 0.
    saved_cost_ms: float = 0.


@dataclass(frozen=True, slots=True)
class _HoleDifference:
    anchor: object
    cutters: tuple

    def covered_by(self, key):
        if key[0] != 'hole' or key[2] != self.anchor:
            return False
        x, y, radius, depth = _hole_tool(key)
        return all(hypot(x - old_x, y - old_y) + old_radius <= radius and
                   (depth is None or old_depth is not None and depth >= old_depth)
                   for old_x, old_y, old_radius, old_depth in self.cutters)


def _hole_tool(key):
    values = dict(key[1])
    return values['x'], values['y'], values['diameter'] / 2, values.get('depth')


def _hole_difference(before, after, same_parent):
    if same_parent and before[0] == after[0] == 'hole' and before[2] == after[2]:
        return _HoleDifference(after[2], (_hole_tool(before), _hole_tool(after)))
    return None


def _context(before, after, same_parent):
    if not same_parent:
        return 'changed_parent'
    if before[0] == after[0] == 'hole' and before[2] == after[2]:
        old, new = dict(before[1]), dict(after[1])
        changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
        return 'depth_edit' if changed == {'depth'} else 'hole_edit'
    return 'edited_inputs'


class GateRun:
    """Per-evaluation decisions and copy-on-write data for the accepted snapshot."""

    def __init__(self, statistics):
        self.mode = _mode.get()
        self._previous = statistics
        self._updates = {}
        self.events = []
        self._closed = False
        self._difference = None
        self._reconvergence_tried = False

    def statistics(self):
        return {**self._previous, **self._updates} if self._updates else self._previous

    def start(self, feature, before, after, same_parent, saved_cost):
        if self.mode == 'eager':
            return None
        if self.mode == 'fixed':
            return 'fixed', 0.
        if self._closed:
            if self.mode == 'kind':
                exclusion = _NON_RECONVERGENCE_TESTS.get(after[0])
                if exclusion is not None:
                    self.events.append(GateEvent(feature, exclusion, 'skipped_registered_nonreconvergence'))
                    return None
                context = 'reconvergence:' + after[0]
            elif (not self._reconvergence_tried and self._difference is not None and before == after
                  and self._difference.covered_by(after)):
                context = 'covered_cutter'
                self._reconvergence_tried = True
            else:
                self.events.append(GateEvent(feature, 'propagation', 'skipped_after_change'))
                return None
        else:
            context = _context(before, after, same_parent)
        if self.mode in ('chain', 'kind'):
            return context, 0.
        scope = feature, after[0], context
        estimate = self._updates.get(scope, self._previous.get(scope, _EMPTY_ESTIMATE))
        estimate = replace(estimate, visits=estimate.visits + 1)
        self._updates[scope] = estimate
        saved_ms = saved_cost()
        profitable = estimate.hit_rate * saved_ms > estimate.comparison_ms
        exploration = (estimate.visits + crc32(feature.encode('utf-8'))) % _EXPLORATION_PERIOD == 0
        if estimate.probes < 2 or profitable or exploration:
            return context, saved_ms
        self.events.append(GateEvent(feature, context, 'skipped_by_estimate', saved_cost_ms=saved_ms))
        if not self._closed:
            self._close(before, after, same_parent)
        return None

    def finish(self, feature, before, after, same_parent, permit, decision, elapsed_ms):
        context, saved_ms = permit
        self.events.append(GateEvent(feature, context, decision.value, elapsed_ms, saved_ms))
        if self.mode == 'fixed':
            return
        if self.mode == 'adaptive':
            scope = feature, after[0], context
            self._updates[scope] = self._updates[scope].observe(decision is PortDecision.EQUAL, elapsed_ms)
        if decision is PortDecision.EQUAL:
            self._closed = False
            self._difference = None
        elif not self._closed:
            # Unknown cannot certify equality. Subsequent comparisons follow
            # the eligibility of the selected policy.
            self._close(before, after, same_parent and decision in _DEFINITE_DIFFERENT)

    def _close(self, before, after, same_parent):
        self._closed = True
        if self.mode in ('chain', 'adaptive'):
            self._difference = _hole_difference(before, after, same_parent)
