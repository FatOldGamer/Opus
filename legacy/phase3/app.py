"""Desktop drawing workspace with versioned background preview and publication."""

from contextlib import ExitStack
from dataclasses import replace
from multiprocessing import get_context
from phase1.allocator_settings import start_process
from pathlib import Path
from queue import Empty
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, ttk

from phase1.app import Form, READY, PENDING, ERROR
from phase1.planner import PlannerCancelled, PlannerError

from .drawing import _projection_plan, drawing_planner
from .export import _Circle, _Stroke, _primitives
from .vault import ReleaseError, Vault
from .workbench import default_plan, load_plan, prepare, preview, release, save_plan


class _ProjectionClient:
    def __init__(self, channels, token, slots):
        self.requests, self.responses = channels
        self.token = token
        self.projection_slots = slots

    def map_jobs(self, payloads, *, cancel):
        batch = tuple(payloads)
        if cancel():
            raise PlannerCancelled
        self.requests.put((self.token, batch))
        while not cancel():
            try:
                token, results, error = self.responses.get(timeout=.02)
            except Empty:
                continue
            except (EOFError, OSError, ValueError) as error:
                raise PlannerError('De tekenplanner is gestopt') from error
            if token == self.token:
                if error is not None:
                    raise PlannerError(error)
                return results
        raise PlannerCancelled


def _project_from_desktop(channels, latest, stopped):
    # The desktop owns both the projection workers and the daemon workbench.
    # A failed workbench therefore cannot leave a nested native pool behind.
    requests, responses = channels
    with ExitStack() as resources:
        planner = None
        while not stopped.is_set():
            try:
                token, batch = requests.get(timeout=.05)
            except Empty:
                continue
            except (EOFError, OSError, ValueError):
                break

            def cancelled():
                return stopped.is_set() or latest.value != token

            if cancelled():
                continue
            try:
                if not planner or not planner.healthy:
                    resources.close()
                    planner = resources.enter_context(drawing_planner())
                    if planner is False:
                        raise PlannerError('Geen rekenslots beschikbaar voor tekenaanzichten')
                result = (token, planner.map_jobs(batch, cancel=cancelled, interactive=True), None)
            except PlannerCancelled:
                continue
            except (OSError, ValueError, RuntimeError) as error:
                result = (token, None, str(error) or type(error).__name__)
            if not cancelled():
                try:
                    responses.put(result)
                except (EOFError, OSError, ValueError):
                    break


def _serve(path, jobs, answers, latest, projections=None, slots=1):
    from phase1.occt_runtime import IteratorRuntimeMonitor

    runtime = IteratorRuntimeMonitor('tekenworker')
    vault = Vault(path)
    runtime.check()
    if projections is not None:
        projections[0].cancel_join_thread()
    previous = None
    while (job := jobs.get()) is not None:
        token, command, revision, plan, options = job

        def cancelled():
            return latest.value != token

        if cancelled():
            continue
        planner = _ProjectionClient(projections, token, slots) if projections is not None else False
        registered = None
        try:
            if command == 'pin':
                source, document, expected = options
                revision = vault.pin(source, document, expected=expected, cancel=cancelled)
                answers.put((token, 'pinned', revision, None, None))
                if plan is None:
                    plan = default_plan(vault, revision, cancel=cancelled)
            if command == 'publish':
                name, step, target = options
                registered, result = release(vault, name, revision, plan, previous=previous,
                                             with_step=step, cancel=cancelled, planner=planner)
                answers.put((token, 'published', revision, name, None))
                if target:
                    vault.export_zip(name, target, cancel=cancelled)
            else:
                if plan is None:
                    plan = default_plan(vault, revision, cancel=cancelled)
                sheets = preview(vault, revision, plan, cancel=cancelled)
                if not cancelled():
                    answers.put((token, 'preview', revision, plan, sheets))
                result = prepare(vault, revision, plan, previous=previous, cancel=cancelled, planner=planner)
            runtime.check()
            if not cancelled():
                previous = result.drawing
                answers.put((token, 'exact', result.revision, plan, result.sheets))
        except (OSError, ValueError, RuntimeError) as error:
            if not cancelled():
                detail = str(error) or type(error).__name__
                if registered is not None:
                    detail = f"Vrijgave {registered['release']} is geregistreerd. ZIP: {detail}"
                answers.put((token, 'error', revision, detail, None))


class DrawingApp:
    def __init__(self, root, vault):
        self.root, self.vault = root, vault
        self.revision = self.plan = None
        self._exact = ()
        self.sheets = ()
        self.pending = False
        self.has_exact = False
        self.closed = False
        self._known = {str(item.id): item for item in vault.revisions()}
        self._published = None
        self._publication_token = None
        context = get_context('spawn')
        self.jobs = context.Queue()
        self.answers = context.Queue()
        self.latest = context.RawValue('q', 0)
        self._projection_stop = Event()
        self._projection_thread = None
        slots = _projection_plan().slots
        self._projection_channels = (context.Queue(), context.Queue()) if slots > 1 else None
        self.worker = context.Process(target=_serve, args=(vault.path, self.jobs, self.answers, self.latest,
                                                           self._projection_channels, slots), daemon=True)
        try:
            start_process(self.worker)
        except BaseException:
            for queue in (self.jobs, self.answers, *(self._projection_channels or ())):
                queue.close()
            raise
        if self._projection_channels is not None:
            self._projection_thread = Thread(target=_project_from_desktop, args=(self._projection_channels, self.latest,
                                                                               self._projection_stop),
                                             name='opus-drawing-planner', daemon=True)
            self._projection_thread.start()
        root.title('Opus · Tekeningen en vrijgave')
        root.geometry('1160x820')
        root.minsize(860, 590)
        ttk.Style(root).theme_use('clam')
        self._layout()
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.bind('<Escape>', lambda event: self.cancel())
        root.after(20, self._poll)

    def _layout(self):
        header = tk.Frame(self.root, bg='#142a3c', padx=18, pady=10)
        header.pack(fill='x')
        tk.Label(header, text='Opus', font=('Segoe UI', 20, 'bold'), bg='#142a3c', fg='white').pack(side='left')
        self.title = tk.StringVar(self.root, 'Tekeningen en vrijgave')
        tk.Label(header, textvariable=self.title, font=('Segoe UI', 12), bg='#142a3c', fg='white', padx=16).pack(side='left')
        self.feedback = tk.Label(header, text='Open een bron', bg=READY, fg='white', padx=10, pady=6, wraplength=420)
        self.feedback.pack(side='right')
        tools = ttk.Frame(self.root, padding=(10, 7))
        tools.pack(fill='x')
        for label, command in (('Bron toevoegen', self.open_source), ('Revisie openen', self.choose_revision),
                               ('Plan openen', self.open_plan), ('Plan opslaan', self.store_plan),
                               ('Aanzicht bewerken', self.edit_view), ('Vrijgeven', self.publish),
                               ('ZIP schrijven', self.package)):
            ttk.Button(tools, text=label, command=command).pack(side='left', padx=(0, 5))
        ttk.Button(tools, text='Annuleren', command=self.cancel).pack(side='right')
        selection = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        selection.pack(fill='x')
        self.sheet = tk.StringVar(self.root)
        self.picker = ttk.Combobox(selection, textvariable=self.sheet, state='readonly', width=15)
        self.picker.pack(side='left')
        self.picker.bind('<<ComboboxSelected>>', lambda event: self.draw())
        self.caption = tk.StringVar(self.root, 'Kies een onderdeel, samenstelling of STEP AP242-bron.')
        ttk.Label(selection, textvariable=self.caption, padding=(12, 0, 0, 0)).pack(side='left')
        self.canvas = tk.Canvas(self.root, bg='#dbe3ed', highlightthickness=0)
        self.canvas.pack(fill='both', expand=True)
        self.canvas.bind('<Configure>', lambda event: self.draw())

    def status(self, text, color=READY):
        self.feedback.configure(text=text, bg=color)

    def _submit(self, command, revision=None, plan=None, options=()):
        self.latest.value += 1
        self.pending = True
        self.has_exact = False
        self.status('Voorbereiden of exact rekenen', PENDING)
        self.jobs.put((self.latest.value, command, revision, plan, options))

    def open_source(self):
        filename = filedialog.askopenfilename(parent=self.root, filetypes=[('CAD-bron', '*.opus *.opusasm *.step *.stp')])
        if filename:
            document = Path(filename).stem
            self._submit('pin', plan=self.plan if self.revision is not None and self.revision.document == document else None,
                         options=(filename, document, self.vault.head(document)))

    def choose_revision(self):
        suggested = str(self.revision.id) if self.revision is not None else ''

        def apply(values):
            revision = self.vault.revision(int(values['revision']))
            self._submit('render', revision, self.plan if self.revision is not None and self.revision.document == revision.document else None)

        Form(self.root, 'Vastgelegde revisie openen', (('revision', 'Revisienummer', suggested, tuple(self._known)),), apply)

    def open_plan(self):
        if self.revision is None:
            return
        filename = filedialog.askopenfilename(parent=self.root, filetypes=[('Opus tekenplan', '*.json')])
        if filename:
            try:
                self._submit('render', self.revision, load_plan(filename))
            except (OSError, ValueError) as error:
                self.status(str(error), ERROR)

    def store_plan(self):
        if self.plan is not None:
            filename = filedialog.asksaveasfilename(parent=self.root, defaultextension='.json',
                                                  filetypes=[('Opus tekenplan', '*.json')])
            if filename:
                try:
                    save_plan(self.plan, filename)
                except (OSError, ValueError) as error:
                    self.status(str(error), ERROR)

    def edit_view(self):
        if not self.has_exact or self.plan is None:
            return
        sheet = next(item for item in self.plan.sheets if item.id == self.sheet.get())
        first = sheet.views[0]

        def apply(values):
            scale = float(values['scale'].replace(',', '.'))
            view = next((item for item in sheet.views if item.id == values['view']), None)
            if view is None or scale <= 0 or values['hidden'] not in ('Ja', 'Nee'):
                raise ReleaseError('Gebruik een aanzicht, een positieve schaal en een geldige lijnkeuze')
            replacement = replace(view, scale=scale, hidden=values['hidden'] == 'Ja')
            revised = replace(sheet, views=tuple(replacement if item.id == view.id else item for item in sheet.views))
            self._submit('render', self.revision, replace(self.plan, sheets=tuple(
                revised if item.id == revised.id else item for item in self.plan.sheets)))

        Form(self.root, 'Aanzicht bewerken', (('view', 'Aanzicht-ID', first.id, tuple(item.id for item in sheet.views)),
             ('scale', 'Bladschaal als factor', first.scale, ()),
             ('hidden', 'Verborgen lijnen', 'Ja' if first.hidden else 'Nee', ('Ja', 'Nee'))), apply)

    def publish(self):
        if not self.has_exact or self.pending:
            return

        def apply(values):
            if values['step'] not in ('Ja', 'Nee'):
                raise ReleaseError('Kies Ja of Nee voor STEP AP242')
            self._submit('publish', self.revision, self.plan, (values['name'], values['step'] == 'Ja', None))

        Form(self.root, 'Exacte revisie vrijgeven', (('name', 'Vrijgavenaam', f'R{self.revision.id}', ()),
             ('step', 'STEP AP242 opnemen', 'Nee', ('Nee', 'Ja'))), apply)

    def package(self):
        filename = filedialog.asksaveasfilename(parent=self.root, defaultextension='.zip', filetypes=[('Vrijgavepakket', '*.zip')])
        if not filename:
            return

        def apply(values):
            self.vault.export_zip(values['name'], filename)
            self.status('Vrijgavepakket weggeschreven')

        Form(self.root, 'Vrijgavepakket schrijven', (('name', 'Vrijgavenaam', self._published or '', ()),), apply)

    def cancel(self):
        if self.pending:
            self.latest.value += 1
            self.pending = False
            self.has_exact = bool(self._exact)
            self._show(self._exact)
            self.status('Berekening geannuleerd')

    def _poll(self):
        if self.closed:
            return
        while True:
            try:
                token, state, revision, plan, sheets = self.answers.get_nowait()
            except Empty:
                break
            if state == 'published':
                self._published = plan
                self._publication_token = token
            if state == 'pinned':
                self._known[str(revision.id)] = revision
            if token != self.latest.value:
                continue
            if state == 'error':
                self.pending = False
                self.has_exact = bool(self._exact)
                self._show(self._exact)
                self.status(plan, ERROR)
            elif state == 'preview':
                self.status('Voorlopige weergave · exact aanzicht volgt', PENDING)
                self._show(sheets)
            elif state == 'exact':
                self.revision, self.plan = revision, plan
                self._known[str(revision.id)] = revision
                self.has_exact, self.pending = True, False
                self._exact = sheets
                self.title.set(f'{revision.document} · R{revision.id}')
                self._show(sheets)
                label = f'Vrijgave {self._published}' if token == self._publication_token else 'Exacte aanzichten actueel'
                self.status(label)
        if not self.worker.is_alive():
            self._projection_stop.set()
            self.status('Rekenproces gestopt · laatste exacte bladen behouden', ERROR)
        self.root.after(20, self._poll)

    def _show(self, sheets):
        self.sheets = sheets
        self.picker.configure(values=tuple(item.id for item in sheets))
        if sheets and self.sheet.get() not in tuple(item.id for item in sheets):
            self.sheet.set(sheets[0].id)
        self.draw()

    def draw(self):
        canvas = self.canvas
        canvas.delete('all')
        selected = next((item for item in self.sheets if item.id == self.sheet.get()), None)
        if selected is None:
            return
        self.caption.set(f'{selected.title} · {selected.revision} · {len(self.sheets)} blad(en)')
        width, height = canvas.winfo_width(), canvas.winfo_height()
        factor = max(.05, min((width - 24) / selected.width_mm, (height - 24) / selected.height_mm))
        left, top = (width - selected.width_mm * factor) / 2, (height - selected.height_mm * factor) / 2

        def point(x, y):
            return left + x * factor, top + (selected.height_mm - y) * factor

        canvas.create_rectangle(*point(0, selected.height_mm), *point(selected.width_mm, 0), fill='white', outline='#879bb0')
        page = self.sheets.index(selected) + 1
        for item in _primitives(selected, page, len(self.sheets)):
            if isinstance(item, _Stroke):
                canvas.create_line(*(value for pair in item.points for value in point(*pair)),
                                   fill='#475569' if item.kind == 'hidden' else '#17283b',
                                   width=1.7 if item.kind == 'section' else 1, dash=(5, 3) if item.kind == 'hidden' else ())
            elif isinstance(item, _Circle):
                x, y = point(*item.center)
                radius = item.radius * factor
                canvas.create_oval(x - radius, y - radius, x + radius, y + radius, outline='#17283b')
            else:
                canvas.create_text(*point(*item.position), text=item.value, fill='#17283b',
                                   anchor='sw' if item.align == 'left' else 's', angle=item.rotation,
                                   font=('Segoe UI', -max(6, int(item.height * factor)), 'bold' if item.bold else 'normal'))

    def close(self):
        self.closed = True
        self.latest.value += 1
        self._projection_stop.set()
        self.jobs.put(None)
        self.worker.join(.35)
        if self.worker.is_alive():
            self.worker.terminate()
            self.worker.join(2)
        self.worker.close()
        if self._projection_thread is not None:
            self._projection_thread.join(.35)
        for queue in (self.jobs, self.answers, *(self._projection_channels or ())):
            queue.cancel_join_thread()
            queue.close()
        self.root.destroy()
