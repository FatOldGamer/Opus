"""Associative drawing plans and packages derived from one pinned source."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from phase2.joints import Pose, compose
from phase2.model import Assembly
from phase2.storage import encode_body, exact_bounds

from .drawing import (Anchor, DimensionSpec, DrawingCancelled, DrawingOccurrence, DrawingSource, Polyline, Section,
                      ViewSpec, evaluate_drawing, project, resolve_view_scopes)
from .export import Balloon, BomRow, ExportSheet, ViewLabel, dxf_bytes, pdf_bytes
from .vault import Cancelled as ReleaseCancelled, ReleaseError, Revision, checkpoint, json_bytes


@dataclass(frozen=True)
class BalloonPlan:
    view_id: str
    occurrence: str
    position: tuple[float, float]


@dataclass(frozen=True)
class SheetPlan:
    id: str
    title: str
    views: tuple[ViewSpec, ...]
    dimensions: tuple[DimensionSpec, ...] = ()
    balloons: tuple[BalloonPlan, ...] = ()
    width_mm: float = 420.0
    height_mm: float = 297.0
    bom_top_left: tuple[float, float] | None = None


@dataclass(frozen=True)
class DrawingPlan:
    title: str
    sheets: tuple[SheetPlan, ...]

    def data(self):
        return asdict(self)

    @classmethod
    def from_data(cls, data):
        def vectors(entry, *names):
            return {key: tuple(value) if key in names and value is not None else value
                    for key, value in entry.items()}

        try:
            sheets = []
            for raw in data['sheets']:
                fields = vectors(raw, 'bom_top_left')
                views = []
                for item in raw['views']:
                    view = vectors(item, 'direction', 'up', 'scope', 'origin', 'model_origin')
                    if view.get('section') is not None:
                        view['section'] = Section(**vectors(view['section'], 'point', 'normal'))
                    views.append(ViewSpec(**view))
                dims = []
                for item in fields.get('dimensions', ()):
                    dim = dict(item)
                    for key in ('first', 'second'):
                        dim[key] = Anchor(**vectors(dim[key], 'point'))
                    dims.append(DimensionSpec(**dim))
                balloons = tuple(BalloonPlan(**vectors(item, 'position')) for item in fields.get('balloons', ()))
                sheets.append(SheetPlan(**{**fields, 'views': tuple(views), 'dimensions': tuple(dims),
                                           'balloons': balloons}))
            plan = cls(data['title'], tuple(sheets))
        except (KeyError, TypeError, ValueError) as error:
            raise ReleaseError(f'Ongeldig tekenplan: {error}') from error
        validate_plan(plan)
        return plan


def load_plan(path):
    return DrawingPlan.from_data(json.loads(Path(path).read_text(encoding='utf-8-sig')))


def save_plan(plan, path):
    from .export import _write

    validate_plan(plan)
    _write(path, json_bytes(plan.data()))


def validate_plan(plan):
    from math import isfinite
    from re import fullmatch

    if not plan.sheets or len({sheet.id for sheet in plan.sheets}) != len(plan.sheets):
        raise ReleaseError('Een tekenplan vereist unieke bladen')
    view_ids, dimension_ids = set(), set()
    for sheet in plan.sheets:
        if not fullmatch(r'[A-Za-z0-9_-]+', sheet.id) or not sheet.views:
            raise ReleaseError('Gebruik een geldige bladnaam en minstens één aanzicht')
        if any(not isfinite(n) or n <= 0 for n in (sheet.width_mm, sheet.height_mm)):
            raise ReleaseError('Ongeldige bladmaat')
        local_ids = {view.id for view in sheet.views}
        if len(local_ids) != len(sheet.views) or view_ids.intersection(local_ids):
            raise ReleaseError('Aanzicht-IDs moeten uniek zijn in de tekening')
        for item in (*sheet.dimensions, *sheet.balloons):
            if item.view_id not in local_ids:
                raise ReleaseError('Maat of ballon verwijst buiten het blad')
        for item in sheet.dimensions:
            if item.id in dimension_ids:
                raise ReleaseError('Maat-IDs moeten uniek zijn in de tekening')
            dimension_ids.add(item.id)
        view_ids.update(local_ids)


@dataclass
class SourceData:
    drawing: DrawingSource
    occurrences: dict
    definitions: dict
    assembly: object = None
    part_shape: object = None
    step_model: object = None
    revision: Revision | None = None
    plan: DrawingPlan | None = None


def _assembly_source(assembly, revision, scope):
    from phase2.storage import Reader

    with _open_reader(assembly.path, Reader) as reader:
        hashes = dict(reader.db.execute('SELECT def_id,checksum FROM body'))
    if set(hashes) != set(assembly.definitions):
        raise ReleaseError('De vastgepinde samenstelling mist een exacte definitie')
    ids = set(assembly.occurrences) if scope is None else set(scope)
    if ids.difference(assembly.occurrences):
        raise ReleaseError('Een verwacht occurrence in de tekening ontbreekt in de bron')
    definitions = {}
    occurrences = {}
    for name in sorted(ids):
        item = assembly.occurrences[name]
        definition = assembly.definitions[item.definition_id]
        key = (definition.id, hashes[definition.id])
        definitions[key] = definition.id
        occurrences[name] = DrawingOccurrence(name, key, item.pose, definition.bounds)
    drawing = DrawingSource(revision, tuple(occurrences.values()), lambda key: assembly.exact_body(definitions[key]))
    return SourceData(drawing, occurrences, definitions, assembly=assembly)


@contextmanager
def _open_reader(path, reader_type):
    reader = reader_type(path)
    try:
        yield reader
    finally:
        reader.close()


@contextmanager
def drawing_source(vault, revision, plan=None, cancel=None):
    ids = None
    if plan is not None:
        views = [view for sheet in plan.sheets for view in sheet.views]
        if not any(view.parent is None and view.scope is None for view in views):
            ids = {name for view in views if view.scope is not None for name in view.scope}
    with vault.materialize(revision, cancel) as path:
        if revision.format == '.opusasm':
            with Assembly(path) as assembly:
                yield replace(_assembly_source(assembly, revision.id, ids), revision=revision, plan=plan)
            return
        if revision.format == '.opus':
            from phase1.model import evaluate
            from phase1.storage import load

            model = evaluate(load(path), cancel=cancel)
            shape = model.stage.shape
            _, digest = encode_body(shape)
            from phase0.geometry import _describe

            anchors = tuple((name, tuple(tuple(_describe(item)['center']) for item in candidates))
                            for name, candidates in sorted(model.stage.refs.items()))
            occurrence = DrawingOccurrence('part', ('part', digest), Pose(), exact_bounds(shape), anchors)
            source = SourceData(DrawingSource(revision.id, (occurrence,), lambda key: shape),
                                {'part': occurrence}, {occurrence.definition_key: model.document.title}, part_shape=shape)
        else:
            from .step import read_step

            source = _step_source(read_step(path), revision, ids)
        yield replace(source, revision=revision, plan=plan)


def _step_source(model, revision, scope):
    products = {item.id: item for item in model.products}
    occurrences, definitions, shapes = {}, {}, {}

    def walk(product_id, name, pose, visited):
        if product_id in visited:
            raise ReleaseError('Cyclische STEP-productstructuur')
        product = products[product_id]
        if product.children:
            for child in product.children:
                walk(child.product_id, f'{name}/{child.id}', compose(pose, child.pose), (*visited, product_id))
        elif scope is None or name in scope:
            if product.shape is None:
                raise ReleaseError('STEP-product mist een exacte vorm')
            if product_id not in shapes:
                _, digest = encode_body(product.shape)
                shapes[product_id] = (product_id, digest), product.shape, exact_bounds(product.shape)
            key, _, bounds = shapes[product_id]
            definitions[key] = product.name or product_id
            occurrences[name] = DrawingOccurrence(name, key, pose, bounds)

    for root in model.roots:
        walk(root, root, Pose(), ())
    if scope is not None and set(occurrences) != scope:
        raise ReleaseError('Een STEP-occurrence uit het tekenplan ontbreekt')
    return SourceData(DrawingSource(revision.id, tuple(occurrences.values()), lambda key: shapes[key[0]][1]),
                      occurrences, definitions, step_model=model)


def _clock():
    return perf_counter_ns() / 1e6


@dataclass(frozen=True)
class Prepared:
    revision: object
    drawing: object
    sheets: tuple
    files: dict
    timings: dict


def _sheet_bom(source, sheet, exact_views):
    visible = {name for view in sheet.views for name in exact_views[view.id].scope}
    counts = Counter(source.occurrences[name].definition_key for name in visible)
    ordered = sorted(counts, key=lambda key: (source.definitions[key], key[0]))
    numbers = {key: index for index, key in enumerate(ordered, 1)}
    rows = tuple(BomRow(str(numbers[key]), source.definitions[key], counts[key], key[0]) for key in ordered)
    return rows, numbers


def _balloons(source, sheet, numbers, exact_views):
    views = {view.id: view for view in sheet.views}
    outputs = []
    for item in sheet.balloons:
        view = views[item.view_id]
        if item.occurrence not in exact_views[view.id].scope:
            raise ReleaseError(f'Ballon op blad {sheet.id!r} verwijst buiten aanzicht {view.id!r} '
                               f'naar occurrence {item.occurrence!r}')
        occurrence = source.occurrences[item.occurrence]
        midpoint = tuple((occurrence.bounds[i] + occurrence.bounds[i + 3]) / 2 for i in range(3))
        anchor = project(view, occurrence.pose.point(midpoint))
        outputs.append(Balloon(str(numbers[occurrence.definition_key]), anchor, item.position))
    return tuple(outputs)


def _labels(sheet, results=None):
    labels = []
    for view in sheet.views:
        left, bottom = view.origin
        height = bottom - 4
        if results is not None:
            points = [point for line in results[view.id].lines for point in line.points]
            if points:
                left = min(point[0] for point in points)
                height = min(sheet.height_mm - 12, max(point[1] for point in points) + 4)
        labels.append(ViewLabel(view.id.rsplit('-', 1)[-1], (left, height), view.scale))
    return tuple(labels)


def _view_bounds(sheet, results):
    bounds = {}
    for view in sheet.views:
        points = [point for line in results[view.id].lines for point in line.points]
        if points:
            x, y = zip(*points)
            bounds[view.id] = min(x), min(y), max(x), max(y)
    return bounds


def _render_drawing(source, revision, plan, previous, cancel, source_ms, planner):
    started = _clock()
    views = tuple(view for sheet in plan.sheets for view in sheet.views)
    dimension_specs = tuple(dim for sheet in plan.sheets for dim in sheet.dimensions)
    try:
        result = evaluate_drawing(source.drawing, views, dimension_specs, previous=previous, cancel=cancel, planner=planner)
    except DrawingCancelled as error:
        raise ReleaseCancelled('Tekening bijwerken geannuleerd') from error
    checkpoint(cancel)
    exact = _clock()
    sheets, bom_data = [], {}
    for sheet in plan.sheets:
        checkpoint(cancel)
        bom, numbers = _sheet_bom(source, sheet, result.views)
        bom_data[sheet.id] = [asdict(row) for row in bom]
        lines = tuple(line for view in sheet.views for line in result.views[view.id].lines)
        dimensions = tuple(result.dimensions[item.id] for item in sheet.dimensions)
        sheets.append(ExportSheet(sheet.id, sheet.title, f'R{revision.id}', lines, dimensions, bom,
                                  sheet.width_mm, sheet.height_mm, view_labels=_labels(sheet, result.views),
                                  balloons=_balloons(source, sheet, numbers, result.views), bom_top_left=sheet.bom_top_left,
                                  view_bounds=_view_bounds(sheet, result.views)))
    checkpoint(cancel)
    timings = {'source_ms': source_ms, 'exact_ms': exact - started, 'layout_ms': _clock() - exact}
    return Prepared(revision, result, tuple(sheets), {}, timings), bom_data


@contextmanager
def _prepare_drawing(vault, revision, plan, previous, cancel, planner):
    validate_plan(plan)
    revision = vault.revision(revision) if isinstance(revision, int) else revision
    start = _clock()
    with drawing_source(vault, revision, plan, cancel) as source:
        drawing, bom_data = _render_drawing(source, revision, plan, previous, cancel, _clock() - start, planner)
        yield drawing, source, bom_data


def prepare_drawing(vault, revision, plan, *, previous=None, cancel=None, planner=None):
    """Compute all exact sheets, dimensions and BOM without serializing files."""
    with _prepare_drawing(vault, revision, plan, previous, cancel, planner) as (drawing, _, _):
        return drawing


def prepare_open_drawing(source, revision, plan, *, previous=None, cancel=None, planner=None):
    """Update exact sheets against the source already opened for this revision and plan."""
    validate_plan(plan)
    if source.revision != revision or source.plan != plan:
        raise ReleaseError('De geopende tekenbron hoort bij een andere revisie of een ander tekenplan')
    drawing, _ = _render_drawing(source, revision, plan, previous, cancel, 0.0, planner)
    return drawing


def prepare(vault, revision, plan, *, previous=None, with_step=False, cancel=None, planner=None):
    with _prepare_drawing(vault, revision, plan, previous, cancel, planner) as (drawing, source, bom_data):
        start_export = _clock()
        revision, result, sheets = drawing.revision, drawing.drawing, drawing.sheets
        draw = result.data()
        files = {'drawing-plan.json': json_bytes(plan.data()),
                 'drawing-data.json': json_bytes({key: draw[key] for key in ('revision', 'views', 'dimensions')}),
                 'bom.json': json_bytes({'source_revision': revision.id, 'sheets': bom_data}),
                 'drawing.pdf': pdf_bytes(tuple(sheets))}
        for page, sheet in enumerate(sheets, 1):
            checkpoint(cancel)
            files[f'dxf/{sheet.id}.dxf'] = dxf_bytes(sheet, page=page, pages=len(sheets))
        if with_step:
            files['model.step'], report = _step_bundle(source, revision, cancel)
            files['step-report.json'] = json_bytes({'source_revision': revision.id, **report})
        checkpoint(cancel)
    return replace(drawing, files=files, timings={
        **drawing.timings, 'vector_export_ms': drawing.timings['layout_ms'] + _clock() - start_export})


def _step_bytes(source, revision):
    return _step_bundle(source, revision)[0]


def _step_bundle(source, revision, cancel=None):
    from .step import StepModel, StepProduct, from_assembly, write_step

    if source.assembly is not None:
        model = from_assembly(source.assembly, cancel=cancel)
    elif source.part_shape is not None:
        model = StepModel((StepProduct('part', source.part_shape, revision.document),), ('part',))
    else:
        model = source.step_model
    with TemporaryDirectory(prefix='opus-ap242-') as folder:
        target = Path(folder) / 'model.step'
        report = asdict(write_step(target, model, cancel=cancel))
        del report['path']
        return target.read_bytes(), report


def release(vault, name, revision, plan, *, previous=None, with_step=False, cancel=None, fault=None, planner=None):
    prepared = prepare(vault, revision, plan, previous=previous, with_step=with_step, cancel=cancel, planner=planner)
    started = _clock()
    manifest = vault.publish(name, prepared.revision, prepared.files, profile='drawing+AP242' if with_step else 'drawing',
                             cancel=cancel, fault=fault)
    return manifest, replace(prepared, timings={**prepared.timings, 'publish_ms': _clock() - started})


def default_plan(vault, revision, module=None, cancel=None):
    """Start an A3 first-angle sheet with a fitted local projection frame."""
    from phase2.model import world_bounds

    revision = vault.revision(revision) if isinstance(revision, int) else revision
    with drawing_source(vault, revision, cancel=cancel) as source:
        if source.assembly is not None:
            module = module or next(iter(source.assembly.grounded), None)
            scope = tuple(name for name, item in source.assembly.occurrences.items() if item.module == module)
        else:
            scope = tuple(source.occurrences)
        if not scope:
            raise ReleaseError('Deze selectie bevat geen te tekenen onderdelen')
        boxes = [world_bounds(source.occurrences[name].bounds, source.occurrences[name].pose) for name in scope]
        origin = tuple(min(box[dim] for box in boxes) for dim in range(3))
        high = tuple(max(box[dim + 3] for box in boxes) for dim in range(3))
        x, y, z = (max(end - start, 0.01) for start, end in zip(origin, high, strict=True))
        requested_scale = min(1.0, 185 / x, 106 / y, 65 / z)
        scale = next((1 / divisor for divisor in (1, 2, 5, 10, 20, 50, 100, 200)
                      if 1 / divisor <= requested_scale), requested_scale)
        common = dict(scope=scope, scale=scale, model_origin=origin)
        front = ViewSpec('S01-Vooraanzicht', (0, 1, 0), (0, 0, 1), origin=(20, 182), **common)
        top = ViewSpec('S01-Bovenaanzicht', (0, 0, -1), (0, 1, 0), origin=(20, 46),
                       parent=front.id, **common)
        cut = Section((origin[0], origin[1] + y / 2, origin[2]), (0, -1, 0))
        section = ViewSpec('S01-Doorsnede', front.direction, front.up, origin=(220, 182), section=cut, **common)
        target = next((name for name in scope if name.endswith(':sled')), scope[0])
        start = Anchor(None, 'datum', origin) if target.endswith(':sled') else Anchor(target, 'min_x')
        end = Anchor(target, 'min_x' if target.endswith(':sled') else 'max_x')
        first = DimensionSpec('S01-M01', top.id, start, end)
        balloon = BalloonPlan(top.id, target, (min(210, 23 + scale * x), 43 + scale * y))
        title = f'{revision.document} - {module}' if module else revision.document
        return DrawingPlan(title, (SheetPlan('S01', title, (front, top, section), (first,), (balloon,),
                                             bom_top_left=(240, 150)),))


def preview(vault, revision, plan, *, cancel=None):
    """Draw provisional outline rectangles straight from manifest bounds."""
    validate_plan(plan)
    revision = vault.revision(revision) if isinstance(revision, int) else revision
    sheets = []
    with drawing_source(vault, revision, plan, cancel) as source:
        views = {view.id: view for sheet in plan.sheets for view in sheet.views}
        scopes = resolve_view_scopes(views, source.occurrences)
        for sheet in plan.sheets:
            lines = []
            for view in sheet.views:
                checkpoint(cancel)
                for name in scopes[view.id]:
                    item = source.occurrences[name]
                    projected = [project(view, item.pose.point(point))
                                 for point in ((x, y, z) for x in (item.bounds[0], item.bounds[3])
                                               for y in (item.bounds[1], item.bounds[4])
                                               for z in (item.bounds[2], item.bounds[5]))]
                    x0, y0 = map(min, zip(*projected))
                    x1, y1 = map(max, zip(*projected))
                    lines.append(Polyline(((x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)), 'visible'))
            sheets.append(ExportSheet(sheet.id, sheet.title, f'R{revision.id} preview', tuple(lines),
                                      width_mm=sheet.width_mm, height_mm=sheet.height_mm, view_labels=_labels(sheet)))
    return tuple(sheets)
