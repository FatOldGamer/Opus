"""An exact planar contact certificate for bounded analytic B-reps."""

from math import fsum, isfinite, ulp

from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepClass import BRepClass_FaceClassifier
from OCP.BRepClass3d import BRepClass3d_SolidClassifier
from OCP.GeomAbs import GeomAbs_Cylinder, GeomAbs_Plane
from OCP.Precision import Precision
from OCP.TopAbs import (
    TopAbs_COMPOUND, TopAbs_FACE, TopAbs_FORWARD, TopAbs_IN, TopAbs_OUT, TopAbs_SHELL, TopAbs_SOLID,
)
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS, TopoDS_Iterator
from OCP.gp import gp_Pnt


def _single_solid(shape):
    """Accept a solid or a hierarchy of single-child compounds around it."""
    while shape.ShapeType() == TopAbs_COMPOUND:
        children = TopoDS_Iterator(shape)
        if not children.More():
            return None
        shape = children.Value()
        children.Next()
        if children.More():
            return None
    if shape.ShapeType() != TopAbs_SOLID or shape.Orientation() != TopAbs_FORWARD:
        return None
    shells = TopoDS_Iterator(shape)
    if not shells.More():
        return None
    shell = shells.Value()
    shells.Next()
    if (shells.More() or shell.ShapeType() != TopAbs_SHELL
            or not BRep_Tool.IsClosed_s(shell)):
        return None
    return shape


def _well_scaled(values, maximum_ulp):
    return all(isfinite(value) and ulp(value) <= maximum_ulp for value in values)


def _axis_direction(direction, axis):
    component = direction.Coord(axis)
    if abs(component) == 1 and all(direction.Coord(index) == 0 for index in (1, 2, 3) if index != axis):
        return component
    return 0


def _axis_mapping(surface, axis, maximum_ulp):
    transform = surface.Trsf()
    row = tuple(transform.Value(axis, column) for column in (1, 2, 3))
    if row.count(0) != 2:
        return None
    local_axis, sign = next((index, value) for index, value in enumerate(row, 1) if value)
    translation = transform.TranslationPart().Coord()
    if abs(sign) != 1 or not _well_scaled(translation, maximum_ulp):
        return None
    return local_axis, sign, translation[axis - 1]


def _support_faces(solid, axis, support, side, maximum_ulp):
    """Bound every trimmed face over its UV envelope along one world axis."""
    faces = []
    explorer = TopExp_Explorer(solid, TopAbs_FACE)
    while explorer.More():
        face = TopoDS.Face(explorer.Current())
        explorer.Next()
        surface = BRepAdaptor_Surface(face, True)
        mapping = _axis_mapping(surface, axis, maximum_ulp)
        if mapping is None:
            return ()
        local_axis, sign, translation = mapping
        local = surface.Surface()
        kind = local.GetType()
        if kind == GeomAbs_Plane:
            plane = local.Plane()
            origin = plane.Location().Coord()
            if not _well_scaled(origin, maximum_ulp):
                return ()
            normal = plane.Axis().Direction()
            if _axis_direction(normal, local_axis):
                # Keep the native origin and the placement separate until after
                # subtracting the proposed plane. A pre-rounded sum can hide a gap.
                difference = fsum((sign * origin[local_axis - 1], translation, -support))
                if side * difference < 0:
                    return ()
                if difference == 0:
                    faces.append(face)
                continue
            if normal.Coord(local_axis) != 0:
                return ()
            position = plane.Position()
            u, v = position.XDirection(), position.YDirection()
            direction_u = _axis_direction(u, local_axis)
            direction_v = _axis_direction(v, local_axis)
            if direction_u and v.Coord(local_axis) == 0:
                low, high = surface.FirstUParameter(), surface.LastUParameter()
                direction = direction_u
            elif direction_v and u.Coord(local_axis) == 0:
                low, high = surface.FirstVParameter(), surface.LastVParameter()
                direction = direction_v
            else:
                return ()
        elif kind == GeomAbs_Cylinder:
            cylinder = local.Cylinder()
            direction = _axis_direction(cylinder.Axis().Direction(), local_axis)
            if not direction:
                return ()
            origin = cylinder.Location().Coord()
            if not _well_scaled(origin, maximum_ulp):
                return ()
            low, high = surface.FirstVParameter(), surface.LastVParameter()
        else:
            return ()
        if not (low < high and _well_scaled((low, high), maximum_ulp)
                and all(side * fsum((sign * origin[local_axis - 1], translation,
                                     sign * direction * offset, -support)) >= 0
                        for offset in (low, high))):
            return ()
    return tuple(faces)


def _inside_trim(face, point, tolerance):
    classifier = BRepClass_FaceClassifier(face, point, tolerance)
    return not classifier.NoWires() and classifier.State() == TopAbs_IN


def _outward(solid, tolerance):
    classifier = BRepClass3d_SolidClassifier(solid)
    classifier.PerformInfinitePoint(tolerance)
    return classifier.State() == TopAbs_OUT


def flat_contact(first, second, first_bounds, second_bounds):
    """Certify zero-volume contact with a common interior point of two planar faces.

    Inputs are already validated B-reps. Their boxes suggest only where to look.
    The certificate uses the actual analytic surfaces, the UV bounds of their
    trimmed regions, and OCCT classification on the two supporting faces.
    Unsupported or inconclusive cases continue through the ordinary exact test.
    """
    tolerance = Precision.Confusion_s()
    maximum_ulp = tolerance / 8
    if not _well_scaled((*first_bounds, *second_bounds), maximum_ulp):
        return False
    try:
        for axis in range(3):
            if first_bounds[axis + 3] == second_bounds[axis]:
                support, side = second_bounds[axis], -1
            elif second_bounds[axis + 3] == first_bounds[axis]:
                support, side = first_bounds[axis], 1
            else:
                continue
            orthogonal = tuple(index for index in range(3) if index != axis)
            intervals = tuple((max(first_bounds[index], second_bounds[index]),
                               min(first_bounds[index + 3], second_bounds[index + 3]))
                              for index in orthogonal)
            if not all(low < high for low, high in intervals):
                continue

            left, right = _single_solid(first), _single_solid(second)
            if left is None or right is None:
                return False
            left_faces = _support_faces(left, axis + 1, support, side, maximum_ulp)
            right_faces = _support_faces(right, axis + 1, support, -side, maximum_ulp)
            if not left_faces or not right_faces:
                continue
            for u, v in ((0.25, 0.25), (0.5, 0.5), (0.75, 0.75), (0.25, 0.75), (0.75, 0.25)):
                location = [support] * 3
                for index, (low, high), fraction in zip(orthogonal, intervals, (u, v), strict=True):
                    location[index] = low + fraction * (high - low)
                point = gp_Pnt(*location)
                if all(any(_inside_trim(face, point, tolerance) for face in faces)
                       for faces in (left_faces, right_faces)):
                    return _outward(left, tolerance) and _outward(right, tolerance)
    except (OverflowError, RuntimeError, TypeError, ValueError):
        return False
    return False
