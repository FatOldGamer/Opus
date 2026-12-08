"""Desktop workspace for inspected and edited assemblies."""

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from phase1.app import Form, READY, PENDING, ERROR

from .joints import Pose
from .model import AssemblyError, Design, Edit
from .service import Worker
from .storage import Reader, create
from .view import AssemblyView, VisualDefinition, VisualInstance


@dataclass
class Scene:
    title: str
    revision: int
    definitions: dict
    occurrences: dict
    grounded: dict


def read_scene(path):
    reader = Reader(Path(path).resolve())
    try:
        title, revision, definitions, occurrences, grounded, _ = reader.manifest()
        return Scene(title, revision, definitions, occurrences, grounded)
    finally:
        reader.close()


def visual_definition(item, mesh=None):
    return VisualDefinition(item.id, item.bounds, mesh, item.kind)


def visual_instance(item):
    return VisualInstance(item.id, item.definition_id, item.pose.translation, item.pose.rotation)


MUTATIONS = {'edit', 'import_part', 'place', 'replace_part', 'save'}
DETAIL_BUDGET_BYTES = 64 * 1024**2


class AssemblyApp:
    def __init__(self, root, filename=None):
        self.root = root
        self.scene = self.path = self.worker = self.selected = None
        self.saved_revision = None
        self.pending = None
        self.mutation = None
        self._meshes = OrderedDict()
        self._mesh_bytes = 0
        self._job_results = OrderedDict()
        self._closing = False
        root.title('Opus · Samenstellingen')
        root.geometry('1240x760')
        root.minsize(970, 565)
        ttk.Style(root).theme_use('clam')
        self._layout()
        self._menu()
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(16, self._poll)
        if filename is not None:
            root.update_idletasks()
            self.open_file(filename)

    def _layout(self):
        panel = tk.Frame(self.root, bg='#142a3c', padx=18, pady=10)
        panel.pack(fill='x')
        tk.Label(panel, text='Opus', font=('Segoe UI', 20, 'bold'), bg='#142a3c', fg='white').pack(side='left')
        self.title = tk.StringVar(self.root, 'Samenstellingen')
        tk.Label(panel, textvariable=self.title, font=('Segoe UI', 11),
                 bg='#142a3c', fg='#e4edf6', padx=18).pack(side='left')
        self.feedback = tk.Label(panel, text='Open een samenstelling', bg=READY, fg='white', padx=12, pady=6)
        self.feedback.pack(side='right')

        toolbar = ttk.Frame(self.root, padding=(10, 7))
        toolbar.pack(fill='x')
        for label, callback in (
            ('+ Opus-onderdeel', self.import_part), ('+ Exemplaar delen', self.place_existing),
            ('Vervang definitie', self.replace_part), ('Exact meten', lambda: self.selected_request('measure')),
            ('Detailmesh', lambda: self.selected_request('mesh')), ('Botsingen', self.collision),
            ('Alles exact laden', lambda: self.request('load_all')),
        ):
            ttk.Button(toolbar, text=label, command=callback).pack(side='left', padx=(0, 5))
        ttk.Button(toolbar, text='Annuleren', command=self.cancel).pack(side='right', padx=4)
        ttk.Button(toolbar, text='Pas in beeld', command=lambda: self.view.fit()).pack(side='right')

        content = ttk.Panedwindow(self.root, orient='horizontal')
        content.pack(fill='both', expand=True, padx=10, pady=(0, 10))
        sidebar = ttk.Frame(content, padding=(6, 8), width=318)
        content.add(sidebar, weight=0)
        ttk.Label(sidebar, text='Occurrences', font=('Segoe UI', 12, 'bold')).pack(anchor='w')
        self.search = tk.StringVar(self.root)
        entry = ttk.Entry(sidebar, textvariable=self.search)
        entry.pack(fill='x', pady=(7, 5))
        entry.bind('<KeyRelease>', lambda event: self.refresh_list())
        self.count = tk.StringVar(self.root)
        ttk.Label(sidebar, textvariable=self.count).pack(anchor='w', pady=(0, 6))
        self.occ_list = tk.Listbox(sidebar, height=13, exportselection=False, activestyle='dotbox')
        self.occ_list.pack(fill='both', expand=True)
        self.occ_list.bind('<<ListboxSelect>>', self._choose_list)

        inspector = ttk.LabelFrame(sidebar, text='Selectie', padding=8)
        inspector.pack(fill='x', pady=(7, 0))
        self.selection = tk.StringVar(self.root, 'Selecteer een occurrence')
        ttk.Label(inspector, textvariable=self.selection, wraplength=285).pack(anchor='w')
        joint = ttk.Frame(inspector)
        joint.pack(fill='x', pady=6)
        self.joint_value = tk.StringVar(self.root)
        ttk.Button(joint, text='Joint', command=lambda: self.selected_request('joint')).pack(side='left')
        ttk.Entry(joint, textvariable=self.joint_value, width=9).pack(side='left', padx=6)
        ttk.Button(joint, text='Toepassen', command=self.edit_joint).pack(side='left')
        self.detail = tk.StringVar(self.root, 'Weergave opent vanuit de voorbereide omhullingen.')
        ttk.Label(inspector, textvariable=self.detail, wraplength=285, justify='left').pack(anchor='w')

        graphic = ttk.Frame(content)
        content.add(graphic, weight=1)
        self.view = AssemblyView(graphic, on_select=self.select_occurrence)
        self.view.pack(fill='both', expand=True)
        ttk.Label(graphic, text='Sleep om te draaien · rechterknop om te verschuiven · wiel om te zoomen',
                  padding=(7, 6)).pack(fill='x')

    def _menu(self):
        menu = tk.Menu(self.root)
        file = tk.Menu(menu, tearoff=False)
        file.add_command(label='Nieuwe samenstelling…', command=self.new_file)
        file.add_command(label='Openen…', command=self.open_file, accelerator='Ctrl+O')
        file.add_command(label='Opslaan', command=lambda: self.request('save'), accelerator='Ctrl+S')
        file.add_separator()
        file.add_command(label='Sluiten', command=self.close)
        menu.add_cascade(label='Bestand', menu=file)
        self.root.configure(menu=menu)
        self.root.bind('<Control-o>', lambda event: self.open_file())
        self.root.bind('<Control-s>', lambda event: self.request('save'))
        self.root.bind('<Escape>', lambda event: self.cancel())

    def status(self, label, color=READY):
        self.feedback.configure(text=label, bg=color)

    def _confirm_close(self):
        if self.mutation is not None:
            self.status('Wacht op de lopende modelwijziging', PENDING)
            return False
        return self.scene is None or self.scene.revision == self.saved_revision or messagebox.askyesno(
            'Samenstelling sluiten', 'De samenstelling bevat niet-opgeslagen wijzigingen. Doorgaan?', parent=self.root)

    def open_file(self, filename=None, *, start_worker=True):
        if filename is None:
            if not self._confirm_close():
                return None
            filename = filedialog.askopenfilename(parent=self.root, filetypes=[('Opus samenstelling', '*.opusasm')])
        if not filename:
            return None
        path = Path(filename).resolve()
        try:
            scene = read_scene(path)
        except AssemblyError as error:
            self.status('Openen mislukt', ERROR)
            self.detail.set(str(error))
            return None
        self.close_project(clear_view=False)
        self.scene, self.path, self.saved_revision = scene, path, scene.revision
        self.title.set(scene.title)
        self.detail.set('Voorbereide weergave · exacte onderdelen worden op verzoek geladen')
        self.selection.set('Selecteer een occurrence')
        self.refresh_list()
        self.view.set_scene((visual_definition(item) for item in scene.definitions.values()),
                            (visual_instance(item) for item in scene.occurrences.values()))
        if start_worker:
            self.worker = Worker(path)
        self.view.present()
        self.status('Samenstelling selecteerbaar')
        return scene

    def new_file(self):
        if not self._confirm_close():
            return
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension='.opusasm',
                                            filetypes=[('Opus samenstelling', '*.opusasm')])
        if path:
            try:
                create(path, Design(Path(path).stem, (), (), {'root': Pose()}, ()))
            except AssemblyError as error:
                self.status('Maken mislukt', ERROR)
                self.detail.set(str(error))
                return
            self.open_file(path)

    def close_project(self, *, clear_view=True):
        if self.worker is not None:
            self.worker.close()
        self.scene = self.path = self.worker = self.selected = None
        self.saved_revision = self.pending = self.mutation = None
        self._job_results.clear()
        self._meshes.clear()
        self._mesh_bytes = 0
        if clear_view:
            self.view.set_scene((), ())
            self.refresh_list()

    def refresh_list(self):
        self.occ_list.delete(0, 'end')
        if self.scene is None:
            self.count.set('')
            return
        filter_value = self.search.get().strip().lower()
        choices = []
        for name in self.scene.occurrences:
            if not filter_value or filter_value in name.lower():
                choices.append(name)
                if len(choices) == 100:
                    break
        if choices:
            self.occ_list.insert('end', *choices)
        if self.selected in choices:
            self.occ_list.selection_set(choices.index(self.selected))
        self.count.set(f'{len(self.scene.occurrences):,} occurrences · {len(self.scene.definitions):,} definities'.replace(',', '.'))

    def _choose_list(self, _event):
        if self.occ_list.curselection():
            self.select_occurrence(self.occ_list.get(self.occ_list.curselection()[0]))

    def select_occurrence(self, occurrence_id):
        self.selected = occurrence_id if self.scene is not None and occurrence_id in self.scene.occurrences else None
        self.view.set_highlight(self.selected)
        if self.selected is None:
            self.selection.set('Selecteer een occurrence')
        else:
            item = self.scene.occurrences[self.selected]
            x, y, z = item.pose.translation
            self.selection.set(f'{item.id}\n{item.definition_id}\nPositie {x:g}, {y:g}, {z:g} mm')

    def request(self, command, *args):
        if self.worker is None:
            return None
        if self.mutation is not None:
            self.status('Wacht op de lopende modelwijziging', PENDING)
            return None
        token = self.worker.request(command, *args)
        self.pending = token
        if command in MUTATIONS:
            self.mutation = token
        self.status('Exacte bewerking wordt uitgevoerd', PENDING)
        return token

    def result_for(self, token):
        return self._job_results.get(token)

    def cancel(self):
        if self.worker is not None and self.pending is not None:
            self.worker.cancel()
            if self.mutation is None:
                self.pending = None
            self.status('Annulering aangevraagd', PENDING if self.mutation is not None else READY)

    def selected_request(self, command):
        if self.selected is not None:
            return self.request(command, self.selected)
        self.detail.set('Selecteer eerst een occurrence')
        return None

    def edit_joint(self):
        if self.selected is not None:
            try:
                value = float(self.joint_value.get().replace(',', '.'))
            except ValueError:
                self.detail.set('Gebruik een maat in mm voor een slider of graden voor een hinge')
                return
            self.request('edit', self.selected, value)

    def collision(self):
        if self.scene is None:
            return
        choices = ('Samenstelling', 'Selectie') if self.selected else ('Samenstelling',)
        scope = choices[-1]
        selected = self.selected

        def apply(values):
            limit = int(values['limit'])
            if limit < 1:
                raise AssemblyError('Het paarbudget moet positief zijn')
            occurrence = selected if values['scope'] == 'Selectie' else None
            self.request('collision', occurrence, limit)

        Form(self.root, 'Botsingen onderzoeken', (('scope', 'Bereik', scope, choices),
             ('limit', 'Paarbudget', '100000', ())), apply)

    def _placement_form(self, command, origin, name):
        if self.scene is None:
            return
        module = self.scene.occurrences[self.selected].module if self.selected else next(iter(self.scene.grounded))
        fields = (('name', 'Occurrence-naam', name, ()), ('module', 'Module', module, tuple(self.scene.grounded)[:200]),
                  ('parent', 'Steunoccurrence (leeg = module)', '', (self.selected,) if self.selected else ()),
                  ('x', 'X (mm)', '0', ()), ('y', 'Y (mm)', '0', ()), ('z', 'Z (mm)', '0', ()),
                  ('kind', 'Joint', 'fixed', ('fixed', 'slider', 'hinge')),
                  ('axis', 'Jointas', 'X', ('X', 'Y', 'Z')))

        def apply(values):
            offset = tuple(float(values[axis].replace(',', '.')) for axis in ('x', 'y', 'z'))
            if values['axis'] not in ('X', 'Y', 'Z'):
                raise AssemblyError('Kies X, Y of Z voor de jointas')
            axis = tuple(float(dimension == values['axis']) for dimension in ('X', 'Y', 'Z'))
            options = {'parent': values['parent'] or None, 'axis': axis}
            self.request(command, origin, values['name'], values['module'], offset, values['kind'], options)

        Form(self.root, 'Onderdeel plaatsen', fields, apply)

    def import_part(self):
        if self.scene is not None:
            path = filedialog.askopenfilename(parent=self.root, filetypes=[('Opus onderdeel', '*.opus')])
            if path:
                self._placement_form('import_part', path, Path(path).stem)

    def place_existing(self):
        if self.selected is not None:
            item = self.scene.occurrences[self.selected]
            self._placement_form('place', item.definition_id, f'{item.id}-nieuw')

    def replace_part(self):
        if self.selected is not None:
            path = filedialog.askopenfilename(parent=self.root, filetypes=[('Opus onderdeel', '*.opus')])
            if path:
                self.request('replace_part', self.scene.occurrences[self.selected].definition_id, path)

    def _poll(self):
        if self._closing:
            return
        if self.worker is not None:
            for result in self.worker.results():
                self._deliver(result)
            if not self.worker.process.is_alive():
                self.pending = self.mutation = None
                self.status('Rekenproces gestopt · weergave behouden', ERROR)
        self.root.after(16, self._poll)

    def _deliver(self, result):
        self._job_results[result.token] = result
        if len(self._job_results) > 160:
            self._job_results.popitem(last=False)
        if result.token == self.mutation:
            self.mutation = None
        if isinstance(result.value, Edit):
            self._apply_edit(result.value)
        elif result.command == 'save' and not result.error and result.value is not None:
            self.saved_revision = self.scene.revision
            self.title.set(self.scene.title)
        if result.token != self.pending:
            return
        self.pending = None
        if result.error:
            self.status('Exacte bewerking gestopt', ERROR)
            self.detail.set(result.error)
            return
        self.status('Samenstelling actueel')
        if result.command == 'measure':
            self.detail.set(f"Volume {result.value['volume_mm3']:,.2f} mm³\nExacte omhulling {result.value['world_bounds_mm']}")
        elif result.command == 'mesh':
            definition, mesh = result.value
            self._set_mesh(definition, mesh)
        elif result.command == 'joint':
            joint = result.value
            self.joint_value.set('' if joint is None or joint.value is None else joint.value)
            self.detail.set(f'{joint.kind} · {joint.parent}' if joint is not None else 'Occurrence zonder joint')
        elif result.command == 'collision':
            counts = result.value['counts']
            status = 'Volledige scan' if result.value['complete'] else 'Deelscan · paarbudget bereikt'
            self.detail.set(f"{status}\n{counts['overlap']} overlap · {counts['contact']} contact\n"
                            f"{counts['clearance']} vrij · {counts['indeterminate']} onbeslist")
        elif result.command == 'load_all':
            self.detail.set(f'{result.exact_resident} exacte partdefinities resident')
        elif result.command == 'save':
            self.detail.set('Samenstelling opgeslagen')

    def _apply_edit(self, edit):
        if edit.revision < self.scene.revision:
            return
        for item in edit.definitions:
            self.scene.definitions[item.id] = item
            self._forget_mesh(item.id, update_view=False)
            self.view.set_definition(visual_definition(item))
        for item in edit.changed:
            if self.scene.occurrences.get(item.id) != item:
                self.scene.occurrences[item.id] = item
                self.view.set_instance(visual_instance(item))
        self.scene.revision = edit.revision
        self.title.set(f'{self.scene.title} •')
        self.refresh_list()
        self.select_occurrence(self.selected)

    def _forget_mesh(self, definition, *, update_view):
        previous = self._meshes.pop(definition, None)
        if previous is not None:
            self._mesh_bytes -= previous
            if update_view:
                self.view.set_definition(visual_definition(self.scene.definitions[definition]))

    def _set_mesh(self, definition, mesh):
        # Includes a margin for Python's detached mesh objects and driver buffers.
        cost = 96 * len(mesh.points) + 192 * len(mesh.triangles)
        if cost > DETAIL_BUDGET_BYTES:
            self.detail.set('Deze detailmesh past niet in het weergavebudget · omhulling behouden')
            return
        self._forget_mesh(definition, update_view=False)
        while self._mesh_bytes + cost > DETAIL_BUDGET_BYTES or len(self._meshes) >= 32:
            self._forget_mesh(next(iter(self._meshes)), update_view=True)
        self._meshes[definition] = cost
        self._mesh_bytes += cost
        self.view.set_definition(visual_definition(self.scene.definitions[definition], mesh))
        self.detail.set(f'Exacte detailmesh voor alle exemplaren van {definition}')

    def close(self):
        if self._confirm_close():
            self.shutdown()

    def shutdown(self):
        if not self._closing:
            self._closing = True
            self.close_project(clear_view=False)
            self.root.destroy()
