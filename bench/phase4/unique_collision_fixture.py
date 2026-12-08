"""Deterministic, analytically checkable interference workload without repeat configurations."""

from collections import Counter
from math import hypot, isqrt, prod
from pathlib import Path

from phase0.geometry import _bounds
from phase2.joints import Pose
from phase2.model import IDENTITY, Definition, Design, Occurrence
from phase2.storage import create, decode_body


PAIR_COUNT = 50_000
CLEARANCE = 4.0
_CLASSES = ('contact', 'overlap', 'clearance')
COUNTS = {kind: (PAIR_COUNT + len(_CLASSES) - 1 - index) // len(_CLASSES)
          for index, kind in enumerate(_CLASSES)}

_PITCH = 1_024
_STOCK = (
    ((96, 176, 154), (80, 136, 122)),
    ((118, 222, 174), (88, 136, 102)),
    ((144, 242, 194), (94, 160, 120)),
)


def _definitions():
    return tuple(Definition(f'stock:{stock}:{side}', 'block', (0., 0., 0., *size))
                 for stock, sizes in enumerate(_STOCK)
                 for side, size in zip(('a', 'b'), sizes, strict=True))


def _cases(count):
    if type(count) is not int or not 1 <= count <= PAIR_COUNT:
        raise ValueError(f'Pair count must be between 1 and {PAIR_COUNT:,}')
    for index in range(count):
        group, kind = divmod(index, len(_CLASSES))
        stock = group % len(_STOCK)
        first, second = _STOCK[stock]
        layer, column = divmod(group, 131)
        gap = (0, -(1 + group % 13), 1 + group % int(CLEARANCE))[kind]
        # All dimensions and offsets are integer millimetres. Positive unique
        # centre displacements avoid equivalent reflected placements of a box.
        delta = (first[0] + gap, (first[1] - second[1]) // 2 + column,
                 (first[2] - second[2]) // 2 + layer)
        pair = f'u{index:05d}:a', f'u{index:05d}:b'
        yield pair, stock, first, second, delta


def build(path, *, count=PAIR_COUNT):
    """Write portable exact B-reps and rigid placements to an assembly fixture."""
    columns = 1 + isqrt(count - 1)
    occurrences = []
    for index, (pair, stock, _, _, delta) in enumerate(_cases(count)):
        row, column = divmod(index, columns)
        origin = column * _PITCH, row * _PITCH, 0
        second = tuple(start + offset for start, offset in zip(origin, delta, strict=True))
        occurrences.extend((Occurrence(pair[0], f'stock:{stock}:a', 'grid', Pose(origin)),
                            Occurrence(pair[1], f'stock:{stock}:b', 'grid', Pose(second))))
    design = Design(f'{count:,} unieke botsingsconfiguraties', _definitions(), tuple(occurrences),
                    {'grid': Pose()}, ())
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return create(path, design)


def _box_result(first, second, delta):
    intervals = tuple(min(a, shift + b) - max(0, shift)
                      for a, b, shift in zip(first, second, delta, strict=True))
    if any(value < 0 for value in intervals):
        return 'clearance', hypot(*(min(0, value) for value in intervals)), 0.0
    volume = prod(intervals)
    return ('overlap', 0.0, float(volume)) if volume else ('contact', 0.0, 0.0)


def expected_pairs(*, count=PAIR_COUNT):
    """Find gap, contact, and volume from intersecting the designed exact intervals."""
    return {pair: _box_result(first, second, delta)
            for pair, _, first, second, delta in _cases(count)}


def verify_configurations(assembly, expected):
    """Verify native body identities and relative placements, independent of memo eligibility."""
    definitions = _definitions()
    if set(assembly.definitions) != {item.id for item in definitions} or len(assembly.occurrences) != 2 * len(expected):
        raise ValueError('Unique fixture has unexpected definitions or occurrence count')
    digests, sizes = {}, {}
    for definition in definitions:
        payload, digest = assembly._body_payload(definition.id)
        # This verifies the actual native bytes against their recorded digest,
        # without populating the assembly owner's exact-body cache.
        shape, _ = decode_body(payload, digest)
        if _bounds(shape) != definition.bounds:
            raise ValueError(f'Native box bounds changed for {definition.id}')
        digests[definition.id] = digest
        sizes[definition.id] = definition.bounds[3:]
    if len(set(digests.values())) != len(definitions):
        raise ValueError('Fixture stock definitions must have different native geometry')

    configurations = set()
    for pair, result in expected.items():
        a, b = (assembly.occurrences[identifier] for identifier in pair)
        if (a.pose.rotation != IDENTITY or b.pose.rotation != IDENTITY
                or not all(value == int(value) for value in (*a.pose.translation, *b.pose.translation))):
            raise ValueError(f'Expected integer translation with identity rotation for {pair}')
        delta = tuple(int(end) - int(start) for start, end in zip(a.pose.translation, b.pose.translation, strict=True))
        first_size, second_size = sizes[a.definition_id], sizes[b.definition_id]
        if _box_result(first_size, second_size, delta) != result:
            raise ValueError(f'Stored native bodies and positions disagree with the analytic oracle for {pair}')
        first_body, second_body = digests[a.definition_id], digests[b.definition_id]
        signature = min((first_body, second_body, delta), (second_body, first_body, tuple(-value for value in delta)))
        if signature in configurations:
            raise ValueError(f'Duplicate native relative collision configuration for {pair}')
        configurations.add(signature)
    counts = dict(Counter(result[0] for result in expected.values()))
    if len(expected) == PAIR_COUNT and counts != COUNTS:
        raise ValueError('Fixture classification distribution changed')
    return {'pairs': len(expected), 'unique_configurations': len(configurations), 'duplicate_configurations': 0,
            'occurrences': len(assembly.occurrences), 'native_definitions': len(definitions), 'counts': counts}
