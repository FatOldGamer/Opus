"""Deterministic rigid poses and assembly joint evaluation."""

from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from math import atan2, ceil, cos, degrees, floor, hypot, isfinite, radians, sin


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
ZERO = (0.0, 0.0, 0.0)
_TOLERANCE = 1e-7


@dataclass(frozen=True)
class Pose:
    """World-from-local pose with a row-major proper rotation matrix."""

    translation: tuple[float, float, float] = ZERO
    rotation: tuple[float, ...] = IDENTITY

    def point(self, point):
        return transform_point(self, point)


@dataclass(frozen=True)
class Joint:
    id: str
    parent: str
    child: str
    kind: str = "fixed"
    offset: tuple[float, float, float] = ZERO
    axis: tuple[float, float, float] = (1.0, 0.0, 0.0)
    value: float | None = None
    limits: tuple[float, float] | None = None
    rotation: tuple[float, ...] = IDENTITY


@dataclass(frozen=True)
class Coupling:
    """Scalar relation second = ratio × first + offset."""

    id: str
    first: str
    second: str
    ratio: float = 1.0
    offset: float = 0.0


@dataclass(frozen=True)
class Diagnostic:
    code: str
    constraint: str
    detail: str


@dataclass(frozen=True)
class JointSolution:
    status: str
    poses: dict[str, Pose]
    values: dict[str, float]
    dirty_joints: tuple[str, ...]
    dirty_occurrences: tuple[str, ...]
    diagnostics: tuple[Diagnostic, ...]
    degrees_of_freedom: int
    _graph: object = field(default=None, repr=False, compare=False)
    _joints: tuple[Joint, ...] = field(default=(), repr=False, compare=False)


class _Conflict(Exception):
    def __init__(self, code, constraint, detail):
        super().__init__(detail)
        self.diagnostic = Diagnostic(code, constraint, detail)


def _matvec(rotation, point):
    x, y, z = point
    a, b, c, d, e, f, g, h, i = rotation
    return a*x + b*y + c*z, d*x + e*y + f*z, g*x + h*y + i*z


def _transpose(rotation):
    a, b, c, d, e, f, g, h, i = rotation
    return a, d, g, b, e, h, c, f, i


def _multiply(left, right):
    if left == IDENTITY:
        return right
    if right == IDENTITY:
        return left
    columns = [_matvec(left, right[index::3]) for index in range(3)]
    return tuple(value for row in zip(*columns) for value in row)


def transform_point(pose, point):
    rotated = point if pose.rotation == IDENTITY else _matvec(pose.rotation, point)
    return tuple(a + b for a, b in zip(pose.translation, rotated, strict=True))


def compose(parent, local):
    return Pose(transform_point(parent, local.translation), _multiply(parent.rotation, local.rotation))


def inverse(pose):
    rotation = _transpose(pose.rotation)
    translation = _matvec(rotation, pose.translation)
    return Pose(tuple(-value for value in translation), rotation)


def _proper_rotation(rotation):
    if len(rotation) != 9 or not all(isfinite(value) for value in rotation):
        return False
    a, b, c, d, e, f, g, h, i = rotation
    determinant = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    dot = _multiply(rotation, _transpose(rotation))
    return abs(determinant - 1) <= _TOLERANCE and all(
        abs(x - y) <= _TOLERANCE for x, y in zip(dot, IDENTITY)
    )


def _axis_rotation(axis, value):
    x, y, z = axis
    angle = radians(value)
    sine, cosine = sin(angle), cos(angle)
    omc = 1 - cosine
    return (
        cosine + x*x*omc, x*y*omc - z*sine, x*z*omc + y*sine,
        y*x*omc + z*sine, cosine + y*y*omc, y*z*omc - x*sine,
        z*x*omc - y*sine, z*y*omc + x*sine, cosine + z*z*omc,
    )


def _relative(joint, value):
    if joint.kind == "fixed":
        return Pose(joint.offset, joint.rotation)
    base = Pose(joint.offset, joint.rotation)
    if joint.kind == "slider":
        return compose(base, Pose(tuple(value * axis for axis in joint.axis)))
    return compose(base, Pose(rotation=_axis_rotation(joint.axis, value)))


def _pose_close(first, second):
    return (hypot(*(a - b for a, b in zip(first.translation, second.translation))) <= _TOLERANCE and
            max(abs(a - b) for a, b in zip(first.rotation, second.rotation)) <= _TOLERANCE)


def _identifiers(entities):
    result = {}
    for item in entities:
        if not isinstance(item.id, str) or not item.id or item.id in result:
            raise ValueError(f"Invalid or duplicate constraint ID {item.id!r}")
        result[item.id] = item
    return result


def _normalize_joint(joint):
    if joint.kind not in ("fixed", "slider", "hinge"):
        raise ValueError(f"Invalid joint kind {joint.kind!r}")
    if not joint.parent or not joint.child or joint.parent == joint.child:
        raise ValueError(f"Joint {joint.id} requires two different occurrences")
    if len(joint.offset) != 3 or not all(isfinite(value) for value in joint.offset):
        raise ValueError(f"Joint {joint.id} has an invalid offset")
    if not _proper_rotation(joint.rotation):
        raise ValueError(f"Joint {joint.id} has an invalid reference rotation")
    if joint.kind == "fixed" and (joint.value is not None or joint.limits is not None):
        raise ValueError(f"Fixed joint {joint.id} cannot have a scalar value or limits")
    if joint.value is not None and not isfinite(joint.value):
        raise ValueError(f"Joint {joint.id} has a non-finite value")
    if joint.limits is not None:
        low, high = joint.limits
        if not isfinite(low) or not isfinite(high) or low > high:
            raise ValueError(f"Joint {joint.id} has invalid limits")
    if len(joint.axis) != 3 or not all(isfinite(value) for value in joint.axis):
        raise ValueError(f"Joint {joint.id} has an invalid axis")
    length = hypot(*joint.axis)
    if length <= 0:
        raise ValueError(f"Joint {joint.id} has a zero axis")
    return replace(joint, offset=tuple(joint.offset), rotation=tuple(joint.rotation),
                   axis=tuple(value / length for value in joint.axis))


@dataclass(frozen=True)
class _Group:
    # Joint values are affine functions of one scalar for each coupling island.
    expressions: dict[str, tuple[float, float]]
    lower: float
    upper: float
    pins: tuple[tuple[float, str], ...]


@dataclass(frozen=True)
class _Link:
    node: str
    source: str
    joint_id: str
    forward: bool


@dataclass(frozen=True)
class _Graph:
    grounded: dict[str, Pose]
    joints: dict[str, Joint]
    couplings: tuple[Coupling, ...]
    links: tuple[_Link, ...]
    roots: tuple[str, ...]
    floating_roots: tuple[str, ...]
    children: dict[str, tuple[str, ...]]
    link_by_joint: dict[str, _Link]
    closures: tuple[str, ...]
    groups: tuple[_Group, ...]
    joint_groups: dict[str, int]


def _affine_groups(joints, couplings):
    movers = tuple(key for key, joint in joints.items() if joint.kind != "fixed")
    neighbors = defaultdict(list)
    for coupling in couplings:
        first, second = coupling.first, coupling.second
        if first not in joints or second not in joints or any(joints[i].kind == "fixed" for i in (first, second)):
            raise ValueError(f"Coupling {coupling.id} requires two slider or hinge joints")
        ratio, offset = coupling.ratio, coupling.offset
        if not isfinite(ratio) or ratio == 0 or not isfinite(offset):
            raise ValueError(f"Invalid affine mapping for coupling {coupling.id}")
        neighbors[first].append((second, ratio, offset, coupling.id))
        neighbors[second].append((first, 1 / ratio, -offset / ratio, coupling.id))

    groups, memberships = [], {}
    for root in movers:
        if root in memberships:
            continue
        expressions = {root: (1.0, 0.0)}
        queue = deque((root,))
        pins = []
        lower, upper = float("-inf"), float("inf")
        while queue:
            node = queue.popleft()
            factor, shift = expressions[node]
            memberships[node] = len(groups)
            joint = joints[node]
            if joint.limits is not None:
                endpoints = sorted((bound - shift) / factor for bound in joint.limits)
                lower, upper = max(lower, endpoints[0]), min(upper, endpoints[1])
                if lower > upper + _TOLERANCE:
                    raise _Conflict("limits", node, "Coupled joint travel has no common interval")
            for target, ratio, offset, key in neighbors[node]:
                a, b = ratio * factor, ratio * shift + offset
                if not isfinite(a) or a == 0 or not isfinite(b):
                    raise _Conflict("coupling_scale", key, "Coupling chain exceeds numeric range")
                if target not in expressions:
                    expressions[target] = a, b
                    queue.append(target)
                else:
                    old_a, old_b = expressions[target]
                    scale = max(abs(old_a), abs(a), 1.0)
                    if abs(a - old_a) > _TOLERANCE * scale:
                        pins.append(((old_b - b) / (a - old_a), key))
                    elif abs(b - old_b) > _TOLERANCE:
                        raise _Conflict("coupling_cycle", key, "Coupled values contradict each other around a loop")
        groups.append(_Group(expressions, lower, upper, tuple(pins)))
    return tuple(groups), memberships


def _compile(grounded, raw_joints, couplings):
    if any(not isinstance(name, str) or not name or len(pose.translation) != 3 or
           not all(isfinite(value) for value in pose.translation) or not _proper_rotation(pose.rotation)
           for name, pose in grounded.items()):
        raise ValueError("Invalid grounded occurrence or pose")
    joints = {joint.id: _normalize_joint(joint) for joint in raw_joints}
    groups, membership = _affine_groups(joints, couplings)
    adjacency = defaultdict(list)
    for key, joint in joints.items():
        adjacency[joint.parent].append((joint.child, key, True))
        adjacency[joint.child].append((joint.parent, key, False))

    roots = list(sorted(grounded))
    seen = set(roots)
    queue = deque(roots)
    links, floating, by_joint = [], [], {}
    children = defaultdict(list)

    def span():
        while queue:
            node = queue.popleft()
            for target, key, forward in adjacency[node]:
                if target in seen:
                    continue
                seen.add(target)
                queue.append(target)
                link = _Link(target, node, key, forward)
                links.append(link)
                by_joint[key] = link
                children[node].append(target)

    span()
    for root in sorted(adjacency):
        if root not in seen:
            seen.add(root)
            roots.append(root)
            floating.append(root)
            queue.append(root)
            span()
    closures = tuple(key for key in joints if key not in by_joint)
    return _Graph(dict(grounded), joints, couplings, tuple(links), tuple(roots), tuple(floating),
                  {key: tuple(values) for key, values in children.items()}, by_joint, closures,
                  groups, membership)


def _joint_values(graph, raw_joints, previous, dirty):
    values = {} if previous is None else previous.values.copy()
    free = {}
    for index, group in enumerate(graph.groups):
        inputs = [(raw_joints[key].value, key) for key in group.expressions]
        pins = list(group.pins)
        for value, key in inputs:
            if value is not None:
                if not isfinite(value):
                    raise ValueError(f"Joint {key} has a non-finite value")
                factor, shift = group.expressions[key]
                pins.append(((value - shift) / factor, key))
        if pins:
            chosen, _ = pins[0]
            for candidate, key in pins[1:]:
                if abs(chosen - candidate) > _TOLERANCE:
                    raise _Conflict("drives", key, "Two imposed values disagree in a coupled joint group")
        else:
            origin = next(iter(group.expressions))
            initial = previous.values.get(origin, 0.0) if previous is not None else 0.0
            chosen = min(group.upper, max(group.lower, initial))
            if group.upper - group.lower > _TOLERANCE:
                free[index] = chosen
        if not isfinite(chosen) or chosen < group.lower - _TOLERANCE or chosen > group.upper + _TOLERANCE:
            constraint = pins[0][1] if pins else next(iter(group.expressions))
            raise _Conflict("limits", constraint, "Joint value is outside the allowed travel")
        if previous is None or dirty.intersection(group.expressions):
            for key, (factor, shift) in group.expressions.items():
                value = factor * chosen + shift
                if not isfinite(value):
                    raise _Conflict("coupling_scale", key, "Coupled joint value is outside numeric range")
                values[key] = value
    return values, free


def _poses(graph, values, previous=None, dirty=None):
    if dirty is None:
        poses = {node: graph.grounded.get(node, previous.poses.get(node, Pose()) if previous else Pose())
                 for node in graph.roots}
    else:
        poses = previous.poses.copy()
    for link in graph.links:
        if dirty is not None and link.node not in dirty:
            continue
        motion = _relative(graph.joints[link.joint_id], values.get(link.joint_id))
        poses[link.node] = compose(poses[link.source], motion if link.forward else inverse(motion))
    return poses


def _dirty_nodes(graph, joint_ids):
    dirty = {graph.link_by_joint[key].node for key in joint_ids if key in graph.link_by_joint}
    queue = deque(dirty)
    while queue:
        node = queue.popleft()
        for child in graph.children.get(node, ()):
            if child not in dirty:
                dirty.add(child)
                queue.append(child)
    return dirty


def _validate_closures(graph, values, poses):
    for key in graph.closures:
        joint = graph.joints[key]
        implied = compose(poses[joint.parent], _relative(joint, values.get(key)))
        if not _pose_close(implied, poses[joint.child]):
            raise _Conflict("closure", key, "Loop or independently grounded poses do not close")


def _known_frames(graph, values, undriven):
    """Propagate only the already driven links and retain component membership."""
    adjacency = defaultdict(list)
    for key, joint in graph.joints.items():
        if key in undriven:
            continue
        motion = _relative(joint, values.get(key))
        adjacency[joint.parent].append((joint.child, motion))
        adjacency[joint.child].append((joint.parent, inverse(motion)))

    frames = dict(graph.grounded)
    components = dict.fromkeys(frames, None)

    def span(roots, component):
        queue = deque(roots)
        while queue:
            node = queue.popleft()
            for target, relative in adjacency[node]:
                if target not in frames:
                    frames[target] = compose(frames[node], relative)
                    components[target] = component
                    queue.append(target)

    span(sorted(graph.grounded), None)
    for node in sorted(adjacency):
        if node not in frames:
            frames[node] = Pose()
            components[node] = node
            span((node,), node)
    return frames, components


def _project_motion(joint, first, second, initial, lower, upper):
    base = compose(first, Pose(joint.offset, joint.rotation))
    local = compose(inverse(base), second)
    x, y, z = joint.axis
    if joint.kind == "slider":
        value = sum(a * b for a, b in zip((x, y, z), local.translation))
    else:
        r = local.rotation
        sine = (x * (r[7] - r[5]) + y * (r[2] - r[6]) + z * (r[3] - r[1])) / 2
        cosine = (r[0] + r[4] + r[8] - 1) / 2
        principal = degrees(atan2(sine, cosine))
        revolutions = round((initial - principal) / 360)
        if isfinite(lower):
            revolutions = max(revolutions, ceil((lower - principal - _TOLERANCE) / 360))
        if isfinite(upper):
            revolutions = min(revolutions, floor((upper - principal + _TOLERANCE) / 360))
        value = principal + 360 * revolutions
    if value < lower - _TOLERANCE or value > upper + _TOLERANCE:
        raise _Conflict("limits", joint.id, "The loop can close only outside the joint travel")
    if not _pose_close(compose(first, _relative(joint, value)), second):
        raise _Conflict("closure", joint.id, "The demanded closure is outside the joint's axis of motion")
    return value


def _infer_closures(graph, values, free):
    """Find movable values fixed by a second, driven path between their ends."""
    if not graph.closures or not free:
        return
    while free:
        unknown = {key for index in free for key in graph.groups[index].expressions}
        frames, components = _known_frames(graph, values, unknown)
        resolved = []
        for index, initial in free.items():
            group = graph.groups[index]
            for key, (factor, shift) in group.expressions.items():
                joint = graph.joints[key]
                if (joint.parent not in frames or joint.child not in frames or
                        components[joint.parent] != components[joint.child]):
                    continue
                lower, upper = sorted((factor * group.lower + shift, factor * group.upper + shift))
                exact = _project_motion(joint, frames[joint.parent], frames[joint.child],
                                        factor * initial + shift, lower, upper)
                solved_root = (exact - shift) / factor
                for member, (gain, bias) in group.expressions.items():
                    values[member] = gain * solved_root + bias
                resolved.append(index)
                break
        if not resolved:
            return
        for index in resolved:
            del free[index]


def _changed(previous, grounded, raw, couplings):
    if (previous is None or previous.status == "conflict" or previous._graph is None or
            grounded != previous._graph.grounded or couplings != previous._graph.couplings or
            len(raw) != len(previous._joints)):
        return None
    changed = set()
    for old, new in zip(previous._joints, raw):
        if old == new:
            continue
        if replace(old, value=new.value) != new:
            return None
        changed.add(new.id)
    return changed


def solve(grounded, joints, couplings=(), *, previous=None, dirty_joint_ids=None):
    """Evaluate a deterministic assembly, reusing placement outside dirty branches.

    A floating pose is kept in its prior gauge when possible. Driven and
    coupled loops must agree with the accumulated rigid transforms. A slider
    or hinge closes against a driven alternate path when that path fixes its
    two joint frames. General nonlinear closed mechanisms are outside this solver.
    """
    joints_by_id = _identifiers(joints)
    raw = tuple(joints_by_id[name] for name in sorted(joints_by_id))
    coupling_by_id = _identifiers(couplings)
    if joints_by_id.keys() & coupling_by_id.keys():
        raise ValueError("Joint and coupling IDs must be distinct")
    couplings = tuple(coupling_by_id[name] for name in sorted(coupling_by_id))
    hints = set(dirty_joint_ids or ())
    if not hints <= joints_by_id.keys():
        raise ValueError("Dirty set contains an unknown joint")
    changes = _changed(previous, grounded, raw, couplings)
    diagnostics = ()
    try:
        graph = previous._graph if changes is not None else _compile(grounded, raw, couplings)
        dirty_joints = set(graph.joints) if changes is None else changes | hints
        if changes is not None:
            for index in {graph.joint_groups[key] for key in dirty_joints if key in graph.joint_groups}:
                dirty_joints.update(graph.groups[index].expressions)
        values, free = _joint_values(graph, joints_by_id, previous if changes is not None else None, dirty_joints)
        _infer_closures(graph, values, free)
        if changes is not None:
            dirty_joints.update(key for key, value in values.items() if value != previous.values.get(key))
        dirty = _dirty_nodes(graph, dirty_joints) if changes is not None else None
        poses = _poses(graph, values, previous, dirty)
        _validate_closures(graph, values, poses)
        dof = len(free) + 6 * len(graph.floating_roots)
        status = "underconstrained" if dof else "solved"
        return JointSolution(status, poses, values, tuple(sorted(dirty_joints)),
                             tuple(sorted(dirty)) if dirty is not None else tuple(sorted(link.node for link in graph.links)),
                             diagnostics, dof, graph, raw)
    except _Conflict as conflict:
        return JointSolution("conflict", {} if previous is None else previous.poses.copy(),
                             {} if previous is None else previous.values.copy(), (), (),
                             (conflict.diagnostic,), 0)
