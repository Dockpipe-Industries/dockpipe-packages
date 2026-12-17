"""Local provider discovery and user-owned sign-in guidance."""

from concurrent.futures import ThreadPoolExecutor
import re
from threading import Event

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from providers import SetupIssue
from ui_common import BACKEND_ERRORS, plain_label


PROVIDER_LABELS = {"codex": "Codex", "claude": "Claude"}


def _resolver_status(provider):
    if provider is None:
        return "Resolver not detected"
    status = provider.get("error") or "Resolver detected"
    name = provider.get("resolver_name")
    version = provider.get("resolver_version")
    if version and isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", name):
        status += f"\nInstalled resolver · {name} {version}"
    return status


def comparison_requirement(ready):
    """Explain the resolver requirements independently of chat settings and sign-in."""
    if not ready:
        return "Send to both needs two available providers with read-only support."
    if len(ready) > 2:
        return f"Send to both needs exactly two available providers. There are {len(ready)}."
    unsupported = [
        PROVIDER_LABELS.get(item["id"], item["id"])
        for item in ready
        if "read_only" not in item.get("capabilities", ())
    ]
    if len(ready) == 1:
        message = "Send to both needs a second provider."
        if unsupported:
            message += f" {unsupported[0]} also needs read-only support."
        return message
    if unsupported:
        return "Send to both needs read-only support from " + " and ".join(unsupported) + "."
    return ""


SETUP_CHANGES = {
    "added": "Newly detected",
    "assets": "Dockpipe selected a different copy of this resolver",
    "tools": "Required tool availability changed",
    "descriptor": "Provider settings changed",
    "version": "Resolver version changed",
}


def setup_report(providers, *, loaded_ids=(), lead=None, is_default=False):
    """Keep paths and other provider-specific diagnostics out of this view."""
    by_id = {provider["id"]: provider for provider in providers}
    ready = [item for item in by_id.values() if not item.get("error")]
    requirement = comparison_requirement(ready)
    lines = [requirement or "Send to both · Both resolvers advertise read-only support."]
    if lead:
        selected = by_id.get(lead)
        label = PROVIDER_LABELS.get(lead, lead)
        if "diagnostic:catalog" in by_id:
            status = "Could not verify the resolver."
        elif not selected or selected.get("error"):
            status = "Unavailable. This check does not switch leads."
        elif selected.get("setup_change"):
            status = "Reopen Agents before sending to this lead."
        else:
            status = "Resolver detected."
        heading = "Default lead when setup opened" if is_default else "Lead when setup opened"
        lines.append(f"{heading} · {label} · {status}")
    if len(ready) == 1 and ready[0]["id"] != lead:
        identifier = ready[0]["id"]
        label = PROVIDER_LABELS.get(identifier, identifier)
        if ready[0].get("setup_change"):
            lines.append(f"Single-provider chat · Reopen Agents to select {label} as lead.")
        else:
            lines.append(f"Single-provider chat · Select {label} as lead.")
    lines.append("")
    changes = []
    for identifier, provider in by_id.items():
        reason = SETUP_CHANGES.get(provider.get("setup_change"))
        if reason and not identifier.startswith("diagnostic:"):
            changes.append(f"{identifier} · {reason}")
    for identifier in sorted(set(loaded_ids) - by_id.keys()):
        if not identifier.startswith("diagnostic:"):
            changes.append(f"{identifier} · No longer detected")
    if changes:
        lines.extend(("Changes since chat opened", *changes, ""))
    catalog_issue = by_id.pop("diagnostic:catalog", None)
    if catalog_issue:
        lines.append(catalog_issue["error"])
    else:
        for identifier, label in PROVIDER_LABELS.items():
            provider = by_id.pop(identifier, None)
            lines.append(f"{label} · {_resolver_status(provider)}")
    for provider in by_id.values():
        if provider["id"].startswith("diagnostic:"):
            lines.append("A provider package could not be read. Check its installation.")
        else:
            lines.append(f"{provider['id']} · {_resolver_status(provider)}")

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

    def __init__(self, parent, providers, check, *, lead=None, is_default=False):
        super().__init__(parent)
        self.setWindowTitle("Provider setup")
        self.resize(650, 500)
        self._check = check
        self._lead = lead
        self._is_default = is_default
        providers = list(providers)
        self._loaded_ids = {provider["id"] for provider in providers}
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
        self.report.setPlainText(setup_report(providers, lead=self._lead, is_default=self._is_default))
        layout.addWidget(self.report)
        scope = plain_label(
            "Resolver versions come from the local catalog. This check does not run provider CLIs, "
            "verify CLI versions or check sign-in.", "muted"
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

    def _failed(self, message="Check unavailable."):
        self.check_button.setEnabled(True)
        self.status.setText(f"{message} Results below have not been refreshed. Try again.")

    def _collect(self):
        if self._pending is None or not self._pending.done():
            return
        self._timer.stop()
        future = self._pending
        self._pending = None
        self.check_button.setEnabled(True)
        try:
            providers, changed = future.result()
        except SetupIssue as issue:
            self._failed(str(issue))
            return
        except BACKEND_ERRORS:
            self._failed()
            return
        self.report.setPlainText(setup_report(
            providers, loaded_ids=self._loaded_ids, lead=self._lead, is_default=self._is_default,
        ))
        if not providers:
            self.status.setText("No chat resolver detected. You can save drafts. Reopen Agents after installing a resolver.")
        elif all(provider.get("error") for provider in providers):
            self.status.setText("No provider passed the local check. You can save drafts. Reopen Agents after fixing setup.")
        elif changed:
            self.status.setText("Local setup changed. Reopen Agents to use the new setup.")
        elif any(provider.get("error") for provider in providers):
            self.status.setText("Check the provider issues below before sending.")
        else:
            self.status.setText("Local setup matches the providers loaded by this chat.")

    def _finish(self):
        self._timer.stop()
        self._cancelled.set()
        self._pending = None
        self._executor.shutdown(wait=False, cancel_futures=True)
