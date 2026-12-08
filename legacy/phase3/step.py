"""OCCT XDE transfer for the Opus single-file AP242 exchange profile."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from math import isclose, isfinite
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from threading import RLock

from OCP.BRep import BRep_Builder, BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepBuilderAPI import BRepBuilderAPI_Copy
from OCP.BRepCheck import BRepCheck_Analyzer
from OCP.collections import (
    IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher, Sequence_TCollection_AsciiString, Sequence_TDF_Label,
)
from phase0.occt_collections import shape_list_members
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.gp import gp_Trsf
from OCP.IFSelect import IFSelect_RetDone
from OCP.Interface import Interface_Static
from OCP.Quantity import Quantity_Color, Quantity_TOC_RGB
from OCP.STEPCAFControl import STEPCAFControl_Reader, STEPCAFControl_Writer
from OCP.STEPConstruct import STEPConstruct_Tool
from OCP.STEPControl import STEPControl_Controller, STEPControl_Reader
from OCP.StepBasic import StepBasic_Product
from OCP.StepRepr import StepRepr_NextAssemblyUsageOccurrence
from OCP.TCollection import TCollection_AsciiString, TCollection_ExtendedString, TCollection_HAsciiString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label, TDF_Tool
from OCP.TDocStd import TDocStd_Document
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_SOLID, TopAbs_VERTEX
from OCP.TopExp import TopExp_Explorer
from OCP.TopLoc import TopLoc_Location
from OCP.TopoDS import TopoDS, TopoDS_Compound, TopoDS_Shape
from OCP.XCAFDimTolObjects import XCAFDimTolObjects_DimensionType_Size_Diameter
from OCP.XCAFDoc import (
    XCAFDoc_ColorGen, XCAFDoc_ColorSurf, XCAFDoc_ColorTool, XCAFDoc_Dimension,
    XCAFDoc_DimTolTool, XCAFDoc_DocumentTool, XCAFDoc_ShapeTool,
)

from phase2.joints import Pose, compose, inverse


class StepError(ValueError):
    """The file is invalid or outside the implemented exchange profile."""


class StepCancelled(StepError):
    """The exchange stopped before publishing any output."""


@dataclass(frozen=True, slots=True)
class StepInstance:
    id: str
    product_id: str
    pose: Pose = Pose()
    name: str = ''
    color: tuple[float, float, float] | None = None


@dataclass(frozen=True, slots=True)
class StepProduct:
    id: str
    shape: TopoDS_Shape | None = None
    name: str = ''
    color: tuple[float, float, float] | None = None
    children: tuple[StepInstance, ...] = ()


@dataclass(frozen=True, slots=True)
class DiameterPMI:
    """An untoleranced semantic diameter on the 1-based B-rep face index."""

    product_id: str
    face_index: int
    value_mm: float


@dataclass(frozen=True, slots=True)
class StepModel:
    """Neutral geometry and poses are always represented in millimetres."""

    products: tuple[StepProduct, ...]
    roots: tuple[str, ...]
    units: str = 'mm'
    warnings: tuple[str, ...] = ()
    pmi: tuple[DiameterPMI, ...] = ()
    schema: str = 'AP242'
    source_units: tuple[str, ...] = ()
    losses: tuple[str, ...] = ()
    max_tolerance_mm: float = 0.0


@dataclass(frozen=True, slots=True)
class StepWriteReport:
    path: Path
    schema: str
    units: str
    products: int
    occurrences: int
    pmi: int
    warnings: tuple[str, ...] = ()
    losses: tuple[str, ...] = ()


_LOCK = RLock()
_UNITS = {'mm': ('MM', 1.0), 'cm': ('CM', 10.0), 'm': ('M', 1000.0),
          'inch': ('INCH', 25.4), 'in': ('INCH', 25.4)}
_SCHEMA = re.compile(rb"FILE_SCHEMA\s*\(\s*\(\s*'([^']+)'", re.IGNORECASE)
_DIAMETER = XCAFDimTolObjects_DimensionType_Size_Diameter


def _checkpoint(cancel):
    if cancel is not None and cancel():
        raise StepCancelled('STEP-overdracht geannuleerd')


@contextmanager
def _settings(**values):
    # OCP 8.0.1 does not bind DESTEP_Parameters. Isolate legacy process settings
    # across Opus calls and restore them after transfer.
    with _LOCK:
        STEPControl_Controller.Init_s()
        previous = {}
        try:
            for name, value in values.items():
                read, write = (Interface_Static.RVal_s, Interface_Static.SetRVal_s) if isinstance(value, float) else (
                    Interface_Static.CVal_s, Interface_Static.SetCVal_s,
                )
                previous[name] = (write, read(name))
                if not write(name, value):
                    raise StepError(f'OCCT accepteert STEP-instelling {name}={value} niet')
            yield
        finally:
            for name, (write, value) in previous.items():
                write(name, value)


def _doc():
    document = TDocStd_Document(TCollection_ExtendedString('MDTV-XCAF'))
    XCAFDoc_DocumentTool.SetLengthUnit_s(document, 0.001)
    return document


def _ext(value):
    return TCollection_ExtendedString(value, True)


def _ascii(value):
    return value.ToCString() if value is not None else ''


def _name(label):
    data = TDataStd_Name()
    return data.Get().ToExtString() if label.FindAttribute(TDataStd_Name.GetID_s(), data) else ''


def _entry(label):
    string = TCollection_AsciiString()
    TDF_Tool.Entry_s(label, string)
    return string.ToCString()


def _header(path):
    with Path(path).open('rb') as stream:
        header = stream.read(128 * 1024)
    match = _SCHEMA.search(header)
    if not header.lstrip().startswith(b'ISO-10303-21;') or not match:
        raise StepError('Geen geldige STEP-Part-21-header met FILE_SCHEMA')
    return match[1].decode('ascii', errors='replace').strip()


def _schema(header):
    upper = header.upper()
    return 'AP242' if upper.startswith('AP242_') else header


def _entities(model):
    return (model.Value(index) for index in range(1, model.NbEntities() + 1))


def _location(pose):
    r = pose.rotation
    translation = pose.translation
    if len(r) != 9 or len(translation) != 3 or not all(isfinite(value) for value in (*r, *translation)):
        raise StepError('Ongeldige transform in het STEP-model')
    transform = gp_Trsf()
    transform.SetValues(*(value for index in range(3) for value in (*r[3 * index:3 * index + 3], translation[index])))
    if transform.IsNegative() or not all(
        isclose(transform.Value(index // 3 + 1, index % 3 + 1), expected, rel_tol=0, abs_tol=1e-9)
        for index, expected in enumerate(r)
    ):
        raise StepError('STEP-occurrences vereisen een rechtshandige rigide transform')
    return TopLoc_Location(transform)


def _pose(location):
    transform = location.Transformation()
    if transform.IsNegative() or not isclose(transform.ScaleFactor(), 1.0, rel_tol=0, abs_tol=1e-9):
        raise StepError('Geschaalde of gespiegelde STEP-occurrences vallen buiten dit profiel')
    rotation = tuple(transform.Value(row, col) for row in range(1, 4) for col in range(1, 4))
    translation = tuple(transform.Value(row, 4) for row in range(1, 4))
    return Pose(translation, rotation)


def _subshapes(shape, kind):
    explorer = TopExp_Explorer(shape, kind)
    while explorer.More():
        yield explorer.Current()
        explorer.Next()


def _body(shape, key):
    if shape is None or shape.IsNull() or not TopExp_Explorer(shape, TopAbs_SOLID).More():
        raise StepError(f'Product {key!r} bevat geen gesloten B-rep-solid')
    if not BRepCheck_Analyzer(shape).IsValid():
        raise StepError(f'Product {key!r} heeft geen geldige B-rep')


def _tolerance(shape):
    return max((
        BRep_Tool.Tolerance_s(cast(subshape))
        for kind, cast in ((TopAbs_FACE, TopoDS.Face), (TopAbs_EDGE, TopoDS.Edge), (TopAbs_VERTEX, TopoDS.Vertex))
        for subshape in _subshapes(shape, kind)
    ), default=0.0)


def _solid_geometry(shape):
    solids = tuple(_subshapes(shape, TopAbs_SOLID))
    if len(solids) == 1:
        return solids[0]
    compound = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(compound)
    for solid in solids:
        builder.Add(compound, solid)
    return compound


def _set_color(tool, label, color):
    if color is None:
        return
    if len(color) != 3 or not all(isfinite(value) and 0 <= value <= 1 for value in color):
        raise StepError('STEP-kleur vereist drie lineaire RGB-waarden van 0 tot 1')
    tool.SetColor(label, Quantity_Color(*color, Quantity_TOC_RGB), XCAFDoc_ColorSurf)


def _color(label):
    value = Quantity_Color()
    for mode in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
        if XCAFDoc_ColorTool.GetColor_s(label, mode, value):
            return value.Red(), value.Green(), value.Blue()
    return None


def _validate_graph(model):
    products = {product.id: product for product in model.products}
    if not products or len(products) != len(model.products) or any(not key for key in products):
        raise StepError('Gebruik unieke, niet-lege STEP-product-ID’s')
    referenced = set()
    for product in products.values():
        if bool(product.children) == (product.shape is not None):
            raise StepError(f'Product {product.id!r} vereist een body of assemblagecomponenten')
        seen = set()
        for item in product.children:
            if not item.id or item.id in seen or item.product_id not in products:
                raise StepError(f'Ongeldige STEP-occurrence {item.id!r} onder {product.id!r}')
            seen.add(item.id)
            referenced.add(item.product_id)
    if not model.roots or len(set(model.roots)) != len(model.roots) or set(model.roots) != (set(products) - referenced):
        raise StepError('STEP-rootproducten komen niet overeen met de assemblagestructuur')
    active, complete = set(), set()

    def visit(key):
        if key in active:
            raise StepError(f'Circulaire STEP-assemblage bij {key}')
        if key not in complete:
            active.add(key)
            for child in products[key].children:
                visit(child.product_id)
            active.remove(key)
            complete.add(key)

    for root in model.roots:
        visit(root)
    if len(complete) != len(products):
        raise StepError('STEP-assemblage bevat een onbereikbare cyclus')
    return products


def _write_pmi(model, labels, document, shapes, millimetres_per_unit):
    tool = XCAFDoc_DocumentTool.DimTolTool_s(document.Main())
    for annotation in model.pmi:
        if not isinstance(annotation, DiameterPMI) or annotation.product_id not in labels:
            raise StepError('Niet-ondersteunde PMI of onbekend PMI-product')
        product = labels[annotation.product_id]
        faces = tuple(_subshapes(shapes.GetShape_s(product), TopAbs_FACE))
        if (shapes.IsAssembly_s(product) or type(annotation.face_index) is not int
                or not 1 <= annotation.face_index <= len(faces)):
            raise StepError('PMI-diameter vereist een cilindervlak in één onderdeel')
        face = faces[annotation.face_index - 1]
        surface = BRepAdaptor_Surface(TopoDS.Face(face))
        if (surface.GetType() != GeomAbs_Cylinder or not isfinite(annotation.value_mm)
                or not isclose(annotation.value_mm, 2 * surface.Cylinder().Radius(), rel_tol=0, abs_tol=1e-6)):
            raise StepError('PMI-diameter komt niet overeen met het gekozen cilindervlak')
        target = shapes.AddSubShape(product, face)
        if target.IsNull():
            raise StepError('OCCT kon het gezicht van de PMI-diameter niet koppelen')
        label = tool.AddDimension()
        attribute = XCAFDoc_Dimension.Set_s(label)
        data = attribute.GetObject()
        data.SetType(_DIAMETER)
        # OCCT 8.0.1 labels this scalar with the target STEP length unit
        # without applying the B-rep writer's geometry conversion.
        data.SetValue(annotation.value_mm / millimetres_per_unit)
        attribute.SetObject(data)
        tool.SetDimension(target, label)


def _make_document(model, cancel, millimetres_per_unit):
    products = _validate_graph(model)
    document = _doc()
    shapes = XCAFDoc_DocumentTool.ShapeTool_s(document.Main())
    colors = XCAFDoc_DocumentTool.ColorTool_s(document.Main())
    labels, product_names, occurrence_names = {}, {}, {}
    inserted = IndexedMap_TopoDS_Shape_TopTools_ShapeMapHasher()
    for index, product in enumerate(products.values()):
        _checkpoint(cancel)
        if product.children:
            label = shapes.NewShape()
        else:
            body = product.shape
            _body(body, product.id)
            if inserted.Contains(body):
                body = BRepBuilderAPI_Copy(body, True, False).Shape()
                _body(body, product.id)
            inserted.Add(body)
            label = shapes.AddShape(body, False)
        labels[product.id] = label
        marker = f'OPUS_PRODUCT_{index}'
        product_names[marker] = product.id, product.name or product.id
        TDataStd_Name.Set_s(label, _ext(marker))
        _set_color(colors, label, product.color)
    for product in products.values():
        for item in product.children:
            _checkpoint(cancel)
            label = shapes.AddComponent(labels[product.id], labels[item.product_id], _location(item.pose))
            if label.IsNull():
                raise StepError(f'OCCT kon occurrence {item.id!r} niet toevoegen')
            marker = f'OPUS_OCCURRENCE_{len(occurrence_names)}'
            occurrence_names[marker] = item.id, item.name or item.id
            TDataStd_Name.Set_s(label, _ext(marker))
            _set_color(colors, label, item.color)
    shapes.UpdateAssemblies()
    _write_pmi(model, labels, document, shapes, millimetres_per_unit)
    return document, product_names, occurrence_names


def _write_ids(model, products, occurrences, cancel):
    remaining_products, remaining_occurrences = dict(products), dict(occurrences)
    for index, entity in enumerate(_entities(model)):
        if index % 1024 == 0:
            _checkpoint(cancel)
        if isinstance(entity, StepBasic_Product):
            identifier, name = remaining_products.pop(_ascii(entity.Id()), ('', ''))
        elif isinstance(entity, StepRepr_NextAssemblyUsageOccurrence):
            identifier, name = remaining_occurrences.pop(_ascii(entity.Name()), ('', ''))
        else:
            continue
        if identifier:
            entity.SetId(TCollection_HAsciiString(identifier))
            entity.SetName(TCollection_HAsciiString(name))
    if remaining_products or remaining_occurrences:
        raise StepError('OCCT kon niet elke product- en occurrence-ID eenduidig overdragen')


def write_step(path, model: StepModel, *, cancel=None) -> StepWriteReport:
    """Write a single AP242 Part 21 file with atomic replacement after validation."""

    path = Path(path)
    unit_specification = _UNITS.get(model.units.casefold())
    if unit_specification is None:
        raise StepError('STEP-uitvoer ondersteunt mm, cm, m en inch')
    unit, millimetres_per_unit = unit_specification
    _checkpoint(cancel)
    document, products, occurrences = _make_document(model, cancel, millimetres_per_unit)
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix='.opus-step-', suffix='.step', delete=False) as temporary:
            temp_path = Path(temporary.name)
        with _settings(**{'write.step.schema': 'AP242DIS', 'write.step.unit': unit}):
            writer = STEPCAFControl_Writer()
            writer.SetColorMode(True)
            writer.SetNameMode(True)
            writer.SetSHUOMode(True)
            writer.SetDimTolMode(True)
            writer.Writer().Model(True)
            if not writer.Transfer(document):
                raise StepError('OCCT kon het XDE-document niet omzetten naar STEP')
            _write_ids(writer.Writer().Model(), products, occurrences, cancel)
            _checkpoint(cancel)
            if writer.Write(str(temp_path)) != IFSelect_RetDone:
                raise StepError('OCCT kon het STEP-bestand niet schrijven')
        if _schema(_header(temp_path)) != 'AP242':
            raise StepError('OCCT leverde geen AP242-bestand')
        with temp_path.open('r+b') as staged:
            os.fsync(staged.fileno())
        _checkpoint(cancel)
        os.replace(temp_path, path)
        return StepWriteReport(path, 'AP242', model.units, len(products), len(occurrences), len(model.pmi),
                               model.warnings, model.losses)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _units(reader):
    length = Sequence_TCollection_AsciiString()
    reader.FileUnits(length, Sequence_TCollection_AsciiString(), Sequence_TCollection_AsciiString())
    return tuple(dict.fromkeys(unit.ToCString() for unit in shape_list_members(length)))


def _unique_id(requested, label, used, warnings, kind):
    if requested and requested not in used:
        return requested
    fallback = f'XDE-{kind}-{_entry(label)}'
    while fallback in used:
        fallback += '-'
    warnings.append(f'{kind}-ID {requested!r} wordt als {fallback!r} ingelezen')
    return fallback


def _read_pmi(document, product_labels, losses):
    tool = XCAFDoc_DocumentTool.DimTolTool_s(document.Main())
    dimensions, tolerances, datums = (Sequence_TDF_Label() for _ in range(3))
    tool.GetDimensionLabels(dimensions)
    tool.GetGeomToleranceLabels(tolerances)
    tool.GetDatumLabels(datums)
    result = []
    for label in shape_list_members(dimensions):
        if not label.IsAttribute(XCAFDoc_Dimension.GetID_s()):
            continue
        attribute = XCAFDoc_Dimension.Set_s(label)
        data = attribute.GetObject()
        values = data.GetValues()
        if (data.GetType() != _DIAMETER or values is None or values.Length() != 1
                or data.IsDimWithClassOfTolerance() or data.IsDimWithPlusMinusTolerance()
                or data.HasDescriptions() or data.HasQualifier() or data.GetModifiers().Size()):
            continue
        first, second = Sequence_TDF_Label(), Sequence_TDF_Label()
        if not XCAFDoc_DimTolTool.GetRefShapeLabel_s(label, first, second) or first.Size() != 1 or second.Size():
            continue
        witness_label = first.Value(1)
        product = product_labels.get(_entry(witness_label.Father()))
        if product is None or product.shape is None:
            continue
        witness = XCAFDoc_ShapeTool.GetShape_s(witness_label)
        if witness.IsNull() or witness.ShapeType() != TopAbs_FACE:
            continue
        cylinder = BRepAdaptor_Surface(TopoDS.Face(witness))
        value = data.GetValue()
        if (cylinder.GetType() != GeomAbs_Cylinder or not isfinite(value)
                or not isclose(value, 2 * cylinder.Cylinder().Radius(), rel_tol=0, abs_tol=1e-6)):
            continue
        indices = [index for index, face in enumerate(_subshapes(product.shape, TopAbs_FACE), 1) if face.IsSame(witness)]
        if len(indices) == 1:
            result.append(DiameterPMI(product.id, indices[0], value))
    if dimensions.Size() > len(result):
        losses.append(f'{dimensions.Size() - len(result)} PMI-maten vallen buiten de semantische diametersubset')
    if tolerances.Size() or datums.Size():
        losses.append(f'{tolerances.Size()} geometrische toleranties en {datums.Size()} datums worden niet overgenomen')
    return tuple(result)


def _decode_document(document, reader, schema, source_units, max_tolerance_mm, cancel):
    shapes = XCAFDoc_DocumentTool.ShapeTool_s(document.Main())
    roots = Sequence_TDF_Label()
    shapes.GetFreeShapes(roots)
    if not roots.Size():
        raise StepError('STEP bevat geen vertaalde vrije productvormen')
    engine = reader.Reader()
    tool = STEPConstruct_Tool(engine.WS())
    shape_map = reader.GetShapeLabelMap()
    occurrence_ids, raw_occurrences, raw_pmi, presentation = {}, 0, 0, False
    warnings, losses = [], []
    for index, entity in enumerate(_entities(engine.StepModel())):
        if index % 1024 == 0:
            _checkpoint(cancel)
        if isinstance(entity, StepRepr_NextAssemblyUsageOccurrence):
            raw_occurrences += 1
            label = reader.FindInstance_s(entity, shapes, tool, shape_map)
            if not label.IsNull():
                occurrence_ids[_entry(label)] = _ascii(entity.Id())
        entity_type = entity.DynamicType().Name()
        raw_pmi += entity_type.startswith(('StepDimTol_', 'StepShape_DimensionalSize', 'StepShape_DimensionalLocation'))
        presentation |= any(token in entity_type for token in ('Draughting', 'Annotation', 'SavedView'))
    if presentation:
        losses.append('Grafische PMI en opgeslagen aanzichten worden niet overgenomen')
    if len(occurrence_ids) < raw_occurrences:
        losses.append(f'{raw_occurrences - len(occurrence_ids)} STEP-occurrence-ID’s zijn niet eenduidig gemapt door XDE')
    if schema != 'AP242':
        warnings.append(f'Bron gebruikt het STEP-schema {schema}')
    if any(unit.upper() not in ('MM', 'MILLIMETRE', 'MILLIMETER') for unit in source_units):
        warnings.append(f'Broneenheden {", ".join(source_units)} zijn intern naar millimeters omgerekend')

    products, identifiers, active, pmi_aliases = {}, set(), set(), {}
    maximum = 0.0
    subshape_colors = auxiliary_shapes = 0

    def visit(label):
        nonlocal maximum, subshape_colors, auxiliary_shapes
        _checkpoint(cancel)
        tag = _entry(label)
        if tag in active:
            raise StepError(f'Circulaire STEP-structuur bij XDE-label {tag}')
        if tag in products:
            return products[tag].id
        active.add(tag)
        if shapes.IsReference_s(label):
            raise StepError('Een vrij STEP-rootlabel met eigen plaatsing valt buiten dit profiel')
        properties = shapes.GetNamedProperties(label, False)
        key = properties.GetString(_ext('ProductID')).ToExtString() if properties is not None else ''
        key = _unique_id(key, label, identifiers, warnings, 'product')
        identifiers.add(key)
        body, children = None, []
        if shapes.IsAssembly_s(label) and raw_occurrences:
            if not shapes.GetLocation_s(label).IsIdentity():
                raise StepError(f'Assemblageproduct {key!r} heeft een onverwerkte hoofdplaatsing')
            components = Sequence_TDF_Label()
            shapes.GetComponents_s(label, components)
            if not components.Size():
                raise StepError(f'STEP-assemblage {key!r} bevat geen componenten')
            local_ids = set()
            for component in shape_list_members(components):
                target = TDF_Label()
                if not shapes.GetReferredShape_s(component, target):
                    raise StepError(f'STEP-component onder {key!r} heeft geen oplosbare productdefinitie')
                item_tag = _entry(component)
                item_id = _unique_id(occurrence_ids.get(item_tag), component, local_ids, warnings, 'occurrence')
                local_ids.add(item_id)
                children.append(StepInstance(item_id, visit(target), _pose(shapes.GetLocation_s(component)),
                                             _name(component), _color(component)))
        else:
            body = shapes.GetShape_s(label)
            _body(body, key)
            if shapes.IsAssembly_s(label):
                # XDE can decompose one STEP product with a solid and supplemental
                # geometry into labels resembling an assembly. The STEP source
                # has no assembly usage entity in this branch.
                components = Sequence_TDF_Label()
                shapes.GetComponents_s(label, components, True)
                for component in shape_list_members(components):
                    target = TDF_Label()
                    if shapes.GetReferredShape_s(component, target):
                        target_body = shapes.GetShape_s(target)
                        if not target_body.IsNull() and TopExp_Explorer(target_body, TopAbs_SOLID).More():
                            pmi_aliases[_entry(target)] = tag
                        else:
                            auxiliary_shapes += 1
                body = _solid_geometry(body)
            amount = _tolerance(body)
            if not isfinite(amount) or amount > max_tolerance_mm:
                raise StepError(f'STEP-product {key!r} overschrijdt het tolerantieplafond van {max_tolerance_mm:g} mm')
            maximum = max(maximum, amount)
            sublabels = Sequence_TDF_Label()
            shapes.GetSubShapes_s(label, sublabels)
            subshape_colors += sum(_color(item) is not None for item in shape_list_members(sublabels))
        products[tag] = StepProduct(key, body, _name(label), _color(label), tuple(children))
        active.remove(tag)
        return key

    root_keys = tuple(visit(root) for root in shape_list_members(roots))
    pmi_labels = {**products, **{alias: products[key] for alias, key in pmi_aliases.items()}}
    pmi = _read_pmi(document, pmi_labels, losses)
    if raw_pmi and not pmi and not any('PMI-maten' in loss or 'toleranties' in loss for loss in losses):
        losses.append('STEP-bron bevat PMI-entiteiten waarvoor XDE geen ondersteunde diameters heeft geleverd')
    if subshape_colors:
        losses.append(f'{subshape_colors} kleuren op vlakken/randen vallen buiten product- en occurrence-kleur')
    if auxiliary_shapes:
        losses.append(f'{auxiliary_shapes} afzonderlijke STEP-hulpvormen zonder solid worden niet overgenomen')
    return StepModel(tuple(products.values()), root_keys, 'mm', tuple(warnings), pmi, schema,
                     source_units, tuple(losses), maximum)


def read_step(path, *, max_tolerance_mm=0.01, cancel=None) -> StepModel:
    """Import data into millimetre B-reps and report unrepresented PMI/styles."""

    if not isfinite(max_tolerance_mm) or max_tolerance_mm <= 0:
        raise StepError('Het STEP-tolerantieplafond moet eindig en positief zijn')
    _checkpoint(cancel)
    schema = _schema(_header(path))
    # Use the requested limit during translation as well as checking the
    # finished B-rep; never force-clamp reported tolerances on the result.
    with _settings(**{'read.maxprecision.val': float(max_tolerance_mm)}):
        reader = STEPCAFControl_Reader()
        reader.SetColorMode(True)
        reader.SetNameMode(True)
        reader.SetProductMetaMode(True)
        reader.SetSHUOMode(True)
        reader.SetGDTMode(True)
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            raise StepError('OCCT kon het geselecteerde STEP-bestand niet lezen')
        source_units = _units(reader.Reader())
        document = _doc()
        _checkpoint(cancel)
        if not reader.Transfer(document):
            raise StepError('OCCT kon de STEP-geometrie niet naar XDE overdragen')
        if reader.ExternFiles().Size():
            raise StepError('Externe STEP-verwijzingen vallen buiten het enkelvoudige bestandsprofiel')
        return _decode_document(document, reader, schema, source_units, max_tolerance_mm, cancel)


def inspect_step(path) -> dict:
    """Read the Part 21 header and native STEP entities without the XDE mapping."""

    schema = _schema(_header(path))
    with _settings():
        reader = STEPControl_Reader()
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            raise StepError('STEP-entiteiten konden niet onafhankelijk van XDE worden gelezen')
        products, occurrences = [], []
        pmi = 0
        for entity in _entities(reader.StepModel()):
            if isinstance(entity, StepBasic_Product):
                products.append((_ascii(entity.Id()), _ascii(entity.Name())))
            elif isinstance(entity, StepRepr_NextAssemblyUsageOccurrence):
                occurrences.append((_ascii(entity.Id()), _ascii(entity.Name())))
            pmi += entity.DynamicType().Name().startswith('StepShape_DimensionalSize')
        return {'schema': schema, 'units': _units(reader), 'products': tuple(products),
                'occurrences': tuple(occurrences), 'dimensional_size_entities': pmi}


def from_assembly(assembly, *, cancel=None) -> StepModel:
    """Capture the exact shape once per used definition and preserve module grouping."""

    occurrences = tuple(assembly.occurrences.values())
    used = dict.fromkeys(item.definition_id for item in occurrences)
    products = []
    for identifier in used:
        _checkpoint(cancel)
        definition = assembly.definitions[identifier]
        products.append(StepProduct(identifier, assembly.exact_body(identifier), identifier,
                                    getattr(definition, 'color', None)))
    ids = set(used)

    def available(key):
        while key in ids:
            key += '-'
        ids.add(key)
        return key

    modules = defaultdict(list)
    module_local = {key: inverse(pose) for key, pose in assembly.grounded.items()}
    for item in occurrences:
        _checkpoint(cancel)
        pose = compose(module_local[item.module], item.pose)
        modules[item.module].append(StepInstance(item.id, item.definition_id, pose, item.id))
    children = []
    for key, items in modules.items():
        identifier = available(f'opus:module:{key}')
        products.append(StepProduct(identifier, name=key, children=tuple(items)))
        children.append(StepInstance(f'module:{key}', identifier, assembly.grounded[key], key))
    root = available('opus:assembly')
    products.append(StepProduct(root, name=assembly.title, children=tuple(children)))
    return StepModel(tuple(products), (root,))


def write_assembly(path, assembly, *, cancel=None) -> StepWriteReport:
    return write_step(path, from_assembly(assembly, cancel=cancel), cancel=cancel)


def write_part(path, shape, *, product_id='opus:part', name='', color=None, units='mm', pmi=(), cancel=None) -> StepWriteReport:
    model = StepModel((StepProduct(product_id, shape, name, color),), (product_id,), units=units, pmi=pmi)
    return write_step(path, model, cancel=cancel)
