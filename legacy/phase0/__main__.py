"""Run a single edit and compare both evaluation paths."""

import argparse
import json
from time import perf_counter_ns

from .model import Params, Workspace, kernel_identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--width', type=float, default=44.0, help='Plate width in mm')
    parser.add_argument('--hole-x', type=float, default=10.0, help='Hole centre x in mm')
    parser.add_argument('--radius', type=float, default=2.0, help='Fillet radius in mm')
    parser.add_argument('--split', action='store_true', help='Split at half the plate width')
    args = parser.parse_args()
    params = Params(width=args.width, hole_x=args.hole_x, radius=args.radius, split=args.split)

    comparison = {}
    for name, full in (('incremental', False), ('full', True)):
        workspace = Workspace()
        start = perf_counter_ns()
        outcome = workspace.apply(params, full=full)
        elapsed_ms = (perf_counter_ns() - start) / 1_000_000
        candidate = outcome.candidate
        comparison[name] = {
            'status': outcome.status,
            'published_revision': outcome.snapshot.revision,
            'recomputed': candidate.recomputed if candidate else (),
            'geometry': candidate.measure if candidate else None,
            'ancestry': candidate.ancestry if candidate else None,
            'elapsed_ms': elapsed_ms,
            'detail': outcome.detail,
        }

    incremental, full = comparison['incremental'], comparison['full']
    matches = all(incremental[key] == full[key] for key in ('status', 'geometry', 'ancestry'))
    print(json.dumps({'kernel': kernel_identity(), 'matches': matches, **comparison}, indent=2))
    return 0 if matches and incremental['status'] in ('committed', 'ambiguous') else 1


if __name__ == '__main__':
    raise SystemExit(main())
