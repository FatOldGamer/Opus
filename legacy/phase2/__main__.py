"""Build a prepared fixture or open the Opus assembly workbench."""

import argparse
from multiprocessing import freeze_support
from pathlib import Path
from phase1.allocator_settings import add_allocator_options, configure_allocator


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('filename', type=Path, nargs='?')
    parser.add_argument('--build', choices=('small', 'medium', 'large'), metavar='SIZE')
    parser.add_argument('--reused', action='store_true', help='Build the 20-definition reuse variant')
    parser.add_argument('--coupled', action='store_true', help='Build the coupled mechanism variant')
    add_allocator_options(parser)
    args = parser.parse_args()
    try:
        configure_allocator(args)
    except ValueError as error:
        parser.error(str(error))
    if args.build:
        if args.filename is None:
            parser.error('Supply the target .opusasm filename with --build')
        from .fixtures import assembly
        from .storage import create

        args.filename.parent.mkdir(parents=True, exist_ok=True)
        print(create(args.filename, assembly(args.build, reused=args.reused, coupled=args.coupled)))
    else:
        import tkinter as tk
        from phase1.occt_runtime import IteratorRuntimeMonitor
        from .app import AssemblyApp

        runtime = IteratorRuntimeMonitor('samenstellingseditor')
        runtime.check()
        root = tk.Tk()
        AssemblyApp(root, args.filename)
        runtime.check()
        root.mainloop()


if __name__ == '__main__':
    freeze_support()
    main()
