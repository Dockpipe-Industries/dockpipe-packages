"""Transient enabled-skill selection for one lead message."""

from concurrent.futures import CancelledError
from dataclasses import dataclass

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QVBoxLayout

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


class SkillPicker(QDialog):
    """Present the current provider's enabled choices without dispatching a turn."""

    def __init__(self, parent, provider, future, *, multiple=False):
        super().__init__(parent)
        self.multiple = multiple
        self.setWindowTitle("Choose skills for this message" if multiple else "Choose a skill for this message")
        self.resize(520, 360)
        self._future = future
        self.selected = None
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"Enabled skills · {provider}", "threadTitle"))
        self.skills = QListWidget()
        self.skills.setAccessibleName("Enabled provider skills")
        if multiple:
            self.skills.setSelectionMode(QListWidget.SelectionMode.MultiSelection)
            self.skills.itemSelectionChanged.connect(self._update_selection)
        else:
            self.skills.currentItemChanged.connect(self._update_selection)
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
        cancel.setDefault(True)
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
            self.skills.addItem(item)
        if not options:
            self.status.setText("This provider returned no enabled skills.")
        elif self.multiple:
            self._update_selection()
        else:
            self.status.setText("Choose one skill for this message.")

    def _update_selection(self):
        if self.multiple:
            count = len(self.skills.selectedItems())
            self.review_button.setEnabled(1 <= count <= 4)
            self.status.setText(f"{count} selected. Choose up to four skills. Click or press Space to toggle.")
        else:
            self.review_button.setEnabled(self.skills.currentItem() is not None)

    def _choose(self):
        if self.multiple:
            items = sorted(self.skills.selectedItems(), key=self.skills.row)
        else:
            items = [self.skills.currentItem()] if self.skills.currentItem() else []
        if 1 <= len(items) <= 4:
            self.selected = tuple((item.data(Qt.ItemDataRole.UserRole), item.text()) for item in items)
            self.accept()

    def _finish(self):
        self._poll.stop()
        pending = self._future
        self._future = None
        if pending is not None:
            pending.cancel()
        self.skills.clear()
