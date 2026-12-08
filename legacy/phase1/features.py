"""B-rep features and kernel-backed references for parametric parts."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from math import isclose, isfinite, pi, radians
from types import MappingProxyType
from urllib.parse import quote

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepBuilderAPI import (
    BRepBuilderAPI_Copy,
    BRepBuilderAPI_MakeEdge,
    BRepBuilderAPI_MakeFace,
    BRepBuilderAPI_MakeVertex,
    BRepBuilderAPI_MakeWire,
)
from OCP.BRepFilletAPI import BRepFilletAPI_MakeChamfer, BRepFilletAPI_MakeFillet
from OCP.BRepGProp import BRepGProp
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism, BRepPrimAPI_MakeRevol
from OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher, List_TopoDS_Shape
from OCP.GeomAbs import GeomAbs_Plane
from OCP.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Vec
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.TopoDS import TopoDS

from phase0.geometry import GeometryError, Stage, _bounds, _coordinates, _describe, _number, _properties
from phase0.occt_collections import shape_list_members
from . import native_cancel
from .references import (
    ReferenceOrigin, ReferenceStage, demand_references, descendants, inherit_references, reference_key,
    require_reference, uses_native_history,
)


@dataclass
class _HoleBatchExecution:
    threads: int
    native_builds: int = 0


_hole_batch_execution = ContextVar("hole_batch_execution", default=None)


@contextmanager
def planned_hole_batches(threads):
    """Apply the worker's thread budget only to qualified batches of holes."""
    if type(threads) is not int or threads < 1:
        raise ValueError("A hole batch requires a positive integer thread budget")
    execution = _HoleBatchExecution(threads)
    token = _hole_batch_execution.set(execution)
    try:
        yield execution
    finally:
        _hole_batch_execution.reset(token)


def extrude(corners, height: float, *, point_ids=None, reference_source=None) -> Stage:
    """Extrude a solved, counterclockwise XY polygon in the positive Z direction."""

    _positive(height, "Extrusion height")
    try:
        coordinates, profile, edges = _profile(corners)
        keys, entities = _edge_pairs(point_ids, len(edges))
        with native_cancel.phase("extrusion"):
            operation = BRepPrimAPI_MakePrism(profile, gp_Vec(0, 0, height))
        shape = _result(operation, "extrusion")
        top, bottom = operation.LastShape(), operation.FirstShape()
        lower = tuple(operation.FirstShape(edge) for edge in edges)
        upper = tuple(operation.LastShape(edge) for edge in edges)
        refs = {"face": (top,), "top": (top,), "bottom": (bottom,)}
        top_origin = (ReferenceOrigin(reference_source, "extrude", "top"),)
        origins = {"face": top_origin, "top": top_origin,
                   "bottom": (ReferenceOrigin(reference_source, "extrude", "bottom"),)}
        lower_origins, upper_origins = [], []
        for index, (lower_edge, upper_edge) in enumerate(zip(lower, upper), 1):
            lower_key, upper_key = (
                (f"lower_{index}", f"upper_{index}") if keys is None
                else (f"bottom:{keys[index - 1]}", f"top:{keys[index - 1]}")
            )
            refs[lower_key] = (lower_edge,)
            refs[upper_key] = (upper_edge,)
            if keys is not None:
                endpoints = entities[index - 1]
                lower_origins.append(ReferenceOrigin(reference_source, "extrude", "bottom edge", endpoints))
                upper_origins.append(ReferenceOrigin(reference_source, "extrude", "top edge", endpoints))
                origins[lower_key] = (lower_origins[-1],)
                origins[upper_key] = (upper_origins[-1],)
        for side, indices in _axis_edges(coordinates, keys).items():
            refs[f"{side}_bottom"] = tuple(lower[index] for index in indices)
            refs[f"{side}_top"] = tuple(upper[index] for index in indices)
            if keys is not None:
                origins[f"{side}_bottom"] = tuple(lower_origins[index] for index in indices)
                origins[f"{side}_top"] = tuple(upper_origins[index] for index in indices)
        refs["edge"] = refs["front_bottom"]
        if "front_bottom" in origins:
            origins["edge"] = origins["front_bottom"]
        return _primitive_stage(shape, refs, origins, "extrude")
    except (GeometryError, native_cancel.Requested):
        raise
    except Exception as error:
        raise GeometryError(f"Extrusion failed: {error}") from error


def hole(stage: Stage, x: float, y: float, diameter: float, depth=None, *, face="face", validate=True) -> Stage:
    """Remove a vertical cylindrical hole measured from a named horizontal face."""

    _positive(diameter, "Hole diameter")
    _finite(x, y)
    try:
        top, height = _hole_extent(stage, face, depth)
        return _cut(stage, [_cylinder(x, y, top, height, diameter)], "hole", validate)
    except (GeometryError, native_cancel.Requested):
        raise
    except Exception as error:
        raise GeometryError(f"Hole failed: {error}") from error


def cut_through_holes(stage, holes, top, height):
    """Cut a previously qualified ordered prefix of independent holes."""
    try:
        with native_cancel.phase("cut_preparation"):
            tools = [_cylinder(x, y, top, height, diameter) for x, y, diameter in holes]
        result = _cut(stage, tools, "hole", validate=True, batch=_hole_batch_execution.get())
        if any(len(result.refs[key]) != len(values) for key, values in stage.refs.items()):
            raise GeometryError("Batched holes changed the set of named reference candidates")
        if _shape_index(result.shape, TopAbs_SOLID).Size() != 1:
            raise GeometryError("Batched holes did not leave exactly one solid")
        source_faces = _shape_index(stage.shape, TopAbs_FACE).Size()
        if _shape_index(result.shape, TopAbs_FACE).Size() != source_faces + len(holes):
            raise GeometryError("Batched holes did not produce one wall for each cutter")
        stock = _properties(stage.shape, BRepGProp.VolumeProperties_s).Mass()
        remaining = _properties(result.shape, BRepGProp.VolumeProperties_s).Mass()
        expected = stock - pi * (height - 2) * sum((diameter / 2) ** 2 for _, _, diameter in holes)
        if not isclose(remaining, expected, rel_tol=1e-12, abs_tol=1e-7):
            raise GeometryError("Batched holes did not remove the expected volume")
        return replace(result, ancestry={**result.ancestry, "batched_holes": len(holes)})
    except (GeometryError, native_cancel.Requested):
        raise
    except Exception as error:
        raise GeometryError(f"Hole batch failed: {error}") from error


def pattern(
    stage: Stage, x: float, y: float, diameter: float, count: int, step_x: float, step_y: float,
    depth=None, *, face="face", skip_seed=False, validate=True,
) -> Stage:
    """Cut a linear pattern of holes; ``count`` includes the seed position."""

    _positive(diameter, "Hole diameter")
    _finite(x, y, step_x, step_y)
    if type(count) is not int or count < 1:
        raise GeometryError("Pattern count must be a positive integer")
    if count > 1 and step_x == step_y == 0:
        raise GeometryError("Pattern step must have a direction")

    try:
        top, height = _hole_extent(stage, face, depth)
        tools = [
            _cylinder(x + index * step_x, y + index * step_y, top, height, diameter)
            for index in range(int(skip_seed), count)
        ]
        if not tools:
            return stage
        return _cut(stage, tools, "pattern", validate)
    except (GeometryError, native_cancel.Requested):
        raise
    except Exception as error:
        raise GeometryError(f"Hole pattern failed: {error}") from error


def fillet(stage: Stage, radius: float, *, edge="rear_top", validate=True) -> Stage:
    """Round one uniquely referenced edge with a constant radius."""

    _positive(radius, "Fillet radius")
    return _edge_feature(stage, edge, radius, BRepFilletAPI_MakeFillet, "fillet", validate)


def chamfer(stage: Stage, distance: float, *, edge="edge", validate=True) -> Stage:
    """Bevel one uniquely referenced edge with equal setback distances."""

    _positive(distance, "Chamfer distance")
    return _edge_feature(stage, edge, distance, BRepFilletAPI_MakeChamfer, "chamfer", validate)


def revolve(
    corners, angle_degrees: float, *, axis_origin=(0.0, 0.0), axis_direction=(0.0, 1.0), point_ids=None,
    reference_source=None,
) -> Stage:
    """Revolve a solved XY polygon around an axis in the sketch plane."""

    _positive(angle_degrees, "Revolution angle")
    if angle_degrees > 360:
        raise GeometryError("Revolution angle exceeds 360 degrees")
    _finite(*axis_origin, *axis_direction)
    try:
        _, profile, edges = _profile(corners)
        keys, entities = _edge_pairs(point_ids, len(edges))
        origin = gp_Pnt(*axis_origin, 0)
        direction = gp_Dir(*axis_direction, 0)
        with native_cancel.phase("revolution"):
            operation = BRepPrimAPI_MakeRevol(profile, gp_Ax1(origin, direction), radians(angle_degrees))
        shape = _result(operation, "revolution")
        result_shapes = _shape_index(shape)
        refs = {
            "start": (operation.FirstShape(),),
            "end": (operation.LastShape(),),
        } if angle_degrees < 360 else {}
        origins = {name: (ReferenceOrigin(reference_source, "revolve", name),) for name in refs}
        for index, edge in enumerate(edges, 1):
            key = f"swept_{index}" if keys is None else f"swept:{keys[index - 1]}"
            refs[key] = descendants(shape_list_members(operation.Generated(edge)), TopAbs_FACE, result_shapes)
            if keys is not None:
                origins[key] = (ReferenceOrigin(reference_source, "revolve", "swept face", entities[index - 1]),)
        return _primitive_stage(shape, refs, origins, "revolve", topology=result_shapes)
    except (GeometryError, native_cancel.Requested):
        raise
    except Exception as error:
        raise GeometryError(f"Revolution failed: {error}") from error


def measure(stage: Stage) -> dict:
    """Report geometric diagnostics compatible with phase 0, using OCCT topology maps."""

    shape = stage.shape
    volume = _properties(shape, BRepGProp.VolumeProperties_s)
    surface = _properties(shape, BRepGProp.SurfaceProperties_s)
    references = {}
    for name, candidates in sorted(stage.refs.items()):
        descriptors = [_describe(candidate) for candidate in candidates]
        references[name] = sorted(
            descriptors, key=lambda item: (item["bounds"], item["center"], item["measure"])
        )
    return {
        "valid": native_cancel.valid(shape, "result_validation"),
        "volume": _number(volume.Mass()),
        "surface_area": _number(surface.Mass()),
        "bounds": [_number(value) for value in _bounds(shape)],
        "solids": _shape_index(shape, TopAbs_SOLID).Size(),
        "faces": _shape_index(shape, TopAbs_FACE).Size(),
        "edges": _shape_index(shape, TopAbs_EDGE).Size(),
        "center_of_mass": _coordinates(volume.CentreOfMass()),
        "references": references,
    }


def _profile(corners):
    coordinates = tuple((x, y) for x, y in corners)
    if len(coordinates) < 3 or len(set(coordinates)) != len(coordinates):
        raise GeometryError("An extrusion or revolution needs at least three distinct polygon vertices")
    for x, y in coordinates:
        _finite(x, y)
    origin_x, origin_y = coordinates[0]
    relative = tuple((x - origin_x, y - origin_y) for x, y in coordinates)
    area_twice = sum(x0 * y1 - y0 * x1 for (x0, y0), (x1, y1) in zip(relative, relative[1:] + relative[:1]))
    if not isfinite(area_twice) or area_twice <= 0:
        raise GeometryError("The sketch polygon must have positive area and counterclockwise orientation")

    vertices = tuple(BRepBuilderAPI_MakeVertex(gp_Pnt(x, y, 0)).Vertex() for x, y in coordinates)
    edges = tuple(
        BRepBuilderAPI_MakeEdge(start, end).Edge()
        for start, end in zip(vertices, vertices[1:] + vertices[:1])
    )
    wire = BRepBuilderAPI_MakeWire()
    for edge in edges:
        wire.Add(edge)
    return coordinates, BRepBuilderAPI_MakeFace(wire.Wire()).Face(), edges


def _edge_pairs(point_ids, count):
    if point_ids is None:
        return None, ()
    point_ids = tuple(point_ids)
    if len(point_ids) != count or any(not isinstance(item, str) or not item for item in point_ids):
        raise GeometryError("Provide one nonempty point ID per profile vertex")
    if len(set(point_ids)) != count:
        raise GeometryError("Profile point IDs must be unique")
    entities = tuple(tuple(sorted((start, end))) for start, end in zip(point_ids, point_ids[1:] + point_ids[:1]))
    return tuple("→".join(quote(item, safe="") for item in pair) for pair in entities), entities


def _axis_edges(coordinates, keys):
    xs, ys = zip(*coordinates)
    segments = tuple(zip(coordinates, coordinates[1:] + coordinates[:1]))
    extrema = (("front", 1, min(ys)), ("rear", 1, max(ys)), ("left", 0, min(xs)), ("right", 0, max(xs)))
    result = {}
    for side, axis, coordinate in extrema:
        indices = [
            index for index, segment in enumerate(segments)
            if all(isclose(point[axis], coordinate, rel_tol=0, abs_tol=1e-7) for point in segment)
        ]
        if keys is not None:
            indices.sort(key=keys.__getitem__)
        result[side] = indices
    return result


def _primitive_stage(shape, named, origins, operation, *, topology=None):
    if topology is None:
        topology = _shape_index(shape)
    if any(candidate.IsNull() or not topology.Contains(candidate)
           for candidates in named.values() for candidate in candidates):
        raise GeometryError(f"{operation} did not produce the specified profile references")
    refs = MappingProxyType(dict(sorted(named.items())))
    return ReferenceStage(shape, refs, {"operation": operation, "input_copies": 0}, MappingProxyType(origins))


def _hole_extent(stage, face, depth):
    support = BRepAdaptor_Surface(TopoDS.Face(require_reference(stage, face, TopAbs_FACE)))
    if support.GetType() != GeomAbs_Plane:
        raise GeometryError("Hole support must be planar")
    plane = support.Plane()
    if abs(abs(plane.Axis().Direction().Z()) - 1) > 1e-12:
        raise GeometryError("Hole support must be horizontal")
    top = plane.Location().Z()
    bottom = _bounds(stage.shape)[2]
    if top <= bottom:
        raise GeometryError("Hole support must have material below it")
    if depth is not None:
        _positive(depth, "Hole depth")
    else:
        depth = top - bottom + 1
    return top + 1, depth + 1


def _cylinder(x, y, top, height, diameter):
    axis = gp_Ax2(gp_Pnt(x, y, top), gp_Dir(0, 0, -1))
    return BRepPrimAPI_MakeCylinder(axis, diameter / 2, height).Shape()


def _cut(stage, cutters, label, validate, *, batch=None):
    body, refs = _isolate(stage, label)
    arguments = List_TopoDS_Shape()
    arguments.Append(body)
    tools = List_TopoDS_Shape()
    for cutter in cutters:
        tools.Append(cutter)
    operation = BRepAlgoAPI_Cut()
    operation.SetArguments(arguments)
    operation.SetTools(tools)
    operation.SetToFillHistory(True)
    operation.SetNonDestructive(True)
    parallel = batch is not None and batch.threads > 1
    operation.SetRunParallel(parallel)
    if batch is not None and operation.RunParallel() != parallel:
        raise GeometryError("OCCT did not apply the planned hole batch mode")
    native_cancel.build_cut(operation, "cut")
    if batch is not None:
        batch.native_builds += 1
    shape = _result(operation, label, validate)
    with native_cancel.phase("cut_history"):
        return _finish_history(stage, refs, operation, shape, label)


def _edge_feature(stage, edge, distance, algorithm, label, validate):
    original = require_reference(stage, edge, TopAbs_EDGE)
    try:
        body, refs = _isolate(stage, label)
        operation = algorithm(body)
        copied = refs.ModifiedShape(original) if isinstance(refs, BRepBuilderAPI_Copy) else refs[reference_key(edge)][0]
        if copied.IsNull():
            raise GeometryError(f"Could not resolve {edge!r} in isolated {label} input")
        operation.Add(distance, TopoDS.Edge(copied))
        with native_cancel.phase(label):
            operation.Build()
        shape = _result(operation, label, validate)
        with native_cancel.phase(f"{label}_history"):
            return _finish_history(stage, refs, operation, shape, label)
    except (GeometryError, native_cancel.Requested):
        raise
    except Exception as error:
        raise GeometryError(f"{label.capitalize()} failed: {error}") from error


def _isolate(stage, label):
    with native_cancel.phase(f"{label}_copy"):
        copy = BRepBuilderAPI_Copy(stage.shape, True, False)
    body = _result(copy, f"{label} input copy", validate=False)
    if uses_native_history():
        return body, copy
    refs = {
        name: tuple(copy.ModifiedShape(candidate) for candidate in candidates)
        for name, candidates in stage.refs.items()
    }
    return body, refs


def _finish_history(stage, isolated, operation, shape, label):
    topology = _shape_index(shape)
    if isinstance(isolated, BRepBuilderAPI_Copy):
        return demand_references(stage, isolated, operation, shape, topology, label)
    return inherit_references(stage, isolated, operation, shape, topology, label)


def _shape_index(shape, kind=None):
    result = IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher()
    if kind is None:
        TopExp.MapShapes_s(shape, result)
    else:
        TopExp.MapShapes_s(shape, kind, result)
    return result


def _result(operation, label, validate=True):
    if not operation.IsDone():
        raise GeometryError(f"OCCT did not complete {label}")
    shape = operation.Shape()
    if shape.IsNull() or not TopExp_Explorer(shape, TopAbs_SOLID).More():
        raise GeometryError(f"OCCT returned no solid for {label}")
    if validate and not native_cancel.valid(shape, f"{label}_validation"):
        raise GeometryError(f"OCCT returned invalid geometry for {label}")
    return shape


def _finite(*values):
    if not all(isfinite(value) for value in values):
        raise GeometryError("Feature parameters must be finite")


def _positive(value, label):
    if not isfinite(value) or value <= 0:
        raise GeometryError(f"{label} must be finite and positive")
