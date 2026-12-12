"""Message input, context preview, and explicit sharing confirmation."""

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QInputDialog,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
)

from backend import validate_text
from ui_common import plain_label
from workspace_files import MAX_FILE_BYTES as MAX_ATTACHMENT_BYTES


def editor_text(editor):
    """Preserve nonbreaking spaces and normalize Qt paragraph breaks."""
    return editor.document().toRawText().replace("\u2029", "\n").replace("\u2028", "\n")


class Composer(QPlainTextEdit):
    """Draft input with explicit text-only attachment and preview affordances."""

    def __init__(self):
        super().__init__()
        self.setAccessibleName("Message")
        self.setPlaceholderText("Message the lead agent")
        self.setMinimumHeight(72)
        self.setMaximumHeight(150)

    def attach_file(self):
        """Preview a small UTF-8 file before copying its contents to the draft."""
        path, _ = QFileDialog.getOpenFileName(self, "Attach a text file")
        if not path:
            return

        try:
            selected = Path(path)
            if not selected.is_file():
                raise ValueError("Select a regular text file.")
            with selected.open("rb") as stream:
                data = stream.read(MAX_ATTACHMENT_BYTES + 1)
            if len(data) > MAX_ATTACHMENT_BYTES:
                raise ValueError("Choose a text file smaller than 32 KiB.")
            contents = data.decode("utf-8")
            if "\0" in contents:
                raise ValueError("Choose a text file.")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Could not attach file", str(error))
            return

        if confirm_text(self, "Attach text file", selected.name, contents, "Add to draft"):
            self._insert_context(selected.name, contents)

    def add_context(self):
        """Let the user review pasted context before adding it to the draft."""
        contents, accepted = QInputDialog.getMultiLineText(self, "Add context", "Paste or type context")
        if accepted and contents.strip():
            self._insert_context("Context", contents)

    def draft_text(self):
        return editor_text(self)

    def append_context(self, source, contents):
        draft = self.draft_text()
        context = source if contents is None else f"{source}\n{contents}"
        addition = f"\n\n{context}" if draft else context
        validate_text(draft + addition)
        self.moveCursor(QTextCursor.MoveOperation.End)
        self.insertPlainText(addition)
        self.setFocus()

    def _insert_context(self, source, contents):
        try:
            self.append_context(source, contents)
        except ValueError as error:
            QMessageBox.warning(self, "Could not add context", str(error))


def confirm_text(parent, title, description, content, action):
    """Show the exact reviewed text and make cancellation the default action."""
    dialog = QDialog(parent)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.setWindowTitle(title)
    dialog.resize(560, 400)
    layout = QVBoxLayout(dialog)
    label = plain_label(description)
    label.setWordWrap(True)
    layout.addWidget(label)
    editor = QPlainTextEdit(content)
    editor.setAccessibleName("Content preview")
    editor.setReadOnly(True)
    layout.addWidget(editor, 1)

    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    confirm = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
    cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
    confirm.setAutoDefault(False)
    cancel.setDefault(True)
    confirm.clicked.connect(dialog.accept)
    cancel.clicked.connect(dialog.reject)
    layout.addWidget(buttons, alignment=Qt.AlignmentFlag.AlignRight)
    return dialog.exec() == QDialog.DialogCode.Accepted
