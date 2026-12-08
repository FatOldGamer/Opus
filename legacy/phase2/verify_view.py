"""Measure the normal assembly desktop workflow and WGL swap cadence on Windows."""

import argparse
import ctypes as ct
from ctypes import wintypes as win
from hashlib import file_digest
import json
from math import ceil, isclose, pi
from multiprocessing import freeze_support
from pathlib import Path
from platform import platform
import sys
from time import perf_counter, sleep
import tkinter as tk
from unittest.mock import patch

from .fixtures import FIRST_SLED
from .metrics import ProcessMemory, VideoBudget
from .view import _api, _camera, _dot, _rotation


def _require(condition, message):
    if not condition:
        raise AssertionError(message)


def _wait(root, condition, timeout, message):
    deadline = perf_counter() + timeout
    while perf_counter() < deadline:
        root.update()
        if condition() and perf_counter() <= deadline:
            return
        sleep(.002)
    raise TimeoutError(message)


def _p95(samples):
    ordered = sorted(samples)
    return ordered[ceil(.95 * len(ordered)) - 1] if ordered else None


def _pixel(view, x, y):
    """Read one composited desktop pixel owned by this test viewport."""

    user = ct.WinDLL('user32', use_last_error=True)
    gdi = ct.WinDLL('gdi32', use_last_error=True)
    hwnd = view.winfo_id()
    point = win.POINT(x, y)
    to_screen = _api(user, 'ClientToScreen', win.BOOL, win.HWND, ct.POINTER(win.POINT))
    at_point = _api(user, 'WindowFromPoint', win.HWND, win.POINT)
    ancestor = _api(user, 'GetAncestor', win.HWND, win.HWND, win.UINT)
    _require(to_screen(hwnd, ct.byref(point)), 'De viewport heeft geen desktopschermpositie')
    _require(ancestor(at_point(point), 2) == ancestor(hwnd, 2), 'Het Opus-scherm is bedekt')
    dc = _api(user, 'GetDC', win.HDC, win.HWND)(None)
    _require(dc, 'Windows GDI gaf geen zichtbare desktopcontext')
    try:
        value = _api(gdi, 'GetPixel', win.DWORD, win.HDC, ct.c_int, ct.c_int)(dc, point.x, point.y)
        _require(value != 0xFFFFFFFF, 'De viewportpixel is niet leesbaar')
        return value
    finally:
        _api(user, 'ReleaseDC', ct.c_int, win.HWND, win.HDC)(None, dc)


def _world_to_view(view, occurrence):
    instance = view.instances[occurrence]
    center, _ = view._boxes[instance.definition_id]
    rotation = _rotation(instance.rotation)
    position = tuple(offset - view.origin[axis] + _dot(rotation[axis*3:axis*3+3], center)
                     for axis, offset in enumerate(instance.translation))
    right, up, _ = _camera(view.yaw, view.pitch)
    width, height = view.winfo_width(), view.winfo_height()
    scale = view._scale(width, height)
    return (round(width/2 + view.pan[0] + scale*_dot(position, right)),
            round(height/2 + view.pan[1] - scale*_dot(position, up)))


def _pick(app, timeout):
    view = app.view
    _require(view.backend_info['hardware'] and view._gl is not None, 'GPU-selection vereist een hardwarecontext')
    # Sample prepared base proxies close to the centre. The expected winner is
    # the frontmost raster ID, since another component may cover that base.
    parts = [identifier for identifier in view.instances if identifier.endswith(':base')] or list(view.instances)
    parts.sort(key=lambda name: sum((x-y)**2 for x,y in zip(view.instances[name].translation, view.origin, strict=True)))
    width, height = view.winfo_width(), view.winfo_height()
    view.present()
    ct.WinDLL('dwmapi').DwmFlush()
    background = _pixel(view, 2, 2)
    for occurrence in parts[:16]:
        x, y = _world_to_view(view, occurrence)
        if not (1 <= x < width-1 and 1 <= y < height-1):
            continue
        before = _pixel(view, x, y)
        if before == background:
            continue
        line = view._gl.render(view, width, height, picking=(x, y))
        if not 0 < line < len(view._ids):
            continue
        identifier = view._ids[line]
        started = perf_counter()
        view.event_generate('<ButtonPress-1>', x=x, y=y)
        view.event_generate('<ButtonRelease-1>', x=x, y=y)
        _wait(app.root, lambda: app.selected == identifier, timeout, 'De zichtbare GPU-ID bereikte de UI-selectie niet')
        return {'occurrence': identifier, 'canvas_xy': [x, y], 'rgb_id': line,
                'owned_desktop_colorref': f'{before:#08x}', 'background_colorref': f'{background:#08x}',
                'click_to_selection_ms': (perf_counter() - started)*1000}
    raise AssertionError('Geen zichtbare GPU-ID op de geteste assemblypixels')


def _worker_cpu(process):
    times = _api(ct.WinDLL('kernel32', use_last_error=True), 'GetProcessTimes', win.BOOL,
                 win.HANDLE, *(ct.POINTER(win.FILETIME),)*4)
    created, ended, kernel, user = (win.FILETIME() for _ in range(4))
    if not times(process.sentinel, *(ct.byref(item) for item in (created, ended, kernel, user))):
        raise ct.WinError(ct.get_last_error())
    return sum((item.dwHighDateTime << 32) | item.dwLowDateTime for item in (kernel, user)) / 10**7


def _open(app, path, counts):
    prior_frame = app.view.frame_stats
    started = perf_counter()
    opened = app.open_file(path, start_worker=True)
    duration = (perf_counter() - started)*1000
    stats = app.view.frame_stats
    _require(opened is not None and app.scene is opened and app.worker is not None and app.worker.process.is_alive(),
             'Opus publiceerde geen open referentieproject met exact rekenproces')
    _require((stats.get('instances'), stats.get('definitions')) == counts, 'Onverwacht aantal view-instanties')
    _require(stats is not prior_frame and stats.get('hardware') and stats.get('swap_ms') is not None,
             f'De echte WGL-renderer presenteerde geen assembly: {stats}')
    return duration, dict(stats)


def _command(app, command, args, timeout):
    started = perf_counter()
    token = app.request(command, *args)
    _require(token is not None, f'Exacte opdracht {command} is niet gestart')
    _wait(app.root, lambda: app.result_for(token) is not None, timeout, f'Exacte opdracht {command} bleef hangen')
    duration = (perf_counter() - started)*1000
    result = app.result_for(token)
    _require(not result.error and result.value is not None, f'Exacte opdracht {command} mislukte: {result.error}')
    return result, duration


def _local_edits(app, trials, timeout):
    baseline = app.scene.occurrences[FIRST_SLED].pose.translation
    _require(isclose(baseline[0], 45.0, abs_tol=1e-8), 'De benchmarkjoint startte niet bij 5 mm')
    app.select_occurrence(FIRST_SLED)
    measured, measure_ms = _command(app, 'measure', (FIRST_SLED,), timeout)
    _require(measured.exact_resident >= 1 and measured.value['volume_mm3'] > 0
             and measured.value['occurrence'] == FIRST_SLED, 'De benchmark warmde het exacte onderdeel niet op')
    cases = []
    prior_revision = app.scene.revision
    for index in range(trials):
        value = 7 if index % 2 == 0 else 5
        result, duration = _command(app, 'edit', (FIRST_SLED, value), timeout)
        placement = app.scene.occurrences[FIRST_SLED].pose.translation
        rendered = app.view.instances[FIRST_SLED].translation
        _require(isclose(placement[0], 40+value, abs_tol=1e-8) and rendered == placement,
                 'De exacte wijziging publiceerde een verkeerde scene-positie')
        _require(app.scene.revision > prior_revision and result.value.revision == app.scene.revision,
                 'De exacte wijziging publiceerde geen nieuwe revisie')
        prior_revision = app.scene.revision
        cases.append({'trial': index+1, 'joint_mm': value, 'new_position_mm': placement,
                      'observed_ms': duration, 'worker_ms': result.milliseconds,
                      'solved_occurrences': result.value.solved_occurrences})
    return {'occurrence': FIRST_SLED, 'warm_measure_ms': measure_ms, 'trials': trials,
            'p95_ms': _p95([case['observed_ms'] for case in cases]),
            'worker_p95_ms': _p95([case['worker_ms'] for case in cases]), 'samples': cases}


class _Background:
    def __init__(self, app):
        self.app = app
        self.in_flight = None
        self.started = perf_counter()
        self.report = []
        self.submits = 0

    def submit(self):
        command, arguments = ('collision', (None, 100000)) if self.submits else ('load_all', ())
        token = self.app.request(command, *arguments)
        _require(token is not None, f'De exacte achtergrondopdracht {command} startte niet')
        self.in_flight = token
        self.submits += 1

    def poll(self):
        result = self.app.result_for(self.in_flight)
        if result is None:
            return
        data = {'command': result.command, 'token': result.token, 'native_ms': result.milliseconds,
                'ended_s': perf_counter() - self.started, 'error': result.error}
        if result.command == 'load_all':
            data['exact_resident'] = result.exact_resident
        elif result.command == 'collision' and not result.error:
            data.update(examined=result.value['examined'], limit=result.value['limit'])
        self.report.append(data)
        self.in_flight = None


def _orbit(app, seconds, timeout, budget, memory):
    worker, view = app.worker, app.view
    background = _Background(app)
    swap = view._gl.swap
    frames = []
    view_times = []
    started = perf_counter()

    def observed_swap(dc):
        begins = perf_counter()
        ok = swap(dc)
        ends = perf_counter()
        if ok:
            frames.append({'t_s': ends-started, 'swap_ms': (ends-begins)*1000,
                           'background_token': background.in_flight})
        return ok

    _wait(app.root, lambda: worker.process.is_alive(), timeout, 'Exact rekenproces is niet beschikbaar')
    initial_cpu = _worker_cpu(worker.process)
    with patch.object(view._gl, 'swap', observed_swap):
        background.submit()
        started = perf_counter()
        sample_at = 0.0
        index = 0
        while True:
            elapsed = perf_counter() - started
            view.set_camera(2*pi*min(elapsed/seconds, 1.0), pi/6)
            stats = view.present()
            view_times.append(stats['frame_ms'])
            app.root.update()
            background.poll()
            if elapsed >= sample_at:
                memory.sample()
                budget.sample()
                sample_at = elapsed + .4
            if elapsed >= seconds:
                break
            if background.in_flight is None:
                background.submit()
            index += 1
            delay = index/60 - (perf_counter() - started)
            if delay > 0:
                sleep(delay)
        worker_cpu = _worker_cpu(worker.process) - initial_cpu
    pending_at_end = background.in_flight
    if pending_at_end is not None:
        app.cancel()

    _require(view.backend_info['hardware'], 'De viewport schakelde tijdens de proef over op fallback')
    _require(len(frames) > 1, 'Geen werkelijke reeks WGL-wissels gemeten')
    _require(all(not job['error'] for job in background.report), f'Achtergrondwerk mislukte: {background.report}')
    gaps = [(current['t_s'] - before['t_s'])*1000 for before, current in zip(frames, frames[1:])]
    covered = [gap for gap, current in zip(gaps, frames[1:], strict=True) if current['background_token'] is not None]
    return {
        'path': '360 graden orthografisch, vaste elevatie 30 graden, doelcadans 60 Hz',
        'duration_s': seconds, 'frames': len(frames),
        'cadence_p95_ms': _p95(gaps), 'active_request_cadence_p95_ms': _p95(covered),
        'swap_p95_ms': _p95([frame['swap_ms'] for frame in frames]),
        'view_submit_and_swap_p95_ms': _p95(view_times), 'max_gap_ms': max(gaps),
        'request_overlap_fraction': len(covered)/len(gaps), 'worker_cpu_s_during_orbit': worker_cpu,
        'background_jobs': background.report, 'background_requests_submitted': background.submits,
        'background_token_cancelled_at_end': pending_at_end,
        'raw_swaps': frames,
    }


def verify(path, opens, edits, seconds, counts, timeout):
    from .app import AssemblyApp

    with path.open('rb') as stream:
        checksum = file_digest(stream, 'sha256').hexdigest()
    root = tk.Tk()
    app = None
    budget = None
    try:
        app = AssemblyApp(root)
        root.geometry('1280x780+40+40')
        root.attributes('-topmost', True)
        root.update()
        primed, _ = _open(app, path, counts)
        budget = VideoBudget(app.view.backend_info['renderer'])
        budget.sample()
        timings = []
        open_memory = []
        for _ in range(opens):
            app.close_project(clear_view=False)
            duration, initial = _open(app, path, counts)
            timings.append(duration)
            memory = ProcessMemory(app.worker.process.pid)
            try:
                memory.sample()
                open_memory.append(memory.report())
            finally:
                memory.close()
            budget.sample()

        selection = _pick(app, timeout)
        memory = ProcessMemory(app.worker.process.pid)
        try:
            memory.sample()
            local = _local_edits(app, edits, timeout)
            memory.sample()
            orbit = _orbit(app, seconds, timeout, budget, memory)
            memory.sample()
            ram = memory.report()
        finally:
            memory.close()
        video = budget.report()
        usage = video['peak_fraction_sample']
        ram_upper = max([ram['sum_of_individual_peaks_upper_bound_bytes'],
                         *(run['sum_of_individual_peaks_upper_bound_bytes'] for run in open_memory)])
        is_large = counts == (50000, 5000)
        targets = {
            'warm_open_to_first_present': {'eligible': is_large and opens >= 60, 'limit_ms': 3000,
                                           'met': _p95(timings) <= 3000},
            'warm_local_exact_edit': {'eligible': is_large and edits >= 60, 'limit_ms': 3000,
                                      'met': local['p95_ms'] <= 3000},
            'swap_cadence_with_background_work': {
                'eligible': is_large and seconds >= 20, 'limit_ms': 33,
                'met': orbit['cadence_p95_ms'] <= 33 and orbit['active_request_cadence_p95_ms'] is not None
                and orbit['active_request_cadence_p95_ms'] <= 33 and orbit['request_overlap_fraction'] >= .90
                and orbit['worker_cpu_s_during_orbit'] > 0,
            },
            'process_memory': {'eligible': is_large and seconds >= 20, 'limit_bytes': 32*1024**3,
                               'met': ram_upper <= 32*1024**3},
            'video_memory': {'eligible': is_large and seconds >= 20, 'limit_fraction': .80,
                             'met': usage is not None and usage['fraction'] <= .80},
        }
        return {
            'platform': platform(), 'tk': root.tk.call('info', 'patchlevel'),
            'viewport_pixels': [app.view.winfo_width(), app.view.winfo_height()],
            'fixture': {'path': str(path), 'sha256': checksum, 'occurrences': counts[0], 'definitions': counts[1]},
            'renderer': dict(app.view.backend_info),
            'quality': 'Instanced blok-/cilinderproxies uit voorbereide bounds, subpixel-point-LOD, '
                       'GPU clip-culling en optionele exacte detailmesh per geladen definitie.',
            'first_frame': initial,
            'open': {'method': 'Normale AssemblyApp.open_file met warm voorbereide SQLite-bestanden en workerstart, '
                               'tot terugkeer na eerste SwapBuffers. Vorig project sluiten valt buiten de timer.',
                     'warm_runs': opens, 'prewarm_ms': primed, 'p95_ms': _p95(timings), 'raw_ms': timings},
            'selection': selection, 'local_exact_edit': local, 'orbit': orbit,
            'memory': {'orbit': ram, 'open_samples': open_memory,
                       'combined_upper_bound_bytes': ram_upper},
            'video_memory': video, 'targets': targets,
        }
    finally:
        if budget is not None:
            budget.close()
        if app is not None:
            app.shutdown()
        else:
            root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('fixture', type=Path)
    parser.add_argument('--opens', type=int, default=60)
    parser.add_argument('--edits', type=int, default=60)
    parser.add_argument('--seconds', type=float, default=20)
    parser.add_argument('--occurrences', type=int, default=50000)
    parser.add_argument('--definitions', type=int, default=5000)
    parser.add_argument('--timeout', type=float, default=60)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('Deze desktopproef vereist interactief Windows met WGL')
    if min(args.opens, args.edits, args.seconds, args.occurrences, args.definitions, args.timeout) <= 0:
        parser.error('Aantallen, duur en timeout moeten positief zijn')
    data = verify(args.fixture.resolve(), args.opens, args.edits, args.seconds,
                  (args.occurrences, args.definitions), args.timeout)
    encoded = json.dumps(data, indent=2, allow_nan=False)
    if args.output is not None:
        args.output.write_text(encoded + '\n', encoding='utf-8')
    print(encoded)
    return 0 if all(not target['eligible'] or target['met'] for target in data['targets'].values()) else 1


if __name__ == '__main__':
    freeze_support()
    raise SystemExit(main())
