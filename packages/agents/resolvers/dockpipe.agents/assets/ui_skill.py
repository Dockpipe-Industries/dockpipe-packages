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

    @property
    def expected_route(self):
        return self.lead, self.model, self.reasoning


class SkillPicker(QDialog):
    """Present the current provider's enabled choices without dispatching a turn."""

    def __init__(self, parent, provider, future):
        super().__init__(parent)
        self.setWindowTitle("Choose a skill for this message")
        self.resize(520, 360)
        self._future = future
        self.selected = None
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"Enabled skills · {provider}", "threadTitle"))
        self.skills = QListWidget()
        self.skills.setAccessibleName("Enabled provider skills")
        self.skills.currentItemChanged.connect(self._update_selection)
        self.skills.itemActivated.connect(self._choose)
        layout.addWidget(self.skills, 1)
        self.status = plain_label("Loading enabled skills…", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.review_button = buttons.addButton("Review skill and message…", QDialogButtonBox.ButtonRole.ActionRole)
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
        self.status.setText(
            "Choose one skill for this message." if options else "This provider returned no enabled skills."
        )

    def _update_selection(self):
        self.review_button.setEnabled(self.skills.currentItem() is not None)

    def _choose(self):
        item = self.skills.currentItem()
        if item is not None:
            self.selected = item.data(Qt.ItemDataRole.UserRole), item.text()
            self.accept()

    def _finish(self):
        self._poll.stop()
        pending = self._future
        self._future = None
        if pending is not None:
            pending.cancel()
        self.skills.clear()
