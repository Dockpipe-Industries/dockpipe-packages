"""Collect the first prompt for a separate provider-native thread."""

from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout

from backend import validate_text
from ui_common import plain_label
from ui_composer import editor_text


class NativeForkDialog(QDialog):
    """Collect an unsent follow-up without editing either chat's draft."""

    def __init__(self, parent, provider):
        super().__init__(parent)
        self.setWindowTitle("Fork provider thread")
        self.resize(560, 340)
        self.prompt = None

        layout = QVBoxLayout(self)
        description = plain_label(
            f"{provider} will carry the source thread’s history into a new thread. "
            "Enter the first follow-up for the new chat."
        )
        description.setWordWrap(True)
        layout.addWidget(description)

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

    def _update_prompt(self):
        self.status.clear()
        self.review_button.setEnabled(bool(editor_text(self.editor).strip()))

    def _review(self):
        prompt = editor_text(self.editor)
        if not prompt.strip():
            return
        try:
            validate_text(prompt)
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.prompt = prompt
        self.accept()
