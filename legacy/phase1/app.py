"""Local desktop editor for the first Opus part workflow."""

from dataclasses import dataclass, replace
from math import hypot, isfinite
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from phase5.sketch_solver.continuation import DragSession

from .allocator_settings import PROFILES, profile_budget, profile_budget_preview, set_profile_budget
from .model import Feature, History, ModelError, Parameters, _resolve_sketch, new_document, update_parameter
from .references import reference_key
from .sketch import Circle, Constraint, Line, Point, Solution
from .storage import load, save
from .view import CadView
from .worker import DisplayResult, Worker


BACKGROUND = '#eff3f7'
INK = '#17283b'
READY = '#266660'
PENDING = '#a75b15'
ERROR = '#a33238'
VIEW_HELP = 'Sleep om te draaien · rechterknop om te verschuiven · wiel om te zoomen'
RENDER_PENDING = 'Exacte geometrie · weergave wordt opgebouwd'

FEATURES = {
    'extrude': ('Extrusie', 'height=Hoogte (mm)', None),
    'revolve': ('Rotatie', 'angle_degrees=Hoek (°)', None),
    'hole': ('Gat', 'x=X (mm)|y=Y (mm)|diameter=Diameter (mm)|depth=Diepte (leeg = door)', 'face'),
    'fillet': ('Afronding', 'radius=Radius (mm)', 'rear_top'),
    'chamfer': ('Afschuining', 'distance=Afstand (mm)', 'front_bottom'),
    'pattern': ('Gatenpatroon', 'x=Start X|y=Start Y|diameter=Diameter (mm)|count=Aantal|step_x=Stap X|step_y=Stap Y|depth=Diepte (leeg = door)', 'face'),
}
DEFAULT_VALUES = {
    'extrude': ('hoogte',), 'revolve': ('360 deg',), 'hole': ('60 mm', '28 mm', '10 mm', ''),
    'fillet': ('2 mm',), 'chamfer': ('2 mm',),
    'pattern': ('20 mm', '18 mm', '8 mm', '4', '20 mm', '0 mm', ''),
}
CONSTRAINTS = ('horizontal', 'vertical', 'coincident', 'equal', 'distance', 'distance_x',
               'distance_y', 'position_x', 'position_y', 'length', 'radius', 'fix', 'angle', 'tangent')


class Form(tk.Toplevel):
    """A small typed form shared by the sketch and feature inspectors."""

    def __init__(self, parent, title, fields, apply):
        super().__init__(parent)
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.resizable(False, False)
        previous_grab = parent.grab_current()
        if previous_grab is not None:
            self.bind('<Destroy>', lambda event: previous_grab.grab_set()
                      if event.widget is self and previous_grab.winfo_exists() else None)
        self.variables = {}
        content = ttk.Frame(self, padding=18)
        content.pack(fill='both', expand=True)
        first = None
        for row, (key, label, value, choices) in enumerate(fields):
            ttk.Label(content, text=label).grid(row=row, column=0, sticky='w', padx=(0, 14), pady=5)
            variable = tk.StringVar(self, '' if value is None else str(value))
            self.variables[key] = variable
            field = (ttk.Combobox(content, textvariable=variable, values=choices, width=31)
                     if choices else ttk.Entry(content, textvariable=variable, width=34))
            field.grid(row=row, column=1, sticky='ew', pady=5)
            first = first or field

        def accept(event=None):
            try:
                apply({key: variable.get().strip() for key, variable in self.variables.items()})
            except (ModelError, ValueError) as error:
                messagebox.showerror('Controleer de invoer', str(error), parent=self)
                return
            self.destroy()

        buttons = ttk.Frame(content)
        buttons.grid(row=len(fields), columnspan=2, sticky='e', pady=(12, 0))
        ttk.Button(buttons, text='Annuleren', command=self.destroy).pack(side='left', padx=5)
        ttk.Button(buttons, text='Toepassen', command=accept).pack(side='left')
        self.bind('<Return>', accept)
        self.bind('<Escape>', lambda event: self.destroy())
        self.grab_set()
        if first:
            first.focus_set()


def _value(value):
    if isinstance(value, tuple):
        return ' | '.join(map(str, value))
    return '' if value is None else str(value)


def _number(value):
    number = float(value.replace(',', '.'))
    if not isfinite(number):
        raise ModelError('Gebruik een eindig getal')
    return number


@dataclass(frozen=True)
class _SketchProjection:
    left: float
    bottom: float
    min_x: float
    min_y: float
    scale: float

    def screen(self, point):
        x, y = point
        return self.left + (x - self.min_x) * self.scale, self.bottom - (y - self.min_y) * self.scale

    def model(self, x, y):
        return self.min_x + (x - self.left) / self.scale, self.min_y + (self.bottom - y) / self.scale


@dataclass
class _PointDrag:
    point: str
    projection: _SketchProjection
    press: tuple[int, int]
    offset: tuple[float, float]
    session: DragSession | None = None
    initial: Solution | None = None
    last_position: tuple[int, int] | None = None


class SketchEditor(tk.Toplevel):
    def __init__(self, app, document):
        super().__init__(app.root)
        self.app = app
        self.document = document
        self.changed = False
        self.point_markers = {}
        self._projection = None
        self._drag = None
        self._drag_error = None
        self.rows = {'points': list(document.sketch.points), 'lines': list(document.sketch.lines),
                     'circles': list(document.sketch.circles), 'constraints': list(document.sketch.constraints)}
        self.title('Schets bewerken')
        self.transient(app.root)
        self.geometry('840x500')
        self.minsize(640, 380)
        content = ttk.Frame(self, padding=14)
        content.pack(fill='both', expand=True)
        content.columnconfigure(0, weight=3)
        content.columnconfigure(1, weight=2)
        content.rowconfigure(1, weight=1)
        toolbar = ttk.Frame(content)
        toolbar.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 8))
        for kind, label in (('points', 'Punt'), ('lines', 'Lijn'), ('circles', 'Cirkel'),
                            ('constraints', 'Constraint')):
            ttk.Button(toolbar, text=f'+ {label}', command=lambda name=kind: self.edit(name)).pack(side='left', padx=(0, 5))
        ttk.Button(toolbar, text='Bewerk', command=self.edit_selected).pack(side='left', padx=5)
        ttk.Button(toolbar, text='Verwijder', command=self.remove).pack(side='left')
        self.tree = ttk.Treeview(content, columns=('refs', 'value'), selectmode='browse')
        self.tree.heading('#0', text='Element of constraint')
        self.tree.heading('refs', text='Verwijzingen')
        self.tree.heading('value', text='Invoer')
        self.tree.column('#0', width=132)
        self.tree.column('refs', width=92)
        self.tree.column('value', width=125)
        self.tree.grid(row=1, column=0, sticky='nsew')
        self.tree.bind('<Double-1>', lambda event: self.edit_selected())
        self.preview = tk.Canvas(content, bg='#f7f9fc', highlightthickness=1, highlightbackground='#c6d1de')
        self.preview.grid(row=1, column=1, sticky='nsew', padx=(10, 0))
        self.preview.bind('<Configure>', lambda event: self.draw())
        self.preview.bind('<ButtonPress-1>', self.press_point)
        self.preview.bind('<B1-Motion>', self.move_point)
        self.preview.bind('<ButtonRelease-1>', self.release_point)
        self.bind('<Escape>', self.cancel_point)
        footer = ttk.Frame(content)
        footer.grid(row=2, column=0, columnspan=2, sticky='ew', pady=(12, 0))
        ttk.Label(footer, text='Profielpunten op volgorde').pack(side='left')
        self.profile = tk.StringVar(self, ', '.join(document.profile))
        ttk.Entry(footer, textvariable=self.profile, width=20).pack(side='left', padx=8)
        ttk.Button(footer, text='Schets toepassen', command=self.apply).pack(side='right')
        self.refresh()
        self.grab_set()

    def refresh(self):
        self.tree.delete(*self.tree.get_children())
        for kind, rows in self.rows.items():
            group = self.tree.insert('', 'end', text={'points': 'Punten', 'lines': 'Lijnen', 'circles': 'Cirkels',
                                                     'constraints': 'Constraints'}[kind], open=True)
            for index, item in enumerate(rows):
                if kind == 'points':
                    name, refs, value = item.id, '', (item.x, item.y)
                elif kind == 'lines':
                    name, refs, value = item.id, f'{item.start}, {item.end}', None
                elif kind == 'circles':
                    name, refs, value = item.id, item.center, item.radius
                else:
                    name = f'{item.id} · {item.kind}' if item.id else item.kind
                    refs, value = ', '.join(item.refs), item.value
                self.tree.insert(group, 'end', iid=f'{kind}:{index}', text=name, values=(refs, _value(value)))
        self.draw()

    def selection(self):
        selected = self.tree.selection()
        if selected and ':' in selected[0]:
            kind, index = selected[0].split(':')
            return kind, int(index)
        return None

    def edit_selected(self):
        selection = self.selection()
        if selection:
            self.edit(*selection)

    def remove(self):
        selection = self.selection()
        if selection:
            kind, index = selection
            del self.rows[kind][index]
            self.changed = True
            self.refresh()

    def edit(self, kind, index=None):
        current = self.rows[kind][index] if index is not None else None
        defaults = (('id', 'Naam', getattr(current, 'id', ''), ()),)
        points = tuple(point.id for point in self.rows['points'])
        if kind == 'points':
            fields = (*defaults, ('x', 'Startpositie X (mm)', getattr(current, 'x', 0), ()),
                      ('y', 'Startpositie Y (mm)', getattr(current, 'y', 0), ()))
            make = lambda values: Point(values['id'], _number(values['x']), _number(values['y']))
        elif kind == 'lines':
            fields = (*defaults, ('start', 'Beginpunt', getattr(current, 'start', ''), points),
                      ('end', 'Eindpunt', getattr(current, 'end', ''), points))
            make = lambda values: Line(**values)
        elif kind == 'circles':
            fields = (*defaults, ('center', 'Middelpunt', getattr(current, 'center', ''), points),
                      ('radius', 'Startradius (mm)', getattr(current, 'radius', 1), ()))
            make = lambda values: Circle(values['id'], values['center'], _number(values['radius']))
        else:
            fields = (('id', 'Naam (optioneel)', getattr(current, 'id', None) or '', ()),
                      ('kind', 'Constraint', getattr(current, 'kind', 'horizontal'), CONSTRAINTS),
                      ('refs', 'Namen gescheiden met komma', ', '.join(current.refs) if current else '', ()),
                      ('value', 'Maat of x | y bij fix', _value(getattr(current, 'value', None)), ()))

            def make(values):
                refs = tuple(value.strip() for value in values['refs'].split(',') if value.strip())
                raw = values['value'] or None
                if raw and '|' in raw:
                    raw = tuple(item.strip() for item in raw.split('|'))
                return Constraint(values['kind'], refs, raw, values['id'].strip() or None)

        def apply(values):
            item = make(values)
            if index is None:
                self.rows[kind].append(item)
            else:
                self.rows[kind][index] = item
            self.changed = True
            self.refresh()

        Form(self, 'Schetselement', fields, apply)

    def draw(self):
        canvas = self.preview
        canvas.delete('all')
        self.point_markers.clear()
        points = {point.id: (point.x, point.y) for point in self.rows['points']}
        radii = {circle.id: circle.radius for circle in self.rows['circles']}
        solved = not self.changed and self.app.history.current == self.document and self.app.result is not None
        drag = self._drag
        dragging = drag is not None and drag.session is not None
        if dragging:
            points, radii = drag.session.accepted.points, drag.session.accepted.radii
        elif solved:
            points = self.app.result.sketch['points']
            radii = self.app.result.sketch['radii']
        if not points:
            self._projection = None
            return
        if drag is None:
            x, y = zip(*points.values())
            scale = max(0.01, min((canvas.winfo_width() - 44) / max(max(x) - min(x), 1),
                                 (canvas.winfo_height() - 52) / max(max(y) - min(y), 1)))
            self._projection = _SketchProjection(22, canvas.winfo_height() - 26, min(x), min(y), scale)
        else:
            self._projection = drag.projection
        position = self._projection.screen
        text = 'Opgeloste schets · XY' if solved or dragging else 'Schetsinvoer · XY'
        canvas.create_text(12, 12, text=self._drag_error or text, anchor='nw',
                           fill=ERROR if self._drag_error else INK)
        for line in self.rows['lines']:
            if line.start in points and line.end in points:
                canvas.create_line(*position(points[line.start]), *position(points[line.end]), fill='#277b8c', width=2)
        for circle in self.rows['circles']:
            if circle.center in points:
                cx, cy = position(points[circle.center])
                radius = radii[circle.id] * self._projection.scale
                canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius, outline='#277b8c')
        for name, point in points.items():
            px, py = position(point)
            self.point_markers[name] = px, py
            canvas.create_oval(px - 3, py - 3, px + 3, py + 3, fill=INK, outline='')
            canvas.create_text(px + 6, py - 5, text=name, anchor='sw', fill=INK)

    def press_point(self, event):
        self._drag_error = None
        for index, point in enumerate(self.rows['points']):
            marker = self.point_markers.get(point.id)
            if marker is not None and abs(marker[0] - event.x) + abs(marker[1] - event.y) < 12:
                row = f'points:{index}'
                self.tree.selection_set(row)
                self.tree.see(row)
                self.preview.focus_set()
                self._drag = _PointDrag(point.id, self._projection, (event.x, event.y),
                                        (event.x - marker[0], event.y - marker[1]))
                return

    def move_point(self, event):
        drag = self._drag
        position = event.x, event.y
        if drag is None or position == drag.last_position:
            return
        if drag.session is None and hypot(event.x - drag.press[0], event.y - drag.press[1]) < 3:
            return
        try:
            if drag.session is None:
                sketch = replace(self.document.sketch, **{key: tuple(value) for key, value in self.rows.items()})
                parameters = Parameters(self.app.history.draft.parameters)
                drag.session = DragSession(_resolve_sketch(sketch, parameters), drag.point)
                drag.initial = drag.session.accepted
            drag.session.move(drag.projection.model(event.x - drag.offset[0], event.y - drag.offset[1]))
            drag.last_position = position
        except ValueError as error:
            if drag.session is not None:
                drag.session.cancel()
            self._drag = None
            self._drag_error = str(error)
        self.draw()

    def release_point(self, event):
        if self._drag is None:
            return
        self.move_point(event)
        drag, self._drag = self._drag, None
        if drag is None:
            return
        if drag.session is None:
            self.draw()
            return
        finished = drag.session.finish()
        accepted = drag.session.accepted
        if accepted.points == drag.initial.points and accepted.radii == drag.initial.radii:
            self.draw()
            return
        # A resolved gesture only updates geometric seeds. Keep expressions and
        # other input rows exactly as the user entered them.
        self.rows['points'] = list(finished.points)
        self.rows['circles'] = list(finished.circles)
        self.changed = True
        self.refresh()
        index = next(index for index, point in enumerate(self.rows['points']) if point.id == drag.point)
        row = f'points:{index}'
        self.tree.selection_set(row)
        self.tree.see(row)

    def cancel_point(self, event=None):
        drag, self._drag = self._drag, None
        if drag is None:
            return
        if drag.session is not None:
            drag.session.cancel()
        self.draw()
        return 'break'

    def apply(self):
        self.cancel_point()
        sketch = replace(self.document.sketch, **{key: tuple(value) for key, value in self.rows.items()})
        profile = tuple(name.strip() for name in self.profile.get().split(',') if name.strip())
        # Preserve unrelated edits made while the sketch dialog was open.
        draft = self.app.history.draft
        updated = replace(draft, sketch=sketch, profile=profile)
        if updated != draft:
            self.app.submit(updated, 'Schets berekenen')
        self.destroy()


class OpusApp:
    def __init__(self, root, filename=None):
        self.root = root
        self.history = History()
        self.worker = Worker()
        self.saved = None
        self.filename = None
        self.opening = None
        self.result = None
        self.display_revision = None
        self._queued_display = None
        self._fit_revision = None
        self._display_failed = False
        self._closing = False
        self.selected_anchor = None
        root.title('Opus')
        root.configure(bg=BACKGROUND)
        root.geometry('1180x750')
        root.minsize(820, 530)
        ttk.Style(root).theme_use('clam')
        self._layout()
        self._menus()
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(15, self._poll)
        if filename:
            self.open_file(filename)
        else:
            self.submit(new_document(), 'Onderdeel openen', action='open')

    def _layout(self):
        header = tk.Frame(self.root, bg='#142a3c', padx=20, pady=12)
        header.pack(fill='x')
        tk.Label(header, text='Opus', font=('Segoe UI', 22, 'bold'), fg='white', bg='#142a3c').pack(side='left')
        self.title_text = tk.StringVar(self.root, 'Onderdeel')
        tk.Label(header, textvariable=self.title_text, font=('Segoe UI', 11), fg='#dee8f1',
                 bg='#142a3c', padx=19).pack(side='left')
        self.feedback = tk.Label(header, text='Starten', fg='white', bg=READY, padx=12, pady=6,
                                 font=('Segoe UI', 10), anchor='w', wraplength=430)
        self.feedback.pack(side='right')

        toolbar = ttk.Frame(self.root, padding=(12, 8))
        toolbar.pack(fill='x')
        ttk.Button(toolbar, text='Schets', command=self.edit_sketch).pack(side='left', padx=(0, 6))
        ttk.Button(toolbar, text='+ Parameter', command=self.edit_parameter).pack(side='left', padx=(0, 14))
        for kind in ('hole', 'fillet', 'chamfer', 'pattern'):
            ttk.Button(toolbar, text=f'+ {FEATURES[kind][0]}', command=lambda name=kind: self.edit_feature(kind=name)).pack(side='left', padx=(0, 6))
        ttk.Button(toolbar, text='Pas in beeld', command=lambda: self.view.fit()).pack(side='right')
        ttk.Button(toolbar, text='Annuleer berekening', command=self.cancel).pack(side='right', padx=8)

        content = ttk.Panedwindow(self.root, orient='horizontal')
        content.pack(fill='both', expand=True, padx=12, pady=(0, 12))
        sidebar = ttk.Frame(content, padding=(7, 8), width=285)
        content.add(sidebar, weight=0)
        ttk.Label(sidebar, text='Onderdeel', font=('Segoe UI', 12, 'bold')).pack(anchor='w', pady=(0, 8))
        self.tree = ttk.Treeview(sidebar, columns=('value',), selectmode='browse')
        self.tree.heading('#0', text='Definitie')
        self.tree.heading('value', text='Invoer')
        self.tree.column('#0', width=145, stretch=True)
        self.tree.column('value', width=104, stretch=True)
        self.tree.pack(fill='both', expand=True)
        self.tree.bind('<Double-1>', lambda event: self.edit_selected())
        editbar = ttk.Frame(sidebar)
        editbar.pack(fill='x', pady=(7, 6))
        ttk.Button(editbar, text='Bewerk', command=self.edit_selected).pack(side='left')
        ttk.Button(editbar, text='Onderdruk / herstel', command=self.toggle_feature).pack(side='left', padx=4)
        ttk.Button(editbar, text='Wis', command=self.delete_feature, width=5).pack(side='left')

        editor = ttk.LabelFrame(sidebar, text='Parameter', padding=(7, 4))
        editor.pack(fill='x', pady=(3, 8))
        editor.columnconfigure(1, weight=1)
        self.parameter_name = tk.StringVar(self.root)
        self.parameter_value = tk.StringVar(self.root)
        ttk.Label(editor, text='Naam').grid(row=0, column=0, sticky='w', padx=(0, 6), pady=2)
        self.parameter_name_entry = ttk.Entry(editor, textvariable=self.parameter_name, width=14)
        self.parameter_name_entry.grid(row=0, column=1, columnspan=2, sticky='ew', pady=2)
        ttk.Label(editor, text='Waarde').grid(row=1, column=0, sticky='w', padx=(0, 6), pady=2)
        self.parameter_entry = ttk.Entry(editor, textvariable=self.parameter_value, width=14)
        self.parameter_entry.grid(row=1, column=1, sticky='ew', pady=2)
        self.parameter_entry.bind('<Return>', lambda event: self._apply_parameter())
        self.parameter_apply = ttk.Button(editor, text='Toepassen', command=self._apply_parameter)
        self.parameter_apply.grid(row=1, column=2, sticky='e', padx=(5, 0))

        self.stats = tk.StringVar(self.root, 'Wacht op exacte geometrie')
        ttk.Label(sidebar, textvariable=self.stats, justify='left', wraplength=235).pack(anchor='w', pady=(4, 0))
        viewport = ttk.Frame(content)
        content.add(viewport, weight=1)
        self.view = CadView(viewport, on_select=self.select_surface)
        self.view.pack(fill='both', expand=True)
        self.selection_text = tk.StringVar(self.root, VIEW_HELP)
        ttk.Label(viewport, textvariable=self.selection_text, padding=(9, 7)).pack(fill='x')

    def _menus(self):
        menu = tk.Menu(self.root)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label='Nieuw', command=self.new_file, accelerator='Ctrl+N')
        file_menu.add_command(label='Nieuw rotatieonderdeel', command=lambda: self.new_file('revolve'))
        file_menu.add_command(label='Openen…', command=self.open_file, accelerator='Ctrl+O')
        file_menu.add_command(label='Opslaan', command=self.save_file, accelerator='Ctrl+S')
        file_menu.add_command(label='Opslaan als…', command=lambda: self.save_file(ask=True))
        menu.add_cascade(label='Bestand', menu=file_menu)
        edit = tk.Menu(menu, tearoff=False)
        edit.add_command(label='Ongedaan maken', command=lambda: self.move('undo'), accelerator='Ctrl+Z')
        edit.add_command(label='Opnieuw', command=lambda: self.move('redo'), accelerator='Ctrl+Y')
        edit.add_separator()
        edit.add_command(label='Basis als extrusie', command=lambda: self.set_base('extrude'))
        edit.add_command(label='Basis als rotatie', command=lambda: self.set_base('revolve'))
        menu.add_cascade(label='Bewerken', menu=edit)
        settings = tk.Menu(menu, tearoff=False)
        settings.add_command(label='Rekengeheugen…', command=self.edit_compute_memory)
        menu.add_cascade(label='Instellingen', menu=settings)
        self.root.configure(menu=menu)
        for sequence, call in (('<Control-n>', self.new_file), ('<Control-o>', self.open_file),
                               ('<Control-s>', self.save_file), ('<Control-z>', lambda: self.move('undo')),
                               ('<Control-y>', lambda: self.move('redo')), ('<Escape>', self.cancel)):
            self.root.bind(sequence, lambda event, callback=call: callback())

    def status(self, text, color=READY):
        self.feedback.configure(text=text, bg=color)

    def edit_compute_memory(self):
        if self.history.pending is not None:
            self.status('Wacht tot de berekening klaar is', PENDING)
            return
        previous = profile_budget()
        dialog = tk.Toplevel(self.root)
        dialog.title('Rekengeheugen')
        dialog.transient(self.root)
        dialog.grab_set()
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill='both', expand=True)
        capacity = tk.IntVar(dialog, previous[1])
        profile = tk.StringVar(dialog, previous[0])
        preview = tk.StringVar(dialog)
        budget_label = tk.StringVar(dialog)

        def refresh():
            budget_label.set(f'Maximale extra commit · {capacity.get()} MiB')
            lines = []
            for name in PROFILES:
                row = profile_budget_preview(name, capacity.get())
                low, high = row['gain_percent_range']
                qualification = f' · {row["active_profile"]} actief' if row['active_profile'] != name else ''
                lines.append(f'{name.capitalize()} · {row["extra_commit_mib"]} MiB · {low:+.1f} tot {high:+.1f}%{qualification}')
            preview.set('\n'.join(lines))

        def save_profile():
            desired = profile.get(), capacity.get()
            if desired != previous:
                set_profile_budget(*desired)
                self.worker.close()
                self.worker = Worker()
                self.status('Rekengeheugen bijgewerkt')
            dialog.destroy()

        ttk.Label(panel, text='Geheugenprofiel').pack(anchor='w')
        ttk.Combobox(panel, textvariable=profile, values=PROFILES, state='readonly').pack(fill='x', pady=(3, 10))
        ttk.Label(panel, textvariable=budget_label).pack(anchor='w')
        ttk.Scale(panel, from_=0, to=min(1024**2, max(256, 2 * previous[1])), variable=capacity,
                  command=lambda value: (capacity.set(round(float(value))), refresh())).pack(fill='x')
        ttk.Label(panel, textvariable=preview, justify='left').pack(anchor='w', pady=8)
        actions = ttk.Frame(panel)
        actions.pack(fill='x')
        ttk.Button(actions, text='Annuleren', command=dialog.destroy).pack(side='right')
        ttk.Button(actions, text='Toepassen', command=save_profile).pack(side='right', padx=4)
        refresh()

    def submit(self, document, label='Onderdeel berekenen', *, action='edit'):
        pending = self.history.pending
        if action == 'edit' and pending is not None and pending.action == 'open':
            self.status('Wacht op het openen van het onderdeel', PENDING)
            return None
        request = self.history.request(document, action)
        if request is not None:
            self._send(request, label)
        return request

    def _send(self, request, label):
        self.status(label, PENDING)
        self.worker.submit(request)

    def cancel(self):
        if self.history.pending is not None:
            self.worker.cancel(self.history.cancel())
            self.status('Berekening geannuleerd')

    def _poll(self):
        if self._closing:
            return
        resource_failure = None
        for result in self.worker.results():
            if isinstance(result, DisplayResult):
                current = self.result is not None and self.result.revision == result.revision
                pending = self.history.pending is not None and self.history.pending.revision == result.revision
                if current or pending:
                    self._queued_display = result
                continue
            if result.error:
                if self.history.rejects(result.revision):
                    if result.resource_error:
                        resource_failure = result.error
                    self.status(result.error, ERROR)
                    self.refresh()
                continue
            if self.history.accept(result.revision):
                first = self.result is None
                if self.opening is not None and self.opening[0] == result.revision:
                    self.filename = self.opening[1]
                    self.saved = self.history.current if self.filename is not None else None
                    self.opening = None
                    first = True
                self.result = result
                self.worker.render(result.revision)
                if first:
                    self._fit_revision = result.revision
                self.selected_anchor = None
                self.selection_text.set('Weergave van een eerdere revisie' if self.display_revision is not None
                                        else 'Weergave wordt opgebouwd')
                self.status(RENDER_PENDING)
                self.refresh()
        self._present_display()
        if not self.worker.healthy:
            self.worker.close()
            self.worker = Worker()
            self.history.cancel()
            self.status(resource_failure or 'Rekenproces herstart · vorige versie behouden', ERROR)
            self._display_failed = False
        elif not self.worker.display_process.is_alive() and not self._display_failed:
            self._display_failed = True
            self.selection_text.set('Weergaveproces gestopt · exacte versie beschikbaar')
        self.root.after(15, self._poll)

    def _present_display(self):
        display = self._queued_display
        if self.history.pending is not None or self.result is None or display is None:
            return
        self._queued_display = None
        if display.revision != self.result.revision:
            return
        if display.error:
            self.selection_text.set(f'Weergave: {display.error}')
            if self.feedback.cget('text') == RENDER_PENDING:
                self.status('Exacte geometrie · weergave mislukt', ERROR)
            return
        self.result = replace(self.result, mesh=display.mesh)
        self.display_revision = display.revision
        fit_needed = self._fit_revision is not None and display.revision >= self._fit_revision
        self.view.set_mesh(display.mesh, fit=fit_needed)
        if fit_needed:
            self._fit_revision = None
        self.selection_text.set(VIEW_HELP)
        if self.feedback.cget('text') == RENDER_PENDING:
            self.status('Actuele geometrie')

    def refresh(self):
        document = self.history.current
        if document is None:
            return
        dirty = document != self.saved
        self.title_text.set((self.filename.stem if self.filename is not None else document.title) + (' •' if dirty else ''))
        previous = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        parameters = self.tree.insert('', 'end', text='Parameters', open=True)
        for index, (name, value) in enumerate(document.parameters):
            self.tree.insert(parameters, 'end', iid=f'parameter:{index}', text=name, values=(value,))
        features = self.tree.insert('', 'end', text='Features', open=True)
        self.tree.insert(features, 'end', iid='sketch:0', text='Schets XY')
        for index, feature in enumerate(document.features):
            value = 'Onderdrukt' if feature.suppressed else FEATURES[feature.kind][0]
            self.tree.insert(features, 'end', iid=f'feature:{index}', text=feature.id, values=(value,))
        if self.result is not None:
            measure, sketch = self.result.measure, self.result.sketch
            self.stats.set(f"Volume {measure['volume']:,.1f} mm³\n{measure['faces']} vlakken · {measure['edges']} randen"
                           f"\nSchets: {sketch['dof']} vrijheidsgraden · residu {sketch['residual']:.2g}")
            diagnostics = sketch.get('diagnostics', ())
            if diagnostics:
                group = self.tree.insert('', 'end', text='Schetsdiagnostiek', open=True)
                names = {'redundant': 'Overbodige vergelijking', 'rank_dependency': 'Lokale rangafhankelijkheid'}
                for item in diagnostics:
                    labels = ', '.join(item['constraint_ids'])
                    self.tree.insert(group, 'end', text=labels, values=(names[item['code']],))
            refs = self.tree.insert('', 'end', text='Verwijzingen', open=False)
            for label, candidates in measure['references'].items():
                self.tree.insert(refs, 'end', iid=f'ref:{label}', text=label,
                                 values=('Geldig' if len(candidates) == 1 else f'{len(candidates)} kandidaten',))
        if previous and self.tree.exists(previous[0]):
            self.tree.selection_set(previous[0])

    def select_surface(self, label):
        if self.result is None or self.display_revision != self.result.revision:
            self.view.set_highlight(None)
            self.selection_text.set('Vlakselectie wacht op de weergave van de actuele revisie')
            return
        self.selected_anchor = label
        self.selection_text.set(f'Geselecteerd vlak · {label}' if label else VIEW_HELP)
        if label and self.tree.exists(f'ref:{label}'):
            self.tree.selection_set(f'ref:{label}')
            self.tree.see(f'ref:{label}')

    def _selection(self, kind=None):
        items = self.tree.selection()
        if not items or ':' not in items[0]:
            return None
        group, value = items[0].split(':', 1)
        if kind and group != kind:
            return None
        return group, value

    def edit_selected(self):
        item = self._selection()
        if not item:
            return
        kind, value = item
        if kind == 'parameter':
            self.edit_parameter(int(value))
        elif kind == 'sketch':
            self.edit_sketch()
        elif kind == 'feature':
            self.edit_feature(int(value))
        elif kind == 'ref' and self.result is not None and self.display_revision == self.result.revision:
            self.view.set_highlight(value)

    def change_parameter(self, name, value):
        document = self.history.draft
        if document is None:
            return None
        return self.submit(update_parameter(document, name, value), f'Maat {name} berekenen')

    def edit_parameter(self, index=None):
        document = self.history.draft
        if document is None:
            return
        name = self.history.current.parameters[index][0] if index is not None else ''
        value = dict(document.parameters).get(name, '')
        self.parameter_name.set(name)
        self.parameter_value.set(value)
        self.parameter_name_entry.configure(state='normal' if index is None else 'readonly')
        field = self.parameter_name_entry if index is None else self.parameter_entry
        field.focus_set()
        field.selection_range(0, 'end')

    def _apply_parameter(self):
        name = self.parameter_name.get().strip()
        value = self.parameter_value.get().strip()
        if not name or not value:
            self.status('Vul een parameternaam en een maat of expressie in', ERROR)
            return
        self.change_parameter(name, value)

    def edit_sketch(self):
        if self.history.draft is not None:
            SketchEditor(self, self.history.draft)

    def edit_feature(self, index=None, kind=None):
        document = self.history.draft
        if document is None:
            return
        current = self.history.current.features[index] if index is not None else None
        kind = current.kind if current else kind
        title, settings, default_anchor = FEATURES[kind]
        existing = dict(current.values) if current else {}
        fields = [('id', 'Naam', current.id if current else self._feature_name(document, title), ())]
        keys = []
        for setting, default in zip(settings.split('|'), DEFAULT_VALUES[kind], strict=True):
            key, label = setting.split('=', 1)
            keys.append(key)
            fields.append((key, label, existing.get(key, default), ()))
        if default_anchor:
            references = self.result.measure['references'] if self.result is not None else {}
            candidates = tuple(name for name, shapes in references.items() if len(shapes) == 1
                               and shapes[0]['type'] == ('face' if kind in ('hole', 'pattern') else 'edge'))
            preferred = next((name for name in (self.selected_anchor, default_anchor, *candidates)
                              if name in candidates), default_anchor)
            shown_anchor = (reference_key(current.anchor) or default_anchor) if current else preferred
            if shown_anchor not in candidates:
                candidates = (*candidates, shown_anchor)
            fields.append(('anchor', 'Vlak of rand', shown_anchor, candidates))

        def apply(values):
            active = self.history.draft
            anchor = values.get('anchor')
            if current is not None and anchor == reference_key(current.anchor):
                anchor = current.anchor
            elif self.result is not None and self.result.reference_bindings:
                anchor = self.result.reference_bindings.get(anchor, anchor)
            feature = Feature(values['id'], kind, tuple((key, values[key] or None) for key in keys),
                              anchor, current.suppressed if current else False)
            output = list(active.features)
            if current:
                target = next((i for i, item in enumerate(output) if item.id == current.id), None)
                if target is None:
                    raise ModelError('Deze feature bestaat niet meer')
                output[target] = feature
            else:
                output.append(feature)
            self.submit(replace(active, features=tuple(output)), f'{title} berekenen')

        Form(self.root, title, fields, apply)

    @staticmethod
    def _feature_name(document, title):
        used = {item.id for item in document.features}
        index = 1
        while f'{title} {index}' in used:
            index += 1
        return f'{title} {index}'

    def _modify_feature(self, operation):
        selected = self._selection('feature')
        if not selected or int(selected[1]) == 0:
            return
        name = self.history.current.features[int(selected[1])].id
        document = self.history.draft
        features = tuple(revised for item in document.features
                         if (revised := operation(item) if item.id == name else item) is not None)
        self.submit(replace(document, features=features), 'Featurewijziging berekenen')

    def toggle_feature(self):
        self._modify_feature(lambda item: replace(item, suppressed=not item.suppressed))

    def delete_feature(self):
        self._modify_feature(lambda item: None)

    def set_base(self, kind):
        document = self.history.draft
        if document is not None:
            label = FEATURES[kind][0]
            key = 'height' if kind == 'extrude' else 'angle_degrees'
            base = Feature(f'{label} 1', kind, ((key, DEFAULT_VALUES[kind][0]),))
            self.submit(replace(document, features=(base, *document.features[1:])), f'{label} berekenen')

    def move(self, action):
        request = self.history.request(action=action)
        if request is not None:
            self._send(request, 'Vorige versie berekenen' if action == 'undo' else 'Volgende versie berekenen')

    def _confirm_switch(self):
        document = self.history.current
        return document is None or document == self.saved or messagebox.askyesno(
            'Onderdeel sluiten', 'De huidige versie bevat niet-opgeslagen wijzigingen. Doorgaan?', parent=self.root)

    def new_file(self, kind='extrude'):
        if self._confirm_switch():
            document = new_document()
            if kind == 'revolve':
                document = replace(document, title='Nieuw rotatieonderdeel',
                                   features=(Feature('Rotatie 1', 'revolve', (('angle_degrees', '360 deg'),)),))
            request = self.submit(document, 'Nieuw onderdeel', action='open')
            self.opening = request.revision, None

    def open_file(self, filename=None):
        if filename is None:
            if not self._confirm_switch():
                return
            filename = filedialog.askopenfilename(parent=self.root, filetypes=[('Opus-onderdeel', '*.opus')])
        if not filename:
            return
        try:
            document = load(filename)
        except ModelError as error:
            self.status(str(error), ERROR)
            return
        request = self.submit(document, 'Onderdeel openen', action='open')
        self.opening = request.revision, Path(filename).resolve()

    def save_file(self, filename=None, *, ask=False):
        document = self.history.current
        if document is None:
            return None
        target = filename or self.filename
        if ask or target is None:
            target = filedialog.asksaveasfilename(parent=self.root, defaultextension='.opus',
                                                  filetypes=[('Opus-onderdeel', '*.opus')])
        if not target:
            return None
        try:
            self.filename = save(document, target)
        except ModelError as error:
            self.status(str(error), ERROR)
            return None
        self.saved = document
        self.refresh()
        if self.history.pending is None:
            self.status('Opgeslagen')
        return self.filename

    def close(self):
        if self._confirm_switch():
            self.shutdown()

    def shutdown(self):
        if not self._closing:
            self._closing = True
            self.worker.close()
            self.root.destroy()
