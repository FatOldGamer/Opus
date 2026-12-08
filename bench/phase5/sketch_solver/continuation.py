"""A headless point-drag transaction around the unchanged sketch solver."""

from dataclasses import dataclass, replace
from math import hypot, isfinite

from phase1.sketch import solve


_VALID = frozenset({'solved', 'underconstrained', 'overconstrained'})
_TOLERANCE = 1e-9


def _seed(sketch, solution):
    return replace(sketch, points=tuple(replace(point, x=solution.points[point.id][0],
                                                y=solution.points[point.id][1]) for point in sketch.points),
                   circles=tuple(replace(circle, radius=solution.radii[circle.id]) for circle in sketch.circles))


def _frame(line, points):
    origin, end = points[line.start], points[line.end]
    dx, dy = (b - a for a, b in zip(origin, end, strict=True))
    length = hypot(dx, dy)
    if length <= 1e-14:
        raise ValueError('Tangentie vereist een lijn met richting')
    return origin, (-dy / length, dx / length)


def _signed_distance(origin, normal, point):
    return sum((value - anchor) * vector for value, anchor, vector in zip(point, origin, normal, strict=True))


def _branches(sketch, solution):
    lines = {line.id: line for line in sketch.lines}
    circles = {circle.id: circle for circle in sketch.circles}
    branches = []
    for constraint in sketch.constraints:
        if constraint.kind == 'tangent':
            a, b = constraint.refs
            line_id, circle_id = (a, b) if a in lines else (b, a)
            line, center = lines[line_id], circles[circle_id].center
            distance = _signed_distance(*_frame(line, solution.points), solution.points[center])
            branches.append((line, center, 1 if distance > 0 else -1))
    return tuple(branches)


def _same_branches(points, branches):
    try:
        return all(sign * _signed_distance(*_frame(line, points), points[center]) > 0
                   for line, center, sign in branches)
    except ValueError:
        return False


def _predict(point, target, points, branches, gain):
    initial = points[point]
    step = tuple(start + gain * (end - start) for start, end in zip(initial, target, strict=True))
    for line, center, sign in branches:
        if center == point:
            origin, normal = _frame(line, points)
            # Keep the predictor a finite distance inside the accepted side.
            # The normal clamp preserves the pull along an oblique tangent.
            minimum = abs(_signed_distance(origin, normal, initial)) / 2
            correction = minimum - sign * _signed_distance(origin, normal, step)
            if correction > 0:
                step = tuple(value + sign * correction * axis for value, axis in zip(step, normal, strict=True))
    return step


@dataclass(frozen=True)
class DragStep:
    generation: int
    target: tuple[float, float]
    seed: tuple[float, float]
    point: tuple[float, float]
    exact: object
    solves: int
    accepted: bool


class DragSession:
    """Apply pointer targets to the latest accepted constrained preview."""

    def __init__(self, source, point):
        initial = solve(source, tolerance=_TOLERANCE)
        if initial.status not in _VALID or point not in initial.points:
            raise ValueError('Slepen vereist een geldige, bestaande schetsreferentie')
        self._source = source
        self._working = replace(source, constraints=tuple(
            replace(row, value=initial.points[row.refs[0]]) if row.kind == 'fix' and row.value is None else row
            for row in source.constraints))
        self._point = point
        self._initial = self.accepted = initial
        self._branches = _branches(source, initial)
        self._generation = 0
        self._closed = False

    def move(self, target):
        if self._closed:
            raise ValueError('Deze sleepbewerking is gesloten')
        target = tuple(target)
        if len(target) != 2 or not all(isfinite(value) for value in target):
            raise ValueError('Gebruik twee eindige aanwijzercoördinaten')
        self._generation += 1
        previous = self.accepted
        point = self._point
        current = previous
        accepted = False
        solves = 0
        for _ in range(96):
            seed = current.points[point]
            distance = hypot(*(a - b for a, b in zip(seed, target, strict=True)))
            gain = .5
            while gain > 2**-16:
                predicted = _predict(point, target, current.points, self._branches, gain)
                if not _same_branches({**current.points, point: predicted}, self._branches):
                    gain /= 2
                    continue
                warm = _seed(self._working, current)
                trial = replace(warm, points=tuple(replace(p, x=predicted[0], y=predicted[1]) if p.id == point else p
                                                    for p in warm.points))
                result = solve(trial, tolerance=_TOLERANCE)
                solves += 1
                actual = result.points[point]
                new_distance = hypot(*(a - b for a, b in zip(actual, target, strict=True)))
                if result.status in _VALID and _same_branches(result.points, self._branches) and new_distance <= distance + 1e-8:
                    current = result
                    break
                gain /= 2
            else:
                break
            if hypot(*(a - b for a, b in zip(actual, seed, strict=True))) <= 1e-8:
                accepted = True
                self.accepted = current
                break
        return DragStep(self._generation, target, previous.points[point], self.accepted.points[point],
                        self.accepted, solves, accepted)

    def finish(self):
        """Return the accepted geometry with its original driving constraints."""
        self._closed = True
        return _seed(self._source, self.accepted)

    def cancel(self):
        """Restore the geometry accepted before the gesture."""
        self.accepted = self._initial
        return self.finish()
