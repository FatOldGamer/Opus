"""Independent, analytically specified minimal-set witnesses for the sketch solver."""

from collections import defaultdict
from dataclasses import replace
from math import hypot

from phase1.sketch import Circle, Constraint, Line, Point, Sketch, solve


def constraint(label, kind, references, value=None):
    return Constraint(kind, tuple(references), value, label)


def _branch_cases():
    for index in range(5):
        unit = 3 + index
        axis = 'x' if index % 2 == 0 else 'y'
        pos = f'position_{axis}'
        shift = f'distance_{axis}'
        # Both endpoints imply A=1. A alone insists that A=0. Eliminating A
        # from the two branches gives compatible endpoint requirements.
        relations = (constraint('A-anchor', pos, 'A', 0),
                     constraint('AB', shift, 'AB', unit), constraint('B-anchor', pos, 'B', unit + 1),
                     constraint('AC', shift, 'AC', 2 * unit), constraint('C-anchor', pos, 'C', 2 * unit + 1))
        points = tuple(Point(name, value, value) for name, value in zip('ABC', (0, unit, 2 * unit), strict=True))
        yield (f'two-alternatives-{axis}-{index}', Sketch(points, constraints=relations),
               (frozenset(('A-anchor', 'AB', 'B-anchor')), frozenset(('A-anchor', 'AC', 'C-anchor'))))


def _direct_cases():
    points = (Point('A', 0, 0), Point('B', 5, 0))
    line = Line('AB', 'A', 'B')
    circle = Circle('C1', 'A', 2)
    fixtures = (
        ('same-coordinate', constraint('left', 'position_x', 'A', 1), constraint('right', 'position_x', 'A', 2)),
        ('fixed-y', constraint('left', 'fix', 'A', (2, 1)), constraint('right', 'position_y', 'A', 2)),
        ('pair-offset', constraint('left', 'distance_x', 'AB', 3), constraint('right', 'distance_x', 'BA', -4)),
        ('coincident-offset', constraint('left', 'coincident', 'AB'), constraint('right', 'distance_y', 'AB', 2)),
        ('horizontal-offset', constraint('left', 'horizontal', ('AB',)), constraint('right', 'distance_y', 'AB', 6)),
    )
    for label, first, second in fixtures:
        yield label, Sketch(points, (line,), (circle,), (first, second)), (frozenset((first.id, second.id)),)


def _cyclic_cases():
    for size in range(3, 8):
        names = 'ABCDEFG'[:size]
        points = tuple(Point(name, index * 2, 0) for index, name in enumerate(names))
        # The path sums to 2*(size-1). The closing arc requires one unit less.
        # Deleting any arc opens the cycle and leaves a feasible graph.
        relations = [constraint(f'edge-{index}', 'distance_x', pair, 2)
                     for index, pair in enumerate(zip(names, names[1:]))]
        relations.append(constraint('closing-edge', 'distance_x', (names[-1], names[0]), 1 - 2 * (size - 1)))
        yield f'cycle-{size}', Sketch(points, constraints=tuple(relations)), (frozenset(row.id for row in relations),)


def _anchored_cases():
    for length in range(2, 7):
        names = 'ABCDEFG'[:length + 1]
        axis = 'x' if length % 2 else 'y'
        shift = f'distance_{axis}'
        pos = f'position_{axis}'
        points = tuple(Point(name, index, index) for index, name in enumerate(names))
        # The links give a unique displacement between anchored endpoints.
        core = [constraint('origin', pos, names[0], 0), constraint('destination', pos, names[-1], length + 1)]
        core += [constraint(f'chain-{index}', shift, pair, 1)
                 for index, pair in enumerate(zip(names, names[1:]))]
        # Satisfied rows share a coordinate with the actual conflict and
        # must not be implicated by a Jacobian or residual symptom alone.
        anchor, *extra = [points[0], *(Point(f'Q{i}', i, i) for i in range(1, 21))]
        unrelated = tuple(constraint(f'valid-{i}', shift, (anchor.id, point.id), i)
                          for i, point in enumerate(extra, 1))
        yield f'anchored-{axis}-{length}', Sketch((*points, *extra), constraints=(*core, *unrelated)), (
            frozenset(row.id for row in core),)


def fixtures():
    return [*_branch_cases(), *_direct_cases(), *_cyclic_cases(), *_anchored_cases()]


def conflict_metrics(engine=solve):
    records = []
    for name, sketch, expected in fixtures():
        outcome = engine(sketch)
        explicit = {frozenset(event.constraint_ids) for event in outcome.diagnostics if event.code == 'conflict'}
        # A fixture with several true minima accepts any of them. Report every
        # emitted set and score it against its nearest known acceptable set.
        scores = []
        for observed in sorted(explicit, key=lambda group: tuple(sorted(group))):
            reference = max(expected, key=lambda group: (len(group & observed) / len(group | observed), sorted(group)))
            overlap = len(reference & observed)
            scores.append({'labels': sorted(observed), 'expected_labels': sorted(reference),
                           'recall': overlap / len(reference), 'precision': overlap / len(observed),
                           'known_minimal': observed in expected})
        # Form a separate solution witness for each single deletion. This is
        # corroboration of the exact analytic fixtures, not the oracle itself.
        removals = []
        for exclusion_set in expected:
            for label in sorted(exclusion_set):
                kept = exclusion_set - {label}
                witness = engine(replace(sketch, constraints=tuple(row for row in sketch.constraints if row.id in kept)))
                removals.append({'minimum': sorted(exclusion_set), 'deleted': label, 'max_residual': witness.max_residual,
                                 'satisfied': witness.status in ('solved', 'overconstrained', 'underconstrained')})
        records.append({'fixture': name, 'expected_minimal_sets': [sorted(group) for group in expected], 'status': outcome.status,
                        'set_scores': scores, 'single_deletion_witnesses': removals,
                        'recall': max((row['recall'] for row in scores), default=0.0),
                        'precision': min((row['precision'] for row in scores), default=None),
                        'explicit_sets_valid': bool(scores) and all(row['known_minimal'] for row in scores)})
    return records
