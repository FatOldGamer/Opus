"""History, geometric inspection and explicit repair of named part references."""

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from threading import RLock
from types import MappingProxyType

from OCP.BRepAdaptor import BRepAdaptor_Curve, BRepAdaptor_Surface
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE
from OCP.TopoDS import TopoDS

from phase0.geometry import GeometryError, Stage, _describe
from phase0.occt_collections import shape_list_members as _read_modified_members


_NO_ORIGINS = MappingProxyType({})
_force_eager = ContextVar('force_eager_reference_history', default=False)

try:
    import _opus_reference_history as _history_module
except ModuleNotFoundError as error:
    if error.name != '_opus_reference_history':
        raise
    _history_module = None


def _include_ambiguity(found, requested, inherited):
    return {name: (candidates, evidence, name in inherited or len(requested[name]) > 1 or len(candidates) > 1)
            for name, (candidates, evidence) in found.items()}


def _legacy_transfer(copy, operation, topology, requested, inherited):
    found = _history_module.transfer(copy, operation, topology, requested)
    return _include_ambiguity(found, requested, inherited)


_native_transfer = (getattr(_history_module, 'transfer_batch', _legacy_transfer)
                    if _history_module is not None else None)


def uses_native_history():
    return _native_transfer is not None and not _force_eager.get()


@contextmanager
def eager_history():
    """Use the original per-reference route to qualify the optional native adapter."""
    token = _force_eager.set(True)
    try:
        yield
    finally:
        _force_eager.reset(token)


@dataclass(frozen=True, slots=True)
class ReferenceOrigin:
    feature: str | None
    operation: str
    role: str
    entities: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PersistentReference:
    """A named interface and the generating role and sketch entities it was bound to."""

    key: str
    origins: tuple[ReferenceOrigin, ...]

    @classmethod
    def from_data(cls, data):
        key = data["key"]
        if not isinstance(key, str) or not key or not isinstance(data["origins"], (list, tuple)):
            raise ValueError("Invalid reference name or provenance")
        origins = []
        for item in data["origins"]:
            feature, operation, role, entities = (item[name] for name in ("feature", "operation", "role", "entities"))
            if (feature is not None and (not isinstance(feature, str) or not feature)
                    or not isinstance(operation, str) or not operation
                    or not isinstance(role, str) or not role
                    or not isinstance(entities, (list, tuple))
                    or any(not isinstance(entity, str) or not entity for entity in entities)):
                raise ValueError("Invalid reference provenance")
            origins.append(ReferenceOrigin(feature, operation, role, tuple(entities)))
        if not origins or len(set(origins)) != len(origins):
            raise ValueError("Missing or repeated reference provenance")
        return cls(key, tuple(origins))


@dataclass(frozen=True)
class ReferenceStage(Stage):
    """Keep the original Stage interface and the origins of its named interfaces."""

    origins: Mapping[str, tuple[ReferenceOrigin, ...]] | None = None
    ambiguous: frozenset[str] = frozenset()


class _DemandedReferences(Mapping):
    """Address all original keys, resolving OCCT history only when requested."""

    def __init__(self, source, copy, operation, topology):
        source_refs = source.refs
        if isinstance(source_refs, _DemandedReferences) and source_refs.depth >= 8:
            # Bound how many native builders a pending chain can retain.
            source_refs.resolve_many(source_refs)
        self.depth = 1 + (source_refs.depth if isinstance(source_refs, _DemandedReferences) else 0)
        self._keys = tuple(source_refs)
        self._known_keys = frozenset(self._keys)
        self._source = source
        self._native_inputs = (copy, operation, topology)
        self._results = {}
        self._lock = RLock()

    def __len__(self):
        return len(self._keys)

    def __iter__(self):
        return iter(self._keys)

    def __getitem__(self, key):
        if key not in self._results:
            if key not in self._known_keys:
                raise KeyError(key)
            self.resolve_many((key,))
        return self._results[key][0]

    def items(self):
        if len(self._results) != len(self._keys):
            self.resolve_many(self._keys)
        return super().items()

    def resolve_many(self, names):
        with self._lock:
            pending = tuple(name for name in names if name not in self._results)
            if not pending:
                return
            source = self._source
            source_refs = source.refs
            inherited = (source._initial_ambiguity if isinstance(source, _DemandedStage)
                         else getattr(source, 'ambiguous', ()))
            if isinstance(source_refs, _DemandedReferences):
                if any(name not in source_refs._results for name in pending):
                    source_refs.resolve_many(pending)
                selected = {name: source_refs._results[name][0] for name in pending}
                inherited = {name for name in pending if name in inherited or source_refs._results[name][2]}
            else:
                selected = {name: source_refs[name] for name in pending}
                inherited = set(inherited)
            self._results.update(_native_transfer(*self._native_inputs, selected, inherited))
            if len(self._results) == len(self._keys):
                self._release_inputs()

    def _release_inputs(self):
        self._source = None
        self._native_inputs = None
        self.depth = 0

    def evidence(self):
        if len(self._results) != len(self._keys):
            self.resolve_many(self._keys)
        return {key: self._results[key][1] for key in self._keys}

    def is_ambiguous(self, key):
        if key not in self._results:
            if key not in self._known_keys:
                return False
            self.resolve_many((key,))
        return self._results[key][2]

    def ambiguities(self):
        if len(self._results) != len(self._keys):
            self.resolve_many(self._keys)
        return frozenset(key for key, (_, _, ambiguous) in self._results.items() if ambiguous)


@dataclass(frozen=True, init=False)
class _DemandedStage(ReferenceStage):
    def __init__(self, shape, refs, ancestry, origins=None, ambiguous=frozenset()):
        object.__setattr__(self, 'shape', shape)
        object.__setattr__(self, 'refs', refs)
        object.__setattr__(self, '_ancestry', ancestry)
        object.__setattr__(self, 'origins', origins)
        object.__setattr__(self, '_initial_ambiguity', ambiguous)

    @property
    def ancestry(self):
        if 'references' not in self._ancestry and isinstance(self.refs, _DemandedReferences):
            return {**self._ancestry, 'references': self.refs.evidence()}
        return self._ancestry

    @property
    def ambiguous(self):
        if isinstance(self.refs, _DemandedReferences):
            return self._initial_ambiguity | self.refs.ambiguities()
        return self._initial_ambiguity


def reference_is_ambiguous(stage, name):
    if isinstance(stage, _DemandedStage) and isinstance(stage.refs, _DemandedReferences):
        return name in stage._initial_ambiguity or stage.refs.is_ambiguous(name)
    return name in getattr(stage, 'ambiguous', ())


def demand_references(stage, copy, operation, shape, topology, label):
    refs = _DemandedReferences(stage, copy, operation, topology)
    return _DemandedStage(shape, refs, {'operation': label, 'input_copies': 1}, provenance(stage))


@dataclass(frozen=True, slots=True)
class ReferenceDescriptor:
    topology: str
    geometry: str
    orientation: str
    bounds: tuple[float, ...]
    center: tuple[float, ...]
    measure: float


@dataclass(frozen=True, slots=True)
class ReferenceInspection:
    key: str
    status: str
    origins: tuple[ReferenceOrigin, ...]
    descriptors: tuple[ReferenceDescriptor, ...]


def provenance(stage):
    return getattr(stage, "origins", None) or _NO_ORIGINS


def provenance_signature(stage):
    return tuple((key, tuple((origin.feature, origin.operation, origin.role, origin.entities) for origin in values),
                  reference_is_ambiguous(stage, key))
                 for key, values in sorted(provenance(stage).items()))


def reference_key(reference):
    return reference.key if isinstance(reference, PersistentReference) else reference


def _status(stage, reference, kind):
    key = reference_key(reference)
    if not isinstance(key, str):
        raise GeometryError("Reference must specify a named interface")
    candidates = stage.refs.get(key, ())
    origins = provenance(stage).get(key, ())
    if not candidates:
        status = "missing"
    elif len(candidates) != 1 or reference_is_ambiguous(stage, key):
        status = "ambiguous"
    elif candidates[0].IsNull() or candidates[0].ShapeType() != kind:
        status = "incompatible"
    elif isinstance(reference, PersistentReference) and (not origins or reference.origins != origins):
        status = "provenance changed"
    else:
        status = "resolved"
    return key, status, origins, candidates


def require_reference(stage, reference, kind):
    key, status, _, candidates = _status(stage, reference, kind)
    if status != "resolved":
        raise GeometryError(f"Reference {key!r} requires one matching subshape; found {len(candidates)} ({status})")
    return candidates[0]


def capture_reference(stage, key, kind):
    """Record a unique current reference for future evaluations."""
    name, status, origins, candidates = _status(stage, key, kind)
    if status != "resolved":
        raise GeometryError(f"Cannot capture reference {name!r}: {status}, {len(candidates)} candidate(s)")
    if not origins:
        raise GeometryError(f"Cannot capture reference {name!r}: source provenance unavailable")
    return PersistentReference(name, origins)


def _descriptor(shape):
    supported = {
        TopAbs_FACE: (BRepAdaptor_Surface, TopoDS.Face),
        TopAbs_EDGE: (BRepAdaptor_Curve, TopoDS.Edge),
    }
    adapter, cast = supported[shape.ShapeType()]
    geometry = adapter(cast(shape)).GetType().name
    values = _describe(shape)
    return ReferenceDescriptor(values["type"], geometry, shape.Orientation().name,
                               tuple(values["bounds"]), tuple(values["center"]), values["measure"])


def inspect_reference(stage, reference, kind):
    """Describe actual candidates for diagnosis without choosing a replacement."""
    key, status, origins, candidates = _status(stage, reference, kind)
    values = tuple(_descriptor(item) for item in candidates
                   if not item.IsNull() and item.ShapeType() in (TopAbs_FACE, TopAbs_EDGE))
    descriptors = tuple(sorted(values, key=lambda item: (item.bounds, item.center, item.measure,
                                                         item.topology, item.geometry, item.orientation)))
    return ReferenceInspection(key, status, origins, descriptors)


def repair_options(stage, kind):
    """List named, uniquely selectable replacements of the required topology type."""
    options = []
    for key in sorted(provenance(stage)):
        if _status(stage, key, kind)[1] == "resolved":
            options.append(inspect_reference(stage, key, kind))
    return tuple(options)


def repair_reference(stage, chosen_key, kind):
    """Capture a replacement explicitly selected by the caller."""
    if not isinstance(chosen_key, str):
        raise GeometryError("Repair requires an explicitly selected reference name")
    return capture_reference(stage, chosen_key, kind)


def descendants(values, kind, topology):
    return tuple(candidate for candidate in values if candidate.ShapeType() == kind and topology.Contains(candidate))


def inherit_references(stage, copied_refs, operation, shape, topology, label):
    """Carry same-kind modified or surviving members via OCCT history only."""
    targets, history = {}, {}
    ambiguous = set(getattr(stage, "ambiguous", ()))
    for name, originals in copied_refs.items():
        accumulated, evidence = [], []
        for original in originals:
            modified = _read_modified_members(operation.Modified(original))
            generated = operation.Generated(original)
            unchanged = topology.Contains(original)
            matches = descendants(modified + ((original,) if unchanged else ()), original.ShapeType(), topology)
            for candidate in matches:
                if not any(candidate.IsSame(prior) for prior in accumulated):
                    accumulated.append(candidate)
            evidence.append({
                "modified": len(modified), "generated": generated.Size(), "unchanged": unchanged,
                "deleted": operation.IsDeleted(original), "accepted": len(matches),
            })
        targets[name] = tuple(accumulated)
        history[name] = evidence
        if len(originals) > 1 or len(accumulated) > 1:
            ambiguous.add(name)
    ancestry = {"operation": label, "input_copies": 1, "references": history}
    return ReferenceStage(shape, MappingProxyType(targets), ancestry, provenance(stage), frozenset(ambiguous))
