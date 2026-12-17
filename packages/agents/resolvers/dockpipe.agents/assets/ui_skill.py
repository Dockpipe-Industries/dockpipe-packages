"""Transient enabled-skill selection for one lead message."""

from concurrent.futures import CancelledError
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout

from backend import skill_option
from ui_common import BACKEND_ERRORS, plain_label


@dataclass(frozen=True)
class SkillSendTarget:
    conversation: str
    lead: str
    provider_name: str
    workspace: str
    draft: str
    model: str
    reasoning: str
    read_only: bool
    state_dir: Path = field(repr=False)


class SkillPicker(QDialog):
    """Present the current provider's enabled choices without dispatching a turn."""

    def __init__(self, parent, provider, future, *, multiple=False):
        super().__init__(parent)
        self.multiple = multiple
        self.setWindowTitle("Choose skills for this message" if multiple else "Choose a skill for this message")
        self.resize(520, 360)
        self._future = future
        self._catalog = []
        self.selected = None
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"Enabled skills · {provider}", "threadTitle"))
        self.search = QLineEdit()
        self.search.setAccessibleName("Filter enabled skills by name")
        self.search.setPlaceholderText("Filter by skill name")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._update_selection)
        layout.addWidget(self.search)
        self.skills = QListWidget()
        self.skills.setAccessibleName("Enabled provider skills")
        self.skills.itemSelectionChanged.connect(self._update_selection)
        if multiple:
            self.skills.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
        else:
            self.skills.itemActivated.connect(self._choose)
        layout.addWidget(self.skills, 1)
        self.status = plain_label("Loading enabled skills…", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.review_button = buttons.addButton("Review skill and message…", QDialogButtonBox.ButtonRole.ActionRole)
        if multiple:
            self.review_button.setText("Review skills and message…")
        self.review_button.setAutoDefault(False)
        self.review_button.setEnabled(False)
        self.review_button.clicked.connect(self._choose)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setAutoDefault(False)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self.poll_result)
        self._poll.start()
        self.finished.connect(self._finish)

    def poll_result(self):
        if self._future is None or not self._future.done():
            return
        future = self._future
        self._future = None
        self._poll.stop()
        try:
            identifiers = set()
            names = set()
            options = [skill_option({"type": "option", **row}, identifiers, names) for row in future.result()]
        except CancelledError:
            self.status.setText("Skill lookup cancelled.")
            return
        except (*BACKEND_ERRORS, KeyError, TypeError):
            self.status.setText("Could not load enabled skills. Check the provider setup and try again.")
            return

        for option in options:
            item = QListWidgetItem(option["text"])
            item.setData(Qt.ItemDataRole.UserRole, option["id"])
            self._catalog.append(item)
        if not options:
            self.status.setText("This provider returned no enabled skills.")
        else:
            self._update_selection()

    def _update_selection(self):
        if not self._catalog:
            self.review_button.setEnabled(False)
            return
        query = self.search.text().strip().casefold()
        matches = 0
        # Qt keyboard navigation can still land on hidden rows. Keep only
        # matching choices and explicit multi-selection picks in the list.
        row = 0
        with QSignalBlocker(self.skills):
            for item in self._catalog:
                matched = query in item.text().casefold()
                if matched:
                    matches += 1
                if matched or (self.multiple and item.isSelected()):
                    if item.listWidget() is None:
                        self.skills.insertItem(row, item)
                    row += 1
                elif item.listWidget() is not None:
                    if item is self.skills.currentItem():
                        self.skills.setCurrentRow(-1, QItemSelectionModel.SelectionFlag.NoUpdate)
                    if item.isSelected():
                        self.skills.clearSelection()
                    self.skills.takeItem(row)

        prefix = ""
        if query:
            prefix = f"Matches: {matches}. " if matches else "No matches. "
        if self.multiple:
            count = len(self.skills.selectedItems())
            self.review_button.setEnabled(1 <= count <= 4)
            self.status.setText(
                f"{prefix}{count} selected. Choose up to four skills. Click or press Space to toggle."
            )
        else:
            self.review_button.setEnabled(bool(self.skills.selectedItems()))
            self.status.setText(prefix + "Choose one skill for this message.")

    def _choose(self):
        items = sorted(self.skills.selectedItems(), key=self.skills.row)
        limit = 4 if self.multiple else 1
        if 1 <= len(items) <= limit:
            self.selected = tuple((item.data(Qt.ItemDataRole.UserRole), item.text()) for item in items)
            self.accept()

    def _finish(self):
        self._poll.stop()
        pending = self._future
        self._future = None
        if pending is not None:
            pending.cancel()
        self._catalog.clear()
        self.skills.clear()
