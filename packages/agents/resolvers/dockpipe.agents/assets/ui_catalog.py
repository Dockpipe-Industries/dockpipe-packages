"""User-initiated inspection of one provider's advertised catalog."""

from concurrent.futures import CancelledError
from dataclasses import dataclass

from PySide6.QtCore import QSignalBlocker, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
)

from ui_common import BACKEND_ERRORS, plain_label


FILTERABLE_SNAPSHOTS = {
    "feature_flags": (
        "Filter by name, stage or setting",
        "Current and default settings from a separate provider process. "
        "An existing thread can use different settings.",
    ),
    "plugins": (
        "Filter by plugin, status or marketplace number",
        "Configured settings only. Marketplace numbers group plugins within this view. "
        "A setting does not confirm installation or availability.",
    ),
    "skills": (
        "Filter by skill or status",
        "Skills reported for this workspace. Filtering does not activate a skill.",
    ),
}

SNAPSHOT_SECTIONS = {
    *FILTERABLE_SNAPSHOTS,
    "windows_readiness",
    "workspace_messages",
    "usage", "account_tokens", "model_provider_capabilities", "config_requirements", "permission_profiles", "hooks", "mcp_status", "mcp_resources",
}

CATALOG_SECTIONS = {
    "config_requirements": "Managed requirements",
    "permission_profiles": "Permission profiles",
    "windows_readiness": "Windows sandbox readiness",
    "feature_flags": "Feature flags",
    "hooks": "Hooks",
    "models": "Models and reasoning",
    "model_provider_capabilities": "Model provider capabilities",
    "account": "Account",
    "threads": "Provider threads…",
    "usage": "Usage",
    "account_tokens": "Account token history",
    "workspace_messages": "Workspace messages",
    "skills": "Skills",
    "skill_settings": "Skill settings…",
    "plugins": "Plugins",
    "mcp": "MCP servers",
    "mcp_status": "Check MCP server status…",
    "mcp_resources": "List MCP resources…",
}
EFFORT_LABELS = {
    "": "Provider default",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra high",
}
CATALOG_EFFORT_LABELS = EFFORT_LABELS | {
    "none": "None",
    "minimal": "Minimal",
    "max": "Max",
    "ultra": "Ultra",
}


@dataclass(frozen=True)
class CatalogEntry:
    identifier: str
    description: str
    efforts: tuple[str, ...] = ()


class ProviderCatalogDialog(QDialog):
    """Show an asynchronous catalog response and let users apply a listed model."""

    apply_model = Signal(str, object)
    usage_requested = Signal()

    def __init__(self,
        provider_name,
        section,
        future,
        current_model,
        current_effort,
        reasoning_enabled,
        default_effort,
        parent,
        *,
        worker_only=False,
    ):
        super().__init__(parent)
        self.worker_only = worker_only
        self.section = section
        self.future = future
        self.current_model = current_model
        self.current_effort = current_effort
        self.reasoning_enabled = reasoning_enabled
        self.default_effort = default_effort
        self._effort_required = False
        self._entries = []
        self.setWindowTitle(f"{provider_name} · {CATALOG_SECTIONS[section]}")
        self.resize(540, 400)

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"{provider_name} · {CATALOG_SECTIONS[section]}", "threadTitle"))
        self.status = plain_label("Loading provider information…", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        if section == "models":
            self.model_filter = QLineEdit()
            self.model_filter.setAccessibleName("Filter models by ID")
            self.model_filter.setPlaceholderText("Filter models by ID")
            self.model_filter.setClearButtonEnabled(True)
            self.model_filter.setMaxLength(256)
            self.model_filter.setEnabled(False)
            self.model_filter.textChanged.connect(self._filter_models)
            layout.addWidget(self.model_filter)
            self.no_matches = plain_label("No matching models. Clear the filter to see all models.", "muted")
            self.no_matches.setWordWrap(True)
            self.no_matches.hide()
            layout.addWidget(self.no_matches)

        self.entries = QListWidget()
        self.entries.setAccessibleName("Provider results")
        self.entries.currentRowChanged.connect(self._select_row)
        layout.addWidget(self.entries, 1)

        self.details = QPlainTextEdit()
        self.details.setAccessibleName("Provider result details")
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        if section in SNAPSHOT_SECTIONS:
            self.entries.hide()
            self.details.setAccessibleName("Provider usage snapshot")
        if section == "mcp_resources":
            self.details.setAccessibleName("MCP resources and templates")
            scope = plain_label(
                "Server-reported names only. An empty list does not establish whether servers are reachable.",
                "muted",
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "mcp_status":
            self.details.setAccessibleName("MCP server status")
            scope = plain_label(
                "Reported authentication and tool counts. A zero count does not establish whether "
                "the server is reachable. Tool names, schemas and credentials are omitted.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "hooks":
            self.details.setAccessibleName("Workspace hooks")
            scope = plain_label(
                "Workspace hooks excluding plugins. Enabled hooks can still require trust. "
                "Commands, paths and diagnostic messages are omitted.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section in FILTERABLE_SNAPSHOTS:
            placeholder, explanation = FILTERABLE_SNAPSHOTS[section]
            self.details.setAccessibleName(CATALOG_SECTIONS[section])
            self.snapshot_filter = QLineEdit()
            self.snapshot_filter.setAccessibleName(f"Filter {CATALOG_SECTIONS[section].lower()}")
            self.snapshot_filter.setPlaceholderText(placeholder)
            self.snapshot_filter.setClearButtonEnabled(True)
            self.snapshot_filter.setMaxLength(128)
            self.snapshot_filter.setEnabled(False)
            self.snapshot_filter.textChanged.connect(self._filter_snapshot)
            layout.insertWidget(2, self.snapshot_filter)
            scope = plain_label(explanation, "muted")
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "windows_readiness":
            self.details.setAccessibleName("Windows sandbox readiness")
            scope = plain_label(
                "Ready means the provider can use its Windows sandbox. "
                "This check does not show whether the current chat uses it or start setup.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "permission_profiles":
            self.details.setAccessibleName("Permission profiles")
            scope = plain_label(
                "Selectable profiles are permitted by the provider for this workspace. "
                "This list does not identify or change the active permissions for this chat.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "config_requirements":
            self.details.setAccessibleName("Managed requirements")
            scope = plain_label(
                "Selected provider policies only. Additional restrictions can apply to this chat.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "model_provider_capabilities":
            self.details.setAccessibleName("Model provider capabilities")
            scope = plain_label(
                "Provider support only. Your model, workspace and chat permissions can restrict these tools.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "workspace_messages":
            self.details.setAccessibleName("Workspace messages")
            scope = plain_label(
                "Messages from your provider account’s workspace. These stay out of chat history.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "usage":
            scope = plain_label(
                "Additional quota numbers apply only to this snapshot and may change on refresh. "
                "Refresh contacts the provider.", "muted"
            )
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)
        if section == "account_tokens":
            self.details.setAccessibleName("Account token history")
            scope = plain_label("Account-wide totals and daily counts include other workspaces.", "muted")
            scope.setWordWrap(True)
            layout.insertWidget(1, scope)

        self.effort = QComboBox()
        self.effort.setAccessibleName("Reasoning effort for this model")
        self.effort.setToolTip("Available reasoning choices for the selected model")
        self.effort.setPlaceholderText("Choose reasoning effort")
        self.effort.currentIndexChanged.connect(self._update_apply)
        self.effort.hide()
        layout.addWidget(self.effort)
        self.reasoning_notice = plain_label("", "muted")
        self.reasoning_notice.setWordWrap(True)
        self.reasoning_notice.hide()
        layout.addWidget(self.reasoning_notice)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        if section == "usage":
            self.refresh_usage = buttons.addButton("Refresh usage", QDialogButtonBox.ButtonRole.ActionRole)
            self.refresh_usage.setAutoDefault(False)
            self.refresh_usage.setEnabled(False)
            self.refresh_usage.clicked.connect(self.usage_requested.emit)
        self.apply = None
        if section == "models":
            action = "Use for this worker" if worker_only else "Apply settings"
            self.apply = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
            self.apply.setEnabled(False)
            self.apply.setAutoDefault(False)
            self.apply.clicked.connect(self._apply)
        layout.addWidget(buttons)

        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self.poll_result)
        self.finished.connect(self.cancel_loading)
        self._poll.start()

    def reload_usage(self, inspect):
        if self.section != "usage" or self.future is not None or not self.isVisible():
            return
        self.refresh_usage.setEnabled(False)
        self._entries.clear()
        self.details.clear()
        self.status.setText("Refreshing provider usage…")
        self.status.show()
        try:
            self.future = inspect()
        except BACKEND_ERRORS:
            self.show_error("Could not refresh usage. Check the provider setup and sign-in.")
            self.refresh_usage.setEnabled(True)
            return
        self._poll.start()

    def cancel_loading(self, *_):
        """Detach the response from this dialog and cancel pending work."""
        self._poll.stop()
        future = self.future
        self.future = None
        if future is not None:
            future.cancel()

    def poll_result(self):
        """Read the result on the Qt thread only when the request has completed."""
        future = self.future
        if future is None or not future.done():
            return

        self._poll.stop()
        self.future = None
        if self.section == "usage":
            self.refresh_usage.setEnabled(True)
        try:
            records = future.result()
        except CancelledError:
            self.show_error("The request was cancelled.")
            return
        except BACKEND_ERRORS:
            self.show_error("Could not load provider information. Check the provider setup and sign-in.")
            return

        self._fill_entries(records)

    def show_error(self, message):
        """Show a safe status message without printing provider diagnostics."""
        self.status.setText(message)
        self.status.show()

    def _fill_entries(self, records):
        self._entries = [
            CatalogEntry(record["id"], record["text"], tuple(record.get("efforts", ())))
            for record in records
        ]
        if self.section == "models":
            self._entries.insert(0, CatalogEntry("", "Let the provider choose its default model."))

        self.status.setVisible(not records)
        if not records:
            self.status.setText("The provider returned no results for this view.")

        if self.section in FILTERABLE_SNAPSHOTS and records:
            self.snapshot_filter.setEnabled(True)
            self._filter_snapshot(self.snapshot_filter.text())
            return

        if self.section in SNAPSHOT_SECTIONS:
            self.details.setPlainText("\n\n".join(entry.description for entry in self._entries))
            return

        for entry in self._entries:
            item = QListWidgetItem(entry.identifier or "Provider default model")
            item.setToolTip(item.text())
            self.entries.addItem(item)

        if self.section == "models":
            self.model_filter.setEnabled(bool(records))
            current = next(
                (index for index, entry in enumerate(self._entries) if entry.identifier == self.current_model),
                -1,
            )
            self.entries.setCurrentRow(current)
            if current < 0:
                if self.worker_only:
                    self.show_error("The worker model was absent from these results. Choose a listed model.")
                else:
                    self.show_error("The saved model was absent from these results. Select a model to change it.")
        elif self._entries:
            self.entries.setCurrentRow(0)

    def _filter_snapshot(self, text):
        query = text.strip().casefold()
        matches = []
        for entry in self._entries:
            # Flag records can pack several settings. Extension descriptions
            # belong to one result and must stay together when filtering.
            rows = entry.description.splitlines() if self.section == "feature_flags" else [entry.description]
            matches.extend(row for row in rows if row.strip() and query in row.casefold())
        self.details.setPlainText("\n".join(matches))
        name = CATALOG_SECTIONS[self.section].lower()
        self.status.setText(f"No matching {name}. Clear the filter to see all results.")
        self.status.setVisible(not matches)

    def _filter_models(self, text):
        query = text.strip().casefold()
        matches = 0
        with QSignalBlocker(self.entries):
            current = self.entries.currentRow()
            for index, entry in enumerate(self._entries):
                visible = query in entry.identifier.casefold()
                self.entries.item(index).setHidden(not visible)
                if visible:
                    matches += 1
            if current >= 0 and self.entries.item(current).isHidden():
                self.entries.setCurrentRow(-1)
        if self.entries.currentRow() != current:
            self._select_row(self.entries.currentRow())
        self.no_matches.setVisible(matches == 0)

    def _populate_efforts(self, entry, default_unavailable):
        if not default_unavailable:
            label = EFFORT_LABELS[""]
            if self.default_effort and self.default_effort in CATALOG_EFFORT_LABELS:
                label += f" ({CATALOG_EFFORT_LABELS[self.default_effort]})"
            self.effort.addItem(label, "")
        for value in dict.fromkeys(entry.efforts):
            if value and value in CATALOG_EFFORT_LABELS:
                self.effort.addItem(CATALOG_EFFORT_LABELS[value], value)

        # An explicit effort belongs to the previously selected model.
        if self.current_effort and entry.identifier != self.current_model:
            self.effort.setCurrentIndex(-1)
        else:
            self.effort.setCurrentIndex(self.effort.findData(self.current_effort))

    def _select_row(self, index):
        entry = self._entries[index] if 0 <= index < len(self._entries) else None
        self.details.setPlainText(entry.description if entry else "")
        if self.apply is None:
            return

        real_model = bool(entry and entry.identifier)
        # A display label alone cannot bind the provider's future default.
        unknown_default = bool(entry and not real_model and self.reasoning_enabled and self.current_model)
        default_unavailable = bool(
            real_model and self.reasoning_enabled and self.default_effort and self.default_effort not in entry.efforts
        )
        review_saved_effort = False
        with QSignalBlocker(self.effort):
            self.effort.clear()
            if real_model and self.reasoning_enabled:
                self._populate_efforts(entry, default_unavailable)
                review_saved_effort = bool(self.current_effort and self.effort.currentIndex() < 0)

        self._effort_required = unknown_default or default_unavailable or review_saved_effort
        self.effort.setVisible(self.effort.count() > 1 or (self._effort_required and self.effort.count() > 0))
        notice = ""
        if unknown_default:
            notice = "The default model’s supported efforts are unknown. Choose a listed model and a compatible effort."
        elif review_saved_effort and self.effort.count():
            if self.worker_only:
                notice = "Choose a reasoning effort for this worker. Chat settings stay unchanged."
            else:
                notice = "Choose a reasoning effort for this model before replacing your saved setting."
        elif self._effort_required:
            if self.effort.count():
                notice = "This model lacks the provider default effort. Choose an advertised effort."
            else:
                notice = "This model has no selectable reasoning effort."
        elif entry and not real_model and self.current_effort:
            if self.worker_only:
                notice = "The worker’s current reasoning effort will be kept."
            else:
                notice = "Your saved reasoning effort will be kept. Use Chat options to reset it."
        self.reasoning_notice.setText(notice)
        self.reasoning_notice.setVisible(bool(notice))
        self._update_apply()

    def _update_apply(self, *_):
        if self.apply is not None:
            item = self.entries.currentItem()
            selected = item is not None and not item.isHidden()
            needs_effort = self._effort_required and self.effort.currentIndex() < 0
            if self._effort_required:
                self.reasoning_notice.setVisible(needs_effort)
            self.apply.setEnabled(selected and not needs_effort)

    def _apply(self):
        index = self.entries.currentRow()
        if index < 0 or self.entries.item(index).isHidden() or not self.apply.isEnabled():
            return

        model = self._entries[index].identifier
        effort = self.effort.currentData() if self.reasoning_enabled else None
        self.apply_model.emit(model, effort)
