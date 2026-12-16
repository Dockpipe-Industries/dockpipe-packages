"""Entry point for the four package-owned desktop workflows."""

import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys

# Older interpreters cannot evaluate the backend's type annotations.
if sys.version_info < (3, 10):
    sys.exit("Agents could not open: Select Python 3.10+ with PySide6 Essentials 6.8+.")

from backend import Backend
from providers import discover, package_state
from windows import VIEWS, notify_chat_closed, register


def main(view):
    if os.name == "posix":
        os.umask(0o077)
    try:
        import PySide6
        from PySide6.QtCore import QLockFile, QTimer
        from PySide6.QtWidgets import QApplication
    except ImportError:
        raise ValueError("Install PySide6 Essentials 6.8+ for the selected Python 3.10+ interpreter.") from None
    if PySide6.__version_info__[:2] < (6, 8):
        raise ValueError("The selected Python has an older PySide6. Agents requires PySide6 Essentials 6.8+.")
    try:
        from ui_main import create_window
    except ImportError:
        raise ValueError("Could not load the Agents interface. Check the Agents package and Qt installation.") from None

    if view not in VIEWS:
        raise ValueError("Unknown Agents view.")
    workspace = Path(os.environ["DOCKPIPE_WORKDIR"])
    state = package_state()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    application = QApplication([sys.argv[0]])
    lock = QLockFile(str(state / f"{view}.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        raise ValueError("This Agents view is already open for the workspace.")

    chat = view == "chat"
    providers = discover(allow_local_chat=True) if chat else {}
    backend = Backend(workspace, state, providers, owner=chat)
    try:
        window = create_window(backend, view)
        window.show()
        timer = QTimer()
        timer.timeout.connect(lambda: None)
        timer.start(250)
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: application.quit())
        with register(state, view, application.platformName()):
            result = application.exec()
    finally:
        backend.close()
        # The event loop is over. A replacement chat must not reconcile runs
        # while this owner is still saving a late cancellation.
        backend.wait_closed()
        lock.unlock()

    if chat and result == 0:
        notify_chat_closed()
    return result


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1]))
    except (KeyError, IndexError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f"Agents could not open: {error}", file=sys.stderr)
        sys.exit(1)
