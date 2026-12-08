"""Exact orthographic B-rep projections and associative drawing witnesses."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from math import asin, ceil, hypot, isfinite, sqrt
from multiprocessing import current_process
from time import perf_counter_ns
from typing import Callable

from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Section
from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy, BRepBuilderAPI_MakeFace
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepLib import BRepLib
from OCP.BRepPrimAPI import BRepPrimAPI_MakeHalfSpace
from OCP.GCPnts import GCPnts_UniformDeflection
from OCP.GeomAbs import GeomAbs_Circle, GeomAbs_Line
from OCP.HLRAlgo import HLRAlgo_Projector
from OCP.HLRBRep import HLRBRep_Algo, HLRBRep_HLRToShape
from OCP.TopAbs import TopAbs_EDGE, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS
from OCP.collections import List_TopoDS_Shape
from OCP.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt, gp_Trsf

from phase0.geometry import _bounds
from phase1.native_cancel import Requested, phase
from phase1.planner import DEFAULT_SCRATCH_BYTES, Planner, PlannerCancelled, PlannerError, local_plan
from phase1.planner_worker import _serve
from phase2.joints import Pose, _proper_rotation, transform_point
from phase2.storage import decode_body, encode_body


class DrawingError(ValueError):
    """An exact vector view or associative dimension could not be produced."""


class DrawingCancelled(DrawingError):
    """An obsolete view or drawing batch was cancelled before publication."""


class UnresolvedAnchor(DrawingError):
    """The named dimension witness is absent from the pinned model."""


class AmbiguousAnchor(DrawingError):
    """The named dimension witness has multiple descendants in the pinned model."""


@dataclass(frozen=True)
class DrawingOccurrence:
    id: str
    definition_key: str | tuple[str, ...]
    pose: Pose
    bounds: tuple[float, ...]
    # Optional exact named local witnesses. Multiple candidates remain ambiguous.
    anchors: tuple[tuple[str, tuple[tuple[float, float, float], ...]], ...] = ()


@dataclass(frozen=True)
class DrawingSource:
    revision: str | int
    occurrences: tuple[DrawingOccurrence, ...]
    shape_for: Callable


@dataclass(frozen=True)
class Section:
    point: tuple[float, float, float]
    normal: tuple[float, float, float]


@dataclass(frozen=True)
class ViewSpec:
    id: str
    # The direction goes from the viewer towards the part; up is world-space.
    direction: tuple[float, float, float]
    up: tuple[float, float, float]
    scope: tuple[str, ...] | None = None
    scale: float = 1.0
    origin: tuple[float, float] = (0.0, 0.0)
    hidden: bool = True
    section: Section | None = None
    parent: str | None = None
    deflection_mm: float = 0.01
    tangent_edges: bool = False
    model_origin: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass(frozen=True)
class Anchor:
    occurrence: str | None = None
    role: str = "datum"
    point: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass(frozen=True)
class DimensionSpec:
    id: str
    view_id: str
    first: Anchor
    second: Anchor
    axis: str = "x"


@dataclass(frozen=True)
class Polyline:
    points: tuple[tuple[float, float], ...]
    kind: str


@dataclass(frozen=True)
class ViewResult:
    id: str
    lines: tuple[Polyline, ...]
    scope: tuple[str, ...]
    deflection_mm: float
    scale: float
    origin: tuple[float, float]
    parent: str | None
    section: bool


@dataclass(frozen=True)
class DimensionResult:
    id: str
    view_id: str
    value: float
    first: tuple[float, float]
    second: tuple[float, float]
    axis: str
    label: str


@dataclass(frozen=True)
class DrawingResult:
    revision: str | int
    views: dict[str, ViewResult]
    dimensions: dict[str, DimensionResult]
    reused_views: tuple[str, ...]
    reused_dimensions: tuple[str, ...]
    profile: dict
    _geometry: dict = field(repr=False, compare=False)
    _view_keys: dict = field(repr=False, compare=False)
    _dimension_keys: dict = field(repr=False, compare=False)

    @property
    def recomputed_views(self):
        reused = set(self.reused_views)
        return tuple(name for name in self.views if name not in reused)

    def data(self):
        return {"revision": self.revision, "views": {key: asdict(view) for key, view in self.views.items()},
                "dimensions": {key: asdict(dimension) for key, dimension in self.dimensions.items()},
                "reused_views": self.reused_views, "recomputed_views": self.recomputed_views,
                "reused_dimensions": self.reused_dimensions, "profile": self.profile}


_AXES = {"x": 0, "y": 1, "z": 2}
_EXTREMA = {f"{mode}_{axis}": (index, mode == "max") for mode in ("min", "max")
            for axis, index in _AXES.items()}
_IDENTITY = Pose()
_ZERO = (0.0, 0.0, 0.0)
_MIN_PLANNED_PROJECTIONS = 8
_MAX_PROJECTION_SLOTS = 4


def _checkpoint(cancel):
    if cancel is not None and cancel():
        raise DrawingCancelled("Drawing regeneration cancelled")


def _name_map(items, label):
    result = {}
    for item in items:
        if not isinstance(item.id, str) or not item.id or item.id in result:
            raise DrawingError(f"Invalid or duplicate {label} ID {item.id!r}")
        result[item.id] = item
    return result


def _numeric_tuple(values, size, label):
    try:
        result = tuple(float(value) for value in values)
        if len(result) == size and all(isfinite(value) for value in result):
            return result
    except (TypeError, ValueError, OverflowError):
        pass
    raise DrawingError(f"{label} needs {size} finite coordinates")


def _unit(values, label):
    vector = _numeric_tuple(values, 3, label)
    length = hypot(*vector)
    if length < 1e-12:
        raise DrawingError(f"{label} has zero length")
    return tuple(value / length for value in vector)


def _cross(a, b):
    x, y, z = a
    u, v, w = b
    return y*w - z*v, z*u - x*w, x*v - y*u


def _dot(a, b):
    return sum(value * axis for value, axis in zip(a, b, strict=True))


def _basis(view):
    inward = _unit(view.direction, "view direction")
    normal = tuple(-axis for axis in inward)
    right = _unit(_cross(_unit(view.up, "view up"), normal), "projected view right")
    return right, _cross(normal, right), normal


def _projection(point, basis):
    return _dot(point, basis[0]), _dot(point, basis[1])


def _page(point, view):
    return tuple(offset + value * view.scale for offset, value in zip(view.origin, point, strict=True))


def _relative_to(point, origin):
    return tuple(value - offset for value, offset in zip(point, origin, strict=True))


def project(view, world_point):
    """Project a world point to millimetres on the view's sheet, y up."""
    view = _normalized_view(view)
    point = _numeric_tuple(world_point, 3, "world point")
    return _page(_projection(_relative_to(point, view.model_origin), _basis(view)), view)


def _placed(shape, pose):
    if pose == _IDENTITY:
        return shape
    transform = gp_Trsf()
    transform.SetValues(*(value for row, offset in zip(range(3), pose.translation, strict=True)
                          for value in (*pose.rotation[row * 3:row * 3 + 3], offset)))
    return shape.Moved(TopLoc_Location(transform))


def _isolated(shape):
    copy = BRepBuilderAPI_Copy(shape, True, False)
    if not copy.IsDone() or copy.Shape().IsNull():
        raise DrawingError("OCCT could not isolate drawing input geometry")
    return copy.Shape()


def _parts(placed, section, basis, cancel):
    if section is None:
        return placed, ()
    point = _numeric_tuple(section.point, 3, "section point")
    normal = _unit(section.normal, "section normal")
    view_normal = basis[2]
    orientation = _dot(view_normal, normal)
    if abs(abs(orientation) - 1) > 1e-9:
        raise DrawingError("An orthographic section must look perpendicular to its cutting plane")
    inward = normal if orientation < 0 else tuple(-axis for axis in normal)
    plane = gp_Pln(gp_Pnt(*point), gp_Dir(*normal))
    far_side = gp_Pnt(*(coordinate + axis for coordinate, axis in zip(point, inward, strict=True)))
    tool = BRepPrimAPI_MakeHalfSpace(BRepBuilderAPI_MakeFace(plane).Face(), far_side).Solid()
    clipped, cut_edges = [], []
    for body in placed:
        _checkpoint(cancel)
        args = List_TopoDS_Shape()
        args.Append(body)
        tools = List_TopoDS_Shape()
        tools.Append(tool)
        clip = BRepAlgoAPI_Common()
        clip.SetArguments(args)
        clip.SetTools(tools)
        clip.SetNonDestructive(True)
        clip.SetRunParallel(False)
        clip.Build()
        if not clip.IsDone() or clip.Shape().IsNull():
            raise DrawingError("OCCT could not clip a solid to the section half-space")
        if not TopExp_Explorer(clip.Shape(), TopAbs_SOLID).More():
            continue
        clipped.append(clip.Shape())
        cut = BRepAlgoAPI_Section(body, plane, False)
        cut.SetNonDestructive(True)
        cut.SetRunParallel(False)
        cut.Build()
        if not cut.IsDone():
            raise DrawingError("OCCT could not intersect a body with the section plane")
        if not cut.Shape().IsNull():
            cut_edges.append(cut.Shape())
    return tuple(clipped), tuple(cut_edges)


def _curve_parameters(curve, deflection):
    first, last = curve.FirstParameter(), curve.LastParameter()
    kind = curve.GetType()
    if kind == GeomAbs_Line:
        return first, last
    if kind == GeomAbs_Circle:
        radius = curve.Circle().Radius()
        if radius <= 0:
            raise DrawingError("Invalid projected circle radius")
        # A chord subtending 4 asin(sqrt(d/(2r))) has sagitta d.
        increment = 4 * asin(sqrt(min(1.0, deflection / (2 * radius))))
        count = max(2, ceil(abs(last - first) / increment))
        if count > 50_000:
            raise DrawingError("Projected circular curve exceeds its vector sampling budget")
        return tuple(first + (last - first) * i / count for i in range(count + 1))
    algorithm = GCPnts_UniformDeflection(curve, deflection * 0.5, first, last, True)
    if not algorithm.IsDone() or algorithm.NbPoints() > 50_001:
        raise DrawingError("OCCT could not sample the projected curve within the configured deflection")
    return tuple(algorithm.Parameter(i) for i in range(1, algorithm.NbPoints() + 1))


def _read_edges(shape, kind, deflection, basis=None):
    if shape.IsNull():
        return ()
    BRepLib.BuildCurves3d_s(shape)
    explorer = TopExp_Explorer(shape, TopAbs_EDGE)
    result = []
    while explorer.More():
        edge = TopoDS.Edge(explorer.Current())
        explorer.Next()
        if BRep_Tool.Degenerated_s(edge):
            continue
        curve = BRepAdaptor_Curve(edge)
        vertices = []
        for parameter in _curve_parameters(curve, deflection):
            point = curve.Value(parameter).Coord()
            projected = point[:2] if basis is None else _projection(point, basis)
            vector = tuple(round(value, 10) + 0.0 for value in projected)
            if not vertices or vector != vertices[-1]:
                vertices.append(vector)
        if len(vertices) >= 2:
            result.append(Polyline(tuple(vertices), kind))
    return tuple(result)


def _line_key(points):
    return min(points, points[::-1])


# Model-space tolerance for coincident projected segments. This is independent
# of the exported chord tolerance, which must not hide distinct nearby lines.
_COINCIDENCE_MM = 1e-7
_DIRECTION_BINS = 10_000


def _direction_key(x, y):
    return round(x * _DIRECTION_BINS), round(y * _DIRECTION_BINS)


def _covering_segments(lines, cancel):
    index = defaultdict(list)
    for line in lines:
        for position, (start, end) in enumerate(zip(line.points, line.points[1:])):
            if position % 256 == 0:
                _checkpoint(cancel)
            dx, dy = end[0] - start[0], end[1] - start[1]
            length = hypot(dx, dy)
            if length > _COINCIDENCE_MM:
                i, j = _direction_key(dx / length, dy / length)
                index[i, j].append((start, end))
                index[-i, -j].append((start, end))
    return index


def _uncovered_segment(start, end, index, cancel):
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    length = hypot(dx, dy)
    if length <= _COINCIDENCE_MM:
        return ((start, end),)
    u, v = dx / length, dy / length
    i, j = _direction_key(u, v)
    cuts = []
    for row in range(i - 1, i + 2):
        for column in range(j - 1, j + 2):
            for position, (a, b) in enumerate(index.get((row, column), ())):
                if position % 256 == 0:
                    _checkpoint(cancel)
                ax, ay = a[0] - x, a[1] - y
                bx, by = b[0] - x, b[1] - y
                if max(abs(u * ay - v * ax), abs(u * by - v * bx)) > _COINCIDENCE_MM:
                    continue
                first, last = sorted((u * ax + v * ay, u * bx + v * by))
                first, last = max(0, first), min(length, last)
                if last - first > _COINCIDENCE_MM:
                    cuts.append((first, last))
    if not cuts:
        return ((start, end),)

    def point(t):
        return round(x + u * t, 10) + 0.0, round(y + v * t, 10) + 0.0

    remaining = []
    cursor = 0
    for first, last in sorted(cuts):
        if first - cursor > _COINCIDENCE_MM:
            remaining.append((start if cursor == 0 else point(cursor), point(first)))
        cursor = max(cursor, last)
    if length - cursor > _COINCIDENCE_MM:
        remaining.append((point(cursor), end))
    return remaining


def _uncovered_line(line, index, cancel):
    points = []
    for position, (start, end) in enumerate(zip(line.points, line.points[1:])):
        if position % 256 == 0:
            _checkpoint(cancel)
        for first, last in _uncovered_segment(start, end, index, cancel):
            if points and points[-1] != first:
                yield Polyline(tuple(points), line.kind)
                points = []
            if not points:
                points.append(first)
            points.append(last)
    if points:
        yield Polyline(tuple(points), line.kind)


def _assemble_lines(lines, cancel=None):
    # A higher layer masks hidden geometry on the same support even when OCCT
    # splits the edges differently, or samples an end-on circle on that line.
    priorities = {"hidden": 0, "visible": 1, "section": 2}
    merged = {}
    for line in lines:
        key = _line_key(line.points)
        old = merged.get(key)
        if old is None or priorities[line.kind] > priorities[old]:
            merged[key] = line.kind
    front = tuple(Polyline(points, kind) for points, kind in merged.items() if kind != "hidden")
    hidden = tuple(points for points, kind in merged.items() if kind == "hidden")
    ordered_front = tuple(sorted(front, key=lambda line: (priorities[line.kind], line.points)))
    if not hidden:
        return ordered_front
    index = _covering_segments(front, cancel)
    clipped = set()
    for points in hidden:
        _checkpoint(cancel)
        clipped.update(_line_key(line.points) for line in _uncovered_line(Polyline(points, "hidden"), index, cancel))
    return tuple(Polyline(points, "hidden") for points in sorted(clipped)) + ordered_front


def _hlr(shapes, basis, view, deflection, cancel):
    solids, section = _parts(shapes, view.section, basis, cancel)
    if not solids:
        return ()
    right, _, normal = basis
    algorithm = HLRBRep_Algo()
    algorithm.Projector(HLRAlgo_Projector(gp_Ax2(gp_Pnt(*_ZERO), gp_Dir(*normal), gp_Dir(*right))))
    for shape in solids:
        algorithm.Add(shape)
    _checkpoint(cancel)
    with phase('drawing_hlr'):
        algorithm.Update()
        algorithm.Hide()
    _checkpoint(cancel)
    result = HLRBRep_HLRToShape(algorithm)
    lines = []
    categories = [("visible", (result.VCompound, result.OutLineVCompound))]
    if view.hidden:
        categories.append(("hidden", (result.HCompound, result.OutLineHCompound)))
    if view.tangent_edges:
        categories.append(("visible", (result.Rg1LineVCompound,)))
        if view.hidden:
            categories.append(("hidden", (result.Rg1LineHCompound,)))
    for kind, extractors in categories:
        for extract in extractors:
            lines.extend(_read_edges(extract(), kind, deflection))
    for shape in section:
        lines.extend(_read_edges(shape, "section", deflection, basis))
    return _assemble_lines(lines, cancel)


def _project_exact(context, shape_for, basis, view, deflection, cancel=None):
    placed = []
    try:
        for shape_key, translation, rotation in context:
            _checkpoint(cancel)
            placed.append(_placed(_isolated(shape_for(shape_key)), Pose(translation, rotation)))
        return _hlr(tuple(placed), basis, view, deflection, cancel)
    except (DrawingError, Requested):
        raise
    except Exception as error:
        raise DrawingError(f"Exact projection failed for view {view.id!r}: {error}") from error


def _projection_worker(_threads):
    def run(payload, announce, *, cancel=None):
        context, encoded, basis, view, deflection = payload
        started = announce()
        shapes = {}

        def shape_for(key):
            if key not in shapes:
                shapes[key] = decode_body(*encoded[key])[0]
            return shapes[key]

        lines = _project_exact(context, shape_for, basis, view, deflection, cancel)
        return {"lines": lines, "projection_ms": (perf_counter_ns() - started) / 1e6}

    return run


def _serve_projections(connection, threads, cpus):
    _serve(connection, threads, cpus, _projection_worker, stateless_cancel_errors=(DrawingCancelled,))


def _projection_plan():
    return local_plan(_MAX_PROJECTION_SLOTS, prefer_last=True)


def _projection_scratch_bytes(payload):
    _, encoded, _, _, _ = payload
    return DEFAULT_SCRATCH_BYTES + 8 * sum(len(blob) for blob, _ in encoded.values())


@contextmanager
def drawing_planner():
    """Warm isolated HLR slots outside a drawing action where possible."""
    settings = _projection_plan()
    if settings.mode == 'inline' or current_process().daemon:
        yield False
        return
    with Planner(slots=settings.slots, threads_per_job=settings.threads_per_job, cpus=settings.cpus,
                 worker_target=_serve_projections, job_timeout=None, scratch_bytes=_projection_scratch_bytes) as planner:
        try:
            yield planner
        finally:
            planner.close(abort_running=True)


def _projection_results(jobs, load_shape, planner, cancel):
    _checkpoint(cancel)
    if planner is None and len(jobs) >= _MIN_PLANNED_PROJECTIONS:
        with drawing_planner() as active:
            return _projection_results(jobs, load_shape, active, cancel)
    if planner is False or planner is None or len(jobs) < _MIN_PLANNED_PROJECTIONS:
        outputs = {}
        for key, (context, basis, view, deflection) in jobs.items():
            started = perf_counter_ns()
            lines = _project_exact(context, load_shape, basis, view, deflection, cancel)
            outputs[key] = {"lines": lines, "projection_ms": (perf_counter_ns() - started) / 1e6}
        return outputs, 0

    encoded = {}

    def payloads():
        for context, basis, view, deflection in jobs.values():
            definitions = {}
            for definition, _, _ in context:
                _checkpoint(cancel)
                if definition not in encoded:
                    encoded[definition] = encode_body(load_shape(definition))
                definitions[definition] = encoded[definition]
            yield context, definitions, basis, view, deflection

    try:
        outputs = planner.map_jobs(payloads(), cancel=cancel)
    except PlannerCancelled as error:
        raise DrawingCancelled("Drawing regeneration cancelled") from error
    except PlannerError as error:
        detail = str(error).strip().rsplit('\n', 1)[-1] or type(error).__name__
        raise DrawingError(f"Exact projection worker failed: {detail}") from error
    _checkpoint(cancel)
    slots = getattr(planner, 'projection_slots', None)
    return dict(zip(jobs, outputs, strict=True)), slots if slots is not None else len(planner.workers)


def _normalized_view(view):
    if not isfinite(view.scale) or view.scale <= 0 or not isfinite(view.deflection_mm) or view.deflection_mm < 1e-8:
        raise DrawingError(f"Invalid scale or sheet deflection in view {view.id}")
    section = view.section
    if section is not None:
        section = Section(_numeric_tuple(section.point, 3, "section point"), _unit(section.normal, "section normal"))
    return replace(view, direction=_unit(view.direction, "view direction"), up=_unit(view.up, "view up"),
                   origin=_numeric_tuple(view.origin, 2, "sheet origin"), section=section,
                   model_origin=_numeric_tuple(view.model_origin, 3, "model origin"))


def resolve_view_scopes(views, occurrences):
    """Resolve each view's occurrence IDs, including inheritance across sheets."""
    scopes = {}
    visited = set()
    all_ids = tuple(sorted(occurrences))

    def find(key):
        if key in scopes:
            return scopes[key]
        if key not in views or key in visited:
            raise DrawingError(f"Unknown or cyclic projected-view parent {key!r}")
        visited.add(key)
        view = views[key]
        parent_scope = find(view.parent) if view.parent is not None else all_ids
        scope = parent_scope if view.scope is None else tuple(sorted(set(view.scope)))
        if any(identifier not in occurrences for identifier in scope):
            raise DrawingError(f"View {key} references an occurrence missing from this revision")
        scopes[key] = scope
        visited.remove(key)
        return scope

    for key in views:
        find(key)
    return scopes


def _local_inputs(scope, origin, occurrences):
    items = []
    for identifier in scope:
        item = occurrences[identifier]
        key = item.definition_key
        if not isinstance(key, str) and not (isinstance(key, tuple) and all(isinstance(token, str) for token in key)):
            raise DrawingError(f"Occurrence {identifier} has no immutable definition key")
        translation = _numeric_tuple(item.pose.translation, 3, "occurrence translation")
        rotation = tuple(item.pose.rotation)
        if rotation != _IDENTITY.rotation and not _proper_rotation(rotation):
            raise DrawingError(f"Occurrence {identifier} has no proper rotation")
        items.append((key, _relative_to(translation, origin), rotation))
    return tuple(sorted(items, key=lambda item: ((item[0],) if isinstance(item[0], str) else item[0],
                                                 item[1], item[2])))


def _anchor_key(anchor, occurrences):
    if anchor.occurrence is None:
        return anchor.role, _numeric_tuple(anchor.point, 3, "datum")
    occurrence = occurrences.get(anchor.occurrence)
    if occurrence is None:
        raise UnresolvedAnchor(f"Dimension refers to missing occurrence {anchor.occurrence!r}")
    return (anchor.occurrence, anchor.role, _numeric_tuple(anchor.point, 3, "dimension witness"),
            occurrence.definition_key, occurrence.pose, occurrence.anchors)


def _world_anchor(anchor, occurrences, load_shape, exact_bounds, scope):
    if anchor.occurrence is None:
        if anchor.role not in ("datum", "point", "origin"):
            raise UnresolvedAnchor(f"World witness has no role {anchor.role!r}")
        return _numeric_tuple(anchor.point, 3, "world datum")
    occurrence = occurrences.get(anchor.occurrence)
    if occurrence is None or anchor.occurrence not in scope:
        raise UnresolvedAnchor(f"Dimension occurrence {anchor.occurrence!r} does not belong to the view")
    if anchor.role in ("datum", "point", "origin"):
        return transform_point(occurrence.pose, _numeric_tuple(anchor.point, 3, "occurrence datum"))
    if anchor.role in _EXTREMA:
        # An extrema witness is a geometric support datum in the occurrence's exact local AABB.
        # It is independent of the display mesh and distinct from a named topological candidate.
        identifier = occurrence.definition_key
        if identifier not in exact_bounds:
            exact_bounds[identifier] = _bounds(load_shape(identifier))
        bounds = exact_bounds[identifier]
        coordinate, use_max = _EXTREMA[anchor.role]
        point = [(bounds[axis] + bounds[axis + 3]) / 2 for axis in range(3)]
        point[coordinate] = bounds[coordinate + (3 if use_max else 0)]
        return transform_point(occurrence.pose, point)

    candidates = [point for name, points in occurrence.anchors if name == anchor.role for point in points]
    if not candidates:
        raise UnresolvedAnchor(f"Occurrence {anchor.occurrence!r} has no witness for role {anchor.role!r}")
    if len(candidates) > 1:
        raise AmbiguousAnchor(f"Occurrence {anchor.occurrence!r}, role {anchor.role!r} has {len(candidates)} witnesses")
    return transform_point(occurrence.pose, _numeric_tuple(candidates[0], 3, "named witness"))


def _dimension_result(spec, view, basis, occurrences, scope, load_shape, exact_bounds):
    witnesses = tuple(_projection(_relative_to(_world_anchor(anchor, occurrences, load_shape, exact_bounds, scope),
                                                view.model_origin), basis)
                      for anchor in (spec.first, spec.second))
    axis = _AXES[spec.axis]
    value = round(abs(witnesses[1][axis] - witnesses[0][axis]), 10) + 0.0
    label = f"{value:.6f}".rstrip("0").rstrip(".")
    return DimensionResult(spec.id, spec.view_id, value, _page(witnesses[0], view), _page(witnesses[1], view),
                           spec.axis, label)


def evaluate_drawing(source, views, dimensions=(), *, previous=None, cancel=None, planner=None):
    """Build all requested outputs from one pinned source revision.

    The resolver returns a closed exact B-rep for each immutable definition key.
    A scope is explicit model visibility. All scoped bodies participate in HLR,
    including possible occluders. Projected views inherit a parent's scope when
    they leave it implicit. Native curves are emitted as controlled polylines in
    paper units. Exact HLR runs once per distinct local geometry and view key.
    Pass a warm drawing planner, or ``False`` for an explicit serial evaluation.
    """
    started = perf_counter_ns()
    _checkpoint(cancel)
    occurrences = _name_map(source.occurrences, "occurrence")
    specifications = {identifier: _normalized_view(view) for identifier, view in _name_map(views, "view").items()}
    scopes = resolve_view_scopes(specifications, occurrences)
    dimensions = _name_map(dimensions, "dimension")
    shapes, local_inputs, exact_bounds = {}, {}, {}

    def load_shape(identifier):
        if identifier not in shapes:
            _checkpoint(cancel)
            try:
                shape = source.shape_for(identifier)
            except DrawingCancelled:
                raise
            except Exception as error:
                raise DrawingError(f"Missing exact geometry {identifier!r}: {error}") from error
            if (shape is None or shape.IsNull() or not TopExp_Explorer(shape, TopAbs_SOLID).More() or
                    not BRepCheck_Analyzer(shape).IsValid()):
                raise DrawingError(f"Exact drawing needs valid closed solids for {identifier!r}")
            shapes[identifier] = shape
        return shapes[identifier]

    results, witnesses, geometry, view_keys, dimension_keys, bases = {}, {}, {}, {}, {}, {}
    reused_views, reused_dimensions, profile_views, profile_dimensions = [], [], {}, {}
    jobs, presentation_data = {}, {}
    geometry_hits = 0
    for identifier, view in specifications.items():
        _checkpoint(cancel)
        view_start = perf_counter_ns()
        basis = bases[identifier] = _basis(view)
        scope = scopes[identifier]
        context_key = scope, view.model_origin
        if context_key not in local_inputs:
            local_inputs[context_key] = _local_inputs(scope, view.model_origin, occurrences)
        context = local_inputs[context_key]
        section = view.section
        if section is not None:
            section = replace(section, point=_relative_to(section.point, view.model_origin))
        deflection = view.deflection_mm / view.scale
        if not isfinite(deflection) or deflection <= 0:
            raise DrawingError(f"View {identifier} has an invalid geometric deflection")
        key = basis, section, view.hidden, view.tangent_edges, deflection, context
        presentation = key, scope, view.scale, view.origin, view.parent, view.deflection_mm
        view_keys[identifier] = presentation
        geometry_reused = True
        if key not in geometry and key not in jobs:
            if previous is not None and key in previous._geometry:
                geometry[key] = previous._geometry[key]
            else:
                jobs[key] = context, basis, replace(view, section=section), deflection
                geometry_reused = False
        geometry_hits += geometry_reused
        layout_reused = previous is not None and previous._view_keys.get(identifier) == presentation
        presentation_data[identifier] = key, scope, section is not None, layout_reused
        profile_views[identifier] = {"wall_ms": (perf_counter_ns() - view_start) / 1e6,
                                     "geometry_reused": geometry_reused, "layout_reused": layout_reused,
                                     "scoped_occurrences": len(scope)}

    projections, slots = _projection_results(jobs, load_shape, planner, cancel)
    geometry.update((key, result['lines']) for key, result in projections.items())
    for identifier, view in specifications.items():
        _checkpoint(cancel)
        view_start = perf_counter_ns()
        key, scope, section, layout_reused = presentation_data[identifier]
        if layout_reused:
            results[identifier] = previous.views[identifier]
            reused_views.append(identifier)
        else:
            drawing_lines = tuple(Polyline(tuple(_page(point, view) for point in line.points), line.kind)
                                  for line in geometry[key])
            results[identifier] = ViewResult(identifier, drawing_lines, scope, view.deflection_mm,
                                             view.scale, view.origin, view.parent, section)
        profile_view = profile_views[identifier]
        profile_view['wall_ms'] += (perf_counter_ns() - view_start) / 1e6
        if not profile_view['geometry_reused']:
            profile_view['projection_ms'] = projections[key]['projection_ms']

    for identifier, spec in dimensions.items():
        _checkpoint(cancel)
        witness_start = perf_counter_ns()
        if spec.view_id not in specifications or spec.axis not in ("x", "y"):
            raise DrawingError(f"Invalid view or axis for dimension {identifier!r}")
        view, scope = specifications[spec.view_id], scopes[spec.view_id]
        basis = bases[spec.view_id]
        if any(anchor.occurrence is not None and anchor.occurrence not in scope for anchor in (spec.first, spec.second)):
            raise UnresolvedAnchor(f"Dimension {identifier!r} refers outside the exact view scope")
        signature = (spec.view_id, spec.axis, basis, view.origin, view.scale, view.model_origin,
                     _anchor_key(spec.first, occurrences), _anchor_key(spec.second, occurrences))
        dimension_keys[identifier] = signature
        reused = previous is not None and previous._dimension_keys.get(identifier) == signature
        if reused:
            witnesses[identifier] = previous.dimensions[identifier]
            reused_dimensions.append(identifier)
        else:
            witnesses[identifier] = _dimension_result(spec, view, basis, occurrences, scope, load_shape, exact_bounds)
        profile_dimensions[identifier] = {"wall_ms": (perf_counter_ns() - witness_start) / 1e6, "reused": reused}
    _checkpoint(cancel)
    profile = {"wall_ms": (perf_counter_ns() - started) / 1e6, "views": profile_views,
               "dimensions": profile_dimensions, "hlr_calls": len(jobs),
               "planner_mode": 'process' if slots else 'inline', "planner_slots": slots or 1,
               "planner_jobs": len(jobs) if slots else 0,
               "geometry_cache_hits": geometry_hits, "unique_shapes_loaded": len(shapes)}
    return DrawingResult(source.revision, results, witnesses, tuple(reused_views), tuple(reused_dimensions),
                         profile, geometry, view_keys, dimension_keys)
