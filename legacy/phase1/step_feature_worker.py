"""Exact single-body feature jobs for STEP geometry already sourced by the caller."""

from hashlib import file_digest
from math import isfinite
from pathlib import Path

from OCP.BRep import BRep_Tool
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
from OCP.BRepFilletAPI import BRepFilletAPI_MakeChamfer, BRepFilletAPI_MakeFillet
from OCP.BRepGProp import BRepGProp
from OCP.BRepOffsetAPI import BRepOffsetAPI_MakeThickSolid
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.BRepTools import BRepTools_CopyModification, BRepTools_Modifier
from OCP.GProp import GProp_GProps
from OCP.IFSelect import IFSelect_RetDone
from OCP.StdFail import StdFail_NotDone
from OCP.STEPControl import STEPControl_Reader
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID
from OCP.TopExp import TopExp, TopExp_Explorer
from OCP.TopoDS import TopoDS
from OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher, List_TopoDS_Shape
from OCP.gp import gp_Pnt

from phase0.geometry import _bounds
from . import native_cancel


OPERATIONS = ('fillet', 'chamfer', 'boolean', 'shell')


def _subshapes(body, kind, cast):
    collection = IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher()
    TopExp.MapShapes_s(body, kind, collection)
    return [cast(collection.FindKey(i)) for i in range(1, collection.Extent() + 1)]


def _measure(body, operation):
    properties = GProp_GProps()
    operation(body, properties)
    return properties.Mass()


def _volume(body):
    return native_cancel.step_property('step_volume', body,
                                       lambda shape: _measure(shape, BRepGProp.VolumeProperties_s))


def _area(body):
    return native_cancel.step_property('step_area', body,
                                       lambda shape: _measure(shape, BRepGProp.SurfaceProperties_s))


def _read(job):
    path = Path(job.source)
    with path.open('rb') as stream:
        if file_digest(stream, 'sha256').hexdigest() != job.sha256:
            raise ValueError(f'STEP-bronhash wijkt af voor {path.name}')
    reader = STEPControl_Reader()
    with native_cancel.phase('step_read'):
        read_status = reader.ReadFile(str(path))
    if read_status != IFSelect_RetDone:
        return None
    with native_cancel.step_progress('step_transfer') as progress:
        transfer_ok = reader.TransferRoots() if progress is None else reader.TransferRoots(progress)
    if not transfer_ok:
        return None
    with native_cancel.phase('step_solid_selection', interruptible=native_cancel.supports_step_properties()):
        solid_list = _subshapes(reader.OneShape(), TopAbs_SOLID, TopoDS.Solid)

        def volume(solid):
            native_cancel.checkpoint()
            return _volume(solid)

        return max(solid_list, key=volume, default=None)


def _input_copy(body):
    with native_cancel.step_progress('input_copy') as progress:
        if progress is None:
            copy = BRepBuilderAPI_Copy(body, True, False)
            return copy.Shape(), copy.ModifiedShape

        # BRepBuilderAPI_Copy uses this same immutable-input modifier but does
        # not expose its progress range. Keep its exact source-to-copy mapping.
        modifier = BRepTools_Modifier(body)
        modifier.Perform(BRepTools_CopyModification(True, False), progress)
        native_cancel.checkpoint()
        if not modifier.IsDone():
            raise StdFail_NotDone('STEP input copy')
        return modifier.ModifiedShape(body), modifier.ModifiedShape


def _edge_build(job, body, stock, scale, modified_shape):
    with native_cancel.phase('edge_selection'):
        edges = [edge for edge in _subshapes(body, TopAbs_EDGE, TopoDS.Edge) if not BRep_Tool.Degenerated_s(edge)]
        group = edges[job.group * 8:(job.group + 1) * 8]
        if not group:
            return None
        route = BRepFilletAPI_MakeFillet if job.operation == 'fillet' else BRepFilletAPI_MakeChamfer
        builder = route(stock)
        for edge in group:
            builder.Add(scale * .01, TopoDS.Edge(modified_shape(edge)))
    with native_cancel.phase(job.operation):
        builder.Build()
    return builder


def _cut_build(stock, bounds, scale):
    x, y, z, end_x, end_y, end_z = bounds
    across = end_x - x
    with native_cancel.phase('cut_preparation'):
        tool = BRepPrimAPI_MakeBox(gp_Pnt(x + .4 * across, y - scale, z - scale),
                                 gp_Pnt(x + .6 * across, end_y + scale, end_z + scale)).Shape()
        arguments, tools = List_TopoDS_Shape(), List_TopoDS_Shape()
        arguments.Append(stock)
        tools.Append(tool)
        builder = BRepAlgoAPI_Cut()
        builder.SetArguments(arguments)
        builder.SetTools(tools)
    native_cancel.build_cut(builder)
    return builder


def _shell_build(stock, scale):
    with native_cancel.phase('shell_preparation', interruptible=native_cancel.supports_step_properties()):
        faces = _subshapes(stock, TopAbs_FACE, TopoDS.Face)
        removed = List_TopoDS_Shape()
        removed.Append(max(faces, key=_area))
        builder = BRepOffsetAPI_MakeThickSolid()
    with native_cancel.step_progress('shell') as progress:
        if progress is None:
            builder.MakeThickSolidByJoin(stock, removed, -scale * .005, 1e-6)
        else:
            builder.MakeThickSolidByJoin(stock, removed, -scale * .005, 1e-6, theRange=progress)
    return builder


def exact_feature(job, announce):
    if job.operation not in OPERATIONS or type(job.group) is not int or job.group < 0:
        raise ValueError('Onbekende werkopdracht op een STEP-lichaam')
    started = announce()
    body = _read(job)
    result = {'started_ns': started, 'operation': job.operation, 'source_sha256': job.sha256}
    if body is None or not native_cancel.valid(body, 'step_input_validation'):
        return {**result, 'status': 'invalid_import'}
    with native_cancel.phase('input_properties', interruptible=native_cancel.supports_step_properties()):
        bounds = native_cancel.step_property('step_bounds', body, _bounds)
        scale = min(bounds[i + 3] - bounds[i] for i in range(3))
        original_volume = _volume(body)
    if not isfinite(scale) or scale <= 0 or not isfinite(original_volume) or original_volume <= 0:
        return {**result, 'status': 'invalid_import_measure'}
    stock, modified_shape = _input_copy(body)
    if job.operation in ('fillet', 'chamfer'):
        build = _edge_build(job, body, stock, scale, modified_shape)
    elif job.operation == 'shell':
        build = _shell_build(stock, scale)
    else:
        build = _cut_build(stock, bounds, scale)
    if build is None or not build.IsDone():
        return {**result, 'status': 'kernel_not_done'}
    shape = build.Shape()
    if shape.IsNull() or not TopExp_Explorer(shape, TopAbs_SOLID).More():
        return {**result, 'status': 'no_result_solid'}
    if not native_cancel.valid(shape, 'step_result_validation'):
        return {**result, 'status': 'invalid_result'}
    with native_cancel.phase('result_properties', interruptible=native_cancel.supports_step_properties()):
        volume = _volume(shape)
    if not isfinite(volume) or volume <= 0:
        return {**result, 'status': 'nonpositive_volume'}
    if job.operation in ('shell', 'boolean') and volume >= original_volume * (1 - 1e-8):
        return {**result, 'status': 'material_not_removed', 'volume_mm3': volume}
    return {**result, 'status': 'success', 'volume_mm3': volume}
