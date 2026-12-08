"""Vector export of evaluated technical sheets in millimetres, with y pointing up."""

from collections import defaultdict
from dataclasses import dataclass
from io import BytesIO
from math import cos, hypot, isfinite, radians, sin, sqrt
from os import fsync, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Mapping, Protocol
from unicodedata import normalize
from zlib import compress


Point = tuple[float, float]
MM_TO_PT = 72 / 25.4


class Polyline(Protocol):
    points: tuple[Point, ...]
    kind: str


class Dimension(Protocol):
    id: str
    view_id: str
    first: Point
    second: Point
    axis: str
    label: str
    value: float


@dataclass(frozen=True, slots=True)
class BomRow:
    item: str
    description: str
    quantity: int
    part_number: str = ''


@dataclass(frozen=True, slots=True)
class ViewLabel:
    text: str
    position: Point
    scale: str | float | None = None


@dataclass(frozen=True, slots=True)
class Balloon:
    label: str
    anchor: Point
    position: Point
    radius_mm: float = 3.5


@dataclass(frozen=True, slots=True)
class ExportSheet:
    id: str
    title: str
    revision: str | int
    lines: tuple[Polyline, ...] = ()
    dimensions: tuple[Dimension, ...] = ()
    bom: tuple[BomRow, ...] = ()
    width_mm: float = 297.0
    height_mm: float = 210.0
    scale: str | float | None = None
    view_labels: tuple[ViewLabel, ...] = ()
    balloons: tuple[Balloon, ...] = ()
    bom_top_left: Point | None = None
    view_bounds: Mapping[str, tuple[float, float, float, float]] | None = None


@dataclass(frozen=True, slots=True)
class _Stroke:
    points: tuple[Point, ...]
    kind: str


@dataclass(frozen=True, slots=True)
class _Circle:
    center: Point
    radius: float
    kind: str


@dataclass(frozen=True, slots=True)
class _Text:
    value: str
    position: Point
    height: float
    kind: str
    align: str = 'left'
    rotation: float = 0.0
    bold: bool = False


_STYLE = {
    'visible': ('ZICHTBAAR', 0.35, ()),
    'hidden': ('VERBORGEN', 0.18, (2.4, 1.3)),
    'section': ('DOORSNEDE', 0.50, ()),
    'hatch': ('ARCERING', 0.13, ()),
    'center': ('HARTLIJN', 0.13, (4.0, 0.8, 0.8, 0.8)),
    'dimension': ('MATEN', 0.18, ()),
    'balloon': ('BALLONNEN', 0.18, ()),
    'frame': ('KADER', 0.25, ()),
    'bom': ('STUKLIJST', 0.18, ()),
    'label': ('AANZICHTTEKST', 0.18, ()),
}


def _number(value):
    if not isfinite(value):
        raise ValueError('Tekeningscoördinaat is niet eindig')
    return '0' if abs(value) < 0.5e-7 else f'{value:.7f}'.rstrip('0').rstrip('.')


def _point(value):
    x, y = value
    if not isfinite(x) or not isfinite(y):
        raise ValueError('Tekeningscoördinaat is niet eindig')
    return x, y


def _text(value):
    value = normalize('NFC', str(value))
    if any(not character.isprintable() for character in value):
        raise ValueError('Tekeningstekst bevat een niet-afdrukbaar teken')
    return value


def _scale(value):
    if isinstance(value, str):
        return _text(value)
    if value is None:
        return 'Zie aanzicht'
    if not isfinite(value) or value <= 0:
        raise ValueError('Tekening heeft een ongeldige schaal')
    return f'1:{_number(1/value)}' if value <= 1 else f'{_number(value)}:1'


def _width_units(text):
    # Helvetica's thin and wide families keep tables and annotations predictable.
    widths = {' ': .28, '.': .28, ',': .28, 'i': .26, 'l': .26, 'I': .30, 'j': .29,
              't': .33, 'f': .34, 'r': .39, 'm': .88, 'w': .78, 'M': .86, 'W': .96,
              'Ø': .82, '±': .60, '°': .46}
    return sum(widths.get(character, .70 if character.isupper() else .58) for character in text)


def _fit(text, width, target, minimum=1.6):
    wanted = target if not text else min(target, width / (_width_units(text) * 1.05))
    if wanted < minimum:
        raise ValueError(f'Tekst past niet binnen de beschikbare breedte: {text!r}')
    return wanted


def _rectangle(x, y, width, height, kind):
    return _Stroke(((x, y), (x+width, y), (x+width, y+height), (x, y+height), (x, y)), kind)


def _leader(tip, vector, length, kind):
    dx, dy = vector
    height = length * .30
    back = tip[0] + length*dx, tip[1] + length*dy
    return _Stroke(((back[0] - height*dy, back[1] + height*dx), tip,
                    (back[0] + height*dy, back[1] - height*dx)), kind)


def _dimension(dimension, step, width, height, view_bounds=None):
    first, second = _point(dimension.first), _point(dimension.second)
    if dimension.axis not in ('x', 'y') or not isfinite(dimension.value):
        raise ValueError(f'Ongeldige maat {dimension.id}')
    axis = 0 if dimension.axis == 'x' else 1
    normal = 1-axis
    if first[axis] > second[axis]:
        first, second = second, first
    space = 6 + 5*step
    lower = min(first[normal], second[normal])
    upper = max(first[normal], second[normal])
    if view_bounds is not None:
        lower = min(lower, view_bounds[normal])
        upper = max(upper, view_bounds[normal+2])
    position = lower - space
    if position < 12:
        position = upper + space
    page_limit = height if axis == 0 else width
    if not 8 < position < page_limit - 8:
        raise ValueError(f'Geen plaats voor maat {dimension.id} op het blad')
    first_tip = (first[0], position) if axis == 0 else (position, first[1])
    second_tip = (second[0], position) if axis == 0 else (position, second[1])
    first_direction = (1, 0) if axis == 0 else (0, 1)
    arrow_length = min(2.3, max(.5, (second[axis] - first[axis]) * .25))
    normal_beyond = position + (1 if position >= (first[normal]+second[normal])/2 else -1)
    first_beyond = (first[0], normal_beyond) if axis == 0 else (normal_beyond, first[1])
    second_beyond = (second[0], normal_beyond) if axis == 0 else (normal_beyond, second[1])
    middle = (first[axis] + second[axis])/2
    label = _text(dimension.label or f'{_number(dimension.value)} mm')
    text_position = (middle, position+1.2) if axis == 0 else (position-1.2, middle)
    yield _Stroke((first, first_beyond), 'dimension')
    yield _Stroke((second, second_beyond), 'dimension')
    if first_tip != second_tip:
        yield _Stroke((first_tip, second_tip), 'dimension')
        yield _leader(first_tip, first_direction, arrow_length, 'dimension')
        yield _leader(second_tip, (-first_direction[0], -first_direction[1]), arrow_length, 'dimension')
    yield _Text(label, text_position, 2.7, 'dimension', 'center', 0 if axis == 0 else 90)


def _balloon(balloon):
    x, y = _point(balloon.position)
    ax, ay = _point(balloon.anchor)
    radius = balloon.radius_mm
    if not isfinite(radius) or radius <= 0:
        raise ValueError('Een ballon heeft een positieve straal nodig')
    length = hypot(ax-x, ay-y)
    if length > radius:
        dx, dy = (x-ax)/length, (y-ay)/length
        yield _Stroke(((ax, ay), (x-dx*radius, y-dy*radius)), 'balloon')
        yield _leader((ax, ay), (dx, dy), min(2.0, (length-radius)/2), 'balloon')
    yield _Circle((x, y), radius, 'balloon')
    value = _text(balloon.label)
    size = _fit(value, radius * 1.55, min(radius, 2.8), minimum=1.0)
    yield _Text(value, (x, y - size*.35), size, 'balloon', 'center')


def _frame(sheet, page, pages):
    width, height = sheet.width_mm, sheet.height_mm
    x, y = width - 152, 8.0
    yield _rectangle(8, y, width-16, height-16, 'frame')
    yield _rectangle(x, y, 144, 24, 'frame')
    for row in (16, 23):
        yield _Stroke(((x, row), (width-8, row)), 'frame')
    for separator in (39, 83, 114):
        yield _Stroke(((x+separator, y), (x+separator, 16)), 'frame')
    title = _text(sheet.title)
    fields = ((f'Tekening {_text(sheet.id)}', 3, 137, 18.4, 2.65, False),
              (title, 3, 137, 25.1, 4.1, True),
              (f'Revisie {_text(sheet.revision)}', 3, 33, 10.9, 2.7, False),
              (f'Schaal {_scale(sheet.scale)}', 42, 38, 10.9, 2.65, False),
              ('Eenheid mm', 86, 25, 10.9, 2.65, False),
              (f'Blad {page}/{pages}', 117, 24, 10.9, 2.65, False))
    for value, start, available, baseline, height, bold in fields:
        yield _Text(value, (x+start, baseline), _fit(value, available, height), 'frame', bold=bold)


def _bom(sheet):
    if not sheet.bom:
        return
    width, row_height = 144, 6.4
    x, top = _point(sheet.bom_top_left) if sheet.bom_top_left is not None else (sheet.width_mm-152, 39 + row_height*(len(sheet.bom)+2))
    rows = [('Stuklijst',), ('Pos.', 'Omschrijving', 'Onderdeelnummer', 'Aantal')]
    for row in sheet.bom:
        if type(row.quantity) is not int or row.quantity < 0:
            raise ValueError(f'Ongeldige hoeveelheid in stuklijstregel {row.item}')
        rows.append(tuple(map(_text, (row.item, row.description, row.part_number, row.quantity))))
    bottom = top - len(rows)*row_height
    if x < 8 or top > sheet.height_mm-8 or x+width > sheet.width_mm-8 or bottom < 8:
        raise ValueError('Stuklijst past niet binnen het bladkader')
    yield _rectangle(x, bottom, width, top-bottom, 'bom')
    edges = (0, 15, 86, 127, width)
    for column in edges[1:-1]:
        yield _Stroke(((x+column, bottom), (x+column, top-row_height)), 'bom')
    for index, row in enumerate(rows):
        y = top - (index+1)*row_height
        if index < len(rows)-1:
            yield _Stroke(((x, y), (x+width, y)), 'bom')
        for column, value in enumerate(row):
            available = width-4 if index == 0 else edges[column+1]-edges[column]-4
            yield _Text(value, (x+edges[column]+2, y+2), _fit(value, available, 2.7), 'bom', bold=index < 2)


def _primitives(sheet, page, count):
    width, height = sheet.width_mm, sheet.height_mm
    if not isfinite(width) or not isfinite(height) or width < 162 or height < 85:
        raise ValueError('Het technische blad vereist minimaal 162 × 85 mm')
    for line in sheet.lines:
        if line.kind not in _STYLE:
            raise ValueError(f'Onbekende tekenlijnstijl {line.kind!r}')
        points = tuple(_point(point) for point in line.points)
        if len(points) < 2:
            raise ValueError('Een tekenlijn vereist minstens twee punten')
        yield _Stroke(points, line.kind)
    dimension_stack = defaultdict(int)
    for dimension in sheet.dimensions:
        key = dimension.view_id, dimension.axis
        bounds = sheet.view_bounds.get(dimension.view_id) if sheet.view_bounds else None
        yield from _dimension(dimension, dimension_stack[key], width, height, bounds)
        dimension_stack[key] += 1
    for label in sheet.view_labels:
        text = _text(label.text)
        if label.scale is not None:
            text += f'  {_scale(label.scale)}'
        yield _Text(text, _point(label.position), 2.85, 'label', bold=True)
    for balloon in sheet.balloons:
        yield from _balloon(balloon)
    yield from _frame(sheet, page, count)
    yield from _bom(sheet)


_PDF_SYMBOLS = str.maketrans({'⌀': 'Ø', '−': '-', '‐': '-', '–': '-', '—': '-', '′': "'", '″': '"'})


def _pdf_string(value):
    try:
        return value.translate(_PDF_SYMBOLS).encode('cp1252').hex().upper()
    except UnicodeEncodeError as error:
        glyphs = ', '.join(f'U+{ord(char):04X}' for char in error.object[error.start:error.end])
        raise ValueError(f'PDF-lettertype biedt {glyphs} niet. DXF behoudt de oorspronkelijke tekst.') from error


def _pairs(points):
    return ' '.join(_number(value) for position in points for value in position)


def _pdf_circle(circle):
    x, y = circle.center
    r = circle.radius
    s = (4 / 3) * (sqrt(2) - 1) * r
    curves = (((x+r, y+s), (x+s, y+r), (x, y+r)), ((x-s, y+r), (x-r, y+s), (x-r, y)),
              ((x-r, y-s), (x-s, y-r), (x, y-r)), ((x+s, y-r), (x+r, y-s), (x+r, y)))
    return f'{_pairs(((x+r,y),))} m\n' + ''.join(f'{_pairs(curve)} c\n' for curve in curves) + 'S\n'


def _pdf_text(text):
    x, y = text.position
    angle = radians(text.rotation)
    cosine, sine = cos(angle), sin(angle)
    if text.align == 'center':
        offset = _width_units(text.value) * text.height * .46
        x, y = x - cosine*offset, y - sine*offset
    matrix = _pairs(((cosine,sine), (-sine,cosine), (x,y)))
    font = 'F2' if text.bold else 'F1'
    return f'BT /{font} {_number(text.height)} Tf {matrix} Tm <{_pdf_string(text.value)}> Tj ET\n'


def _pdf_content(sheet, page, pages):
    scale = _number(MM_TO_PT)
    result = BytesIO()
    result.write(f'q\n{scale} 0 0 {scale} 0 0 cm\n0 G 0 g 1 J 1 j\n'.encode('ascii'))
    current = None
    for item in _primitives(sheet, page, pages):
        if isinstance(item, _Text):
            output = _pdf_text(item)
        else:
            if current != item.kind:
                current = item.kind
                _, width, pattern = _STYLE[current]
                dashes = ' '.join(_number(value) for value in pattern)
                result.write(f'{_number(width)} w [{dashes}] 0 d\n'.encode('ascii'))
            if isinstance(item, _Circle):
                output = _pdf_circle(item)
            else:
                points = iter(item.points)
                output = f'{_pairs((next(points),))} m\n' + ''.join(f'{_pairs((point,))} l\n' for point in points) + 'S\n'
        result.write(output.encode('ascii'))
    result.write(b'Q\n')
    return compress(result.getvalue())


def pdf_bytes(sheets):
    """Encode a vector PDF. Unsupported PDF glyphs are reported, never replaced by '?' marks."""

    sheets = tuple(sheets)
    if not sheets:
        raise ValueError('PDF vereist minstens een technisch blad')
    pages = len(sheets)
    kids = ' '.join(f'{5 + i*2} 0 R' for i in range(pages))
    objects = [b'<< /Type /Catalog /Pages 2 0 R /ViewerPreferences << /PrintScaling /None >> >>',
               f'<< /Type /Pages /Count {pages} /Kids [{kids}] >>'.encode('ascii'),
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>']
    for page, sheet in enumerate(sheets, 1):
        payload = _pdf_content(sheet, page, pages)
        width, height = _number(sheet.width_mm*MM_TO_PT), _number(sheet.height_mm*MM_TO_PT)
        objects.append((f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] '
                        f'/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {4+page*2} 0 R >>').encode('ascii'))
        objects.append(f'<< /Length {len(payload)} /Filter /FlateDecode >>\nstream\n'.encode('ascii')
                       + payload + b'\nendstream')
    pdf = BytesIO()
    pdf.write(b'%PDF-1.7\n%\xe2\xe3\xcf\xd3\n')
    offsets = [0]
    for identifier, data in enumerate(objects, 1):
        offsets.append(pdf.tell())
        pdf.write(f'{identifier} 0 obj\n'.encode('ascii') + data + b'\nendobj\n')
    xref = pdf.tell()
    pdf.write(f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode('ascii'))
    for offset in offsets[1:]:
        pdf.write(f'{offset:010} 00000 n \n'.encode('ascii'))
    pdf.write(f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode('ascii'))
    return pdf.getvalue()


class _Dxf:
    def __init__(self):
        self.stream = BytesIO()
        self.next_id = 256
        self.model_id, self.paper_id = '1A', '1B'

    def add(self, *pairs):
        for code, value in pairs:
            if isinstance(value, float):
                value = _number(value)
            self.stream.write(f'{code}\r\n{value}\r\n'.encode('utf-8'))

    def handle(self):
        handle = f'{self.next_id:X}'
        self.next_id += 1
        return handle

    def section(self, name):
        self.add((0, 'SECTION'), (2, name))

    def table(self, name, size):
        handle = self.handle()
        self.add((0, 'TABLE'), (2, name), (5, handle), (330, '0'), (100, 'AcDbSymbolTable'), (70, size))
        return handle

    def row(self, entity, owner, subclass, name, handle=None):
        self.add((0, entity), (5, handle or self.handle()), (330, owner),
                 (100, 'AcDbSymbolTableRecord'), (100, subclass), (2, name), (70, 0))

    def entity(self, name, layer, subclass, owner=None):
        self.add((0, name), (5, self.handle()), (330, owner or self.model_id),
                 (100, 'AcDbEntity'), (8, layer), (100, subclass))

    def point(self, position, group=10, *, planar=False):
        x, y = position
        self.add((group, x), (group+10, y))
        if not planar:
            self.add((group+20, 0))


def _dxf_tables(dxf):
    dxf.section('TABLES')
    types = (('ByBlock', ()), ('ByLayer', ()), ('Continuous', ()),
             ('OpusHidden', (2.4, -1.3)), ('OpusCenter', (4.0, -.8, .8, -.8)))
    owner = dxf.table('LTYPE', len(types))
    for kind, dashes in types:
        dxf.row('LTYPE', owner, 'AcDbLinetypeTableRecord', kind)
        dxf.add((3, kind), (72, 65), (73, len(dashes)), (40, float(sum(map(abs, dashes)))))
        for dash in dashes:
            dxf.add((49, dash), (74, 0))
    dxf.add((0, 'ENDTAB'))

    owner = dxf.table('LAYER', len(_STYLE)+1)
    for kind, (layer, width, _) in {'default': ('0', .25, ()), **_STYLE}.items():
        line_type = {'hidden': 'OpusHidden', 'center': 'OpusCenter'}.get(kind, 'Continuous')
        dxf.row('LAYER', owner, 'AcDbLayerTableRecord', layer)
        dxf.add((62, 7), (6, line_type), (290, 1), (370, round(width*100)))
    dxf.add((0, 'ENDTAB'))

    owner = dxf.table('STYLE', 2)
    for name, font in (('Standard', 'arial.ttf'), ('OpusBold', 'arialbd.ttf')):
        dxf.row('STYLE', owner, 'AcDbTextStyleTableRecord', name)
        dxf.add((40, 0.0), (41, 1.0), (50, 0.0), (71, 0), (42, 2.7), (3, font), (4, ''))
    dxf.add((0, 'ENDTAB'))

    owner = dxf.table('BLOCK_RECORD', 2)
    for name, handle in (('*Model_Space', dxf.model_id), ('*Paper_Space', dxf.paper_id)):
        dxf.row('BLOCK_RECORD', owner, 'AcDbBlockTableRecord', name, handle)
        dxf.add((280, 1), (281, 0))
    dxf.add((0, 'ENDTAB'), (0, 'ENDSEC'))


def _dxf_blocks(dxf):
    dxf.section('BLOCKS')
    for name, owner in (('*Model_Space', dxf.model_id), ('*Paper_Space', dxf.paper_id)):
        dxf.entity('BLOCK', '0', 'AcDbBlockBegin', owner)
        dxf.add((2, name), (70, 0))
        dxf.point((0, 0))
        dxf.add((3, name), (1, ''))
        dxf.entity('ENDBLK', '0', 'AcDbBlockEnd', owner)
    dxf.add((0, 'ENDSEC'))


def _dxf_geometry(dxf, item):
    layer = _STYLE[item.kind][0]
    if isinstance(item, _Text):
        value = item.value
        if len(value.encode('utf-8')) > 255:
            raise ValueError(f'DXF-tekst overschrijdt 255 bytes: {value!r}')
        dxf.entity('TEXT', layer, 'AcDbText')
        dxf.point(item.position)
        dxf.add((40, item.height), (1, value), (50, item.rotation),
                (7, 'OpusBold' if item.bold else 'Standard'))
        if item.align == 'center':
            dxf.add((72, 1))
            dxf.point(item.position, 11)
        dxf.add((100, 'AcDbText'), (73, 0))
    elif isinstance(item, _Circle):
        dxf.entity('CIRCLE', layer, 'AcDbCircle')
        dxf.point(item.center)
        dxf.add((40, item.radius))
    elif len(item.points) == 2:
        dxf.entity('LINE', layer, 'AcDbLine')
        dxf.point(item.points[0])
        dxf.point(item.points[1], 11)
    else:
        dxf.entity('LWPOLYLINE', layer, 'AcDbPolyline')
        closed = item.points[0] == item.points[-1]
        points = item.points[:-1] if closed else item.points
        dxf.add((90, len(points)), (70, int(closed)))
        for point in points:
            dxf.point(point, planar=True)


def dxf_bytes(sheet, *, page=1, pages=1):
    """Encode one editable AutoCAD 2007 sheet in paper millimetres in model space."""

    if not 1 <= page <= pages:
        raise ValueError('Ongeldig bladnummer voor DXF')
    dxf = _Dxf()
    dxf.section('HEADER')
    for key, code, value in (('$ACADVER', 1, 'AC1021'), ('$DWGCODEPAGE', 3, 'ANSI_1252'),
                             ('$HANDSEED', 5, 'FFFFFF'), ('$INSUNITS', 70, 4), ('$MEASUREMENT', 70, 1),
                             ('$LUNITS', 70, 2), ('$LWDISPLAY', 290, 1)):
        dxf.add((9, key), (code, value))
    for key, point in (('$EXTMIN', (0, 0)), ('$EXTMAX', (sheet.width_mm, sheet.height_mm)),
                       ('$LIMMIN', (0, 0)), ('$LIMMAX', (sheet.width_mm, sheet.height_mm))):
        dxf.add((9, key))
        dxf.point(point, planar=key.startswith('$LIM'))
    dxf.add((0, 'ENDSEC'))
    _dxf_tables(dxf)
    _dxf_blocks(dxf)
    dxf.section('ENTITIES')
    for item in _primitives(sheet, page, pages):
        _dxf_geometry(dxf, item)
    dxf.add((0, 'ENDSEC'), (0, 'EOF'))
    return dxf.stream.getvalue()


def _write(path, payload):
    target = Path(path).resolve()
    with NamedTemporaryFile(dir=target.parent, prefix='.opus-export-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def export_pdf(sheets, path):
    return _write(path, pdf_bytes(sheets))


def export_dxf(sheet, path, *, page=1, pages=1):
    return _write(path, dxf_bytes(sheet, page=page, pages=pages))
