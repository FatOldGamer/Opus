"""Independent OCCT evidence for the output-port audit fixtures."""

from dataclasses import dataclass
from io import BytesIO
import json
from unittest.mock import patch

from OCP.BRepTools import BRepTools
from OCP.collections import IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher
from OCP.TopExp import TopExp
from OCP.TopTools import TopTools_FormatVersion

from . import features, model, references


def native_bytes(shape):
    stream = BytesIO()
    BRepTools.Write_s(shape, stream, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
    payload = stream.getvalue()
    if not payload:
        raise AssertionError('The OCCT oracle obtained an empty B-rep')
    return payload


class _NativeMembers:
    def __init__(self, body):
        self.topology = IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher()
        TopExp.MapShapes_s(body, self.topology)
        self._serialized = {}

    def member(self, shape):
        if shape.IsNull():
            return 0, -1, b''
        index = self.topology.FindIndex(shape)
        orientation = shape.Orientation().value
        key = index, orientation
        if not index:
            return index, orientation, native_bytes(shape)
        if key not in self._serialized:
            self._serialized[key] = native_bytes(shape)
        return index, orientation, self._serialized[key]


@dataclass(frozen=True)
class Evidence:
    body: bytes
    named: tuple
    origins: tuple
    ambiguity: frozenset
    history_record: str
    native_history: tuple | None


def witness(stage, *, native_history=None):
    members = _NativeMembers(stage.shape)
    named = tuple((name, tuple(members.member(item) for item in candidates))
                  for name, candidates in sorted(stage.refs.items()))
    raw_origins = getattr(stage, 'origins', None) or {}
    origins = tuple((name, tuple((item.feature, item.operation, item.role, item.entities) for item in candidates))
                    for name, candidates in sorted(raw_origins.items()))
    ambiguity = frozenset(getattr(stage, 'ambiguous', ()))
    record = json.dumps(stage.ancestry, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return Evidence(native_bytes(stage.shape), named, origins, ambiguity, record, native_history)


def _native_history(isolated, operation, shape):
    members = _NativeMembers(shape)
    records = []
    for name, original_shapes in sorted(isolated.items()):
        operations = []
        for original in original_shapes:
            modified = tuple(members.member(item) for item in operation.Modified(original))
            generated = tuple(members.member(item) for item in operation.Generated(original))
            untouched = members.member(original) if members.topology.Contains(original) else None
            operations.append((tuple(sorted(modified)), tuple(sorted(generated)),
                               operation.IsDeleted(original), untouched))
        records.append((name, tuple(operations)))
    return tuple(records)


def rebuild(document):
    """Evaluate afresh and collect native history before the builders are discarded."""
    direct_history = {}
    inherit = features.inherit_references

    def observe(source, isolated, operation, new_shape, topology, label):
        history = _native_history(isolated, operation, new_shape)
        result = inherit(source, isolated, operation, new_shape, topology, label)
        direct_history[id(result)] = history
        return result

    with references.eager_history(), patch.object(features, 'inherit_references', observe):
        exact = model.evaluate(document)
    return exact, direct_history
