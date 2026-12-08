"""Observe one benchmark process tree and its shared admission ledger."""

import json
from pathlib import Path
import sqlite3
from time import perf_counter_ns

from .release_collision_bench import MEMORY_INTERVAL_NS, _TreeMemory


class MixedObservation:
    """Sample simultaneous private commit and read admission counts without changing the ledger."""

    def __init__(self, root_pid, budget, *, sample_interval_ns=MEMORY_INTERVAL_NS):
        self._budget_uri = Path(getattr(budget, 'path', budget)).resolve().as_uri() + '?mode=ro'
        self._interval_ns = sample_interval_ns
        self._memory = _TreeMemory(root_pid)
        self._ledger = None
        self._closed = False
        self._valid = 0
        self._unavailable = 0
        self._overlapping = 0
        self._over_capacity = 0
        self._capacity = None
        self._last = None
        self.timeline = []
        self._peak = dict.fromkeys(('running', 'waiting', 'waiting_interactive',
                                   'cpu_slots_used', 'memory_bytes_reserved'), 0)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def sample(self):
        memory = self._memory.sample()
        try:
            if self._ledger is None:
                self._ledger = sqlite3.connect(self._budget_uri, uri=True, timeout=0, isolation_level=None)
            rows = list(self._ledger.execute('SELECT granted, priority, cpu_slots, memory_bytes, cores, pid FROM jobs'))
            if self._capacity is None:
                capacity = self._ledger.execute('SELECT cpu_capacity, memory_capacity FROM settings').fetchone()
                if capacity is not None:
                    self._capacity = {'cpu_slots': capacity[0], 'scratch_bytes': capacity[1]}
        except sqlite3.OperationalError:
            # The owner may still be creating the ledger, or an admission write may be in progress.
            self._unavailable += 1
            if memory:
                self.timeline.append({'at_ns': memory['at_ns'], 'private_bytes': memory['private_bytes']})
            return

        counts = dict.fromkeys(self._peak, 0)
        active_cores = set()
        active_pids = set()
        overlap = False
        for granted, priority, cpu_slots, memory_bytes, packed, pid in rows:
            if not granted:
                counts['waiting'] += 1
                counts['waiting_interactive'] += (priority == 0)
                continue
            counts['running'] += 1
            counts['cpu_slots_used'] += cpu_slots
            counts['memory_bytes_reserved'] += memory_bytes
            active_pids.add(pid)
            keys = set(json.loads(packed))
            overlap |= not active_cores.isdisjoint(keys)
            active_cores.update(keys)

        self._overlapping += overlap
        if self._capacity is not None:
            self._over_capacity += (counts['cpu_slots_used'] > self._capacity['cpu_slots'] or
                                    counts['memory_bytes_reserved'] > self._capacity['scratch_bytes'])
        for name, value in counts.items():
            self._peak[name] = max(self._peak[name], value)
        self._valid += 1
        self._last = {**counts, 'at_ns': perf_counter_ns()}
        self.timeline.append({**self._last, 'active_pids': sorted(active_pids),
                              'private_bytes': memory['private_bytes'] if memory else None})

    def report(self):
        interval_ms = self._interval_ns / 1e6
        return {
            'memory': {**self._memory.report(), 'sample_interval_ms': interval_ms},
            'budget': {
                'scope': 'sampled read-only reservation ledger, excluding work still in the local planner queues',
                'sample_interval_ms': interval_ms,
                'valid_samples': self._valid,
                'unavailable_samples': self._unavailable,
                'capacity': self._capacity,
                'peak': dict(self._peak),
                'last': self._last,
                'explicit_core_overlap_samples': self._overlapping,
                'over_capacity_samples': self._over_capacity,
            },
        }

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._ledger is not None:
            self._ledger.close()
            self._ledger = None
        self._memory.close()
