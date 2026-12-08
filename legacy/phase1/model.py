"""Parametric part definitions, incremental evaluation and revision history."""

import ast
from dataclasses import asdict, dataclass, field, replace
from math import hypot, isfinite, ulp
import re
from time import perf_counter_ns

from phase0.geometry import GeometryError, Stage

from . import features
from .gate_policy import GateRun
from .query import OutputPortCache, PortDecision, compare_output_ports, output_ports
from .references import PersistentReference, provenance, reference_key
from .sketch import Circle, Constraint, Line, Point, Sketch, solve


class ModelError(ValueError):
    """The proposed part cannot be evaluated."""


class Cancelled(Exception):
    """The caller dropped this calculation before publication."""


@dataclass(frozen=True)
class Feature:
    id: str
    kind: str
    values: tuple[tuple[str, float | str | None], ...]
    anchor: str | PersistentReference | None = None
    suppressed: bool = False


@dataclass(frozen=True)
class Document:
    title: str
    parameters: tuple[tuple[str, float | str], ...]
    sketch: Sketch
    profile: tuple[str, ...]
    features: tuple[Feature, ...]

    def data(self):
        data = asdict(self)
        for constraint in data['sketch']['constraints']:
            if constraint['id'] is None:
                del constraint['id']
        return data

    @classmethod
    def from_data(cls, data):
        def anchor(value):
            if isinstance(value, dict):
                return PersistentReference.from_data(value)
            if value is not None and not isinstance(value, str):
                raise ValueError('Ongeldige featurereferentie')
            return value

        try:
            sketch = data['sketch']
            constraints = []
            for item in sketch['constraints']:
                value = item.get('value')
                if isinstance(value, list):
                    value = tuple(value)
                constraints.append(Constraint(item['kind'], tuple(item['refs']), value, item.get('id')))
            return cls(
                data['title'], tuple(map(tuple, data['parameters'])),
                Sketch(
                    tuple(Point(**point) for point in sketch['points']),
                    tuple(Line(**line) for line in sketch['lines']),
                    tuple(Circle(**circle) for circle in sketch['circles']),
                    tuple(constraints),
                ),
                tuple(data['profile']),
                tuple(Feature(item['id'], item['kind'], tuple(map(tuple, item['values'])),
                              anchor(item.get('anchor')), item.get('suppressed', False))
                      for item in data['features']),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ModelError('Ongeldige onderdeeldefinitie') from error


@dataclass(frozen=True)
class Quantity:
    value: float
    unit: str = ''


UNITS = {'mm': Quantity(1, 'length'), 'cm': Quantity(10, 'length'),
         'm': Quantity(1000, 'length'), 'inch': Quantity(25.4, 'length'),
         'deg': Quantity(1, 'angle')}
UNIT_SUFFIX = re.compile(r'(?<![\w.])((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(mm|cm|inch|deg|m)\b')


def _binary(operator, a, b):
    if isinstance(operator, (ast.Add, ast.Sub)) and a.unit == b.unit:
        return Quantity(a.value + (b.value if isinstance(operator, ast.Add) else -b.value), a.unit)
    if isinstance(operator, ast.Mult) and not (a.unit and b.unit):
        return Quantity(a.value * b.value, a.unit or b.unit)
    if isinstance(operator, ast.Div) and (not b.unit or a.unit == b.unit):
        return Quantity(a.value / b.value, '' if b.unit else a.unit)
    raise ModelError('Expressie combineert onverenigbare eenheden of operatoren')


class Parameters:
    def __init__(self, pairs):
        self.inputs = dict(pairs)
        if len(self.inputs) != len(pairs) or any(not isinstance(name, str) or not name.isidentifier()
                                                  or name in UNITS for name in self.inputs):
            raise ModelError('Gebruik unieke parameternamen die geen eenheid zijn')
        self.results = {}
        self.evaluating = set()
        for name in self.inputs:
            self._read(name)

    def _read(self, name):
        if name in UNITS:
            return UNITS[name]
        if name in self.results:
            return self.results[name]
        if name in self.evaluating:
            raise ModelError(f'Circulaire parameterafhankelijkheid bij {name}')
        if name not in self.inputs:
            raise ModelError(f'Onbekende parameter {name}')
        self.evaluating.add(name)
        self.results[name] = self._quantity(self.inputs[name])
        self.evaluating.remove(name)
        return self.results[name]

    def _walk(self, node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Quantity(float(node.value))
        if isinstance(node, ast.Name):
            return self._read(node.id)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            amount = self._walk(node.operand)
            return Quantity(amount.value * (-1 if isinstance(node.op, ast.USub) else 1), amount.unit)
        if isinstance(node, ast.BinOp):
            return _binary(node.op, self._walk(node.left), self._walk(node.right))
        raise ModelError('Gebruik getallen, parameternamen, eenheden en de operatoren + − × ÷')

    def _quantity(self, value):
        try:
            if type(value) in (float, int):
                amount = Quantity(float(value))
            elif isinstance(value, str) and len(value) <= 256:
                expr = UNIT_SUFFIX.sub(r'(\1*\2)', value.strip().replace(',', '.'))
                amount = self._walk(ast.parse(expr, mode='eval').body)
            else:
                raise ModelError('Ongeldige parameterwaarde')
        except (SyntaxError, ArithmeticError, RecursionError) as error:
            raise ModelError(f'Ongeldige expressie {value!r}') from error
        if not isfinite(amount.value):
            raise ModelError('Maat moet eindig zijn')
        return amount

    def number(self, value, unit='length'):
        amount = self._quantity(value)
        if amount.unit and amount.unit != unit:
            raise ModelError(f'Verwacht een {dict(length="lengtemaat", angle="hoek", **{"": "getal"})[unit]}')
        return amount.value


def rectangle(width=120.0, depth=72.0):
    points = (Point('A', 0.0, 0.0), Point('B', width, 0.0),
              Point('C', width, depth), Point('D', 0.0, depth))
    lines = (Line('AB', 'A', 'B'), Line('BC', 'B', 'C'),
             Line('CD', 'C', 'D'), Line('DA', 'D', 'A'))
    constraints = (
        Constraint('fix', ('A',), (0.0, 0.0)),
        Constraint('horizontal', ('AB',)), Constraint('vertical', ('BC',)),
        Constraint('horizontal', ('CD',)), Constraint('vertical', ('DA',)),
        Constraint('distance_x', ('A', 'B'), 'breedte'),
        Constraint('distance_y', ('B', 'C'), 'diepte'),
    )
    return Sketch(points, lines, (), constraints)


def new_document():
    return Document(
        'Nieuw onderdeel', (('breedte', '120 mm'), ('diepte', '72 mm'), ('hoogte', '12 mm')),
        rectangle(), ('A', 'B', 'C', 'D'),
        (Feature('Extrusie 1', 'extrude', (('height', 'hoogte'),)),
         Feature('Gat 1', 'hole', (('x', 'breedte/3'), ('y', 'diepte/2'),
                                  ('diameter', '16 mm'), ('depth', None)), 'face'),
         Feature('Afronding 1', 'fillet', (('radius', '4 mm'),), 'rear_top')),
    )


def update_parameter(document, name, value):
    parameters = dict(document.parameters)
    parameters[name] = value
    return replace(document, parameters=tuple(parameters.items()))


def _resolve_sketch(sketch, parameters):
    def constraint_value(constraint):
        unit = 'angle' if constraint.kind == 'angle' else 'length'
        value = constraint.value
        if value is None:
            return None
        if isinstance(value, tuple):
            return tuple(parameters.number(item, unit) for item in value)
        return parameters.number(value, unit)

    return replace(sketch, constraints=tuple(replace(item, value=constraint_value(item))
                                              for item in sketch.constraints))


@dataclass(frozen=True)
class Step:
    name: str
    elapsed_ms: float
    reused: bool


@dataclass(frozen=True)
class FeatureResult:
    key: tuple
    parent: object
    stage: object
    _port_cache: OutputPortCache = field(default_factory=OutputPortCache, repr=False, compare=False)
    _build_ms: float = field(default=0., repr=False, compare=False)


@dataclass(frozen=True)
class Evaluation:
    document: Document
    resolved_sketch: Sketch
    solution: object
    features: dict
    stage: object
    measure: dict
    profile: tuple[Step, ...]
    _plate_prefix: tuple | None = field(default=None, repr=False, compare=False)
    _gate_statistics: dict = field(default_factory=dict, repr=False, compare=False)
    _validation_ms: float = field(default=0., repr=False, compare=False)
    gate_events: tuple = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class _HoleBase:
    stage: object
    edges: tuple[tuple[float, float, float, float, float, float], ...]
    top: float
    height: float
    clearance: float


@dataclass(eq=False, frozen=True)
class _DeferredPlateHole:
    """Keep a feature's exact prefix addressable without building all prefixes."""

    base: _HoleBase
    predecessor: '_DeferredPlateHole | None'
    feature_id: str
    cutter: tuple
    face: str | PersistentReference
    _cache: dict = field(default_factory=dict, init=False, repr=False)

    def prefix(self):
        current = self
        while current is not None:
            yield current
            current = current.predecessor

    def materialize(self, checkpoint, *, stock_at=None, retain=True):
        if 'body' in self._cache:
            return self._cache['body']
        pending = []
        stock = self.base.stage
        for item in self.prefix():
            if stock_at is not None and item is stock_at[0]:
                stock = stock_at[1]
                break
            if 'body' in item._cache:
                stock = item._cache['body']
                break
            pending.append(item)
        pending.reverse()
        checkpoint()
        result = None
        if len(pending) > 1:
            try:
                cutters = tuple(item.cutter for item in pending)
                result = features.cut_through_holes(stock, cutters, self.base.top, self.base.height)
            except GeometryError:
                # The ordinary path retains feature-level errors and reference history.
                pass
        if result is None:
            result = stock
            for item in pending:
                checkpoint()
                try:
                    result = features.hole(result, *item.cutter, face=item.face)
                except GeometryError as error:
                    raise ModelError(f'{item.feature_id}: {error}') from error
        checkpoint()
        return self._cache.setdefault('body', result) if retain else result

    @property
    def shape(self):
        return self.materialize(_no_checkpoint).shape

    @property
    def refs(self):
        return self.materialize(_no_checkpoint).refs

    @property
    def ancestry(self):
        return self.materialize(_no_checkpoint).ancestry

    @property
    def origins(self):
        return provenance(self.materialize(_no_checkpoint))

    @property
    def ambiguous(self):
        return getattr(self.materialize(_no_checkpoint), 'ambiguous', frozenset())


def _no_checkpoint():
    pass


def _late_plate_prefix(stage, previous):
    if previous is None or not isinstance(stage, _DeferredPlateHole):
        return None
    # An extra native cut pays back only when a long common prefix precedes
    # a short edited suffix. Keep the original single batch for early edits.
    for suffix, node in enumerate(stage.prefix()):
        if suffix > 4:
            return None
        entry = previous.features.get(node.feature_id)
        if entry is not None and entry.stage is node:
            if suffix and sum(1 for _ in node.prefix()) >= max(32, 8 * suffix):
                return node
            return None
    return None


# Only use batching for disks with more clearance than the kernel's base tolerance.
_HOLE_CLEARANCE = 1e-5


def _plate_base(stage, corners):
    if stage is None or stage.ancestry.get('operation') != 'extrude' or len(corners) < 3:
        return None
    edges = []
    for i, (x, y) in enumerate(corners):
        following = (i + 1) % len(corners)
        next_x, next_y = corners[following]
        dx, dy = next_x - x, next_y - y
        length = hypot(dx, dy)
        if not isfinite(length) or length <= _HOLE_CLEARANCE:
            return None
        edges.append((x, y, next_y, dx / length, dy / length, length))
    try:
        top, height = features._hole_extent(stage, 'face', None)
    except RuntimeError:
        return None
    if not isfinite(top) or not isfinite(height) or height <= 2 + _HOLE_CLEARANCE:
        return None
    clearance = max(_HOLE_CLEARANCE, 32 * max(ulp(value) for corner in corners for value in corner))
    return _HoleBase(stage, tuple(edges), top, height, clearance)


def _interior_disk(base, x, y, radius):
    # A disk is wholly inside the original extruded polygon if its centre
    # passes the ray test and it stays away from every finite boundary edge.
    inside = False
    margin = radius + base.clearance
    for px, py, next_y, u, v, length in base.edges:
        dx, dy = x - px, y - py
        along = min(length, max(0., u * dx + v * dy))
        distance = hypot(dx - along * u, dy - along * v)
        if not isfinite(distance) or distance <= margin:
            return False
        if (py > y) != (next_y > y) and (u * dy - v * dx > 0) == (v > 0):
            inside = not inside
    return inside


def _defer_plate_hole(feature, stage, corners, args):
    anchor = feature.anchor or 'face'
    if (feature.kind != 'hole' or reference_key(anchor) != 'face'
            or set(args) - {'x', 'y', 'diameter', 'depth'} or args.get('depth') is not None):
        return None
    cutter = tuple(args.get(name) for name in ('x', 'y', 'diameter'))
    if any(value is None or not isfinite(value) for value in cutter):
        return None
    x, y, diameter = cutter
    radius = diameter / 2
    previous = stage if isinstance(stage, _DeferredPlateHole) else None
    base = previous.base if previous is not None else _plate_base(stage, corners)
    if base is None or radius <= base.clearance:
        return None
    # Qualified through-holes leave the original planar support connected.
    # Check its exact origin before deferring, without materializing the prefix.
    if isinstance(anchor, PersistentReference) and anchor.origins != provenance(base.stage).get('face'):
        return None
    if not _interior_disk(base, x, y, radius):
        return None
    if previous is not None:
        for prior in previous.prefix():
            px, py, width = prior.cutter
            if hypot(x - px, y - py) <= radius + width / 2 + base.clearance:
                return None
    return _DeferredPlateHole(base, previous, feature.id, cutter, anchor)


def _feature_args(feature, parameters):
    args = {}
    for name, value in feature.values:
        if name in args:
            raise ModelError(f'Dubbele invoer voor {name}')
        unit = 'angle' if name == 'angle_degrees' else ('' if name == 'count' else 'length')
        args[name] = None if value is None else parameters.number(value, unit)
    if 'count' in args:
        if args['count'] is None or not args['count'].is_integer():
            raise ModelError('Aantal exemplaren moet een geheel getal zijn')
        args['count'] = int(args['count'])
    return args


def _run_feature(feature, stage, corners, point_ids, args):
    kind = feature.kind
    if stage is None:
        if kind == 'extrude':
            return features.extrude(corners, point_ids=point_ids, reference_source=feature.id, **args)
        if kind == 'revolve':
            return features.revolve(corners, point_ids=point_ids, reference_source=feature.id, **args)
        raise ModelError('Begin met een extrusie of rotatie')
    if kind in ('hole', 'pattern'):
        operation = features.hole if kind == 'hole' else features.pattern
        return operation(stage, **args, face=feature.anchor or 'face')
    if kind == 'fillet':
        return features.fillet(stage, **args, edge=feature.anchor or 'rear_top')
    if kind == 'chamfer':
        return features.chamfer(stage, **args, edge=feature.anchor or 'front_bottom')
    raise ModelError(f'Niet-ondersteunde feature {kind}')


def evaluate(document, previous=None, cancel=None):
    """Recompute changed queries and cut off propagation when their exact outputs agree."""
    steps = []

    def checkpoint():
        if cancel is not None and cancel():
            raise Cancelled

    def record(name, since, reused=False):
        steps.append(Step(name, (perf_counter_ns() - since) / 1e6, reused))

    def exact_stage(candidate, stock_at=None):
        if not isinstance(candidate, _DeferredPlateHole):
            return candidate
        started = perf_counter_ns()
        try:
            return candidate.materialize(checkpoint, stock_at=stock_at)
        finally:
            elapsed = (perf_counter_ns() - started) / 1e6
            steps[-1] = replace(steps[-1], elapsed_ms=steps[-1].elapsed_ms + elapsed)

    checkpoint()
    start = perf_counter_ns()
    parameters = Parameters(document.parameters)
    sketch = _resolve_sketch(document.sketch, parameters)
    record('parameters', start)
    start = perf_counter_ns()
    reuse_sketch = previous is not None and sketch == previous.resolved_sketch
    try:
        solution = previous.solution if reuse_sketch else solve(sketch)
    except ValueError as error:
        raise ModelError(f'Schets: {error}') from error
    if solution.status in ('inconsistent', 'nonconvergent'):
        conflicts = {label for item in solution.diagnostics if item.code == 'conflict' for label in item.constraint_ids}
        violated = {label for item in solution.diagnostics if item.code == 'unsatisfied' for label in item.constraint_ids}
        message = f'Schets voldoet niet. Residu {solution.max_residual:.3g}.'
        if conflicts:
            message += ' Botsende constraints ' + ', '.join(sorted(conflicts)) + '.'
        if violated - conflicts:
            message += ' Buiten tolerantie ' + ', '.join(sorted(violated - conflicts)) + '.'
        raise ModelError(message)
    record('sketch', start, reuse_sketch)

    if not isinstance(document.title, str) or len(set(document.profile)) != len(document.profile):
        raise ModelError('Ongeldige naam of profieldefinitie')
    try:
        corners = tuple(solution.points[name] for name in document.profile)
    except KeyError as error:
        raise ModelError(f'Onbekend profielpunt {error.args[0]}') from error
    if len(corners) < 3:
        raise ModelError('Een profiel vereist ten minste drie hoekpunten')
    seen = set()
    stage = None
    results = {}
    gate = GateRun(previous._gate_statistics) if previous is not None else None

    def downstream_cost(index):
        return previous._validation_ms + sum(
            previous.features[item.id]._build_ms for item in document.features[index + 1:]
            if not item.suppressed and item.id in previous.features
        )

    for index, feature in enumerate(document.features):
        checkpoint()
        if not feature.id.strip() or feature.id in seen:
            exact_stage(stage)
            raise ModelError('Een feature vereist een unieke naam')
        seen.add(feature.id)
        if feature.suppressed:
            continue
        start = perf_counter_ns()
        try:
            args = _feature_args(feature, parameters)
            profile_key = (document.profile, corners) if stage is None else ()
            key = feature.kind, tuple(sorted(args.items())), feature.anchor, profile_key
            entry = previous.features.get(feature.id) if previous is not None else None
            reuse = entry is not None and entry.key == key and entry.parent is stage
        except (GeometryError, TypeError, ModelError) as error:
            exact_stage(stage)
            raise ModelError(f'{feature.id}: {error}') from error
        if not reuse:
            deferred = _defer_plate_hole(feature, stage, corners, args)
            port_cache = OutputPortCache()
            build_ms = 0.
            if deferred is None:
                source = exact_stage(stage)
                start = perf_counter_ns()
                try:
                    deferred = _run_feature(feature, source, corners, document.profile, args)
                except (GeometryError, TypeError, ModelError) as error:
                    raise ModelError(f'{feature.id}: {error}') from error
                build_ms = (perf_counter_ns() - start) / 1e6
                if entry is not None and entry.key[0] == feature.kind and isinstance(entry.stage, Stage):
                    same_parent = entry.parent is stage
                    permit = gate.start(feature.id, entry.key, key, same_parent, lambda: downstream_cost(index))
                    if permit is not None:
                        checkpoint()
                        compare_started = perf_counter_ns()
                        decision = compare_output_ports(deferred, entry.stage, port_cache, entry._port_cache,
                                                        certify=output_ports)
                        gate.finish(feature.id, entry.key, key, same_parent, permit, decision,
                                    (perf_counter_ns() - compare_started) / 1e6)
                        if decision is PortDecision.EQUAL:
                            deferred = entry.stage
                            port_cache = entry._port_cache
            entry = FeatureResult(key, stage, deferred, port_cache, build_ms)
        results[feature.id] = entry
        stage = entry.stage
        record(feature.id, start, reuse)
    if stage is None:
        raise ModelError('Het onderdeel heeft geen actieve body')
    checkpoint()
    reuse = previous is not None and previous.stage is stage
    plate_prefix = previous._plate_prefix if reuse else None
    if not reuse:
        prefix = _late_plate_prefix(stage, previous)
        if prefix is not None:
            prior_prefix = previous._plate_prefix
            if prior_prefix is not None and prefix is prior_prefix[0]:
                plate_prefix = prior_prefix
            else:
                start = perf_counter_ns()
                try:
                    stock = prefix.materialize(checkpoint, stock_at=prior_prefix, retain=False)
                except ModelError:
                    # The normal terminal build still owns feature diagnostics.
                    pass
                else:
                    plate_prefix = (prefix, stock)
                steps[-1] = replace(steps[-1], elapsed_ms=steps[-1].elapsed_ms + (perf_counter_ns() - start) / 1e6)
    try:
        output = stage if reuse else exact_stage(stage, plate_prefix)
    except ModelError:
        if plate_prefix is None:
            raise
        plate_prefix = None
        output = exact_stage(stage)
    start = perf_counter_ns()
    measured = previous.measure if reuse else features.measure(output)
    if not measured['valid'] or measured['solids'] != 1:
        raise ModelError('Verwacht één geldig gesloten solid')
    record('validation', start, reuse)
    checkpoint()
    return Evaluation(document, sketch, solution, results, stage, measured, tuple(steps), plate_prefix,
                      _gate_statistics=gate.statistics() if gate is not None else {},
                      _validation_ms=previous._validation_ms if reuse else steps[-1].elapsed_ms,
                      gate_events=tuple(gate.events) if gate is not None else ())


@dataclass(frozen=True)
class Request:
    revision: int
    document: Document
    action: str
    cursor: int


class History:
    """Only the most recent successfully evaluated request may enter the timeline."""

    def __init__(self):
        self._versions = []
        self.cursor = -1
        self.generation = 0
        self.pending = None

    @property
    def current(self):
        return self._versions[self.cursor] if self.cursor >= 0 else None

    @property
    def draft(self):
        return self.pending.document if self.pending is not None else self.current

    @property
    def can_undo(self):
        return self.cursor > 0

    @property
    def can_redo(self):
        return self.cursor + 1 < len(self._versions)

    def request(self, document=None, action='edit'):
        cursor = self.cursor
        if action == 'undo' and self.can_undo:
            cursor -= 1
            document = self._versions[cursor]
        elif action == 'redo' and self.can_redo:
            cursor += 1
            document = self._versions[cursor]
        elif action not in ('edit', 'open'):
            return None
        if document is None:
            return None
        self.generation += 1
        self.pending = Request(self.generation, document, action, cursor)
        return self.pending

    def cancel(self):
        self.generation += 1
        self.pending = None
        return self.generation

    def rejects(self, revision):
        if self.pending is None or revision != self.pending.revision:
            return False
        self.pending = None
        return True

    def accept(self, revision):
        request = self.pending
        if request is None or revision != request.revision:
            return False
        self.pending = None
        if request.action == 'open' or self.cursor < 0:
            self._versions = [request.document]
            self.cursor = 0
        elif request.action in ('undo', 'redo'):
            self.cursor = request.cursor
        elif request.document != self.current:
            del self._versions[self.cursor + 1:]
            self._versions.append(request.document)
            self.cursor += 1
        return True
