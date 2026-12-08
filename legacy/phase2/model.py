"""Assembly source, occurrence placement, and selective access to exact parts."""

from collections import OrderedDict, defaultdict
from dataclasses import dataclass, replace
from math import isfinite
from pathlib import Path

from phase1.planner import local_plan

from .joints import Coupling, Joint, Pose, solve


class AssemblyError(ValueError):
    """An operation could not produce a consistent assembly revision."""


class Cancelled(AssemblyError):
    """The caller stopped an operation before its publication boundary."""


@dataclass(frozen=True)
class Definition:
    id: str
    kind: str
    bounds: tuple[float, ...]
    bore_radius: float = 0.0


@dataclass(frozen=True)
class Occurrence:
    id: str
    definition_id: str
    module: str
    pose: Pose


@dataclass(frozen=True)
class Design:
    title: str
    definitions: tuple[Definition, ...]
    occurrences: tuple[Occurrence, ...]
    grounded: dict[str, Pose]
    joints: tuple[Joint, ...]
    couplings: tuple[Coupling, ...] = ()


@dataclass(frozen=True)
class Edit:
    revision: int
    changed: tuple[Occurrence, ...]
    solved_occurrences: int
    definitions: tuple[Definition, ...] = ()


IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def checkpoint(cancel):
    if cancel is not None and cancel():
        raise Cancelled('Bewerking geannuleerd')


def world_bounds(bounds, pose):
    """Conservative AABB for an occurrence with an arbitrary rigid pose."""
    x, y, z = pose.translation
    if pose.rotation == IDENTITY:
        return (bounds[0] + x, bounds[1] + y, bounds[2] + z,
                bounds[3] + x, bounds[4] + y, bounds[5] + z)
    result_min, result_max = [], []
    for axis, offset in enumerate(pose.translation):
        low = high = offset
        for component, scale in enumerate(pose.rotation[axis * 3:axis * 3 + 3]):
            ends = scale * bounds[component], scale * bounds[component + 3]
            low += min(ends)
            high += max(ends)
        result_min.append(low)
        result_max.append(high)
    return (*result_min, *result_max)


class Assembly:
    """Read the manifest eagerly. Load native shapes and joint islands on demand."""

    def __init__(self, path, *, resident_bytes=512 * 1024**2, parallel=True):
        from .storage import Reader

        self.path = Path(path).resolve()
        self._reader = Reader(self.path)
        try:
            title, revision, definitions, occurrences, grounds, coupled = self._reader.manifest()
        except BaseException:
            self._reader.close()
            raise
        self.title = title
        self.revision = revision
        self._disk_revision = revision
        self.definitions = definitions
        self.occurrences = occurrences
        self.grounded = grounds
        self._coupled = coupled
        self._occurrences_by_definition = defaultdict(set)
        for item in occurrences.values():
            self._occurrences_by_definition[item.definition_id].add(item.id)
        self._resident = OrderedDict()
        self._resident_bytes = 0
        self._resident_budget = resident_bytes
        self._dirty_poses = {}
        self._dirty_joints = {}
        self._solutions = {}
        self._new_bodies = {}
        self._new_occurrences = {}
        self._index = None
        self._parallel = parallel
        self.planner_profile = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._reader.close()
        self._resident.clear()
        self._resident_bytes = 0

    @property
    def exact_resident(self):
        return len(self._resident)

    @property
    def tracked_resident_bytes(self):
        return self._resident_bytes

    def resident(self, definition_id):
        return definition_id in self._resident

    def _body_payload(self, definition_id):
        if definition_id in self._new_bodies:
            return self._new_bodies[definition_id][1:3]
        return self._reader.body(definition_id)

    def _read_body(self, definition_id):
        from .storage import decode_body

        return decode_body(*self._body_payload(definition_id))

    def exact_body(self, definition_id):
        existing = self._resident.get(definition_id)
        if existing is not None:
            self._resident.move_to_end(definition_id)
            return existing[0]
        entry = self._read_body(definition_id)
        cost = entry[1]
        if cost > self._resident_budget:
            raise AssemblyError('De exacte definitie past niet in het lokale laadbudget')
        while self._resident_bytes + cost > self._resident_budget:
            _, removed = self._resident.popitem(last=False)
            self._resident_bytes -= removed[1]
        self._resident[definition_id] = entry
        self._resident_bytes += cost
        return entry[0]

    def load_all(self, cancel=None):
        """Stage the full exact set. A failed or cancelled load keeps the cache intact."""
        staged = OrderedDict()
        bytes_used = 0
        for definition_id in self.definitions:
            checkpoint(cancel)
            entry = self._resident.get(definition_id)
            if entry is None:
                entry = self._read_body(definition_id)
            bytes_used += entry[1]
            if bytes_used > self._resident_budget:
                raise AssemblyError('De volledige set past niet in het lokale laadbudget')
            staged[definition_id] = entry
        checkpoint(cancel)
        self._resident = staged
        self._resident_bytes = bytes_used
        return len(staged)

    def measure(self, occurrence_id):
        from phase0.geometry import _properties
        from OCP.BRepGProp import BRepGProp
        from .storage import exact_bounds

        occurrence = self.occurrences[occurrence_id]
        shape = self.exact_body(occurrence.definition_id)
        volume = _properties(shape, BRepGProp.VolumeProperties_s).Mass()
        return {'occurrence': occurrence_id, 'definition': occurrence.definition_id,
                'volume_mm3': volume, 'world_bounds_mm': world_bounds(exact_bounds(shape), occurrence.pose)}

    def joint_for(self, occurrence_id):
        return next((joint for joint in self._dirty_joints.values() if joint.child == occurrence_id), None) or self._reader.joint_for(occurrence_id)

    def edit_joint(self, occurrence_id, value, *, cancel=None):
        """Solve one rooted module or the coupled design, then publish all poses together."""
        if type(value) not in (int, float) or not isfinite(value):
            raise AssemblyError('Jointmaat moet eindig zijn')
        occurrence = self.occurrences[occurrence_id]
        joint = self.joint_for(occurrence_id)
        if joint is None or joint.kind not in ('slider', 'hinge'):
            raise AssemblyError('Kies een occurrence met een lineaire of scharnierende joint')
        checkpoint(cancel)
        self.exact_body(occurrence.definition_id)
        module = None if self._coupled else occurrence.module
        ground = self.grounded if module is None else {module: self.grounded[module]}
        old_joints = {item.id: self._dirty_joints.get(item.id, item) for item in self._reader.joints(module)}
        old_joints.update((item.id, item) for item in self._dirty_joints.values()
                          if item.child in self._new_occurrences and
                          (module is None or self._new_occurrences[item.child].module == module))
        old_joints[joint.id] = replace(joint, value=float(value))
        # A local change has one authoritative solve and one publication. Keep
        # the selected exact body and the warm solver cache in the assembly owner.
        plan = local_plan(1)
        solution = solve(ground, tuple(old_joints.values()), self._reader.couplings() if module is None else (),
                         previous=self._solutions.get(module), dirty_joint_ids=(joint.id,))
        if solution.status not in ('solved', 'underconstrained', 'ok'):
            raise AssemblyError(f'Jointoplossing geweigerd: {solution.diagnostics}')
        if occurrence_id not in solution.poses:
            raise AssemblyError('De joint leverde geen exacte plaatsing op')
        proposals = tuple(replace(self.occurrences[name], pose=pose) for name, pose in solution.poses.items()
                          if name in self.occurrences and self.occurrences[name].pose != pose)
        checkpoint(cancel)
        self._solutions[module] = solution
        self._dirty_joints[joint.id] = old_joints[joint.id]
        self._publish_poses(proposals)
        self.planner_profile = {'operation': 'joint', 'mode': plan.mode, 'job_count': 1,
                                'slots': plan.slots, 'threads_per_job': plan.threads_per_job}
        return Edit(self.revision, proposals, len(solution.dirty_occurrences))

    def _publish_poses(self, proposals):
        for item in proposals:
            self.occurrences[item.id] = item
            self._dirty_poses[item.id] = item.pose
            if self._index is not None:
                self._index.update(item.id, world_bounds(self.definitions[item.definition_id].bounds, item.pose))
        self.revision += 1

    def import_part(self, source, occurrence_id, module, offset, *, kind='fixed', parent=None,
                    axis=(1.0, 0.0, 0.0), cancel=None):
        """Import a validated phase 1 part and attach it to a module datum."""
        from phase1.model import evaluate
        from phase1.storage import load
        from .storage import encode_body, exact_bounds

        definition_id = f'def:{occurrence_id}'
        if definition_id in self.definitions:
            raise AssemblyError('Deze definitienaam bestaat al')
        checkpoint(cancel)
        evaluation = evaluate(load(source), cancel=cancel)
        definition = Definition(definition_id, 'part', exact_bounds(evaluation.stage.shape))
        entry = definition, *encode_body(evaluation.stage.shape)
        return self._place(definition, occurrence_id, module, offset, kind, parent, axis, cancel, entry)

    def place_existing(self, definition_id, occurrence_id, module, offset, *, kind='fixed', parent=None,
                       axis=(1.0, 0.0, 0.0), cancel=None):
        if definition_id not in self.definitions:
            raise AssemblyError('Onbekende gedeelde definitie')
        return self._place(self.definitions[definition_id], occurrence_id, module, offset, kind,
                           parent, axis, cancel)

    def _place(self, definition, occurrence_id, module, offset, kind, parent, axis, cancel, entry=None):
        if (not occurrence_id or occurrence_id in self.occurrences or occurrence_id in self.grounded
                or module not in self.grounded):
            raise AssemblyError('Gebruik een unieke occurrence-naam en een bestaande module')
        if kind not in ('fixed', 'slider', 'hinge') or len(offset) != 3 or not all(map(isfinite, offset)):
            raise AssemblyError('Ongeldige plaatsing of joint')
        parent = parent or module
        if parent == module:
            support = self.grounded[module]
        elif parent in self.occurrences and self.occurrences[parent].module == module:
            support = self.occurrences[parent].pose
        else:
            raise AssemblyError('Kies een bovenliggende occurrence binnen dezelfde module')
        checkpoint(cancel)
        joint = Joint(f'joint:{occurrence_id}', parent, occurrence_id, kind=kind, offset=offset, axis=axis,
                      value=None if kind == 'fixed' else 0.0)
        solution = solve({parent: support}, (joint,))
        pose = solution.poses.get(occurrence_id)
        if pose is None:
            raise AssemblyError(f'Plaatsing mislukt: {solution.diagnostics}')
        checkpoint(cancel)
        item = Occurrence(occurrence_id, definition.id, module, pose)
        if entry is not None:
            self.definitions[definition.id] = definition
            self._new_bodies[definition.id] = entry
        self.occurrences[occurrence_id] = item
        self._occurrences_by_definition[definition.id].add(occurrence_id)
        self._new_occurrences[occurrence_id] = item
        self._dirty_joints[joint.id] = joint
        self._solutions.clear()
        self._index = None
        self.revision += 1
        return Edit(self.revision, (item,), 1, (definition,) if entry is not None else ())

    def replace_part(self, definition_id, source, *, cancel=None):
        from phase1.model import evaluate
        from phase1.storage import load
        from .storage import encode_body, exact_bounds

        if definition_id not in self.definitions:
            raise AssemblyError('Onbekende definitie')
        checkpoint(cancel)
        stage = evaluate(load(source), cancel=cancel).stage
        definition = Definition(definition_id, 'part', exact_bounds(stage.shape))
        body, digest = encode_body(stage.shape)
        checkpoint(cancel)
        self.definitions[definition_id] = definition
        self._new_bodies[definition_id] = (definition, body, digest)
        entry = self._resident.pop(definition_id, None)
        if entry is not None:
            self._resident_bytes -= entry[1]
        self._index = None
        self.revision += 1
        instances = tuple(self.occurrences[name] for name in sorted(self._occurrences_by_definition[definition_id]))
        return Edit(self.revision, instances, 0, (definition,))

    def save(self):
        from .storage import commit_edits

        if self._disk_revision == self.revision:
            return
        commit_edits(self.path, self._disk_revision, self.revision, self._new_bodies.values(),
                     self._new_occurrences.values(), self._dirty_joints.values(), self._dirty_poses)
        self._disk_revision = self.revision
        self._dirty_poses.clear()
        self._dirty_joints.clear()
        self._new_bodies.clear()
        self._new_occurrences.clear()

    def _collision_shape(self, occurrence_id):
        from .collision import PlacedBody

        item = self.occurrences[occurrence_id]
        try:
            shape = self.exact_body(item.definition_id)
        except AssemblyError:
            return None
        return PlacedBody(shape, item.pose.translation, item.pose.rotation)

    def collision_index(self):
        from .collision import CollisionIndex

        if self._index is None:
            self._index = CollisionIndex({name: world_bounds(self.definitions[item.definition_id].bounds, item.pose)
                                          for name, item in self.occurrences.items()})
        return self._index

    def collisions(self, *, dirty=None, clearance=0.0, cancel=None, batch_size=256, max_pairs=None):
        from .collision import CollisionCancelled
        from .planner_jobs import collision_batches

        try:
            for batch in collision_batches(self, dirty=dirty, clearance=clearance, batch_size=batch_size,
                                           max_pairs=max_pairs, cancel=cancel):
                yield from batch
        except CollisionCancelled as error:
            raise Cancelled('Botsingsonderzoek geannuleerd') from error
