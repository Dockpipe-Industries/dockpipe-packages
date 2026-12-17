"""Opt-in notifications for transitions observed by an open chat surface."""

from collections import deque

from PySide6.QtWidgets import QStyle, QSystemTrayIcon

from ui_common import LIVE_STATUSES
from ui_request import PendingRequest


class ChatNotifications:
    """Track transitions and suppress repeat alerts for recent limited runs."""

    def __init__(self, window):
        self.window = window
        self.tray = None
        self.live = set()
        self.run_end_revision = None
        self.pending = set()
        self.limited = deque(maxlen=100)

    @staticmethod
    def available():
        return QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages()

    def enable(self, snapshot):
        if not self.available():
            return False
        if self.tray is None:
            icon = self.window.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
            self.tray = QSystemTrayIcon(icon, self.window)
            self.tray.setToolTip("Dockpipe Agents")
        self.tray.show()
        self.observe(snapshot, quiet=True)
        return True

    def disable(self):
        if self.tray is not None:
            self.tray.hide()
        self.live.clear()
        self.run_end_revision = None
        self.pending.clear()
        self.limited.clear()

    def observe(self, snapshot, *, quiet=False):
        if self.tray is None or not self.tray.isVisible():
            return

        live = set()
        pending = set()
        revision = snapshot.get("run_end_revision")
        finished = (
            revision is not None
            and self.run_end_revision is not None
            and revision > self.run_end_revision
        )
        self.run_end_revision = revision
        new_limit = False
        for run in snapshot.get("runs", []):
            status = run["status"]
            identity = run["id"]
            if run.get("rate_limit_reached") and identity not in self.limited:
                self.limited.append(identity)
                new_limit = True
            if status in LIVE_STATUSES:
                live.add(identity)
            elif identity in self.live:
                finished = True
            request = PendingRequest.from_run(run["conversation"], run)
            if request is not None:
                pending.add(request)

        new_request = bool(pending - self.pending)
        self.live = live
        self.pending = pending
        if quiet or not (new_request or new_limit or finished) or not self.available():
            return

        if new_request:
            message = "Open Agents to review a pending request."
        elif new_limit:
            message = "Provider reported an account limit. Open Agents for details."
        else:
            message = "A run ended. Open Agents to check the result."
        self.tray.showMessage("Dockpipe Agents", message)
