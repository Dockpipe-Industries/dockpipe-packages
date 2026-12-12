"""User-initiated inspection of one provider's advertised catalog."""

from concurrent.futures import CancelledError
from dataclasses import dataclass

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QVBoxLayout,
)

from ui_common import BACKEND_ERRORS, plain_label


CATALOG_SECTIONS = {
    "models": "Models and reasoning",
    "account": "Account",
    "usage": "Usage",
    "skills": "Skills",
    "plugins": "Plugins",
    "mcp": "MCP servers",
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

    apply_model = Signal(str, str)

    def __init__(self,
        provider_name,
        section,
        future,
        current_model,
        current_effort,
        reasoning_enabled,
        parent,
    ):
        super().__init__(parent)
        self.section = section
        self.future = future
        self.current_model = current_model
        self.current_effort = current_effort
        self.reasoning_enabled = reasoning_enabled
        self._entries = []
        self.setWindowTitle(f"{provider_name} · {CATALOG_SECTIONS[section]}")
        self.resize(540, 400)

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"{provider_name} · {CATALOG_SECTIONS[section]}", "threadTitle"))
        self.status = plain_label("Loading provider information…", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.entries = QListWidget()
        self.entries.setAccessibleName("Provider results")
        self.entries.currentRowChanged.connect(self._select_row)
        layout.addWidget(self.entries, 1)

        self.details = QPlainTextEdit()
        self.details.setAccessibleName("Provider result details")
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)

        self.effort = QComboBox()
        self.effort.setAccessibleName("Reasoning effort for this model")
        self.effort.setToolTip("Available reasoning choices for the selected model")
        self.effort.hide()
        layout.addWidget(self.effort)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        self.apply = None
        if section == "models":
            self.apply = buttons.addButton("Apply settings", QDialogButtonBox.ButtonRole.AcceptRole)
            self.apply.setEnabled(False)
            self.apply.setAutoDefault(False)
            self.apply.clicked.connect(self._apply)
        layout.addWidget(buttons)

        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self.poll_result)
        self.finished.connect(self.cancel_loading)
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

        for entry in self._entries:
            item = QListWidgetItem(entry.identifier or "Provider default model")
            item.setToolTip(item.text())
            self.entries.addItem(item)

        if self.section == "models":
            current = next(
                (index for index, entry in enumerate(self._entries) if entry.identifier == self.current_model),
                -1,
            )
            self.entries.setCurrentRow(current)
            if current < 0:
                self.show_error("The saved model was absent from these results. Select a model to change it.")
        elif self._entries:
            self.entries.setCurrentRow(0)

    def _select_row(self, index):
        entry = self._entries[index] if 0 <= index < len(self._entries) else None
        self.details.setPlainText(entry.description if entry else "")
        if self.apply is None:
            return

        self.apply.setEnabled(entry is not None)
        self.effort.clear()
        if entry is not None:
            self.effort.addItem(EFFORT_LABELS[""], "")
            available = dict.fromkeys(entry.efforts) if self.reasoning_enabled else ()
            for value in available:
                if value and value in CATALOG_EFFORT_LABELS:
                    self.effort.addItem(CATALOG_EFFORT_LABELS[value], value)
            if entry.identifier == self.current_model:
                selection = self.effort.findData(self.current_effort)
                if selection >= 0:
                    self.effort.setCurrentIndex(selection)
        self.effort.setVisible(self.effort.count() > 1)

    def _apply(self):
        index = self.entries.currentRow()
        if index >= 0:
            self.apply_model.emit(self._entries[index].identifier, self.effort.currentData() or "")
