"""Refittable occurrence bounds and exact B-rep interferences."""

from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass
from math import isclose, isfinite

from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepExtrema import BRepExtrema_DistShapeShape
from OCP.BRepGProp import BRepGProp
from OCP.collections import List_TopoDS_Shape
from OCP.GProp import GProp_GProps
from OCP.gp import gp_Trsf, gp_Vec
from OCP.TopAbs import TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS_Shape

from phase0.geometry import _bounds

from .contact import flat_contact


Bounds = tuple[float, float, float, float, float, float]
Pair = tuple[Hashable, Hashable]


@dataclass(frozen=True, slots=True)
class PlacedBody:
    """Shared geometry with a proper rotation and a translation in millimetres."""

    shape: TopoDS_Shape
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rotation: tuple | None = None


@dataclass(frozen=True, slots=True)
class CollisionResult:
    pair: Pair
    classification: str
    distance: float | None = None
    volume: float | None = None
    error: str = ""


class CollisionCancelled(Exception):
    """The caller stopped a scan before all requested pairs were evaluated."""


class CollisionLimitExceeded(Exception):
    """The pair budget was reached and the streamed report is incomplete."""

    def __init__(self, max_pairs):
        self.max_pairs = max_pairs
        super().__init__(f"Collision scan exceeded the {max_pairs} candidate-pair budget")


@dataclass(slots=True)
class _Node:
    bounds: Bounds
    parent: int = -1
    left: int = -1
    right: int = -1
    occurrence: int = -1
    count: int = 1


def _box(bounds) -> Bounds:
    values = tuple(float(value) for value in bounds)
    if (len(values) != 6 or not all(isfinite(value) for value in values)
            or any(values[i] > values[i + 3] for i in range(3))):
        raise ValueError("Bounds must have six finite, ordered coordinates")
    return values


def _union(first: Bounds, second: Bounds) -> Bounds:
    return (
        min(first[0], second[0]), min(first[1], second[1]), min(first[2], second[2]),
        max(first[3], second[3]), max(first[4], second[4]), max(first[5], second[5]),
    )


def _near(first: Bounds, second: Bounds, reach: float) -> bool:
    return (
        first[0] - second[3] <= reach and second[0] - first[3] <= reach
        and first[1] - second[4] <= reach and second[1] - first[4] <= reach
        and first[2] - second[5] <= reach and second[2] - first[5] <= reach
    )


def _nonnegative(value: float, label: str) -> None:
    if not isfinite(value) or value < 0:
        raise ValueError(f"{label} must be finite and nonnegative")


def _checkpoint(cancel):
    if cancel is not None and cancel():
        raise CollisionCancelled


class CollisionIndex:
    """Balanced BVH of conservative world-space occurrence bounds.

    Occurrence ordering comes from the supplied mapping. Existing occurrences can
    move via update; rebuild after changed membership or substantial relocation.
    Keep the index fixed while iterating a scan over an assembly snapshot.
    """

    def __init__(self, bounds: Mapping[Hashable, Bounds]):
        self.rebuild(bounds)

    def rebuild(self, bounds: Mapping[Hashable, Bounds] | None = None) -> None:
        if bounds is None:
            bounds = {key: self._nodes[leaf].bounds for key, leaf in zip(self._ids, self._leaves)}
        ids = tuple(bounds)
        boxes = [_box(bounds[key]) for key in ids]
        self._ids = ids
        self._ordinal = {key: index for index, key in enumerate(ids)}
        self._nodes = []
        self._leaves = [-1] * len(ids)
        if ids:
            centers = tuple(tuple(box[axis] / 2 + box[axis + 3] / 2 for box in boxes) for axis in range(3))
            spans = tuple(max(axis) - min(axis) for axis in centers)
            self._root = self._build(list(range(len(ids))), boxes, centers, spans)
        else:
            self._root = -1

    def _build(self, occurrences, boxes, centers, spans, parent=-1):
        if len(occurrences) == 1:
            occurrence = occurrences[0]
            index = len(self._nodes)
            self._nodes.append(_Node(boxes[occurrence], parent, occurrence=occurrence))
            self._leaves[occurrence] = index
            return index

        axis = max(range(3), key=spans.__getitem__)
        occurrences.sort(key=centers[axis].__getitem__)
        index = len(self._nodes)
        node = _Node(boxes[occurrences[0]], parent, count=len(occurrences))
        self._nodes.append(node)
        middle = len(occurrences) // 2
        child_spans = tuple(span / 2 if i == axis else span for i, span in enumerate(spans))
        node.left = self._build(occurrences[:middle], boxes, centers, child_spans, index)
        node.right = self._build(occurrences[middle:], boxes, centers, child_spans, index)
        node.bounds = _union(self._nodes[node.left].bounds, self._nodes[node.right].bounds)
        return index

    def update(self, occurrence: Hashable, bounds: Bounds) -> None:
        """Refit the path from one moved occurrence to the root."""

        node = self._nodes[self._leaves[self._ordinal[occurrence]]]
        updated = _box(bounds)
        while node.bounds != updated:
            node.bounds = updated
            if node.parent < 0:
                break
            node = self._nodes[node.parent]
            updated = _union(self._nodes[node.left].bounds, self._nodes[node.right].bounds)

    def candidate_batches(
        self, *, dirty: Iterable[Hashable] | None = None, clearance=0.0,
        contact_tolerance=1e-6, batch_size=256, max_pairs=None, cancel=None,
    ):
        """Yield bounded batches of unique pairs with conservatively nearby boxes.

        Clearance widens the query window in millimetres; exact distances may
        exceed it. With dirty IDs, both endpoints can be dirty but each pair is
        emitted once. Unknown dirty IDs are errors rather than silent omissions.
        With a pair budget, exceeding it raises CollisionLimitExceeded. Batches
        already yielded are partial until the iterator finishes successfully.
        """

        _nonnegative(clearance, "Clearance window")
        _nonnegative(contact_tolerance, "Contact tolerance")
        if type(batch_size) is not int or batch_size < 1:
            raise ValueError("Batch size must be a positive integer")
        if max_pairs is not None and (type(max_pairs) is not int or max_pairs < 0):
            raise ValueError("Maximum candidate count must be a nonnegative integer")
        reach = max(clearance, contact_tolerance)
        dirty_ordinals = None if dirty is None else {self._ordinal[key] for key in dirty}
        pairs = self._all_pairs(reach, cancel) if dirty_ordinals is None else self._dirty_pairs(dirty_ordinals, reach, cancel)
        batch = []
        total = 0
        _checkpoint(cancel)
        for pair in pairs:
            if max_pairs is not None and total == max_pairs:
                raise CollisionLimitExceeded(max_pairs)
            batch.append(pair)
            total += 1
            if len(batch) == batch_size or total == max_pairs:
                _checkpoint(cancel)
                yield self._ordered(batch)
                batch.clear()
        if batch:
            _checkpoint(cancel)
            yield self._ordered(batch)

    def _all_pairs(self, reach, cancel):
        if self._root < 0:
            return
        stack = [(self._root, self._root)]
        visited = 0
        while stack:
            visited += 1
            if visited % 256 == 0:
                _checkpoint(cancel)
            first_index, second_index = stack.pop()
            first = self._nodes[first_index]
            second = self._nodes[second_index]
            if first_index == second_index:
                if first.occurrence < 0:
                    stack.extend(((first.right, first.right), (first.left, first.right), (first.left, first.left)))
            elif _near(first.bounds, second.bounds, reach):
                if first.occurrence >= 0 and second.occurrence >= 0:
                    yield min(first.occurrence, second.occurrence), max(first.occurrence, second.occurrence)
                elif first.count >= second.count:
                    stack.extend(((first.right, second_index), (first.left, second_index)))
                else:
                    stack.extend(((first_index, second.right), (first_index, second.left)))

    def _dirty_pairs(self, dirty_ordinals, reach, cancel):
        for source in sorted(dirty_ordinals):
            _checkpoint(cancel)
            source_bounds = self._nodes[self._leaves[source]].bounds
            stack = [self._root]
            while stack:
                node = self._nodes[stack.pop()]
                if not _near(source_bounds, node.bounds, reach):
                    continue
                if node.occurrence < 0:
                    stack.extend((node.right, node.left))
                    continue
                target = node.occurrence
                if target == source or (target < source and target in dirty_ordinals):
                    continue
                yield min(source, target), max(source, target)

    def _ordered(self, batch):
        return tuple((self._ids[first], self._ids[second]) for first, second in sorted(batch))

    def scan(
        self, body_for, *, dirty=None, clearance=0.0, contact_tolerance=1e-6,
        volume_tolerance=1e-9, batch_size=256, max_pairs=None, cancel=None,
    ):
        """Yield exact result batches; resolve bodies only for broad-phase pairs."""

        _nonnegative(volume_tolerance, "Volume tolerance")
        batches = self.candidate_batches(
            dirty=dirty, clearance=clearance, contact_tolerance=contact_tolerance,
            batch_size=batch_size, max_pairs=max_pairs, cancel=cancel,
        )
        for candidates in batches:
            results = []
            for pair in candidates:
                _checkpoint(cancel)
                results.append(classify_pair(
                    pair, body_for, contact_tolerance=contact_tolerance, volume_tolerance=volume_tolerance,
                ))
            _checkpoint(cancel)
            yield tuple(results)


def classify_pair(pair: Pair, body_for, *, contact_tolerance=1e-6, volume_tolerance=1e-9,
                  _use_contact_witness=True, _body_checks=None, _contact_frame=None,
                  _certified=None) -> CollisionResult:
    """Compute overlap volume and distance on precise bodies within kernel tolerances.

    The resolver returns a world-space OCCT shape, a translated PlacedBody, or
    None for a missing exact body. Display meshes are never used for this test.
    """

    _nonnegative(contact_tolerance, "Contact tolerance")
    _nonnegative(volume_tolerance, "Volume tolerance")
    if len(pair) != 2 or pair[0] == pair[1]:
        raise ValueError("Interference requires two different occurrences")
    try:
        bodies = tuple(body_for(key) for key in pair)
        first, second = (_world_body(body) for body in bodies)
        if first is None or second is None:
            missing = [str(key) for key, shape in zip(pair, (first, second)) if shape is None]
            return CollisionResult(pair, "indeterminate", error=f"Missing exact body: {', '.join(missing)}")
        bounds = []
        for identifier, shape in zip(pair, (first, second), strict=True):
            if _body_checks is not None and identifier in _body_checks:
                checked_bounds = _body_checks[identifier]
            else:
                checked_bounds = _bounds(shape) if BRepCheck_Analyzer(shape).IsValid() else None
                if _body_checks is not None:
                    _body_checks[identifier] = checked_bounds
            if checked_bounds is None:
                return CollisionResult(pair, "indeterminate", error="Invalid exact input body")
            bounds.append(checked_bounds)
        first_bounds, second_bounds = bounds
        if _use_contact_witness:
            if _contact_frame is None:
                proved = flat_contact(first, second, first_bounds, second_bounds)
            else:
                # Identical local B-reps and an exact relative translation make
                # this contact certificate independent of the assembly origin.
                local_first = bodies[0].shape
                local_second = _world_body(PlacedBody(bodies[1].shape, _contact_frame))
                proved = flat_contact(local_first, local_second, _bounds(local_first), _bounds(local_second))
                if proved:
                    _certified.add(pair)
            if proved:
                return CollisionResult(pair, "contact", distance=0.0, volume=0.0)
        kernel_window = max(1e-7, contact_tolerance)
        if _near(first_bounds, second_bounds, kernel_window):
            # The phase-0 adapter established that even safe booleans may
            # update reused topology flags. Work on isolated kernel objects.
            first, second = (_isolated(shape) for shape in (first, second))
            volume = _intersection(first, second)
            if volume > volume_tolerance:
                return CollisionResult(pair, "overlap", distance=0.0, volume=volume)
            if volume > 0:
                return CollisionResult(pair, "indeterminate", volume=volume, error="Overlap at the volume tolerance")

        distance = BRepExtrema_DistShapeShape()
        distance.LoadS1(first)
        distance.LoadS2(second)
        distance.SetDeflection(max(1e-9, min(1e-7, contact_tolerance / 4)))
        distance.Perform()
        if not distance.IsDone() or distance.NbSolution() == 0:
            return CollisionResult(pair, "indeterminate", error="OCCT did not determine minimum distance")
        if distance.InnerSolution():
            return CollisionResult(pair, "indeterminate", error="Distance and intersection classifications disagree")
        value = distance.Value()
        if not isfinite(value) or value < 0:
            return CollisionResult(pair, "indeterminate", error="Invalid minimum distance")
        shallow_box_overlap = min(
            min(first_bounds[axis + 3], second_bounds[axis + 3]) - max(first_bounds[axis], second_bounds[axis])
            for axis in range(3)
        )
        if value <= contact_tolerance and 0 < shallow_box_overlap <= kernel_window:
            return CollisionResult(pair, "indeterminate", distance=value,
                                   error="Potential overlap within the kernel contact window")
        classification = "contact" if value <= contact_tolerance else "clearance"
        return CollisionResult(pair, classification, distance=value, volume=0.0)
    except CollisionCancelled:
        raise
    except Exception as error:
        return CollisionResult(pair, "indeterminate", error=str(error) or type(error).__name__)


def _world_body(body):
    if body is None:
        return None
    if isinstance(body, PlacedBody):
        shape = body.shape
        if shape is None or shape.IsNull():
            return None
        if len(body.translation) != 3 or not all(isfinite(value) for value in body.translation):
            raise ValueError("Occurrence translation must have three finite coordinates")
        if body.rotation is not None:
            rows = _rotation_rows(body.rotation)
            transform = gp_Trsf()
            transform.SetValues(*(value for row, offset in zip(rows, body.translation) for value in (*row, offset)))
            shape = shape.Moved(TopLoc_Location(transform))
        elif any(body.translation):
            transform = gp_Trsf()
            transform.SetTranslation(gp_Vec(*body.translation))
            shape = shape.Moved(TopLoc_Location(transform))
    else:
        shape = body
    if shape.IsNull():
        return None
    if not TopExp_Explorer(shape, TopAbs_SOLID).More():
        raise ValueError("Interference requires a closed solid body")
    return shape


def _rotation_rows(rotation):
    if len(rotation) == 9:
        rows = tuple(tuple(rotation[offset:offset + 3]) for offset in (0, 3, 6))
    elif len(rotation) == 3:
        rows = tuple(tuple(row) for row in rotation)
    else:
        raise ValueError("Occurrence rotation must be a row-major 3 by 3 matrix")
    if any(len(row) != 3 or not all(isfinite(value) for value in row) for row in rows):
        raise ValueError("Occurrence rotation must have nine finite coordinates")

    for i, first in enumerate(rows):
        for j, second in enumerate(rows[:i + 1]):
            product = sum(a * b for a, b in zip(first, second))
            if not isclose(product, float(i == j), rel_tol=0, abs_tol=1e-9):
                raise ValueError("Occurrence rotation must be orthonormal")
    (a, b, c), (d, e, f), (g, h, i) = rows
    if a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g) < 0:
        raise ValueError("Occurrence rotation must be right-handed")
    return rows


def _isolated(shape):
    copy = BRepBuilderAPI_Copy(shape, True, False)
    if not copy.IsDone() or copy.Shape().IsNull():
        raise RuntimeError("OCCT could not isolate the interference input")
    return copy.Shape()


def _intersection(first, second):
    arguments = List_TopoDS_Shape()
    arguments.Append(first)
    tools = List_TopoDS_Shape()
    tools.Append(second)
    common = BRepAlgoAPI_Common()
    common.SetArguments(arguments)
    common.SetTools(tools)
    common.SetNonDestructive(True)
    common.SetToFillHistory(False)
    common.SetRunParallel(False)
    common.Build()
    if not common.IsDone():
        raise RuntimeError("OCCT did not complete the interference intersection")
    shape = common.Shape()
    if shape.IsNull():
        raise RuntimeError("OCCT returned a null interference intersection")
    if not TopExp_Explorer(shape, TopAbs_SOLID).More():
        return 0.0
    if not BRepCheck_Analyzer(shape).IsValid():
        raise RuntimeError("OCCT returned an invalid interference intersection")
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, props)
    volume = props.Mass()
    if not isfinite(volume) or volume <= 0:
        raise RuntimeError("OCCT returned a nonpositive intersection solid volume")
    return volume
