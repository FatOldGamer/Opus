"""Regression cases for host trace boundaries and actual contender work."""

from datetime import datetime, timedelta, timezone
import unittest

from .diagnose_drawing_workers import _qualify_load
from .drawing_host_slots import read_run, scheduled_window


class HostSlots(unittest.TestCase):
    def setUp(self):
        self.epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.trace = [{'type': 'metadata', 'interval_ms': 1000, 'qpc_frequency': 1000, 'max_seconds': 10}]
        for slot, delay in ((1, 0), (5, 200), (6, 0)):
            self.trace.append({'type': 'sample', 'scheduled_second': slot, 'qpc': slot * 1000 + delay,
                               'schedule_delay_ms': delay, 'utc': self.at(slot + delay / 1000).isoformat()})

    def at(self, seconds):
        return self.epoch + timedelta(seconds=seconds)

    def test_both_edges_in_gap_without_arrivals(self):
        row = scheduled_window(self.trace, self.at(2), self.at(4))
        self.assertEqual((row['expected'], row['received'], row['missing_slots']), (3, 0, [2, 3, 4]))

    def test_no_gaps_and_delayed_arrival_after_window(self):
        for start, finish, expected in ((4.8, 5, 1), (5.2, 5.3, 0), (5, 6, 2)):
            row = scheduled_window(self.trace, self.at(start), self.at(finish))
            self.assertEqual((row['received'], row['missing_slots']), (expected, []))

    def test_outside_evidence_fails(self):
        with self.assertRaises(ValueError):
            scheduled_window(self.trace, self.at(5), self.at(8))

    def test_sealed_original_traces(self):
        for run, counts in (('r19', (781, 1)), ('r24', (1048, 66))):
            row = read_run(run)
            self.assertEqual((row['inventor_window']['expected'], row['inventor_window']['missing']), counts)
            if run == 'r24':
                self.assertEqual(row['audit_subwindow']['missing_slots'], list(range(3114, 3131)))

    def test_sleeping_contender_and_work_outside_action_rejected(self):
        load = {'started_ns': 10_000_000, 'ended_ns': 122_000_000, 'cpu_ms': 90, 'iterations': 8192}
        self.assertEqual(_qualify_load(load, 20_000_000, 100), (100, 78))
        for failed in ({'iterations': 0}, {'cpu_ms': 10}, {'ended_ns': 90_000_000}):
            with self.assertRaises(ValueError):
                _qualify_load({**load, **failed}, 20_000_000, 100)


if __name__ == '__main__':
    unittest.main()
