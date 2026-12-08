"""Start the Opus part workbench."""

import argparse
from multiprocessing import freeze_support
import tkinter as tk

from .allocator_settings import add_allocator_options, configure_allocator
from .app import OpusApp
from .occt_runtime import IteratorLatencyError, IteratorRuntimeMonitor, verify_iterator_runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('filename', nargs='?', help='Open an existing .opus part')
    parser.add_argument('--occt-self-test', action='store_true', help='Test OCCT iterator latency and exit')
    add_allocator_options(parser)
    args = parser.parse_args()
    try:
        configure_allocator(args)
    except ValueError as error:
        parser.error(str(error))
    if args.occt_self_test:
        try:
            measured = verify_iterator_runtime()
        except IteratorLatencyError as error:
            parser.exit(1, f'{error}\n')
        print(f'Einde van OCCT-iterator: {measured:.1f} µs p50.')
        return
    runtime = IteratorRuntimeMonitor('onderdeeleditor')
    runtime.check()
    root = tk.Tk()
    OpusApp(root, args.filename)
    runtime.check()
    root.mainloop()


if __name__ == '__main__':
    freeze_support()
    main()
