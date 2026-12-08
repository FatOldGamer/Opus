"""Check physical core selection and group-aware CPU Set binding."""

import json
import os
from struct import pack
from subprocess import check_output
import sys
import unittest
from unittest.mock import Mock, patch

from . import cpu_topology as topology


def _cpu_set(identifier, group, logical, physical, *, efficiency=0, flags=0, extension=b''):
    payload = pack('<IH6B', identifier, group, logical, physical, 0, 0, efficiency, flags)
    return pack('<II', 32 + len(extension), 0) + payload + bytes(12) + extension


class VerifyCpuTopology(unittest.TestCase):
    def test_smt_alternatives_share_one_budget_identity(self):
        locations = {(0, 0): (0, 0), (0, 1): (0, 0), (1, 0): (1, 0)}
        with patch.object(topology.os, 'name', 'nt'), patch.object(topology, '_windows_core_locations', return_value=locations):
            first = topology.CpuTarget(0, 0, 40)
            sibling = topology.CpuTarget(0, 1, 41)
            other_group = topology.CpuTarget(1, 0, 42)
            self.assertEqual(topology.core_identity(first), topology.core_identity(sibling))
            self.assertNotEqual(topology.core_identity(first), topology.core_identity(other_group))
            self.assertEqual(topology.host_core_capacity(), 2)

    def test_one_thousand_physical_cores_across_groups_with_smt(self):
        # A group contains at most 64 logical processors. Default assumptions
        # of 1 group and 8 cores would discard most of this fixture.
        records = []
        for physical in range(1000):
            group, group_core = divmod(physical, 32)
            for sibling in (0, 1):
                logical = group_core * 2 + sibling
                records.append(_cpu_set(4000 + physical * 2 + sibling, group, logical, group_core))
        targets = topology._physical_targets(topology._records(b''.join(reversed(records))))
        self.assertEqual(len(targets), 1000)
        self.assertEqual(len({topology.cpu_location(target) for target in targets}), 1000)
        self.assertEqual(len({target.group for target in targets}), 32)
        self.assertTrue(all(target.logical_index % 2 == 0 for target in targets))
        self.assertEqual(targets[32], topology.CpuTarget(1, 0, 4064))
        self.assertEqual(targets[-1], topology.CpuTarget(31, 14, 5998))

    def test_availability_allocations_and_efficiency_order(self):
        raw = b''.join((
            _cpu_set(11, 0, 0, 0, flags=topology._PARKED),
            _cpu_set(12, 0, 1, 0),
            _cpu_set(13, 0, 2, 1, flags=topology._ALLOCATED),
            _cpu_set(14, 0, 3, 1, flags=topology._ALLOCATED | topology._ALLOCATED_TO_PROCESS),
            _cpu_set(15, 0, 4, 2),
            pack('<II', 12, 900) + bytes(4),
            _cpu_set(41, 1, 0, 0, efficiency=2, extension=bytes(8)),
            _cpu_set(42, 1, 1, 0, efficiency=2),
            _cpu_set(43, 1, 2, 1, efficiency=1),
            _cpu_set(44, 1, 3, 1, efficiency=1, flags=topology._PARKED),
            _cpu_set(70, 2, 0, 0),
        ))
        records = tuple(topology._records(raw))
        available = topology._selectable(records, {0, 1}, {0: 0b1111}, {11, 12, 13, 14, 15, 41, 44, 70})
        self.assertEqual(topology._physical_targets(available), (
            topology.CpuTarget(1, 0, 41), topology.CpuTarget(1, 3, 44),
            topology.CpuTarget(0, 1, 12), topology.CpuTarget(0, 3, 14),
        ))

    def test_rejects_truncated_or_zero_length_records(self):
        for raw in (pack('<II', 0, 0), _cpu_set(7, 0, 0, 0)[:-1], bytes(7), pack('<II', 12, 0) + bytes(4)):
            with self.subTest(raw=raw), self.assertRaises(RuntimeError):
                tuple(topology._records(raw))

    def test_multigroup_affinity_sends_ids_and_checks_readback(self):
        raw = _cpu_set(201, 0, 0, 0) + _cpu_set(507, 3, 0, 0)
        records = tuple(topology._records(raw))
        requested = (records[0].target, records[1].target)
        installed = set()
        api = Mock()
        api.GetActiveProcessorGroupCount.return_value = 4

        def assign(_process, values, count):
            installed.update(values[:count])
            return True

        api.SetProcessDefaultCpuSets.side_effect = assign
        with (patch.object(topology.os, 'name', 'nt'), patch.object(topology, '_windows', return_value=api),
              patch.object(topology, '_available_records', return_value=records),
              patch.object(topology, '_default_ids', side_effect=lambda *_: frozenset(installed))):
            self.assertEqual(topology.set_affinity(requested), 'group-cpu-sets')
            self.assertEqual(installed, {201, 507})
            api.SetProcessAffinityMask.assert_not_called()
            with self.assertRaises(ValueError):
                topology.set_affinity((0, requested[0]))
            with self.assertRaises(ValueError):
                topology.set_affinity((topology.CpuTarget(3, 0, 508),))

    @unittest.skipUnless(os.name == 'nt', 'Requires host Win32 CPU APIs')
    def test_host_affinity_is_applied_in_an_isolated_process(self):
        cpus = topology.physical_cpus()
        self.assertGreaterEqual(len(cpus), 1)
        self.assertEqual(len(topology.physical_cpus(maximum=1)), 1)
        output = check_output([sys.executable, '-m', 'phase1.verify_cpu_topology', '--host-worker'], text=True)
        worker = json.loads(output)
        self.assertIn(worker['mode'], ('process-mask', 'group-cpu-sets'))
        self.assertEqual(worker['assigned'], worker['observed'])


def _host_worker():
    cpus = topology.physical_cpus()
    if not cpus:
        raise RuntimeError('Host reports no selectable CPU')
    first = cpus[0]
    other = next((target for target in cpus if target.group != first.group), None)
    assigned = cpus[:2] if other is None else (first, other)
    mode = topology.set_affinity(assigned)
    print(json.dumps({'mode': mode, 'assigned': assigned, 'observed': topology.physical_cpus()}))


if __name__ == '__main__':
    if sys.argv[1:] == ['--host-worker']:
        _host_worker()
    else:
        unittest.main()
