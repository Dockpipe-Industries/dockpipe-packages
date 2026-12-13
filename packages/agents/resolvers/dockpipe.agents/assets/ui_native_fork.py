"""Collect the first prompt for a separate provider-native thread."""

from concurrent.futures import CancelledError

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QListWidget,
    QListWidgetItem, QPlainTextEdit, QPushButton, QVBoxLayout,
)

from backend import validate_text
from ui_common import BACKEND_ERRORS, plain_label
from ui_composer import editor_text


class NativeForkDialog(QDialog):
    """Collect an unsent follow-up without editing either chat's draft."""

    def __init__(self, parent, provider, lookup=None):
        super().__init__(parent)
        self.setWindowTitle("Fork provider thread")
        self.resize(580, 510 if lookup else 340)
        self.prompt = None
        self.point = None
        self.point_label = ""
        self.lookup = lookup
        self.pending = None
        self.cursor = None
        self.poll = QTimer(self)
        self.poll.setInterval(60)
        self.poll.timeout.connect(self._receive_points)
        self.finished.connect(self._cancel_lookup)

        layout = QVBoxLayout(self)
        description = plain_label(
            f"{provider} will carry the source thread’s history into a new thread. "
            "Enter the first follow-up for the new chat."
        )
        description.setWordWrap(True)
        layout.addWidget(description)

        self.choose_turn = QCheckBox("Fork through a completed turn")
        self.choose_turn.setVisible(lookup is not None)
        layout.addWidget(self.choose_turn)
        self.points = QListWidget()
        self.points.setAccessibleName("Completed turns, newest first")
        self.points.setMinimumHeight(140)
        self.points.hide()
        layout.addWidget(self.points)
        controls = QHBoxLayout()
        self.point_status = plain_label("")
        self.point_status.setWordWrap(True)
        self.point_status.hide()
        controls.addWidget(self.point_status, 1)
        self.older = QPushButton("Older turns")
        self.older.setAutoDefault(False)
        self.older.hide()
        controls.addWidget(self.older)
        layout.addLayout(controls)
        self.choose_turn.toggled.connect(self._toggle_points)
        self.points.currentRowChanged.connect(self._update_prompt)
        self.older.clicked.connect(self._load_points)

        layout.addWidget(plain_label("First follow-up prompt"))
        self.editor = QPlainTextEdit()
        self.editor.setAccessibleName("First follow-up prompt")
        layout.addWidget(self.editor, 1)

        self.status = plain_label("", "error")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.review_button = buttons.addButton("Review follow-up…", QDialogButtonBox.ButtonRole.ActionRole)
        self.review_button.setEnabled(False)
        self.review_button.setAutoDefault(False)
        self.review_button.clicked.connect(self._review)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.editor.textChanged.connect(self._update_prompt)
        self.editor.setFocus()

    def _cancel_lookup(self):
        self.poll.stop()
        if self.pending is not None:
            self.pending.cancel()
            self.pending = None

    def _toggle_points(self, enabled):
        self._cancel_lookup()
        self.points.setVisible(enabled)
        self.point_status.setVisible(enabled)
        self.older.hide()
        self.cursor = None
        if enabled:
            self._load_points()
        else:
            self.points.clear()
            self._update_prompt()

    def _load_points(self):
        self.points.clear()
        self.older.hide()
        self._update_prompt()
        self.point_status.setText("Loading completed turns…")
        try:
            self.pending = self.lookup(self.cursor)
        except BACKEND_ERRORS:
            self._lookup_failed()
            return
        self.poll.start()

    def _lookup_failed(self):
        self.point_status.setText("Could not load turns. Clear the checkbox and try again.")

    def _receive_points(self):
        if self.pending is None or not self.pending.done():
            return
        self.poll.stop()
        future = self.pending
        self.pending = None
        try:
            page = future.result()
        except (*BACKEND_ERRORS, CancelledError):
            self._lookup_failed()
            return
        for row in reversed(page):
            item = QListWidgetItem(row["text"])
            item.setData(Qt.ItemDataRole.UserRole, row["id"])
            self.points.addItem(item)
        self.cursor = getattr(page, "next_cursor", None)
        self.older.setVisible(bool(self.cursor))
        if page:
            self.point_status.setText("Choose a turn to include. Later turns will be left out.")
        else:
            self.point_status.setText("No completed turns available.")

    def _update_prompt(self):
        self.status.clear()
        selected = not self.choose_turn.isChecked() or self.points.currentItem() is not None
        self.review_button.setEnabled(selected and bool(editor_text(self.editor).strip()))

    def _review(self):
        prompt = editor_text(self.editor)
        if not prompt.strip():
            return
        try:
            validate_text(prompt)
        except ValueError as error:
            self.status.setText(str(error))
            return
        if self.choose_turn.isChecked():
            item = self.points.currentItem()
            if item is None:
                return
            self.point = item.data(Qt.ItemDataRole.UserRole)
            self.point_label = item.text()
        self.prompt = prompt
        self.accept()
