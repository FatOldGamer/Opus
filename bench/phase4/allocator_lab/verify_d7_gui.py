"""Exercise the real Opus memory settings menu while keeping every window hidden."""

import argparse
import json
import os
from pathlib import Path
import re
import sys
import tkinter as tk
from tkinter import ttk
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from phase1 import app as desktop
from phase1.allocator_settings import PROFILES, profile_budget, profile_budget_preview, set_profile_budget
from phase1.model import History, new_document


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


def descendants(widget):
    for child in widget.winfo_children():
        yield child
        yield from descendants(child)


def widget_of(widgets, kind, description, matches=lambda _widget: True):
    candidates = [widget for widget in widgets if isinstance(widget, kind) and matches(widget)]
    require(len(candidates) == 1, f'Verwacht precies één {description}, kreeg {len(candidates)}')
    return candidates[0]


def label_text(root, widget):
    name = str(widget.cget('textvariable'))
    return str(root.getvar(name)) if name else str(widget.cget('text'))


def preview(root, dialog, capacity):
    labels = [label_text(root, item) for item in descendants(dialog) if isinstance(item, ttk.Label)]
    budget = f'Maximale extra commit · {capacity} MiB'
    require(budget in labels, f'Budgetlabel voor {capacity} MiB ontbreekt: {labels!r}')
    previews = [text.splitlines() for text in labels if '%' in text]
    require(len(previews) == 1 and len(previews[0]) == len(PROFILES), f'Onbedoelde profielweergave: {labels!r}')

    rows = {}
    for profile, line in zip(PROFILES, previews[0], strict=True):
        match = re.fullmatch(r'([^·]+) · (\d+) MiB · ([+-]\d+\.\d) tot ([+-]\d+\.\d)%(?: · (\w+) actief)?', line)
        require(match is not None, f'Geheugen en percentage ontbreken in {line!r}')
        name, extra, low, high, fallback = match.groups()
        sensor = profile_budget_preview(profile, capacity)
        require(name == profile.capitalize(), f'Onverwacht profiel: {name!r}')
        require(int(extra) == sensor['extra_commit_mib'], f'Geheugenschatting wijkt af voor {profile}: {line!r}')
        require([float(low), float(high)] == [round(value, 1) for value in sensor['gain_percent_range']],
                f'Percentages wijken af voor {profile}: {line!r}')
        active = sensor['active_profile'] if sensor['active_profile'] != profile else None
        require(fallback == active, f'Ander actief profiel dan getoond: {line!r}')
        rows[profile] = {'visible_text': line, 'active_profile': sensor['active_profile']}
    require(not root.winfo_viewable() and not dialog.winfo_viewable(), 'Een venster is zichtbaar geworden')
    return {'slider_mib': capacity, 'budget_label': budget, 'profiles': rows}


class HiddenDialog(tk.Toplevel):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.withdraw()


def verify(launcher, catalog):
    root = tk.Tk()
    root.withdraw()
    instances, callback_errors = [], []
    root.report_callback_exception = lambda _kind, error, _traceback: callback_errors.append(repr(error))

    class InertWorker:
        def __init__(self):
            require(not instances or instances[-1].closed, 'Oude en nieuwe rekenpool overlappen bij wijzigen budget')
            self.closed = False
            instances.append(self)

        def close(self):
            require(not self.closed, 'Een rekenwerker is tweemaal afgesloten')
            self.closed = True

    desktop_app = object.__new__(desktop.OpusApp)
    desktop_app.root = root
    desktop_app.history = History()
    desktop_app.feedback = tk.Label(root)
    desktop_app.worker = InertWorker()

    overrides = {}
    if launcher is not None:
        overrides['OPUS_ALLOCATOR_PROFILE_LAUNCHER'] = str(launcher.absolute())
    if catalog is not None:
        overrides['OPUS_ALLOCATOR_CATALOG'] = str(catalog.absolute())

    def check_callbacks():
        root.update_idletasks()
        require(not callback_errors, f'Tk-interactie mislukte: {callback_errors!r}')

    def open_from_menu():
        settings.invoke('Rekengeheugen…')
        check_callbacks()
        return widget_of(root.winfo_children(), HiddenDialog, 'rekengeheugenvenster')

    def choose(dialog, button):
        widget_of(descendants(dialog), ttk.Button, button, lambda item: item.cget('text') == button).invoke()
        check_callbacks()
        require(not dialog.winfo_exists(), f'{button} sloot het dialoogvenster niet')

    def slide(dialog, slider, capacity):
        slider.set(capacity)
        check_callbacks()
        require(round(float(slider.get())) == capacity, f'Schuifregelaar kwam niet uit op {capacity} MiB')
        return preview(root, dialog, capacity)

    try:
        with patch.dict(os.environ, overrides), patch.object(desktop.tk, 'Toplevel', HiddenDialog), patch.object(desktop, 'Worker', InertWorker):
            initial_profile = 'gebalanceerd' if 'gebalanceerd' in PROFILES else 'zuinig'
            set_profile_budget(initial_profile, 32)
            desktop_app._menus()
            menubar = root.nametowidget(str(root.cget('menu')))
            settings = root.nametowidget(str(menubar.entrycget('Instellingen', 'menu')))

            request = desktop_app.history.request(new_document(), action='open')
            settings.invoke('Rekengeheugen…')
            check_callbacks()
            require(not any(isinstance(item, HiddenDialog) for item in root.winfo_children()),
                    'Instellingen openden tijdens een hangende ontwerpwijziging')
            require('Wacht tot de berekening klaar is' == desktop_app.feedback.cget('text'),
                    'De wachtstatus ontbrak')
            desktop_app.history.rejects(request.revision)

            dialog = open_from_menu()
            require(dialog.title() == 'Rekengeheugen', f'Onverwachte titel: {dialog.title()!r}')
            slider = widget_of(descendants(dialog), ttk.Scale, 'geheugenschuifregelaar')
            profile_menu = widget_of(descendants(dialog), ttk.Combobox, 'profielkeuze')
            require(profile_menu.get() == initial_profile, 'Het huidige profiel is niet getoond')
            require(tuple(profile_menu.cget('values')) == PROFILES, 'Onjuiste keuzelijst voor rekenprofielen')
            initial = preview(root, dialog, 32)
            increase = slide(dialog, slider, 96)
            decrease = slide(dialog, slider, 32)
            require(initial == decrease, 'Dezelfde instelling gaf na terugschuiven een andere weergave')
            require(profile_budget() == (initial_profile, 32), 'Het schuiven heeft het nog niet bevestigde budget opgeslagen')
            choose(dialog, 'Annuleren')
            require(len(instances) == 1 and not instances[0].closed, 'Annuleren heeft de rekenwerker vervangen')

            dialog = open_from_menu()
            slider = widget_of(descendants(dialog), ttk.Scale, 'geheugenschuifregelaar')
            profile_menu = widget_of(descendants(dialog), ttk.Combobox, 'profielkeuze')
            profile_menu.current(PROFILES.index('snel'))
            slide(dialog, slider, 96)
            choose(dialog, 'Toepassen')
            after_increase = profile_budget()
            require(after_increase == ('snel', 96), f'Opgeslagen toename wijkt af: {after_increase}')
            require(instances[0].closed and desktop_app.worker is instances[1], 'Toepassen heeft de rekenwerker niet vervangen')

            dialog = open_from_menu()
            slider = widget_of(descendants(dialog), ttk.Scale, 'geheugenschuifregelaar')
            profile_menu = widget_of(descendants(dialog), ttk.Combobox, 'profielkeuze')
            require(profile_menu.get() == 'snel' and round(float(slider.get())) == 96,
                    'Opnieuw openen toont het opgeslagen profiel of budget niet')
            preview(root, dialog, 96)
            slide(dialog, slider, 32)
            choose(dialog, 'Toepassen')
            after_decrease = profile_budget()
            require(after_decrease == ('snel', 32), f'Opgeslagen afname wijkt af: {after_decrease}')
            require(instances[1].closed and desktop_app.worker is instances[2], 'Tweede toepasactie werkte de rekenwerker niet bij')
            return {'menu': 'Instellingen → Rekengeheugen…', 'hidden': True, 'pending_edit_blocked': True,
                    'same_slider': [initial, increase, decrease], 'saved_increase': after_increase,
                    'saved_decrease': after_decrease, 'worker_replacements': len(instances) - 1,
                    'worker_kind': 'Inert testobject; instellingen en Tk-bediening zijn werkelijk'}
    finally:
        root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--launcher', type=Path)
    parser.add_argument('--catalog', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = json.dumps(verify(args.launcher, args.catalog), ensure_ascii=True, indent=2)
    if args.output is None:
        print(result)
    else:
        with args.output.open('x', encoding='utf-8') as stream:
            stream.write(result + '\n')


if __name__ == '__main__':
    main()
