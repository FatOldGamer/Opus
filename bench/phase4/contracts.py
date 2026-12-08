"""Common millimetre fixture manifests and engine-independent benchmark gates."""

from argparse import ArgumentParser
from collections import defaultdict
from collections.abc import Mapping
from hashlib import sha256
import json
from math import ceil, floor, hypot, isclose, isfinite, pi, sqrt
from pathlib import Path


PLATE = 'plate-150-early-width'
ASSEMBLY = 'assembly-50k-first-exact-edit'
DRAWING = 'drawing-120-exact-batch'
SMALL_PLATE = 'plate-30-early-width'
SIMPLE = 'plate-1-early-width'
TASKS = (PLATE, ASSEMBLY, DRAWING, SMALL_PLATE, SIMPLE)
PRIMARY_TASKS = (PLATE, ASSEMBLY, DRAWING)
MINIMUM_PAIRED_BLOCKS = 60
VERSION = 'opus.phase4.contracts.v1'

_LENGTH_TOLERANCE = 1e-6
_VOLUME_TOLERANCE = 1e-5
_PROJECTION_TOLERANCE = 0.05
_LAYERS = ('visible', 'hidden', 'section')
_ABSENT = object()
_PLATE_FEATURE_COUNTS = {PLATE: 150, SMALL_PLATE: 30, SIMPLE: 1}
_ROLES = (
    ('base', 'base', (0, 0, 0)), ('rail-1', 'rail', (20, 20, 12)), ('rail-2', 'rail', (20, 90, 12)),
    ('sled', 'sled', (40, 20, 22)), ('spacer-1', 'spacer', (8, 40, 12)), ('spacer-2', 'spacer', (184, 72, 12)),
    ('bolt-1', 'bolt', (8, 8, 12)), ('bolt-2', 'bolt', (192, 8, 12)),
    ('bolt-3', 'bolt', (8, 112, 12)), ('bolt-4', 'bolt', (192, 112, 12)),
)
_DEFINITIONS = (
    ('base', 'block', (0, 0, 0, 200, 120, 12)), ('rail', 'block', (0, 0, 0, 160, 10, 10)),
    ('sled', 'block', (0, 0, 0, 40, 80, 10)), ('spacer', 'block', (0, 0, 0, 8, 8, 8)),
    ('bolt', 'cylinder', (-2.5, -2.5, 0, 2.5, 2.5, 6)),
)
_VIEW_KINDS = (
    ('front', (0, 1, 0), (0, 0, 1), None),
    ('top', (0, 0, -1), (0, 1, 0), None),
    ('section-y', (0, 1, 0), (0, 0, 1), {'point': (0, 60, 0), 'normal': (0, 1, 0)}),
    ('right', (1, 0, 0), (0, 0, 1), None),
    ('rear', (0, -1, 0), (0, 0, 1), None),
    ('section-x', (1, 0, 0), (0, 0, 1), {'point': (100, 0, 0), 'normal': (1, 0, 0)}),
)
_VIEW_ENVELOPES = {
    'front': ('visible', (-100, -16, 100, 16)),
    'top': ('visible', (-100, -60, 100, 60)),
    'section-y': ('section', (-100, -16, 100, 16)),
    'right': ('visible', (-60, -16, 60, 16)),
    'rear': ('visible', (-100, -16, 100, 16)),
    'section-x': ('section', (-60, -16, 60, 6)),
}


def _plate_holes(width, count):
    columns = (count + 2) // 3
    return tuple(((index // 3 + 0.5) * width / columns, (index % 3 + 1) * 20, 1.5, 0, 12)
                 for index in range(count))


def _plate_volume(width, count):
    return 12 * (width * 80 - count * pi * 1.5**2)


def _assembly_fixture():
    return {
        'leaf_occurrences': 50_000,
        'unique_definitions': 5_000,
        'modules': 5_000,
        'grid_columns': ceil(sqrt(5_000)),
        'grid_pitch_mm': 500,
        'definition_shapes': [dict(type=kind, shape=shape, bounds_mm=bounds, unique_variants=1_000)
                              for kind, shape, bounds in _DEFINITIONS],
        'definition_variant_bore': 'radius_mm = 0.4 + 0.5*(5*variant_index + sequence_index)/5000',
        'definition_sequence': [name for name, _, _ in _DEFINITIONS],
        'definition_selection': 'cycle 1000 variants separately for each role type, consuming every occurrence in module order',
        'roles': [dict(name=role, definition_type=kind, offset_mm=point) for role, kind, point in _ROLES],
        'target_joint': {'kind': 'slider', 'occurrence': 'm00000:sled', 'axis': (1, 0, 0), 'limits_mm': (0, 100)},
    }


def _drawing_views():
    views = {}
    for index in range(1, 21):
        module = f'm{(index - 1) * 250:05d}'
        scope = tuple(sorted(f'{module}:{role}' for role, _, _ in _ROLES))
        for name, direction, up, section in _VIEW_KINDS:
            layer, envelope = _VIEW_ENVELOPES[name]
            views[f's{index:02d}-{name}'] = {
                'module': module, 'scope': scope, 'direction': direction, 'up': up, 'section': section, 'scale': 0.5,
                'witness_layer': layer, 'projected_envelope_mm': envelope,
            }
    return views


def manifest(task):
    """Return reproducible input, action, endpoint and independent witnesses."""

    if task not in TASKS:
        raise ValueError(f'Unknown benchmark task {task!r}')
    result = {
        'version': VERSION, 'id': task, 'primary': task in PRIMARY_TASKS, 'units': 'mm',
        'minimum_noninteractive_paired_blocks': MINIMUM_PAIRED_BLOCKS,
        'length_tolerance_mm': _LENGTH_TOLERANCE, 'volume_tolerance_mm3': _VOLUME_TOLERANCE,
    }
    if task in _PLATE_FEATURE_COUNTS:
        count = _PLATE_FEATURE_COUNTS[task]
        return dict(result, fixture={'width_mm': 1200, 'depth_mm': 80, 'height_mm': 12,
                                     'cut_features': count, 'holes_mm': _plate_holes(1200, count)},
                    action={'name': 'change-driven-width', 'from_mm': 1200, 'to_mm': 1201,
                            'all_hole_x_positions_depend_on_width': True},
                    endpoint='From committed dimensional action to the validated exact regenerated body on an open native baseline.',
                    expected={'before_volume_mm3': _plate_volume(1200, count), 'volume_mm3': _plate_volume(1201, count),
                              'volume_delta_mm3': 960, 'bounds_mm': (0, 0, 0, 1201, 80, 12),
                              'holes_mm': _plate_holes(1201, count)})
    if task == ASSEMBLY:
        return dict(result, fixture=_assembly_fixture(),
                    action={'name': 'first-exact-local-slider-edit', 'from_mm': 5, 'to_mm': 7,
                            'initial_target_exact_state': 'deferred'},
                    endpoint='From the local joint edit on a loaded lightweight manifest to its committed exact placement, including target-body access.',
                    expected={'before_translation_mm': (45, 20, 22), 'translation_mm': (47, 20, 22),
                              'world_bounds_mm': (47, 20, 22, 87, 100, 32),
                              'volume_mm3': 40 * 80 * 10 - 10 * pi * 0.4002**2,
                              'changed_occurrences': ('m00000:sled',)})
    return dict(result, fixture=dict(_assembly_fixture(), sheets=20, sheet_size_mm=(420, 297), views=_drawing_views(),
                                     projection='orthographic direction towards part; up is world-space',
                                     view_coordinate_frame='on each drawing view, undo sheet offset and scale; origin is module-local (100,60,16)',
                                     section_coordinate_frame='cut point and normal stated in module-local XYZ',
                                     section_layers=_LAYERS, tangent_edges=False, hidden_lines=True,
                                     projected_comparison_tolerance_mm=_PROJECTION_TOLERANCE),
                action={'name': 'update-120-exact-views-after-shared-bolt-bore-edit', 'definition': 'bolt:0000',
                        'from_radius_mm': 0.4004, 'to_radius_mm': 0.4804},
                endpoint='From drawing update against the edited native source to all 120 exact views and their annotation/BOM data export-ready.',
                expected={'before_bolt_volume_mm3': 6 * pi * (2.5**2 - 0.4004**2),
                          'bolt_volume_mm3': 6 * pi * (2.5**2 - 0.4804**2), 'bom_unchanged': True,
                          'dimensions_mm': {f's{index:02d}-sled-x': 45 for index in range(1, 21)}})


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def contract_sha256(task):
    return sha256(canonical_json(manifest(task)).encode('utf-8')).hexdigest()


def _number(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _close(value, expected, tolerance):
    return _number(value) and isclose(value, expected, abs_tol=tolerance, rel_tol=0)


def _vector(value, expected, tolerance=_LENGTH_TOLERANCE):
    return (isinstance(value, (list, tuple)) and len(value) == len(expected)
            and all(_close(actual, required, tolerance) for actual, required in zip(value, expected)))


def _path(value, path):
    for key in path.split('.'):
        if not isinstance(value, Mapping) or key not in value:
            return _ABSENT
        value = value[key]
    return value


class _Assessment:
    def __init__(self, evidence):
        self.evidence = evidence
        self.missing = []
        self.mismatches = []
        self.checks = 0

    def check(self, path, expected, predicate=None):
        observed = _path(self.evidence, path)
        if observed is _ABSENT:
            self.missing.append(path)
            return
        self.checks += 1
        valid = predicate(observed) if predicate is not None else observed == expected
        if not valid:
            self.mismatches.append({'field': path, 'expected': expected, 'observed': observed})

    def numeric(self, path, expected, tolerance=_LENGTH_TOLERANCE):
        self.check(path, expected, lambda actual: _close(actual, expected, tolerance))

    def vector(self, path, expected):
        self.check(path, expected, lambda actual: _vector(actual, expected))

    def integer(self, path, expected):
        self.check(path, expected, lambda actual: type(actual) is int and actual == expected)

    def exact_flag(self, path):
        self.check(path, True, lambda actual: actual is True)

    def report(self):
        return {'equivalent': not self.missing and not self.mismatches, 'missing': self.missing,
                'mismatches': self.mismatches, 'checks': self.checks}


def _verify_plate(assessment, specification):
    count = specification['fixture']['cut_features']
    expected = specification['expected']
    assessment.exact_flag('native_parametric')
    assessment.numeric('before.length_mm', 1200)
    assessment.numeric('after.length_mm', 1201)
    assessment.integer('before.cut_features', count)
    assessment.integer('after.cut_features', count)
    assessment.numeric('before.volume_mm3', expected['before_volume_mm3'], _VOLUME_TOLERANCE)
    assessment.numeric('after.volume_mm3', expected['volume_mm3'], _VOLUME_TOLERANCE)
    assessment.vector('after.bounds_mm', expected['bounds_mm'])
    holes = expected['holes_mm']

    def match_centers(values):
        if not isinstance(values, (tuple, list)) or len(values) != count:
            return False
        if not all(isinstance(row, (tuple, list)) and len(row) == 5 and all(map(_number, row)) for row in values):
            return False
        column_spacing = 1201 / ((count + 2) // 3)
        ordered = sorted(values, key=lambda row: (round(row[0] / column_spacing - 0.5), round(row[1] / 20)))
        return all(_vector(actual, required) for actual, required in zip(ordered, holes))

    assessment.check('after.holes_mm', f'{count} analytic through cylinders [x,y,r,zmin,zmax]', match_centers)


def _verify_assembly(assessment, specification):
    expected = specification['expected']
    assessment.exact_flag('native_joint')
    assessment.integer('occurrences', 50_000)
    assessment.integer('unique_definitions', 5_000)
    assessment.integer('modules', 5_000)
    assessment.check('before.target_exact_state', 'deferred')
    assessment.numeric('before.offset_mm', 5)
    assessment.vector('before.translation_mm', expected['before_translation_mm'])
    assessment.numeric('after.offset_mm', 7)
    assessment.vector('after.translation_mm', expected['translation_mm'])
    assessment.vector('after.world_bounds_mm', expected['world_bounds_mm'])
    assessment.numeric('after.volume_mm3', expected['volume_mm3'], _VOLUME_TOLERANCE)
    target = expected['changed_occurrences']
    assessment.check('after.changed_occurrences', target, lambda actual: isinstance(actual, (list, tuple)) and tuple(actual) == target)


def _section_matches(actual, expected):
    if expected is None:
        return actual is None
    if not isinstance(actual, Mapping) or not _vector(actual.get('normal'), expected['normal']):
        return False
    point = actual.get('point')
    normal = expected['normal']
    return (isinstance(point, (tuple, list)) and len(point) == 3 and all(map(_number, point))
            and abs(sum((a - b) * n for a, b, n in zip(point, expected['point'], normal))) <= _LENGTH_TOLERANCE)


def _polylines(record):
    return record.get('polylines') if isinstance(record, Mapping) else None


def _segments(polylines):
    if not isinstance(polylines, (list, tuple)):
        raise ValueError('Each projection layer requires a list of polylines')
    segments = []
    for line in polylines:
        if (not isinstance(line, (list, tuple)) or len(line) < 2
                or not all(isinstance(point, (list, tuple)) and len(point) == 2
                           and all(_number(value) and abs(value) <= 250 for value in point) for point in line)):
            raise ValueError('Each polyline requires at least two finite model-mm XY vertices')
        for first, second in zip(line, line[1:]):
            if hypot(second[0] - first[0], second[1] - first[1]) > 1e-12:
                segments.append(tuple(sorted((tuple(first), tuple(second)))))
    return segments


def _quality_geometry(record, section):
    geometry = _polylines(record)
    if not isinstance(geometry, Mapping) or set(geometry) != set(_LAYERS):
        return None
    try:
        segments = {layer: _segments(geometry[layer]) for layer in _LAYERS}
        return segments if segments['visible'] and bool(segments['section']) == (section is not None) else None
    except ValueError:
        return None


def _envelope(segments):
    xs, ys = zip(*(point for segment in segments for point in segment))
    return min(xs), min(ys), max(xs), max(ys)


def _verify_drawing(assessment, specification):
    expected = specification['expected']
    views = specification['fixture']['views']
    assessment.exact_flag('native_associative')
    assessment.integer('occurrences', 50_000)
    assessment.integer('unique_definitions', 5_000)
    assessment.numeric('before.bore_radius_mm', 0.4004)
    assessment.numeric('after.bore_radius_mm', 0.4804)
    assessment.numeric('before.bolt_volume_mm3', expected['before_bolt_volume_mm3'], _VOLUME_TOLERANCE)
    assessment.numeric('after.bolt_volume_mm3', expected['bolt_volume_mm3'], _VOLUME_TOLERANCE)
    assessment.exact_flag('bom_unchanged')
    assessment.check('changed_views', 'one or more valid view IDs', lambda actual: isinstance(actual, (tuple, list))
                     and bool(actual) and all(isinstance(key, str) and key in views for key in actual))

    dimensions = expected['dimensions_mm']
    assessment.check('dimensions_mm', dimensions, lambda actual: isinstance(actual, Mapping) and set(actual) == set(dimensions)
                     and all(_close(actual[key], value, _LENGTH_TOLERANCE) for key, value in dimensions.items()))
    observed_views = _path(assessment.evidence, 'views')
    if observed_views is _ABSENT:
        assessment.missing.append('views')
    else:
        assessment.checks += 1
        observed_ids = tuple(observed_views) if isinstance(observed_views, Mapping) else ()
        if set(observed_ids) != set(views):
            assessment.mismatches.append({'field': 'views', 'expected': tuple(views), 'observed': observed_ids})
    for key, required in views.items():
        prefix = f'views.{key}'
        if _path(assessment.evidence, prefix) is _ABSENT:
            continue
        assessment.check(f'{prefix}.status', 'exact')
        assessment.vector(f'{prefix}.direction', required['direction'])
        assessment.vector(f'{prefix}.up', required['up'])
        assessment.numeric(f'{prefix}.scale', required['scale'])
        assessment.check(f'{prefix}.scope', required['scope'], lambda actual: isinstance(actual, (tuple, list))
                         and all(isinstance(item, str) for item in actual) and tuple(sorted(actual)) == required['scope'])
        assessment.check(f'{prefix}.section', required['section'], lambda actual: _section_matches(actual, required['section']))
        geometry = _path(assessment.evidence, f'{prefix}.polylines')
        if geometry is _ABSENT:
            assessment.missing.append(f'{prefix}.polylines')
        else:
            assessment.checks += 1
            geometry = _quality_geometry(_path(assessment.evidence, prefix), required['section'])
            if geometry is None:
                assessment.mismatches.append({'field': f'{prefix}.polylines',
                                              'expected': 'finite visible, hidden and section vector layers'})
                continue
            bounds = _envelope(geometry[required['witness_layer']])
            assessment.checks += 1
            if not _vector(bounds, required['projected_envelope_mm'], _PROJECTION_TOLERANCE):
                assessment.mismatches.append({'field': f'{prefix}.projected_envelope_mm',
                                              'expected': required['projected_envelope_mm'], 'observed': bounds})


def validate(task, evidence):
    """Return semantic fixture equivalence; missing evidence cannot pass a timing gate."""

    specification = manifest(task)
    assessment = _Assessment(evidence)
    verify = _verify_assembly if task == ASSEMBLY else _verify_drawing if task == DRAWING else _verify_plate
    verify(assessment, specification)
    return {'task': task, 'contract_sha256': contract_sha256(task), **assessment.report()}


def _interpolate(first, second, fraction):
    return tuple(a + (b - a) * fraction for a, b in zip(first, second))


def _projection_cells(segment, padding):
    cell = 2.0
    first, second = segment
    chunks = max(1, ceil(hypot(first[0] - second[0], first[1] - second[1]) / cell))
    occupied = set()
    a = first
    for index in range(1, chunks + 1):
        b = second if index == chunks else _interpolate(first, second, index / chunks)
        x0, x1 = floor((min(a[0], b[0]) - padding) / cell), floor((max(a[0], b[0]) + padding) / cell)
        y0, y1 = floor((min(a[1], b[1]) - padding) / cell), floor((max(a[1], b[1]) + padding) / cell)
        occupied.update((x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1))
        a = b
    return occupied


def _capsule_interval(start, dx, dy, length, target, tolerance):
    """Fractions of the source within tolerance of a finite target segment."""
    a, b = target
    tx, ty = b[0] - a[0], b[1] - a[1]
    target_length = hypot(tx, ty)
    tx, ty = tx / target_length, ty / target_length
    ax, ay = start[0] - a[0], start[1] - a[1]
    # Clip against the rectangle in the target's tangent/normal frame.
    interval = None
    low, high = 0., 1.
    for base, step, minimum, maximum in (
        (ax * tx + ay * ty, dx * tx + dy * ty, 0., target_length),
        (ay * tx - ax * ty, dy * tx - dx * ty, -tolerance, tolerance),
    ):
        if step:
            left, right = sorted(((minimum - base) / step, (maximum - base) / step))
            low, high = max(low, left), min(high, right)
        elif not minimum <= base <= maximum:
            break
    else:
        if low <= high:
            interval = (low, high)
    # The entire capsule is convex. The outermost intersections of rectangle
    # and end disks bound one closed interval, including a tangential contact.
    for x, y in (a, b):
        px, py = x - start[0], y - start[1]
        distance = abs(dx * py - dy * px) / length
        if distance <= tolerance:
            center = (dx * px + dy * py) / length
            half_width = sqrt((tolerance - distance) * (tolerance + distance))
            left, right = max(0., (center - half_width) / length), min(1., (center + half_width) / length)
            if left <= right:
                interval = (left, right) if interval is None else (min(left, interval[0]), max(right, interval[1]))
    return interval


def _covered(source, target, tolerance):
    exact = set(target)
    remaining = [segment for segment in source if segment not in exact]
    if not remaining:
        return True
    buckets = defaultdict(list)
    for segment in exact:
        for address in _projection_cells(segment, tolerance):
            buckets[address].append(segment)
    for segment in remaining:
        first, second = segment
        dx, dy = second[0] - first[0], second[1] - first[1]
        length = hypot(dx, dy)
        candidates = {candidate for address in _projection_cells(segment, 0.) for candidate in buckets.get(address, ())}
        intervals = [_capsule_interval(first, dx, dy, length, candidate, tolerance) for candidate in candidates]
        end = 0.
        for left, right in sorted(interval for interval in intervals if interval is not None):
            if left > end:
                return False
            end = max(end, right)
            if end == 1.:
                break
        if end < 1.:
            return False
    return True


def compare_view_layers(opus_views, inventor_views, view_ids):
    """Check specified views for mutual curve coverage within each line layer."""

    if not isinstance(opus_views, Mapping) or not isinstance(inventor_views, Mapping):
        return {'equivalent': False, 'checked_layers': 0, 'tolerance_model_mm': _PROJECTION_TOLERANCE,
                'differences': [{'reason': 'both engines require normalized view mappings'}]}
    view_ids = tuple(view_ids)
    checked, differences = 0, []
    for view in view_ids:
        left = _polylines(opus_views.get(view))
        right = _polylines(inventor_views.get(view))
        if not isinstance(left, Mapping) or not isinstance(right, Mapping):
            differences.append({'view': view, 'reason': 'missing engine projection'})
            continue
        for layer in _LAYERS:
            try:
                a, b = _segments(left.get(layer)), _segments(right.get(layer))
            except ValueError:
                differences.append({'view': view, 'layer': layer, 'reason': 'missing or invalid vector layer'})
                continue
            checked += 1
            if not (_covered(a, b, _PROJECTION_TOLERANCE) and _covered(b, a, _PROJECTION_TOLERANCE)):
                differences.append({'view': view, 'layer': layer, 'reason': 'mutual curve coverage could not be confirmed'})
    return {'equivalent': bool(view_ids) and not differences and checked == len(view_ids) * len(_LAYERS),
            'checked_layers': checked,
            'tolerance_model_mm': _PROJECTION_TOLERANCE, 'differences': differences}


def compare_drawing_projection(opus_views, inventor_views):
    """Require every registered view and layer of the full 120-view batch."""
    return compare_view_layers(opus_views, inventor_views, _drawing_views())


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('task', choices=TASKS)
    parser.add_argument('--evidence', type=Path, help='Validate a JSON file with normalized native evidence')
    arguments = parser.parse_args()
    if arguments.evidence is None:
        result = dict(manifest(arguments.task), contract_sha256=contract_sha256(arguments.task))
    else:
        result = validate(arguments.task, json.loads(arguments.evidence.read_text(encoding='utf-8-sig')))
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    if arguments.evidence is not None and not result['equivalent']:
        raise SystemExit(2)


if __name__ == '__main__':
    main()
