"""Opus drawings, revision history, release and STEP AP242 workbench."""

import argparse
from dataclasses import asdict
import json
from multiprocessing import freeze_support
from pathlib import Path
from phase1.allocator_settings import add_allocator_options, configure_allocator

from .vault import Vault


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--vault', type=Path, default=Path('phase3/.workspace/vault.sqlite'))
    add_allocator_options(parser)
    sub = parser.add_subparsers(dest='command')
    pin = sub.add_parser('pin', help='Capture an immutable revision of .opus, .opusasm or AP242 .step')
    pin.add_argument('document')
    pin.add_argument('source', type=Path)
    pin.add_argument('--expected', type=int, help='Expected revision for changing an existing document')
    history = sub.add_parser('history', help='Read a document revision history')
    history.add_argument('document')
    plan = sub.add_parser('plan', help='Generate the default associative drawing plan')
    plan.add_argument('revision', type=int)
    plan.add_argument('file', type=Path)
    plan.add_argument('--module')
    render = sub.add_parser('render', help='Calculate a vector draft PDF from a pinned source')
    render.add_argument('revision', type=int)
    render.add_argument('plan', type=Path)
    render.add_argument('pdf', type=Path)
    publish = sub.add_parser('release', help='Register a fully validated drawing release')
    publish.add_argument('name')
    publish.add_argument('revision', type=int)
    publish.add_argument('plan', type=Path)
    publish.add_argument('--step', action='store_true', help='Include a STEP AP242 model')
    package = sub.add_parser('package', help='Write a verified release bundle to a local ZIP')
    package.add_argument('name')
    package.add_argument('zip', type=Path)
    model = sub.add_parser('step', help='Export a pinned revision as STEP AP242')
    model.add_argument('revision', type=int)
    model.add_argument('file', type=Path)
    inspect = sub.add_parser('inspect-step', help='Inspect a STEP AP242 file')
    inspect.add_argument('file', type=Path)
    return parser


def _json(value):
    print(json.dumps(value, indent=2, ensure_ascii=False))


def run(args):
    if args.command == 'inspect-step':
        from .step import read_step

        model = read_step(args.file)
        _json({'roots': model.roots, 'products': [
            {'id': item.id, 'name': item.name, 'instances': len(item.children), 'color': item.color}
            for item in model.products], 'units': model.units, 'warnings': model.warnings})
        return
    vault = Vault(args.vault)
    if args.command is None:
        import tkinter as tk
        from phase1.occt_runtime import IteratorRuntimeMonitor
        from .app import DrawingApp

        runtime = IteratorRuntimeMonitor('tekeneditor')
        runtime.check()
        root = tk.Tk()
        DrawingApp(root, vault)
        runtime.check()
        root.mainloop()
    elif args.command == 'pin':
        _json(asdict(vault.pin(args.source, args.document, expected=args.expected)))
    elif args.command == 'history':
        _json([asdict(item) for item in vault.history(args.document)])
    elif args.command == 'plan':
        from .workbench import default_plan, save_plan

        save_plan(default_plan(vault, args.revision, args.module), args.file)
        print(args.file)
    elif args.command == 'render':
        from .export import _write
        from .workbench import load_plan, prepare

        result = prepare(vault, args.revision, load_plan(args.plan))
        _write(args.pdf, result.files['drawing.pdf'])
        _json(result.timings)
    elif args.command == 'release':
        from .workbench import load_plan, release

        manifest, result = release(vault, args.name, args.revision, load_plan(args.plan), with_step=args.step)
        _json({'manifest': manifest, 'timings': result.timings})
    elif args.command == 'package':
        print(vault.export_zip(args.name, args.zip))
    elif args.command == 'step':
        from .export import _write
        from .workbench import _step_bundle, drawing_source

        revision = vault.revision(args.revision)
        with drawing_source(vault, revision) as source:
            data, report = _step_bundle(source, revision)
        _write(args.file, data)
        _json({'file': str(args.file), 'source_revision': revision.id, **report})


def main():
    parser = _parser()
    try:
        args = parser.parse_args()
        configure_allocator(args)
        run(args)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f'Opus: {error}\n')


if __name__ == '__main__':
    freeze_support()
    main()
