"""Deterministic, local 2D constraint solver for the native sketch model."""

from collections import defaultdict
from dataclasses import dataclass, replace
from math import atan2, hypot, isfinite, pi, radians, tau, ulp
from typing import Callable


@dataclass(frozen=True)
class Point:
    id: str
    x: float
    y: float


@dataclass(frozen=True)
class Line:
    id: str
    start: str
    end: str


@dataclass(frozen=True)
class Circle:
    id: str
    center: str
    radius: float


@dataclass(frozen=True)
class Constraint:
    kind: str
    refs: tuple[str, ...]
    value: float | tuple[float, float] | None = None
    id: str | None = None


@dataclass(frozen=True)
class Sketch:
    points: tuple[Point, ...]
    lines: tuple[Line, ...] = ()
    circles: tuple[Circle, ...] = ()
    constraints: tuple[Constraint, ...] = ()


@dataclass(frozen=True)
class ConstraintDiagnostic:
    code: str
    constraint_ids: tuple[str, ...]
    equations: int
    residual: float | None = None


@dataclass(frozen=True)
class SketchIsland:
    variables: int
    equations: int
    rank: int
    status: str


@dataclass(frozen=True)
class Solution:
    status: str
    points: dict[str, tuple[float, float]]
    radii: dict[str, float]
    rank: int
    degrees_of_freedom: int
    redundant_equations: int
    max_residual: float
    iterations: int
    diagnostics: tuple[ConstraintDiagnostic, ...] = ()
    islands: tuple[SketchIsland, ...] = ()


Gradient = dict[int, float]


@dataclass(frozen=True)
class _Equation:
    variables: tuple[int, ...]
    evaluate: Callable[[list[float]], tuple[float, Gradient]]
    relation: tuple
    target: float = 0.0
    constraint_id: str = ""


def _number(value, label):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value):
        raise ValueError(f"{label} requires a finite number")
    return float(value)


def _index(entities):
    result = {}
    for entity in entities:
        if not isinstance(entity.id, str) or not entity.id or entity.id in result:
            raise ValueError(f"Invalid or duplicate sketch ID {entity.id!r}")
        result[entity.id] = entity
    return dict(sorted(result.items()))


def _gradient(terms):
    result = defaultdict(float)
    for index, coefficient in terms:
        result[index] += coefficient
    return {index: coefficient for index, coefficient in result.items() if coefficient}


def _linear(terms, target=0.0):
    gradient = _gradient(terms)
    ordered = tuple(sorted(gradient.items()))
    sign = -1 if ordered and ordered[0][1] < 0 else 1

    def evaluate(values):
        return sum(values[index] * weight for index, weight in gradient.items()) - target, gradient

    relation = "linear", tuple((index, sign * value) for index, value in ordered)
    return _Equation(tuple(gradient), evaluate, relation, sign * target)


def _difference(values, segment):
    ax, ay, bx, by = segment
    return values[bx] - values[ax], values[by] - values[ay]


def _along(segment, dx, dy):
    ax, ay, bx, by = segment
    return ((ax, -dx), (ay, -dy), (bx, dx), (by, dy))


def _length(values, segment):
    dx, dy = _difference(values, segment)
    length = hypot(dx, dy)
    direction = (dx / length, dy / length) if length else (1.0, 0.0)
    return length, _along(segment, *direction)


def _undirected(segment):
    return min(segment, segment[2:] + segment[:2])


def _distance(segment, target):
    if target == 0:
        return [_linear(_along(segment, 1, 0)), _linear(_along(segment, 0, 1))]
    if segment[:2] == segment[2:]:
        return [_linear((), target)]

    def evaluate(values):
        length, grad = _length(values, segment)
        return length - target, _gradient(grad)

    return [_Equation(segment, evaluate, ("distance", _undirected(segment)), target)]


def _equal_lines(first, second):
    def evaluate(values):
        a, grad_a = _length(values, first)
        b, grad_b = _length(values, second)
        return a - b, _gradient((*grad_a, *((i, -weight) for i, weight in grad_b)))

    relation = "equal-length", *sorted((_undirected(first), _undirected(second)))
    return _Equation(first + second, evaluate, relation)


def _line_angle(values, segment):
    dx, dy = _difference(values, segment)
    length = hypot(dx, dy)
    if length < 1e-14:
        return 0.0, ()
    return atan2(dy, dx), _along(segment, (-dy / length) / length, (dx / length) / length)


def _angle(first, second, target, initial):
    if any(hypot(*_difference(initial, segment)) < 1e-14 for segment in (first, second)):
        raise ValueError("Angle requires two nonzero lines in the initial sketch")

    def evaluate(values):
        angle_a, grad_a = _line_angle(values, first)
        angle_b, grad_b = _line_angle(values, second)
        if not grad_a or not grad_b:
            return float("inf"), {}
        residual = (angle_b - angle_a - target + pi) % tau - pi
        return residual, _gradient((*((i, -weight) for i, weight in grad_a), *grad_b))

    return _Equation(first + second, evaluate, ("angle", first, second), target)


def _tangent(line, center, radius, initial):
    ax, ay, _, _ = line
    cx, cy = center
    dx, dy = _difference(initial, line)
    if hypot(dx, dy) < 1e-14:
        raise ValueError("Tangency requires a nonzero line in the initial sketch")
    side = -1 if dx * (initial[cy] - initial[ay]) < dy * (initial[cx] - initial[ax]) else 1

    def evaluate(values):
        dx, dy = _difference(values, line)
        length = hypot(dx, dy)
        if length < 1e-14:
            return float("inf"), {}
        qx, qy = values[cx] - values[ax], values[cy] - values[ay]
        nx, ny = -dy / length, dx / length
        signed_distance = nx * qx + ny * qy
        delta_x = (qy - signed_distance * ny) / length
        delta_y = (-qx + signed_distance * nx) / length
        gradient = _gradient((*_along(line, delta_x, delta_y),
                              (cx, nx), (cy, ny), (ax, -nx), (ay, -ny), (radius, -side)))
        return signed_distance - side * values[radius], gradient

    return _Equation((*line, *center, radius), evaluate, ("tangent", line, center, radius, side))


def _compile(constraint, points, lines, circles, initial):
    kind, refs, value = constraint.kind, constraint.refs, constraint.value
    unary = {"horizontal", "vertical", "length", "radius", "fix", "position_x", "position_y"}
    binary = {"coincident", "distance", "distance_x", "distance_y", "equal", "angle", "tangent"}
    if kind not in unary | binary or len(refs) != (1 if kind in unary else 2):
        raise ValueError(f"Unknown constraint or wrong number of references: {kind!r}")

    if kind in {"horizontal", "vertical"}:
        segment = lines[refs[0]]
        return [_linear(_along(segment, int(kind == "vertical"), int(kind == "horizontal")))]
    if kind == "fix":
        ix, iy = points[refs[0]]
        if value is None:
            value = initial[ix], initial[iy]
        if not isinstance(value, (tuple, list)) or len(value) != 2:
            raise ValueError("fix requires an (x, y) value")
        return [_linear(((ix, 1),), _number(value[0], "fix x")),
                _linear(((iy, 1),), _number(value[1], "fix y"))]
    if kind in {"position_x", "position_y"}:
        index = points[refs[0]][int(kind == "position_y")]
        return [_linear(((index, 1),), _number(value, kind))]
    if kind in {"coincident", "distance", "distance_x", "distance_y"}:
        segment = points[refs[0]] + points[refs[1]]
        if kind == "coincident":
            return _distance(segment, 0.0)
        target = _number(value, kind)
        if kind == "distance":
            if target < 0:
                raise ValueError("distance must be nonnegative")
            return _distance(segment, target)
        return [_linear(_along(segment, int(kind == "distance_x"), int(kind == "distance_y")), target)]
    if kind == "length":
        target = _number(value, kind)
        if target < 0:
            raise ValueError("length must be nonnegative")
        return _distance(lines[refs[0]], target)
    if kind == "radius":
        target = _number(value, kind)
        if target <= 0:
            raise ValueError("radius must be positive")
        return [_linear(((circles[refs[0]][1], 1),), target)]
    if kind == "equal":
        if all(ref in lines for ref in refs):
            return [_equal_lines(lines[refs[0]], lines[refs[1]])]
        if all(ref in circles for ref in refs):
            return [_linear(((circles[refs[0]][1], 1), (circles[refs[1]][1], -1)))]
        raise ValueError("equal requires two lines or two circles")
    if kind == "angle":
        return [_angle(lines[refs[0]], lines[refs[1]], radians(_number(value, kind)), initial)]

    # A line can appear on either side of the tangent relation.
    line, circle = refs if refs[0] in lines else tuple(reversed(refs))
    center, radius = circles[circle]
    return [_tangent(lines[line], center, radius, initial)]


def _islands(size, equations):
    roots = list(range(size))

    def root(index):
        while roots[index] != index:
            roots[index] = roots[roots[index]]
            index = roots[index]
        return index

    for equation in equations:
        if equation.variables:
            for variable in equation.variables[1:]:
                a, b = root(equation.variables[0]), root(variable)
                roots[max(a, b)] = min(a, b)
    groups = defaultdict(list)
    for equation in equations:
        island = root(equation.variables[0]) if equation.variables else -1
        groups[island].append(equation)
    return list(groups.values())


def _evaluate(equations, values, local_index):
    result = []
    for equation in equations:
        residual, gradient = equation.evaluate(values)
        result.append((residual, {local_index[i]: coefficient for i, coefficient in gradient.items()}))
    return result


def _normal_system(rows, size, damping):
    matrix = [defaultdict(float) for _ in range(size)]
    rhs = [0.0] * size
    for residual, jacobian in rows:
        for i, coefficient in jacobian.items():
            rhs[i] -= coefficient * residual
            for j, other in jacobian.items():
                matrix[i][j] += coefficient * other
    for i, row in enumerate(matrix):
        row[i] += damping * max(1.0, row[i])
    return matrix, rhs


def _eliminate(matrix, rhs):
    """Solve the positive-definite damped system using sparse elimination."""
    for column, row in enumerate(matrix):
        pivot = row[column]
        if not isfinite(pivot) or pivot <= 0:
            return None
        trailing = [(index, value) for index, value in row.items() if index > column and value]
        for next_index in range(column + 1, len(matrix)):
            lower = matrix[next_index]
            coefficient = lower.pop(column, 0.0)
            if coefficient:
                factor = coefficient / pivot
                rhs[next_index] -= factor * rhs[column]
                for index, value in trailing:
                    lower[index] -= factor * value

    solution = [0.0] * len(matrix)
    for index in reversed(range(len(matrix))):
        row = matrix[index]
        subtotal = sum(weight * solution[j] for j, weight in row.items() if j > index)
        solution[index] = (rhs[index] - subtotal) / row[index]
    return solution


def _rank(rows, columns, tolerance):
    """Estimate rank and identify the dependent rows in the local Jacobian."""
    jacobian = []
    zero_rows = []
    for index, (_, gradient) in enumerate(rows):
        scale = max(map(abs, gradient.values()), default=0.0)
        if scale > 0:
            jacobian.append((index, {column: value / scale for column, value in gradient.items()}))
        else:
            zero_rows.append(index)

    rank = 0
    for column in range(columns):
        if rank == len(jacobian):
            break
        pivot_row = max(range(rank, len(jacobian)), key=lambda i: abs(jacobian[i][1].get(column, 0.0)))
        pivot = jacobian[pivot_row][1].get(column, 0.0)
        if abs(pivot) <= tolerance:
            continue
        jacobian[rank], jacobian[pivot_row] = jacobian[pivot_row], jacobian[rank]
        trailing = [(index, value / pivot) for index, value in jacobian[rank][1].items() if index > column]
        for index in range(rank + 1, len(jacobian)):
            row = jacobian[index][1]
            coefficient = row.pop(column, 0.0)
            if coefficient:
                for j, weight in trailing:
                    value = row.get(j, 0.0) - coefficient * weight
                    if abs(value) > tolerance:
                        row[j] = value
                    else:
                        row.pop(j, None)
        rank += 1
    return rank, (*zero_rows, *(index for index, _ in jacobian[rank:]))


def _labelled_constraints(constraints):
    assigned = set()
    for constraint in constraints:
        label = constraint.id
        if label is not None:
            if not isinstance(label, str) or not label.strip() or label in assigned:
                raise ValueError(f"Invalid or duplicate constraint ID {label!r}")
            assigned.add(label)
    ordered = sorted(constraints, key=lambda item: (item.kind, tuple(item.refs), repr(item.value), item.id or ""))
    ordinals = defaultdict(int)
    for constraint in ordered:
        label = constraint.id
        if label is None:
            stem = f"{constraint.kind}({', '.join(map(str, constraint.refs))})"
            ordinal = ordinals[stem] + 1
            label = stem if ordinal == 1 else f"{stem} #{ordinal}"
            while label in assigned:
                ordinal += 1
                label = f"{stem} #{ordinal}"
            ordinals[stem] = ordinal
            assigned.add(label)
        yield label, constraint


def _island_diagnostics(equations, rows, dependent, status, tolerance):
    if status == "satisfied" and not dependent:
        return ()
    relations = defaultdict(list)
    for index, equation in enumerate(equations):
        relations[equation.relation].append(index)

    diagnostics = []
    proven_redundant = set()
    for relation, indices in relations.items():
        by_target = defaultdict(list)
        for index in indices:
            by_target[equations[index].target].append(index)
        if relation == ("linear", ()):
            for index in indices:
                equation = equations[index]
                if abs(equation.target) > tolerance:
                    diagnostics.append(ConstraintDiagnostic("conflict", (equation.constraint_id,), 1))
                elif equation.target == 0 and status == "satisfied":
                    diagnostics.append(ConstraintDiagnostic("redundant", (equation.constraint_id,), 1))
                    proven_redundant.add(index)
        elif len(by_target) > 1 and relation[0] != "angle":
            low, high = min(by_target), max(by_target)
            if high - low > 2 * tolerance + 4 * max(ulp(low), ulp(high)):
                labels = tuple(sorted({equations[by_target[value][0]].constraint_id for value in (low, high)}))
                diagnostics.append(ConstraintDiagnostic("conflict", labels, 2))
        if status != "satisfied" or relation == ("linear", ()):
            continue
        for duplicates in by_target.values():
            if len(duplicates) > 1:
                labels = tuple(sorted({equations[index].constraint_id for index in duplicates}))
                diagnostics.append(ConstraintDiagnostic("redundant", labels, len(duplicates) - 1))
                proven_redundant.update(duplicates)

    if status == "satisfied":
        dependencies = defaultdict(int)
        for index in dependent:
            if index not in proven_redundant:
                dependencies[equations[index].constraint_id] += 1
        diagnostics.extend(ConstraintDiagnostic("rank_dependency", (label,), count)
                           for label, count in dependencies.items())
    else:
        if not any(item.code == "conflict" for item in diagnostics):
            from .linear_conflict import find_linear_conflict

            labels = find_linear_conflict(equations, tolerance)
            if labels:
                count = sum(equation.constraint_id in labels for equation in equations)
                diagnostics.append(ConstraintDiagnostic("conflict", labels, count))
        violated = defaultdict(list)
        for equation, (residual, _) in zip(equations, rows, strict=True):
            if abs(residual) > tolerance:
                violated[equation.constraint_id].append(abs(residual))
        for label, residuals in violated.items():
            maximum = max(residuals)
            diagnostics.append(ConstraintDiagnostic("unsatisfied", (label,), len(residuals),
                                                    maximum if isfinite(maximum) else None))
    return diagnostics


def _solve_island(equations, values, radius_indices, tolerance, max_iterations):
    variables = sorted({i for equation in equations for i in equation.variables})
    indices = {index: i for i, index in enumerate(variables)}
    rows = _evaluate(equations, values, indices)
    damping = 1e-6
    iterations = 0
    status = "nonconvergent"
    for _ in range(max_iterations + 1):
        residual = max(abs(value) for value, _ in rows)
        if residual <= tolerance * 0.1:
            status = "satisfied"
            break
        if not isfinite(residual) or iterations == max_iterations:
            if residual <= tolerance:
                status = "satisfied"
            break

        matrix, rhs = _normal_system(rows, len(variables), damping)
        # A stationary nonzero residual identifies a conflict on this local branch.
        stationarity = max(1e-12, tolerance * 1e-3) * max(1.0, residual)
        if max(map(abs, rhs), default=0.0) <= stationarity:
            status = "satisfied" if residual <= tolerance else "inconsistent"
            break
        step = _eliminate(matrix, rhs)
        before = [values[index] for index in variables]
        if step is not None:
            after = [value + delta for value, delta in zip(before, step)]
            if all(isfinite(value) and (index not in radius_indices or value > 0)
                   for index, value in zip(variables, after)):
                for index, value in zip(variables, after):
                    values[index] = value
                candidate = _evaluate(equations, values, indices)
                if hypot(*(value for value, _ in candidate)) < hypot(*(value for value, _ in rows)):
                    rows = candidate
                    damping = max(damping / 3, 1e-15)
                    iterations += 1
                    continue
                for index, value in zip(variables, before):
                    values[index] = value
        damping *= 10
        iterations += 1
    return status, rows, len(variables), iterations


def solve(sketch, *, tolerance=1e-7, max_iterations=40, rank_tolerance=1e-10):
    """Solve one deterministic local branch from the supplied points and radii.

    Angles are entered in degrees and contribute residuals in radians. Other
    residuals use sketch length units. Consistent redundant equations are
    counted separately, with status ``overconstrained`` if DOF is also zero.
    A conflict diagnostic proves incompatible scalar targets or an infeasible
    set of linear differences. Unsatisfied
    constraints and dependencies in the local Jacobian identify numerical
    symptoms without implying global infeasibility or removable constraints.
    """
    tolerance = _number(tolerance, "tolerance")
    rank_tolerance = _number(rank_tolerance, "rank_tolerance")
    if not 0 < tolerance or not 0 < rank_tolerance < 1 or max_iterations < 1:
        raise ValueError("Tolerances and iteration limit must be positive")

    point_entities = _index(sketch.points)
    line_entities = _index(sketch.lines)
    circle_entities = _index(sketch.circles)
    sizes = len(point_entities) + len(line_entities) + len(circle_entities)
    if len(point_entities.keys() | line_entities.keys() | circle_entities.keys()) != sizes:
        raise ValueError("Point, line and circle IDs must be distinct")

    points, circles, values = {}, {}, []
    for name, point in point_entities.items():
        points[name] = len(values), len(values) + 1
        values.extend((_number(point.x, "point x"), _number(point.y, "point y")))
    try:
        lines = {name: points[line.start] + points[line.end] for name, line in line_entities.items()}
        for name, circle in circle_entities.items():
            radius = _number(circle.radius, "initial radius")
            if radius <= 0:
                raise ValueError("Initial radius must be positive")
            circles[name] = points[circle.center], len(values)
            values.append(radius)

        equations = []
        for label, constraint in _labelled_constraints(sketch.constraints):
            equations.extend(replace(equation, constraint_id=label)
                             for equation in _compile(constraint, points, lines, circles, values))
    except KeyError as error:
        raise ValueError(f"Unknown or incompatible sketch reference {error.args[0]!r}") from error

    radius_indices = {index for _, index in circles.values()}
    rank, iterations, residual = 0, 0, 0.0
    statuses = set()
    islands, diagnostics = [], []
    for island in _islands(len(values), equations):
        status, rows, size, solved_iterations = _solve_island(
            island, values, radius_indices, tolerance, max_iterations
        )
        island_rank, dependent = _rank(rows, size, rank_tolerance)
        detected = _island_diagnostics(island, rows, dependent, status, tolerance)
        if any(item.code == "conflict" for item in detected):
            status = "inconsistent"
        diagnostics.extend(detected)
        islands.append(SketchIsland(size, len(island), island_rank, status))
        statuses.add(status)
        rank += island_rank
        iterations = max(iterations, solved_iterations)
        residual = max(residual, *(abs(value) for value, _ in rows))

    freedoms, redundant = len(values) - rank, len(equations) - rank
    if "inconsistent" in statuses:
        status = "inconsistent"
    elif "nonconvergent" in statuses:
        status = "nonconvergent"
    elif freedoms:
        status = "underconstrained"
    elif redundant:
        status = "overconstrained"
    else:
        status = "solved"
    return Solution(status, {name: (values[ix], values[iy]) for name, (ix, iy) in points.items()},
                    {name: values[index] for name, (_, index) in circles.items()},
                    rank, freedoms, redundant, residual, iterations,
                    tuple(sorted(set(diagnostics), key=lambda item: (item.code, item.constraint_ids,
                                                                     item.equations, item.residual or 0))),
                    tuple(islands))


def rectangle_fixture(rectangles, *, coupled=False):
    """Eight constraints per rectangle, with a small deterministic initial error."""
    if rectangles < 1:
        raise ValueError("At least one rectangle is required")
    points, lines, constraints = [], [], []
    origin = 0.0
    for index in range(rectangles):
        width, height = 20.0 + index % 4, 8.0 + index % 3
        prefix = f"r{index:03d}"
        point_ids = tuple(f"{prefix}.{name}" for name in ("a", "b", "c", "d"))
        line_ids = tuple(f"{prefix}.{name}" for name in ("bottom", "right", "top", "left"))
        a, b, c, d = point_ids
        ab, bc, cd, da = line_ids
        coordinates = ((origin - 0.1, 0.15), (origin + width + 0.2, -0.28),
                       (origin + width - 0.16, height - 0.12), (origin + 0.25, height + 0.11))
        points.extend(Point(name, x, y) for name, (x, y) in zip(point_ids, coordinates))
        lines.extend((Line(ab, a, b), Line(bc, b, c), Line(cd, c, d), Line(da, d, a)))
        anchor = (Constraint("coincident", (f"r{index - 1:03d}.b", a)) if coupled and index
                  else Constraint("fix", (a,), (origin, 0.0)))
        constraints.extend((Constraint("horizontal", (ab,)), Constraint("vertical", (bc,)),
                            Constraint("horizontal", (cd,)), Constraint("vertical", (da,)),
                            Constraint("distance_x", (a, b), width), Constraint("distance_y", (a, d), height),
                            Constraint("equal", (ab, cd)), anchor))
        origin += width if coupled else 28.0
    return Sketch(tuple(points), tuple(lines), constraints=tuple(constraints))
