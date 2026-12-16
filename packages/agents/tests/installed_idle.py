"""Observe an installed desktop entry point before the user requests any work."""

import json
import os
from pathlib import Path
import resource
import sys
import time
from unittest.mock import patch


started = time.monotonic()
assets = Path(sys.argv[1]).resolve(strict=True)
view = sys.argv[2]
sys.path.insert(0, str(assets))
observations = {}
processes = []
network = []


def observe(event, arguments):
    if event == "subprocess.Popen":
        processes.append(os.fsdecode(arguments[0]))
    elif event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        network.append(event)


sys.addaudithook(observe)

from PySide6.QtCore import QTimer
import desktop
import ui_main


def observe_window(backend, name):
    window = create_window(backend, name)

    def shown():
        observations["visible"] = window.isVisible()
        observations["ready_ms"] = round((time.monotonic() - started) * 1000, 1)
        observations["providers"] = sorted(backend.providers)
        observations["unavailable"] = sorted(key for key, item in backend.providers.items() if item.error)
        if name == "chat":
            observations["lead_visible"] = window.lead.isVisible()
            observations["setup_visible"] = window.setup_button.isVisible()
        else:
            observations["rows"] = window.activity.topLevelItemCount()

    def finish():
        try:
            observations["conversations"] = backend.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            observations["runs"] = backend.db.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        finally:
            window.close()

    QTimer.singleShot(0, shown)
    QTimer.singleShot(950, finish)
    return window


create_window = ui_main.create_window
with patch.object(ui_main, "create_window", side_effect=observe_window):
    result = desktop.main(view)

observations["peak_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
observations["processes"] = processes
observations["network"] = network
observations["view"] = view
print(json.dumps(observations))
sys.exit(result)
