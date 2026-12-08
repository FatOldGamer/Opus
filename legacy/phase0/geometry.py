"""Exact B-rep operations and persistent-reference evidence for the phase 0 fixture."""

from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType
from typing import Mapping

from OCP.Bnd import Bnd_Box
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Splitter
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepBuilderAPI import (
    BRepBuilderAPI_Copy,
    BRepBuilderAPI_MakeEdge,
    BRepBuilderAPI_MakeFace,
    BRepBuilderAPI_MakeWire,
)
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
from OCP.BRepGProp import BRepGProp
from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
from OCP.collections import List_TopoDS_Shape
from OCP.GProp import GProp_GProps
from OCP.gp import gp_Ax2, gp_Dir, gp_Pln, gp_Pnt, gp_Vec
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS, TopoDS_Shape

from .occt_collections import shape_list_members


DEPTH = 24.0
HEIGHT = 10.0
HOLE_Y = 8.0
HOLE_RADIUS = 2.0


class GeometryError(RuntimeError):
    """The input or OCCT result is unsuitable for an exact model update."""


@dataclass(frozen=True)
class Stage:
    """One exact body and all kernel-supported candidates for its named references."""

    shape: TopoDS_Shape
    refs: Mapping[str, tuple[TopoDS_Shape, ...]]
    ancestry: dict = field(default_factory=dict)


def extrude(width: float) -> Stage:
    if not isfinite(width) or width <= 0:
        raise GeometryError("Profile width must be finite and positive")

    try:
        points = (
            gp_Pnt(0, 0, 0),
            gp_Pnt(width, 0, 0),
            gp_Pnt(width, DEPTH, 0),
            gp_Pnt(0, DEPTH, 0),
        )
        edges = tuple(
            BRepBuilderAPI_MakeEdge(start, end).Edge()
            for start, end in zip(points, points[1:] + points[:1])
        )
        wire = BRepBuilderAPI_MakeWire()
        for edge in edges:
            wire.Add(edge)
        face = BRepBuilderAPI_MakeFace(wire.Wire()).Face()
        prism = BRepPrimAPI_MakePrism(face, gp_Vec(0, 0, HEIGHT))
        shape = _built_shape(prism, "extrude")
        refs = {"face": (prism.LastShape(),), "edge": (prism.FirstShape(edges[0]),)}
        for candidates in refs.values():
            for candidate in candidates:
                if candidate.IsNull() or not _contains(shape, candidate):
                    raise GeometryError("Extrusion did not preserve its named profile outputs")
        return Stage(shape, MappingProxyType(refs), {"operation": "extrude"})
    except GeometryError:
        raise
    except Exception as error:
        raise GeometryError(f"Extrusion failed: {error}") from error


def cut(stage: Stage, hole_x: float) -> Stage:
    if not isfinite(hole_x):
        raise GeometryError("Hole location must be finite")

    try:
        axis = gp_Ax2(gp_Pnt(hole_x, HOLE_Y, -1), gp_Dir(0, 0, 1))
        tool = BRepPrimAPI_MakeCylinder(axis, HOLE_RADIUS, HEIGHT + 2).Shape()
        return _boolean(stage, tool, BRepAlgoAPI_Cut(), "cut")
    except GeometryError:
        raise
    except Exception as error:
        raise GeometryError(f"Boolean cut failed: {error}") from error


def fillet(stage: Stage, radius: float) -> Stage:
    if not isfinite(radius) or not 0 < radius < min(DEPTH, HEIGHT):
        raise GeometryError("Fillet radius must be positive and smaller than the profile height")

    try:
        body, copied_refs = _copy_input(stage, "fillet")
        # The cut fixture leaves its longitudinal back-top edge intact.
        back_edges = []
        for edge in _subshapes(body, TopAbs_EDGE):
            x_min, y_min, z_min, x_max, y_max, z_max = _bounds(edge)
            if (
                x_max - x_min > 1e-7
                and abs(y_min - DEPTH) < 1e-7
                and abs(y_max - DEPTH) < 1e-7
                and abs(z_min - HEIGHT) < 1e-7
                and abs(z_max - HEIGHT) < 1e-7
            ):
                back_edges.append(edge)
        if len(back_edges) != 1:
            raise GeometryError("Fillet requires exactly one longitudinal back-top edge")

        operation = BRepFilletAPI_MakeFillet(body)
        operation.Add(radius, TopoDS.Edge(back_edges[0]))
        operation.Build()
        return _forward(copied_refs, operation, _built_shape(operation, "fillet"), "fillet")
    except GeometryError:
        raise
    except Exception as error:
        raise GeometryError(f"Fillet failed: {error}") from error


def split(stage: Stage, width: float) -> Stage:
    if not isfinite(width) or width <= 0:
        raise GeometryError("Split width must be finite and positive")

    try:
        plane = gp_Pln(gp_Pnt(width / 2, DEPTH / 2, HEIGHT / 2), gp_Dir(1, 0, 0))
        extent = max(DEPTH, HEIGHT)
        tool = BRepBuilderAPI_MakeFace(plane, -extent, extent, -extent, extent).Face()
        return _boolean(stage, tool, BRepAlgoAPI_Splitter(), "split")
    except GeometryError:
        raise
    except Exception as error:
        raise GeometryError(f"Splitter failed: {error}") from error


def measure(stage: Stage) -> dict:
    """Return rounded, JSON-compatible diagnostics for the deterministic fixture."""

    shape = stage.shape
    volume = _properties(shape, BRepGProp.VolumeProperties_s)
    surface = _properties(shape, BRepGProp.SurfaceProperties_s)
    references = {}
    for name, candidates in sorted(stage.refs.items()):
        descriptors = [_describe(candidate) for candidate in candidates]
        references[name] = sorted(
            descriptors,
            key=lambda descriptor: (descriptor["bounds"], descriptor["center"], descriptor["measure"]),
        )

    return {
        "valid": BRepCheck_Analyzer(shape).IsValid(),
        "volume": _number(volume.Mass()),
        "surface_area": _number(surface.Mass()),
        "bounds": [_number(value) for value in _bounds(shape)],
        "solids": len(_subshapes(shape, TopAbs_SOLID)),
        "faces": len(_subshapes(shape, TopAbs_FACE)),
        "edges": len(_subshapes(shape, TopAbs_EDGE)),
        "center_of_mass": _coordinates(volume.CentreOfMass()),
        "references": references,
    }


def _boolean(stage, tool, operation, name):
    # Non-destructive booleans can still change flags on reused input topology.
    body, copied_refs = _copy_input(stage, name)
    arguments = List_TopoDS_Shape()
    arguments.Append(body)
    tools = List_TopoDS_Shape()
    tools.Append(tool)
    operation.SetArguments(arguments)
    operation.SetTools(tools)
    operation.SetNonDestructive(True)
    operation.SetToFillHistory(True)
    operation.SetRunParallel(False)
    operation.Build()
    return _forward(copied_refs, operation, _built_shape(operation, name), name)


def _copy_input(stage, name):
    copier = BRepBuilderAPI_Copy(stage.shape, True, False)
    body = _built_shape(copier, f"{name} input copy")
    copied_refs = {
        key: tuple(copier.ModifiedShape(candidate) for candidate in candidates)
        for key, candidates in stage.refs.items()
    }
    return body, copied_refs


def _forward(refs, operation, shape, name):
    targets = {}
    history = {}
    for key, originals in refs.items():
        candidates = []
        sources = []
        for original in originals:
            modified = shape_list_members(operation.Modified(original))
            generated = shape_list_members(operation.Generated(original))
            deleted = operation.IsDeleted(original)
            # Fillet can mark untouched edges deleted although the result retains
            # their identical topology. Presence proved by IsSame takes priority.
            unchanged = _contains(shape, original)
            # Generated topology may have a different semantic role, even if
            # its shape type matches that of the reference.
            descendants = modified
            if unchanged:
                descendants += (original,)
            accepted = 0
            for descendant in descendants:
                if descendant.ShapeType() != original.ShapeType() or not _contains(shape, descendant):
                    continue
                accepted += 1
                if not any(descendant.IsSame(candidate) for candidate in candidates):
                    candidates.append(descendant)
            sources.append(
                {
                    "modified": len(modified),
                    "generated": len(generated),
                    "deleted": deleted,
                    "unchanged": unchanged,
                    "accepted": accepted,
                }
            )
        targets[key] = tuple(candidates)
        history[key] = sources
    return Stage(shape, MappingProxyType(targets), {
        "operation": name,
        "input_copies": 1,
        "references": history,
    })


def _built_shape(operation, name):
    if not operation.IsDone():
        raise GeometryError(f"OCCT did not complete {name}")
    shape = operation.Shape()
    if shape.IsNull() or not BRepCheck_Analyzer(shape).IsValid():
        raise GeometryError(f"OCCT returned invalid geometry for {name}")
    return shape


def _subshapes(shape, kind):
    explorer = TopExp_Explorer(shape, kind)
    unique = []
    while explorer.More():
        subshape = explorer.Current()
        if not any(subshape.IsSame(previous) for previous in unique):
            unique.append(subshape)
        explorer.Next()
    return unique


def _contains(shape, target):
    explorer = TopExp_Explorer(shape, target.ShapeType())
    while explorer.More():
        if explorer.Current().IsSame(target):
            return True
        explorer.Next()
    return False


def _bounds(shape):
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape, box, False, False)
    return (*_xyz(box.CornerMin()), *_xyz(box.CornerMax()))


def _describe(shape):
    is_face = shape.ShapeType() == TopAbs_FACE
    properties = _properties(
        shape, BRepGProp.SurfaceProperties_s if is_face else BRepGProp.LinearProperties_s
    )
    return {
        "type": "face" if is_face else "edge",
        "bounds": [_number(value) for value in _bounds(shape)],
        "center": _coordinates(properties.CentreOfMass()),
        "measure": _number(properties.Mass()),
    }


def _properties(shape, compute):
    properties = GProp_GProps()
    compute(shape, properties)
    return properties


def _xyz(point):
    return point.X(), point.Y(), point.Z()


def _coordinates(point):
    return [_number(value) for value in _xyz(point)]


def _number(value):
    return round(value, 9) + 0.0
