"""Local provider discovery and user-owned sign-in guidance."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from ui_common import BACKEND_ERRORS, plain_label


def setup_report(providers):
    """Keep paths and other provider-specific diagnostics out of this view."""
    by_id = {provider["id"]: provider for provider in providers}
    lines = []
    for identifier, label in (("codex", "Codex"), ("claude", "Claude")):
        provider = by_id.pop(identifier, None)
        if provider is None:
            status = "Resolver not detected"
        else:
            status = provider.get("error") or "Resolver detected"
        lines.append(f"{label} · {status}")
    for provider in by_id.values():
        if provider["id"].startswith("diagnostic:"):
            lines.append("A provider package could not be read. Check its installation.")
        else:
            status = provider.get("error") or "Resolver detected"
            lines.append(f"{provider['id']} · {status}")

    lines.extend((
        "",
        "Install either resolver or both from a trusted Dockpipe store. Install the matching CLI separately.",
        "",
        "Codex · codex-app-server",
        "Keep codex and Go 1.22 or newer on PATH outside the workspace. "
        "Check sign-in in your terminal with codex login status.",
        "",
        "Claude · claude-cli",
        "Use Claude Code 2.x on PATH or set CLAUDE_CLI_BIN to an absolute executable outside the workspace. "
        "Check sign-in in your terminal with claude auth status.",
        "",
        "If signed out, sign in through the provider CLI. Keep credentials out of chat. "
        "After a change, stop active work and reopen Agents. Select a lead before sending.",
    ))
    return "\n".join(lines)


class ProviderSetupDialog(QDialog):
    """Compare package discovery with this chat without changing a running session."""

    def __init__(self, parent, providers, check):
        super().__init__(parent)
        self.setWindowTitle("Provider setup")
        self.resize(650, 500)
        self._check = check
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agents-setup")
        self._cancelled = Event()
        self._pending = None
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._collect)
        self.finished.connect(self._finish)

        layout = QVBoxLayout(self)
        self.status = plain_label("Showing providers from when this chat opened.")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setAccessibleName("Provider detection and setup steps")
        self.report.setPlainText(setup_report(providers))
        layout.addWidget(self.report)
        scope = plain_label(
            "Check local packages and tool discovery only. This does not run provider CLIs, "
            "verify versions or check sign-in.", "muted"
        )
        scope.setWordWrap(True)
        layout.addWidget(scope)

        buttons = QHBoxLayout()
        self.check_button = QPushButton("Check local setup")
        self.check_button.clicked.connect(self._start)
        buttons.addWidget(self.check_button)
        buttons.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    def _start(self):
        if self._pending is not None or self._cancelled.is_set():
            return
        self.status.setText("Checking local packages and tools…")
        self.check_button.setEnabled(False)
        try:
            self._pending = self._executor.submit(self._check, self._cancelled)
        except RuntimeError:
            self._failed()
            return
        self._timer.start()

    def _failed(self):
        self.check_button.setEnabled(True)
        self.status.setText("Check unavailable. Results below have not been refreshed. Try again.")

    def _collect(self):
        if self._pending is None or not self._pending.done():
            return
        self._timer.stop()
        future = self._pending
        self._pending = None
        self.check_button.setEnabled(True)
        try:
            providers, changed = future.result()
        except BACKEND_ERRORS:
            self._failed()
            return
        self.report.setPlainText(setup_report(providers))
        if changed:
            self.status.setText("Local setup changed. Reopen Agents to use the new setup.")
        else:
            self.status.setText("Local setup matches the providers loaded by this chat.")

    def _finish(self):
        self._timer.stop()
        self._cancelled.set()
        self._pending = None
        self._executor.shutdown(wait=False, cancel_futures=True)
