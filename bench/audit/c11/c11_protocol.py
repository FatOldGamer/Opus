"""Pure C11 cell, wire, measurement and power helpers for a later Windows run."""

from random import Random
from statistics import median


ARM_NS = 500_000_000
LOAD_CALIBRATION_MS = 350
MAX_BLOCKS = 120
HALF_WIDTH = .05
DETECTABLE_EFFECT = .10
SEED = 1729
BOOTSTRAPS = 5000


def location(value):
    return (0, value) if isinstance(value, int) else tuple(value)


def command(rows, *, rotation=0, active_ms=0, target=0):
    positions = set()
    fields = [active_ms, rotation, len(rows)]
    for row in rows:
        role = row['role']
        group, cpu = location(row['cpu'])
        if (group, cpu) in positions:
            raise ValueError('Repeated C11 CPU in an arm')
        positions.add((group, cpu))
        rate = target if role in ('memory', 'compute') and not active_ms else 0
        fields.extend((role, group, cpu, rate))
    return ' '.join(map(str, fields))


def cells(layout):
    """Keep topology-selected placements immutable and describe paired comparisons."""
    available = layout['arms']
    solos = {location(rows[0]['cpu']): rows for label, rows in available.items() if label.startswith('solo-')}
    output = {}

    def arm(rows, allocator='ucrt'):
        return {'placement': rows, 'allocator': allocator}

    for name, rows in available.items():
        if name.startswith('solo-'):
            output[name] = {'arms': {'a': arm(rows), 'a_repeat': arm(rows)}, 'aa': [('a', 'a_repeat')]}
        if name.startswith('scale-') and len(rows) > 1:
            matching_solos = {f'solo_{g}_{cpu}': arm(solos[g, cpu]) for g, cpu in (location(row['cpu']) for row in rows)}
            output[name] = {'arms': {'a': arm(rows), 'a_repeat': arm(rows), **matching_solos}, 'aa': [('a', 'a_repeat')],
                            'scale_relative_to': {label: item['placement'][0]['cpu'] for label, item in matching_solos.items()}}

    def contrast(label, first, second):
        output[label] = {'arms': {'a': first, 'a_repeat': first, 'b': second, 'b_repeat': second},
                         'aa': [('a', 'a_repeat'), ('b', 'b_repeat')], 'ab': ('a', 'b')}

    for width in (2, 3, 4):
        same, other = (available.get(f'c10-{width}-{label}') for label in ('same', 'split'))
        if same and other:
            contrast(f'c10-placement-{width}', arm(same), arm(other))
    for role in ('compute', 'memory'):
        same, other = (available.get(f'mixed-2-2-{role}-{label}') for label in ('same', 'other'))
        if same and other:
            contrast(f'mixed-2-2-{role}', arm(same), arm(other))
    if available.get('mixed-4-3-compute') and available.get('mixed-4-3-memory'):
        contrast('mixed-4-3', arm(available['mixed-4-3-compute']), arm(available['mixed-4-3-memory']))
    for name in ('allocator-local-4', 'allocator-scale-7'):
        if name in available:
            contrast(name, arm(available[name]), arm(available[name], 'mimalloc'))
    return output


def balanced_orders(labels, seed=SEED):
    """Produce randomized cycles of a Williams Latin square, recording the tail."""
    names = tuple(labels)
    if not names or len(set(names)) != len(names):
        raise ValueError('Use distinct C11 arm names')
    rng = Random(seed)
    n = len(names)
    pattern = [0] + [((i + 1) // 2 if i % 2 else n - i // 2) for i in range(1, n)]
    while True:
        shuffled = rng.sample(names, n)
        orders = [tuple(shuffled[(i + shift) % n] for i in pattern) for shift in range(n)]
        if n % 2 and n > 1:
            orders += [tuple(reversed(row)) for row in orders[:]]
        rng.shuffle(orders)
        yield from orders


def lane_ms(arm, hz):
    return {(row['group'], row['cpu']): 1000 * (row['end_qpc'] - row['start_qpc']) / (hz * row['job_count'])
            for row in arm['lanes'] if row['role'] == 'occt'}


def matched_ratio(first, second, hz):
    a, b = lane_ms(first, hz), lane_ms(second, hz)
    cpus = a.keys() & b.keys()
    if not cpus:
        raise ValueError('C11 comparison has no physically matching OCCT lane')
    return median(b[cpu] / a[cpu] for cpu in cpus)


def paired_interval(ratios, minimum_clean=10, seed=SEED, bootstraps=BOOTSTRAPS):
    """Resample complete blocks, with one matched CPU aggregate per block."""
    if len(ratios) < minimum_clean:
        return {'n': len(ratios), 'median': median(ratios) if ratios else None, 'ci95': None, 'half_width': None}
    rng = Random(seed)
    distribution = sorted(median(rng.choices(ratios, k=len(ratios))) for _ in range(bootstraps))
    trim = bootstraps // 40
    lo, hi = distribution[trim], distribution[-trim-1]
    return {'n': len(ratios), 'median': median(ratios), 'ci95': [lo, hi], 'half_width': (hi - lo) / 2}


def power(blocks, aa, hz):
    clean = [block for block in blocks if block['neutral_clean'] and not block['technical_invalid']]
    controls = {f'{a}/{b}': paired_interval([matched_ratio(row['arms'][a], row['arms'][b], hz) for row in clean])
                for a, b in aa}
    precise = bool(controls) and all(control['half_width'] is not None and control['half_width'] <= HALF_WIDTH
                                     for control in controls.values())
    valid = not any(block['technical_invalid'] for block in blocks)
    return {'attempted_blocks': len(blocks), 'clean_blocks': len(clean), 'A/A': controls,
            'precise_enough': precise, 'technical_validity': valid,
            'stop': precise or len(blocks) >= MAX_BLOCKS,
            'classification': ('qualified' if valid else 'niet vast te stellen') if precise else
                              ('niet vast te stellen' if len(blocks) >= MAX_BLOCKS else 'measuring')}


def achieved_load(arm, role, hz):
    lanes = [row for row in arm['lanes'] if row['role'] == role]
    if not lanes:
        raise ValueError(f'C11 has no {role} load lanes in this arm')
    duration = (max(row['end_qpc'] for row in lanes) - min(row['start_qpc'] for row in lanes)) / hz
    units = 'useful_copy_bytes' if role == 'memory' else 'job_count'
    return sum(row[units] for row in lanes) / duration


def calibrated_target(all_receipts_by_placement, role, hz, *, fraction=.8):
    """Use equally paced arms against the weaker measured placement ceiling."""
    if not 0 < fraction <= 1:
        raise ValueError('Choose a positive, preregistered fraction of saturated throughput')
    maxima = {label: median(achieved_load(arm, role, hz) for arm in arms)
              for label, arms in all_receipts_by_placement.items()}
    widths = {sum(row['role'] == role for row in arm['lanes']) for arms in all_receipts_by_placement.values() for arm in arms}
    if len(widths) != 1 or min(maxima.values()) <= 0:
        raise ValueError('Use the same nonzero number of saturated load lanes in matched placements')
    target = int(fraction * min(maxima.values()) / widths.pop())
    if target <= 0:
        raise ValueError('C11 pacing cannot turn into an unbounded load silently')
    return {'units_per_lane_per_second': target, 'units': 'useful_bytes' if role == 'memory' else 'arithmetic_chunks',
            'fraction': fraction, 'saturated_median_per_placement': maxima}


def native_action(actor, rows, hz, *, rotation=0, active_ms=0, target=0):
    """Send the explicit role/CPU list to the existing C3-style child pipe."""
    from phase0.native_threads.publication_probe import _read, _send

    _send(actor, command(rows, rotation=rotation, active_ms=active_ms, target=target))
    result = _read(actor)
    observed = [(row['role'], (row['group'], row['cpu'])) for row in result['lanes']]
    expected = [(row['role'], location(row['cpu'])) for row in rows]
    if observed != expected or result['verified_exact_bodies'] != 8 * sum(role == 'occt' for role, _ in expected):
        raise RuntimeError('C11 lost explicit lane placement or exact geometry verification')
    for sample in (result, *result['lanes']):
        sample['start_ns'] = sample['start_qpc'] * 1_000_000_000 // hz
        sample['end_ns'] = sample['end_qpc'] * 1_000_000_000 // hz
    return result
