"""Measure visible feedback and verify the phase 1 desktop workflow on Windows."""

import argparse
import ctypes
from ctypes import wintypes
import json
from math import ceil, isclose, pi
from multiprocessing import freeze_support
from pathlib import Path
from platform import platform
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, perf_counter_ns, sleep
import tkinter as tk
from unittest.mock import patch

from .app import ERROR, PENDING, READY, OpusApp
from .fixtures import plate, plate_oracle
from .model import evaluate


def _milliseconds(since):
    return (perf_counter_ns() - since) / 1e6


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _wait(predicate, timeout, message, *, root=None):
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        if root is not None:
            root.update()
        if predicate():
            if perf_counter() <= deadline:
                return
            break
        sleep(0.002)
    raise TimeoutError(message)


class FeedbackPixel:
    """Read one composited desktop pixel from the test's own Tk status label."""

    def __init__(self, widget):
        self.widget = widget
        user = ctypes.WinDLL('user32', use_last_error=True)
        gdi = ctypes.WinDLL('gdi32', use_last_error=True)

        self._get_dc = user.GetDC
        self._get_dc.argtypes = [wintypes.HWND]
        self._get_dc.restype = wintypes.HDC
        self._release_dc = user.ReleaseDC
        self._release_dc.argtypes = [wintypes.HWND, wintypes.HDC]
        self._release_dc.restype = ctypes.c_int
        self._to_screen = user.ClientToScreen
        self._to_screen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self._to_screen.restype = wintypes.BOOL
        self._to_physical = user.LogicalToPhysicalPointForPerMonitorDPI
        self._to_physical.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self._to_physical.restype = wintypes.BOOL
        self._at_point = user.WindowFromPoint
        self._at_point.argtypes = [wintypes.POINT]
        self._at_point.restype = wintypes.HWND
        self._ancestor = user.GetAncestor
        self._ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
        self._ancestor.restype = wintypes.HWND
        self._pixel = gdi.GetPixel
        self._pixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        self._pixel.restype = wintypes.DWORD
        self.hwnd = self.widget.winfo_id()
        self.window = self._ancestor(self.hwnd, 2)
        self.dc = self._get_dc(None)
        if not self.dc:
            raise RuntimeError('Geen Windows-desktopcontext voor Opus-feedbackmeting')

    def color(self, rgb):
        r, g, b = (channel // 257 for channel in self.widget.winfo_rgb(rgb))
        return r | (g << 8) | (b << 16)

    def sample(self):
        point = wintypes.POINT(self.widget.winfo_width() - 5, self.widget.winfo_height() // 2)
        if not self._to_screen(self.hwnd, ctypes.byref(point)):
            raise RuntimeError('Feedbacklabel heeft geen geldige desktoppositie')
        if self._ancestor(self._at_point(point), 2) != self.window:
            raise RuntimeError('Het Opus-feedbacklabel is door een ander venster bedekt')
        if not self._to_physical(self.hwnd, ctypes.byref(point)):
            raise RuntimeError('Windows kon de feedbackpositie niet naar fysieke pixels omzetten')
        color = self._pixel(self.dc, point.x, point.y)
        if color == 0xFFFFFFFF:
            raise RuntimeError('Windows GDI kon het Opus-feedbacklabel niet uitlezen')
        return color

    def close(self):
        self._release_dc(None, self.dc)


def _finished(app, request, timeout, *, require_mesh=True):
    _require(request is not None, 'De wijziging kreeg geen rekenopdracht')
    deadline = perf_counter() + timeout
    _wait(lambda: app.history.pending is None, timeout, f'Exacte update {request.revision} bleef hangen', root=app.root)
    _require(app.result is not None and app.result.revision == request.revision,
             f'Exacte update {request.revision} mislukte: {app.feedback.cget("text")}')
    _require(app.history.current == request.document, 'De rekenuitkomst hoort bij een ander document')
    if require_mesh:
        _drawn_scene(app, request.revision, deadline - perf_counter())
    return app.result


def _drawn_scene(app, revision, timeout):
    def drawn():
        result = app.result
        return (app.display_revision == revision and result.revision == revision
                and result.mesh is not None and app.view._mesh is result.mesh
                and app.view._pending is None and bool(app.view._projected))

    _wait(drawn, timeout, f'De actuele viewport voor versie {revision} bleef uit', root=app.root)


def _confirm_volume(result, hole_count, width, *, edited_radius=1.5):
    expected = 12 * (width * 80 - pi * ((hole_count - 1) * 1.5**2 + edited_radius**2))
    _require(result.measure['valid'] and result.measure['solids'] == 1, 'De plaat is geen geldig solid')
    _require(isclose(result.measure['bounds'][3], width, rel_tol=0, abs_tol=1e-6), 'Verkeerde plaatbreedte')
    _require(isclose(result.measure['volume'], expected, rel_tol=0, abs_tol=1e-6), 'Verkeerd plaatvolume')
    _require(result.sketch['dof'] == 0, 'De benchmarkplaat verloor schetsconstraints')


def _parameter_form(app, name, value):
    index = next(i for i, (parameter, _) in enumerate(app.history.current.parameters) if parameter == name)
    app.edit_parameter(index)
    app.parameter_value.set(value)
    app.root.update()
    return app.parameter_apply


def _feedback_trials(app, count, timeout):
    pixel = FeedbackPixel(app.feedback)
    try:
        ready, pending = pixel.color(READY), pixel.color(PENDING)
        samples = []
        for trial in range(count):
            width = 1201 if trial % 2 == 0 else 1200
            apply = _parameter_form(app, 'breedte', f'{width} mm')
            try:
                _wait(lambda: pixel.sample() == ready, min(2, timeout),
                      'De proef startte zonder een zichtbaar gereed-label', root=app.root)
            except TimeoutError as error:
                raise TimeoutError(f'{error}. Tk {app.feedback.cget("bg")}, '
                                   f'GDI {pixel.sample():06x}, verwacht {ready:06x}') from error
            started = perf_counter_ns()
            apply.invoke()
            handler = _milliseconds(started)
            request = app.history.pending
            _require(request is not None, 'Toepassen vanuit het parameterformulier verstuurde niets')
            visible = None
            first_update = None
            first_readback = None
            reads = 0
            while _milliseconds(started) < 1000:
                app.root.update()
                updated = perf_counter_ns()
                color = pixel.sample()
                reads += 1
                if first_update is None:
                    first_update = (updated - started) / 1e6
                    first_readback = _milliseconds(updated)
                if color == pending:
                    visible = _milliseconds(started)
                    break
                if app.history.pending is None:
                    break
            result = _finished(app, request, timeout)
            _confirm_volume(result, 30, width)
            samples.append({'trial': trial + 1, 'visible_ms': visible, 'handler_ms': handler,
                            'first_update_from_click_ms': first_update, 'first_pixel_readback_ms': first_readback,
                            'pixel_reads': reads, 'worker_ms': result.milliseconds})
        return samples
    finally:
        pixel.close()


def _polygon_coords(view):
    return [view.coords(item) for item in view.find_all() if view.type(item) == 'polygon']


def _viewport(app, timeout):
    view = app.view
    root = app.root
    _wait(lambda: bool(_polygon_coords(view)), timeout, 'Geen zichtbare driehoeken op het canvas', root=root)
    before = _polygon_coords(view)
    for coordinates in reversed(before):
        x = round(sum(coordinates[::2]) / 3)
        y = round(sum(coordinates[1::2]) / 3)
        if 0 < x < view.winfo_width() and 0 < y < view.winfo_height():
            break
    else:
        raise AssertionError('De viewport toont geen selecteerbaar model')
    view.event_generate('<ButtonPress-1>', x=x, y=y)
    view.event_generate('<ButtonRelease-1>', x=x, y=y)
    _require(app.selected_anchor and 'Geselecteerd vlak' in app.selection_text.get(), 'Klik selecteerde geen vlak')

    def changed(action):
        previous = _polygon_coords(view)
        action()
        _wait(lambda: _polygon_coords(view) != previous, timeout, 'Muisgebaar veranderde de viewport niet', root=root)

    def drag(button, dx, dy):
        view.event_generate(f'<ButtonPress-{button}>', x=x, y=y)
        view.event_generate(f'<B{button}-Motion>', x=x + dx, y=y + dy)
        view.event_generate(f'<ButtonRelease-{button}>', x=x + dx, y=y + dy)

    changed(lambda: drag(1, 36, 17))
    changed(lambda: drag(3, 22, 18))
    changed(lambda: view.event_generate('<MouseWheel>', x=x, y=y, delta=120))
    changed(view.fit)
    return {'drawn_polygons': len(before), 'picked': app.selected_anchor, 'orbit_pan_zoom_fit': True}


def _changes_and_reopen(app, timeout):
    _finished(app, app.submit(plate(30), 'Kleine benchmarkplaat', action='open'), timeout)
    baseline = app.history.current
    prior_result = app.result
    prior_scene = app.display_revision

    def before_publication(request, action):
        observed = False
        ordinary_results = app.worker.results

        def results():
            nonlocal observed
            for result in ordinary_results():
                # Intervene between the real exact result returning via IPC
                # and ordinary app publication. A display result cannot count.
                if not observed and result.revision == request.revision and getattr(result, 'measure', None):
                    observed = True
                    action()
                yield result

        with patch.object(app.worker, 'results', results):
            _wait(lambda: observed, timeout,
                  f'Rekenproces stuurde geen exacte uitkomst voor versie {request.revision}', root=app.root)

    cancelled = app.change_parameter('breedte', '1201 mm')
    before_publication(cancelled, app.cancel)
    _require(app.history.current == baseline and app.history.pending is None and app.result is prior_result
             and app.display_revision == prior_scene,
             'Rekenuitvoer accepteerde een geannuleerde wijziging')

    superseded = app.change_parameter('breedte', '1201 mm')
    edits = []

    def replace_pending():
        intermediate = app.change_parameter('breedte', '1202 mm')
        latest = app.change_parameter('breedte', '1203 mm')
        edits.extend((intermediate, latest, app.history.current))

    before_publication(superseded, replace_pending)
    intermediate, latest, current_during_submission = edits
    _require(superseded.revision < intermediate.revision < latest.revision and current_during_submission == baseline,
             'Snelle invoer veranderde het actuele model vóór acceptatie')
    _confirm_volume(_finished(app, latest, timeout), 30, 1203)
    _require(app.history.cursor == 1, 'Een verouderde opdracht kwam in de ongedaangeschiedenis')

    app.move('undo')
    _confirm_volume(_finished(app, app.history.pending, timeout), 30, 1200)
    app.move('redo')
    _confirm_volume(_finished(app, app.history.pending, timeout), 30, 1203)
    retained_document = app.history.current
    retained_measure = app.result.measure

    invalid = app.change_parameter('breedte', 'ongedefinieerde_parameter')
    _require(invalid is not None, 'De ongeldige expressie bereikte de echte worker niet')
    _wait(lambda: app.history.pending is None, timeout, 'Ongeldige expressie beëindigde niet', root=app.root)
    _require(app.feedback.cget('bg') == ERROR and app.history.current == retained_document
             and app.result.measure == retained_measure, 'Ongeldige expressie publiceerde toch een model')

    with TemporaryDirectory(prefix='opus-ui-') as folder:
        target = Path(folder) / 'werkplaats.opus'
        _require(app.save_file(target) == target and target.is_file(), 'Opslaan leverde geen Opus-bestand')
        newer = app.change_parameter('breedte', '1204 mm')
        _confirm_volume(_finished(app, newer, timeout), 30, 1204)
        app.open_file(target)
        opened = _finished(app, app.history.pending, timeout)
        _require(app.history.current == retained_document and app.saved == retained_document
                 and opened.measure == retained_measure and not app.history.can_undo,
                 'Heropenen van het opgeslagen ontwerp leverde een andere exacte toestand')
    return {'cancelled_revision': cancelled.revision,
            'coalesced_revisions': [superseded.revision, intermediate.revision, latest.revision],
            'undo_redo': True, 'reopen': True, 'invalid_preserved_exact_state': True}


def _medium_trials(app, count, scene_count, timeout):
    opened = app.submit(plate(150), 'Middelgrote benchmarkplaat', action='open')
    _confirm_volume(_finished(app, opened, timeout), 150, 1200)

    def edit(trial):
        radius = 1.65 if trial % 2 == 0 else 1.5
        started = perf_counter_ns()
        request = app.change_parameter('radius_laatste', f'{radius} mm')
        result = _finished(app, request, timeout, require_mesh=False)
        exact_ms = _milliseconds(started)
        _confirm_volume(result, 150, 1200, edited_radius=radius)
        sample = {'trial': trial + 1, 'exact_ms': exact_ms, 'worker_ms': result.milliseconds,
                  'scene_current_at_exact': app.display_revision == request.revision}
        return request.revision, started, sample

    samples = [edit(trial)[2] for trial in range(count)]
    scene_samples = []
    if scene_count:
        _drawn_scene(app, app.result.revision, timeout)
    for trial in range(scene_count):
        revision, started, sample = edit(count + trial)
        _drawn_scene(app, revision, timeout - _milliseconds(started) / 1000)
        scene_samples.append({**sample, 'scene_ms': _milliseconds(started)})
    return samples, scene_samples


def _medium_early_edit(app, timeout):
    from .planner import available_physical_cpus

    physical_cores = max(1, len(available_physical_cpus()))
    expected_threads = min(4, max(1, physical_cores))

    baseline = app.submit(plate(150), 'Middelgrote benchmarkplaat', action='open')
    _confirm_volume(_finished(app, baseline, timeout), 150, 1200)

    started = perf_counter_ns()
    request = app.change_parameter('breedte', '1201 mm')
    result = _finished(app, request, timeout, require_mesh=False)
    exact_ms = _milliseconds(started)
    _drawn_scene(app, request.revision, timeout - exact_ms / 1000)
    scene_ms = _milliseconds(started)

    _confirm_volume(result, 150, 1201)
    _require(result.native_threads == expected_threads,
             f'Verwacht {expected_threads} OCCT-threads, kreeg {result.native_threads}')
    _require(result.native_batch_builds == 1, 'De breedtewijziging gebruikte niet één native gatbatch')
    serial = evaluate(request.document)
    plate_oracle(serial, 150, width=1201)
    _require(result.measure['references'] == serial.measure['references'],
             'De benoemde vlakken en randen wijken af van de seriële evaluatie')
    _require(result.measure == serial.measure, 'De exacte plaatgeometrie wijkt af van de seriële evaluatie')

    mesh = app.result.mesh
    labels = {triangle.label for triangle in mesh.triangles}
    _require({'face', 'bottom'} <= labels, 'De actuele viewport verloor benoemde plaatvlakken')
    _require(isclose(max(point[0] for point in mesh.points), 1201, rel_tol=0, abs_tol=1e-6),
             'De actuele viewport toont een andere plaatbreedte')
    batch_document = plate(30)
    batch = app.worker.submit_batch(batch_document).result(timeout=timeout)
    _require(batch['worker_slot'] == (1 if physical_cores >= 8 else 0),
             'De onderdeelbatch kreeg niet het juiste rekenslot')
    _require(batch['measure'] == evaluate(batch_document).measure,
             'De desktopplanner wijzigde de exacte geometrie van een zelfstandige opdracht')
    return {'fixture': '150 gaten, breedte 1200 → 1201 mm', 'revision': request.revision,
            'exact_ms': exact_ms, 'scene_ms': scene_ms, 'worker_ms': result.milliseconds,
            'native_threads': result.native_threads, 'native_batch_builds': result.native_batch_builds,
            'serial_geometry_match': True, 'serial_reference_match': True,
            'named_references': sorted(result.measure['references']),
            'viewport_named_faces': sorted({'face', 'bottom'} & labels),
            'independent_job': {'worker_slot': batch['worker_slot'], 'serial_geometry_match': True}}


def _p95(values):
    ordered = sorted(float('inf') if value is None else value for value in values)
    value = ordered[ceil(len(ordered) * 0.95) - 1]
    return None if value == float('inf') else value


def verify(*, trials, medium_edits, timeout, medium_scene_trials=3, skip_visible_feedback=False):
    root = tk.Tk()
    app = None
    try:
        app = OpusApp(root)
        root.geometry('1180x750+48+48')
        root.attributes('-topmost', True)
        _finished(app, app.history.pending, timeout)
        viewport = _viewport(app, timeout)

        initial = app.submit(plate(30), 'Kleine benchmarkplaat', action='open')
        _confirm_volume(_finished(app, initial, timeout), 30, 1200)
        warmup = app.change_parameter('breedte', '1201 mm')
        _confirm_volume(_finished(app, warmup, timeout), 30, 1201)
        reset = app.change_parameter('breedte', '1200 mm')
        _confirm_volume(_finished(app, reset, timeout), 30, 1200)
        if skip_visible_feedback:
            apply = _parameter_form(app, 'breedte', '1201 mm')
            apply.invoke()
            _require(app.feedback.cget('bg') == PENDING, 'Toepassen wijzigde de Tk-status niet')
            _confirm_volume(_finished(app, app.history.pending, timeout), 30, 1201)
            samples = []
        else:
            samples = _feedback_trials(app, trials, timeout)
        p95 = _p95([sample['visible_ms'] for sample in samples]) if samples else None
        edits = _changes_and_reopen(app, timeout)
        medium, scenes = _medium_trials(app, medium_edits, medium_scene_trials, timeout) if medium_edits else ([], [])
        medium_p95 = _p95([sample['exact_ms'] for sample in medium]) if medium else None
        early = _medium_early_edit(app, timeout) if medium_edits else None
        return {
            'platform': platform(),
            'tk': root.tk.call('info', 'patchlevel'),
            'screen': [root.winfo_screenwidth(), root.winfo_screenheight()],
            'viewport': viewport,
            'visible_feedback': {
                'method': 'Parameterformulier Toepassen tot eerste PENDING-pixel op eigen Tk-label, '
                          'Windows GDI-desktoplezing op fysieke pixelcoördinaten, zonder DwmFlush. '
                          'Meet compositorobservatie, geen fysieke scan-out.',
                'fixture': '30 gaten, warme applicatie, breedte 1200/1201 mm',
                'skipped': skip_visible_feedback,
                'gate_eligible': len(samples) >= 100,
                'count': len(samples),
                'missing': sum(sample['visible_ms'] is None for sample in samples),
                'p95_ms': p95,
                'goal_ms': 100,
                'within_goal': p95 is not None and p95 <= 100,
                'samples': samples,
            },
            'changes': edits,
            'medium_early_edit': early,
            'medium_late_edit': {
                'fixture': '150 gaten, wijzig afwisselend de straal van het laatste gat',
                'method': 'Opus wijzigingscommando tot publicatie van exact model en bemating in de UI. '
                          'De renderer blijft actief. Geen wachttijd op een mesh in de meetreeks.',
                'count': len(medium),
                'gate_eligible': len(medium) >= 60,
                'p95_ms': medium_p95,
                'worker_p95_ms': _p95([sample['worker_ms'] for sample in medium]) if medium else None,
                'max_observed_ms': max((sample['exact_ms'] for sample in medium), default=None),
                'goal_ms': 1000,
                'within_goal': medium_p95 is not None and medium_p95 <= 1000,
                'samples': medium,
                'scene_method': 'Aparte vervolgmetingen tot actuele viewportrevisie na tekenen op het Tk-canvas.',
                'scene_samples': scenes,
            },
        }
    finally:
        if app is not None:
            app.shutdown()
        else:
            root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trials', type=int, default=100, help='Warm feedback trials (100 for acceptance)')
    parser.add_argument('--medium-edits', type=int, default=3, help='Late edits of the 150-hole fixture')
    parser.add_argument('--medium-scene-trials', type=int, default=3, help='Additional edits timed until the canvas draws')
    parser.add_argument('--skip-medium', action='store_true', help='Do not open the medium fixture')
    parser.add_argument('--skip-visible-feedback', action='store_true',
                        help='Verify Tk state and geometry without a composited desktop pixel measurement')
    parser.add_argument('--timeout', type=float, default=60, help='Per-operation timeout in seconds')
    parser.add_argument('--output', type=Path, help='Save an additional JSON report')
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('The visible feedback measurement requires an interactive Windows desktop')
    if args.trials < 1 or args.medium_edits < 0 or args.medium_scene_trials < 0 or args.timeout <= 0:
        parser.error('Use positive trials and timeout and zero or more medium edits')
    report = verify(trials=args.trials, medium_edits=0 if args.skip_medium else args.medium_edits,
                    timeout=args.timeout, medium_scene_trials=args.medium_scene_trials,
                    skip_visible_feedback=args.skip_visible_feedback)
    encoded = json.dumps(report, indent=2, allow_nan=False)
    if args.output is not None:
        args.output.write_text(encoded + '\n', encoding='utf-8')
    print(encoded)
    metrics = (report['visible_feedback'], report['medium_late_edit'])
    return 0 if all(not metric['gate_eligible'] or metric['within_goal'] for metric in metrics) else 1


if __name__ == '__main__':
    freeze_support()
    raise SystemExit(main())
