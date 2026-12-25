"""Multiprocessing worker helpers for the mask_editor FlexiTools module.

Kept separate from __init__.py so spawned child processes never need to import
Tkinter or the main FlexiTools application module.
"""

from multiprocessing import get_context
import sys


def export_worker(sender, operation, args, kwargs):
    def progress(message, completed=None, total=None):
        sender.send(("progress", message, completed, total))

    with sender:
        try:
            result = operation(*args, **kwargs, progress=progress)
        except Exception as error:
            sender.send(("error", str(error)))
        else:
            sender.send(("result", result))


def run_export_job(events, operation, *args, **kwargs):
    # Frozen PyInstaller builds do not inherit runtime sys.path entries for
    # dynamically loaded plugins into spawned child processes.
    if getattr(sys, "frozen", False):
        def progress(message, completed=None, total=None):
            events.put((message, completed, total))
        return operation(*args, **kwargs, progress=progress)

    # gdstk can hold the GIL while making a large GDS call. Keep those calls
    # outside the Tk process and drain progress even after the window closes.
    context = get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    with receiver, sender:
        process = context.Process(target=export_worker, args=(sender, operation, args, kwargs))
        process.start()
        sender.close()
        try:
            while True:
                try:
                    kind, *values = receiver.recv()
                except EOFError:
                    break
                if kind == "progress":
                    events.put(tuple(values))
                elif kind == "result":
                    return values[0]
                elif kind == "error":
                    raise RuntimeError(values[0])
        finally:
            receiver.close()
            process.join()
        raise RuntimeError(f"匯出程序提前結束（結束碼 {process.exitcode}）。")
