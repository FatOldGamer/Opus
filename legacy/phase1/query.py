"""Conservative output equality for exact part queries."""

from dataclasses import dataclass
from enum import Enum
from functools import cache
from hashlib import sha256
from io import BytesIO
import json

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepTools import BRepTools
from OCP.GeomAbs import GeomAbs_Cone, GeomAbs_Cylinder, GeomAbs_Plane, GeomAbs_Sphere, GeomAbs_Torus
from OCP.Precision import Precision
from OCP.TopAbs import TopAbs_FACE
from OCP.TopoDS import TopoDS
from OCP.TopTools import TopTools_FormatVersion

from phase0.geometry import Stage, _bounds
from phase0.model import kernel_identity

from .features import _shape_index
from .references import provenance_signature


@dataclass(frozen=True)
class OutputPorts:
    body: bytes
    references: tuple
    origins: tuple
    history: str


class PortDecision(Enum):
    EQUAL = 'equal'
    DIFFERENT_EXACT = 'different_exact'
    BYPASSED_DIFFERENT = 'bypassed_different'
    UNKNOWN = 'unknown'


def _coordinates(value):
    return value.X(), value.Y(), value.Z()


def _surface_parameters(face):
    surface = BRepAdaptor_Surface(TopoDS.Face(face))
    kind = surface.GetType()
    if kind == GeomAbs_Plane:
        plane = surface.Plane()
        # Coefficients describe the supporting plane, independent of trim.
        return kind.value, plane.Coefficients()
    if kind == GeomAbs_Cylinder:
        cylinder = surface.Cylinder()
        return kind.value, _coordinates(cylinder.Location()), _coordinates(cylinder.Axis().Direction()), cylinder.Radius()
    if kind == GeomAbs_Cone:
        cone = surface.Cone()
        return kind.value, _coordinates(cone.Apex()), _coordinates(cone.Axis().Direction()), cone.SemiAngle()
    if kind == GeomAbs_Sphere:
        sphere = surface.Sphere()
        return kind.value, _coordinates(sphere.Location()), sphere.Radius()
    if kind == GeomAbs_Torus:
        torus = surface.Torus()
        return (kind.value, _coordinates(torus.Location()), _coordinates(torus.Axis().Direction()),
                torus.MajorRadius(), torus.MinorRadius())
    # Freeform and offset parameters can be inconclusive. The bounds and exact
    # serialization paths still apply when only the surface type is available.
    return (kind.value,)


@dataclass(slots=True)
class OutputPortCache:
    """Evidence for one immutable, process-local feature stage."""

    _source: Stage | None = None
    _topology: tuple | None = None
    _face_samples: dict | None = None
    _bounds: tuple | None = None
    _surface_fingerprint: int | None = None
    _exact: OutputPorts | None = None

    def bind(self, stage):
        if self._source is not stage:
            self._source = stage
            self._topology = self._face_samples = self._bounds = self._surface_fingerprint = self._exact = None

    def topology(self, faces=None):
        if self._topology is None:
            shape = self._source.shape
            faces = _shape_index(shape, TopAbs_FACE) if faces is None else faces
            self._topology = (shape.ShapeType(), shape.Orientation(), faces.Size())
        return self._topology

    def sampled_difference(self, previous, faces):
        count = faces.Size()
        # Cutters often contribute tail faces; the head can reveal base edits.
        # Stop on the first independent difference before inspecting the body.
        indices = dict.fromkeys(i for i in (count, count - 1, 1, count - 2, 2, count - 3) if 0 < i <= count)
        if self._face_samples is None:
            self._face_samples = {}
        if previous._face_samples is None:
            previous._face_samples = {}
        previous_faces = None
        for i in indices:
            candidate = self._face_samples.get(i)
            if candidate is None:
                candidate = self._face_samples[i] = _surface_parameters(faces.FindKey(i))
            prior = previous._face_samples.get(i)
            if prior is None:
                if previous_faces is None:
                    previous_faces = _shape_index(previous._source.shape, TopAbs_FACE)
                prior = previous._face_samples[i] = _surface_parameters(previous_faces.FindKey(i))
            if candidate != prior:
                return True
        return False

    def bounds(self):
        if self._bounds is None:
            self._bounds = _bounds(self._source.shape)
        return self._bounds

    def surface_fingerprint(self):
        if self._surface_fingerprint is None:
            faces = _shape_index(self._source.shape, TopAbs_FACE)
            self._surface_fingerprint = hash(tuple(_surface_parameters(faces.FindKey(i))
                                                   for i in range(1, faces.Size() + 1)))
        return self._surface_fingerprint

    def exact(self, certify):
        if self._exact is None:
            self._exact = certify(self._source)
        return self._exact


@cache
def _signature_namespace():
    return repr(('opus-exact-part-v1', sorted(kernel_identity().items()),
                 Precision.Confusion_s(), Precision.Angular_s())).encode('utf-8')


def output_ports(stage):
    """Return exact proof data, or None when this stage cannot be compared."""
    if not isinstance(stage, Stage):
        return None
    try:
        data = BytesIO()
        BRepTools.Write_s(stage.shape, data, False, False, TopTools_FormatVersion.TopTools_FormatVersion_CURRENT)
        if not data.tell():
            return None
        digest = sha256(_signature_namespace())
        digest.update(data.getbuffer())

        # Ordinals only compare membership inside two byte-identical snapshots.
        # They are never used to bind a reference after a change in topology.
        topology = _shape_index(stage.shape)
        references = []
        for name, candidates in sorted(stage.refs.items()):
            members = tuple((topology.FindIndex(candidate), candidate.Orientation().value) for candidate in candidates)
            if any(index == 0 for index, _ in members):
                return None
            references.append((name, members))
        history = json.dumps(stage.ancestry, sort_keys=True, separators=(',', ':'), allow_nan=False)
        return OutputPorts(digest.digest(), tuple(references), provenance_signature(stage), history)
    except (RuntimeError, ValueError, TypeError):
        return None


def compare_output_ports(candidate, previous, fresh_cache, previous_cache, *, certify=output_ports):
    """Reject definite differences cheaply and accept equality only from exact evidence."""
    if not isinstance(candidate, Stage) or not isinstance(previous, Stage):
        return PortDecision.UNKNOWN
    fresh_cache.bind(candidate)
    previous_cache.bind(previous)
    try:
        faces = _shape_index(candidate.shape, TopAbs_FACE)
        if (fresh_cache.topology(faces) != previous_cache.topology()
                or fresh_cache.sampled_difference(previous_cache, faces)
                or fresh_cache.bounds() != previous_cache.bounds()
                or fresh_cache.surface_fingerprint() != previous_cache.surface_fingerprint()):
            # These facts can only decline a reuse. Coincident bounds and face
            # supports can describe different trims, faces or references.
            return PortDecision.BYPASSED_DIFFERENT
    except (RuntimeError, ValueError, TypeError):
        # A failed hint supplies no evidence. The exact test can still decide.
        pass
    new = fresh_cache.exact(certify)
    if new is None:
        return PortDecision.UNKNOWN
    old = previous_cache.exact(certify)
    if old is None:
        return PortDecision.UNKNOWN
    return PortDecision.EQUAL if new == old else PortDecision.DIFFERENT_EXACT
