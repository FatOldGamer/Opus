"""Reproduce the analytical, Opus and independent NIST AP242 exchange checks."""

import argparse
from hashlib import file_digest, sha256
import json
from math import isclose, pi
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.BRepGProp import BRepGProp
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.GeomAbs import GeomAbs_Cylinder
from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
from OCP.TopExp import TopExp_Explorer
from OCP.TopoDS import TopoDS

from phase0.geometry import _bounds, _properties
from phase2.fixtures import FIRST_MODULE, FIRST_SLED, assembly
from phase2.joints import Pose
from phase2.model import Assembly
from phase2.storage import create

from .step import (
    DiameterPMI, StepCancelled, StepInstance, StepModel, StepProduct, inspect_step, read_step,
    write_assembly, write_part, write_step,
)


NIST_SOURCE = 'https://github.com/usnistgov/SFA/blob/master/Release/NIST-PMI-STEP-Files.zip'
NIST_ARCHIVE_SHA256 = '1fb91bb8ff0fe02032b948fda0775bc74591cd0bebc0988347d32574e5884f90'
NIST_MEMBER = 'NIST-PMI-STEP-Files/nist_ftc_08_asme1_ap242-e2.stp'
NIST_MEMBER_SHA256 = '7b9283b4288d152fd181d76c39285d7c79fbba34fda1e14a41ac4a983f6d68b3'
STEEL_DENSITY_KG_MM3 = 7.85e-6


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _near(first, second, abs_tol=1e-7):
    return all(isclose(a, b, rel_tol=0, abs_tol=abs_tol) for a, b in zip(first, second, strict=True))


def _measure(shape):
    volume = _properties(shape, BRepGProp.VolumeProperties_s)
    center = volume.CentreOfMass()
    explorer = TopExp_Explorer(shape, TopAbs_SOLID)
    count = 0
    while explorer.More():
        count += 1
        explorer.Next()
    return {'volume_mm3': volume.Mass(), 'center_mm': [center.X(), center.Y(), center.Z()],
            'bounds_mm': _bounds(shape), 'solids': count}


def _verify_header(path):
    with path.open('rb') as file:
        header = file.read(8192).split(b'DATA;', 1)[0]
    _require(b'FILE_SCHEMA' in header and b'AP242_MANAGED_MODEL_BASED_3D_ENGINEERING' in header,
             'The Part 21 file does not advertise the AP242 MIM')


def _analytical(folder):
    path = folder / 'analytical.step'
    cylinder = BRepPrimAPI_MakeCylinder(4.0, 12.0).Shape()
    rotated = (0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0)
    color, override = (0.2, 0.4, 0.6), (0.8, 0.2, 0.4)
    faces = TopExp_Explorer(cylinder, TopAbs_FACE)
    face_index = 1
    while faces.More() and BRepAdaptor_Surface(TopoDS.Face(faces.Current())).GetType() != GeomAbs_Cylinder:
        face_index += 1
        faces.Next()
    _require(faces.More(), 'Analytical cylinder has no cylindrical face')
    model = StepModel((
        StepProduct('P1', cylinder, 'Klem é', color),
        StepProduct('P2', BRepPrimAPI_MakeBox(20.0, 10.0, 5.0).Shape(), 'Blok'),
        StepProduct('SUB', name='Subassemblage', children=(
            StepInstance('I1', 'P1', Pose((25.4, 0.0, 0.0)), 'Cilinder', override),
            StepInstance('I2', 'P1', Pose((0.0, 25.4, 0.0)), 'Tweede cilinder'),
        )),
        StepProduct('ROOT', name='Samenstelling', children=(
            StepInstance('SUB0', 'SUB', Pose((101.6, 0.0, 0.0), rotated)), StepInstance('E2', 'P2'),
        )),
    ), ('ROOT',), units='inch', pmi=(DiameterPMI('P1', face_index, 8.0),))
    write_step(path, model)
    _verify_header(path)
    raw = inspect_step(path)
    imported = read_step(path)
    products = {product.id: product for product in imported.products}
    _require(imported.roots == ('ROOT',) and imported.units == 'mm' and imported.source_units == ('INCH',),
             'Root or inch-to-millimetre conversion differs')
    _require(raw['dimensional_size_entities'] == 1 and len(imported.pmi) == 1
             and imported.pmi[0].product_id == 'P1' and isclose(imported.pmi[0].value_mm, 8, abs_tol=1e-8),
             'Semantic 8 mm PMI diameter did not survive')
    _require(set(raw['products']) == {(p.id, p.name) for p in model.products}
             and {key for key, _ in raw['occurrences']} == {'I1', 'I2', 'SUB0', 'E2'},
             'STEP filing changed actual PRODUCT or NAUO identifiers')
    _require(products['P1'].name == 'Klem é' and _near(products['P1'].color, color), 'Product name or color differs')
    copied = {item.id: item for item in products['SUB'].children}
    _require(set(copied) == {'I1', 'I2'} and all(item.product_id == 'P1' for item in copied.values())
             and _near(copied['I1'].color, override) and _near(copied['I1'].pose.translation, (25.4, 0, 0)),
             'Reuse, placement or occurrence color differs')
    child = next(item for item in products['ROOT'].children if item.id == 'SUB0')
    _require(_near(child.pose.translation, (101.6, 0, 0)) and _near(child.pose.rotation, rotated),
             'Nested rigid transform did not survive')
    measures = {key: _measure(products[key].shape) for key in ('P1', 'P2')}
    for key, value, center, bounds in (
        ('P1', pi * 4**2 * 12, (0, 0, 6), (-4, -4, 0, 4, 4, 12)),
        ('P2', 1000, (10, 5, 2.5), (0, 0, 0, 20, 10, 5)),
    ):
        measure = measures[key]
        _require(measure['solids'] == 1 and isclose(measure['volume_mm3'], value, abs_tol=1e-7)
                 and _near(measure['center_mm'], center) and _near(measure['bounds_mm'], bounds),
                 f'Imported geometry differs from analytical product {key}')
        measure['expected_volume_mm3'] = value
        measure['mass_kg_at_assumed_density'] = measure['volume_mm3'] * STEEL_DENSITY_KG_MM3
    before = path.read_bytes()
    try:
        write_step(path, model, cancel=lambda: True)
    except StepCancelled:
        _require(path.read_bytes() == before, 'A canceled writer changed the existing output')
    else:
        raise AssertionError('The step writer did not honor cancellation')
    return {'part21': raw, 'geometry': measures, 'assumed_density_kg_mm3': STEEL_DENSITY_KG_MM3,
            'retained_pmi_diameter_mm': imported.pmi[0].value_mm, 'warnings': imported.warnings,
            'losses': imported.losses, 'maximum_import_tolerance_mm': imported.max_tolerance_mm,
            'canceled_export_preserved_existing_file': True}


def _opus_assembly(folder):
    database = folder / 'assembly.opus'
    path = folder / 'assembly.step'
    create(database, assembly('small'))
    with Assembly(database) as source:
        source.edit_joint(FIRST_SLED, 7)
        report = write_assembly(path, source)
        expected = source.measure(FIRST_SLED)
    _verify_header(path)
    raw = inspect_step(path)
    opened = read_step(path)
    products = {entry.id: entry for entry in opened.products}
    children = [item for item in products[f'opus:module:{FIRST_MODULE}'].children if item.id == FIRST_SLED]
    _require(report.products == 31 and report.occurrences == 110 and len(raw['occurrences']) == 110
             and len(products) == 31 and len(children) == 1,
             'Expected 20 part definitions, 10 module products, 1 root and 100 leaf + 10 module occurrences')
    _require(_near(children[0].pose.translation, (47, 20, 22)), 'Sled placement changed in STEP exchange')
    measured = _measure(products[children[0].product_id].shape)
    _require(isclose(measured['volume_mm3'], expected['volume_mm3'], rel_tol=1e-9), 'Sled volume changed')
    return {'part_definitions': 20, 'module_products': 10, 'leaf_occurrences': 100,
            'step_products': len(products), 'step_occurrences': len(raw['occurrences']),
            'modified_sled_translation_mm': children[0].pose.translation, 'modified_sled_geometry': measured,
            'warnings': opened.warnings, 'losses': opened.losses, 'maximum_import_tolerance_mm': opened.max_tolerance_mm}


def _nist(folder, archive):
    if archive is None:
        return {'status': 'skipped', 'source': NIST_SOURCE, 'expected_archive_sha256': NIST_ARCHIVE_SHA256}
    with archive.open('rb') as stream:
        archive_hash = file_digest(stream, 'sha256').hexdigest()
    _require(archive_hash == NIST_ARCHIVE_SHA256, 'The NIST archive does not match the pinned SHA-256')
    with ZipFile(archive) as zipped:
        fixture = zipped.read(NIST_MEMBER)
    fixture_hash = sha256(fixture).hexdigest()
    _require(fixture_hash == NIST_MEMBER_SHA256, 'The NIST STEP member does not match the pinned SHA-256')
    path = folder / 'independent-nist.step'
    path.write_bytes(fixture)
    _verify_header(path)
    raw = inspect_step(path)
    read = read_step(path)
    _require(len(raw['products']) == 1 and raw['dimensional_size_entities'] == 9 and not raw['occurrences']
             and len(read.products) == 1 and read.products[0].shape is not None and read.losses,
             'The measured independent NIST STEP source and loss report differ from the pinned fixture')
    geometry = _measure(read.products[0].shape)
    output = folder / 'independent-nist-roundtrip.step'
    reexported = write_step(output, read)
    reopened = read_step(output)
    repeated = _measure(reopened.products[0].shape)
    _require(repeated['solids'] == geometry['solids'] and _near(repeated['bounds_mm'], geometry['bounds_mm'])
             and isclose(repeated['volume_mm3'], geometry['volume_mm3'], rel_tol=1e-8),
             'The NIST solid changed after the supported STEP-to-STEP transfer')
    return {'status': 'passed', 'source': NIST_SOURCE, 'archive_sha256': archive_hash,
            'member': NIST_MEMBER, 'member_sha256': fixture_hash, 'part21': raw,
            'retained_semantic_diameters': len(read.pmi), 'warnings': read.warnings, 'detected_losses': read.losses,
            'maximum_import_tolerance_mm': read.max_tolerance_mm, 'geometry': geometry,
            'reexport_geometry': repeated, 'reexport_recorded_losses': reexported.losses}


def _linked_source(folder):
    from .vault import ReleaseError, Vault
    from .workbench import default_plan, prepare

    path = folder / 'linked.step'
    vault = Vault(folder / 'linked-vault.sqlite')
    identifier = 'linked-product'
    write_part(path, BRepPrimAPI_MakeBox(40.0, 24.0, 12.0).Shape(), product_id=identifier, name='Linked box')
    first_bytes = path.read_bytes()
    first = vault.pin(path, 'linked', expected=None)
    plan = default_plan(vault, first)
    first_result = prepare(vault, first, plan)
    first_width = first_result.drawing.dimensions['S01-M01'].value

    write_part(path, BRepPrimAPI_MakeBox(42.0, 24.0, 12.0).Shape(), product_id=identifier, name='Linked box')
    second = vault.pin(path, 'linked', expected=first.id)
    latest = prepare(vault, second, plan, previous=first_result.drawing)
    latest_width = latest.drawing.dimensions['S01-M01'].value
    _require(isclose(first_width, 40, abs_tol=1e-7) and isclose(latest_width, 42, abs_tol=1e-7)
             and latest.revision.id == second.id,
             'The same drawing plan did not move from 40 to 42 mm with the pinned linked source')
    with vault.materialize(first) as retained:
        _require(retained.read_bytes() == first_bytes, 'Pinning the new STEP changed old source bytes')
        _require(inspect_step(retained)['products'] == ((identifier, 'Linked box'),), 'The old STEP product ID changed')
    _require(inspect_step(path)['products'] == ((identifier, 'Linked box'),), 'The new STEP product ID changed')
    replay = prepare(vault, first, plan)
    _require(replay.drawing.dimensions == first_result.drawing.dimensions,
             'Reopening the old pinned source changed its drawing')

    try:
        vault.pin(path, 'linked', expected=first.id)
    except ReleaseError:
        _require(vault.head('linked') == second.id and [record.id for record in vault.history('linked')]
                 == [first.id, second.id], 'A stale write modified the linked source history')
    else:
        raise AssertionError('The vault accepted a stale expected linked source revision')
    return {'product_id': identifier, 'old_revision': first.id, 'new_revision': second.id,
            'old_source_sha256': first.digest, 'new_source_sha256': second.digest,
            'old_dimension_mm': first_width, 'new_dimension_mm': latest_width, 'old_bytes_preserved': True,
            'stale_expected_revision_rejected': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--nist', type=Path, help='Pinned official NIST PMI STEP ZIP archive')
    parser.add_argument('--output', type=Path, required=True, help='Write raw verification JSON here')
    options = parser.parse_args()
    with TemporaryDirectory(prefix='opus-step-verify-') as directory:
        folder = Path(directory)
        result = {'analytical': _analytical(folder), 'opus_assembly': _opus_assembly(folder),
                  'nist': _nist(folder, options.nist), 'linked_source_revision': _linked_source(folder)}
    options.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print(options.output)


if __name__ == '__main__':
    main()
