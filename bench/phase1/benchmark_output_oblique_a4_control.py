"""Run the A6 observer control using the original A4 edit and CPU mask."""

from argparse import ArgumentParser
import json
from pathlib import Path
from unittest.mock import patch

from phase0.model import kernel_identity
from phase0.verify import machine_info

from . import benchmark_output_ports_a4 as a4, benchmark_output_ports_a6 as a6
from . import features, references
from .benchmark_output_ports import _body_digest
from .cpu_topology import physical_cpus
from .planner_worker import _configure
from .verify import require


def run(blocks):
    require(not references.uses_native_history(), 'A4 used the Python history route')
    cpus = physical_cpus(4)
    require(len(cpus) == 4, 'The four A4 physical cores are unavailable')

    def prepare(spec):
        measured = a4._fixtures(spec.holes)['oblique_planar_cut']
        return a6.Prepared(spec, measured.prior, measured.expected, measured.prior_witness,
                           measured.expected_witness, 'chamfer', ())

    def register_a4_cores(_threads, _cpu):
        return _configure(4, cpus)

    with (patch.object(a6, '_prepare', prepare), patch.object(a6, '_configure', register_a4_cores),
          features.planned_hole_batches(4)):
        result = a6._oblique(blocks, 150, cpus[0])
    root = Path(__file__).parent
    names = ('benchmark_output_oblique_a4_control.py', 'benchmark_output_ports_a6.py', 'benchmark_output_ports_a4.py',
             'model.py', 'query.py', 'features.py', 'references.py')
    return {'host': machine_info(), 'kernel': kernel_identity(),
            'sources_sha256': {name: _body_digest(root / name) for name in names},
            'protocol': {'blocks': blocks, 'fixture': 'actual A4 oblique_planar_cut, no downstream suffix',
                         'affinity': 'four physical cores', 'setup_native_threads': 4,
                         'history_backend': 'bounded Python on current sources'}, 'oblique_observer_control': result}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--blocks', type=int, default=12)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.blocks < 1:
        parser.error('Blocks must be positive')
    report = run(args.blocks)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
