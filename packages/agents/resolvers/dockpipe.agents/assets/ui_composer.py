"""Message input, context preview, and explicit sharing confirmation."""

from concurrent.futures import Future
from pathlib import Path
from threading import Lock, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
)

from backend import validate_text
from ui_common import plain_label
from workspace_files import MAX_FILE_BYTES as MAX_ATTACHMENT_BYTES


_ATTACHMENT_READ = Lock()
_ACCEPT_SELECTION = 2


def _read_attachment(selected):
    if not selected.is_file():
        raise ValueError("Select a regular text file.")
    with selected.open("rb") as stream:
        data = stream.read(MAX_ATTACHMENT_BYTES + 1)
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ValueError("Choose a text file no larger than 32 KiB.")
    try:
        contents = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("Choose a UTF-8 text file.") from error
    if "\0" in contents:
        raise ValueError("Choose a text file.")
    return contents


def _begin_attachment_read(selected):
    # A cancelled read may remain blocked in the filesystem. Keep one slot for
    # all windows until the syscall returns, without holding the Qt event loop.
    if not _ATTACHMENT_READ.acquire(blocking=False):
        raise ValueError("A previous attachment is still being read. Try again once it finishes.")
    result = Future()

    def read():
        try:
            contents = _read_attachment(selected)
        except (OSError, ValueError) as error:
            result.set_exception(error)
        except Exception:
            result.set_exception(ValueError("The selected attachment could not be read."))
        else:
            result.set_result(contents)
        finally:
            _ATTACHMENT_READ.release()

    try:
        Thread(target=read, name="agents-attachment-read", daemon=True).start()
    except RuntimeError as error:
        _ATTACHMENT_READ.release()
        raise ValueError("The attachment reader could not start.") from error
    return result


def normalize_editor_text(text):
    lines = text.replace("\r\n", "\n").replace("\r", "\n")
    return lines.replace("\u2029", "\n").replace("\u2028", "\n")


def editor_text(editor):
    """Preserve nonbreaking spaces and normalize Qt paragraph breaks."""
    return normalize_editor_text(editor.document().toRawText())


class Composer(QPlainTextEdit):
    """Draft input with explicit text-only attachment and preview affordances."""

    def __init__(self):
        super().__init__()
        self._attachment_revision = 0
        self._attachment_wait = None
        self.setAccessibleName("Message")
        self.setPlaceholderText("Message the lead agent")
        self.setMinimumHeight(72)
        self.setMaximumHeight(150)

    def attach_file(self):
        """Preview a small UTF-8 file before copying its contents to the draft."""
        self.cancel_attachment()
        revision = self._attachment_revision
        path, _ = QFileDialog.getOpenFileName(self, "Attach a text file")
        if not path or not self._attachment_current(revision):
            return

        selected = Path(path)
        try:
            pending = _begin_attachment_read(selected)
        except ValueError as error:
            QMessageBox.warning(self, "Could not attach file", str(error))
            return

        if not self._wait_for_attachment(selected.name, pending) or not self._attachment_current(revision):
            return
        if not pending.done():
            return
        try:
            contents = pending.result()
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Could not attach file", str(error))
            return

        reviewed = review_file(self, selected.name, contents)
        if reviewed is not None and self._attachment_current(revision):
            self._insert_context(*reviewed)

    def cancel_attachment(self):
        """Discard any file selection, read, or review for the previous draft."""
        self._attachment_revision += 1
        if self._attachment_wait is not None:
            self._attachment_wait.reject()

    def _attachment_current(self, revision):
        return revision == self._attachment_revision and self.isEnabled()

    def _wait_for_attachment(self, name, pending):
        if pending.done():
            return True

        dialog = QDialog(self)
        dialog.setWindowTitle("Attach text file")
        layout = QVBoxLayout(dialog)
        label = plain_label(f"Reading {name}…")
        label.setWordWrap(True)
        layout.addWidget(label)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons, alignment=Qt.AlignmentFlag.AlignRight)

        def check_read():
            if pending.done():
                dialog.accept()

        timer = QTimer(dialog)
        timer.setInterval(25)
        timer.timeout.connect(check_read)
        self._attachment_wait = dialog
        timer.start()
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            timer.stop()
            self._attachment_wait = None
            dialog.deleteLater()

    def add_context(self):
        """Let the user review pasted context before adding it to the draft."""
        contents = request_context(self)
        if contents and contents.strip():
            self._insert_context("Context", contents)

    def draft_text(self):
        return editor_text(self)

    def append_context(self, source, contents):
        draft = self.draft_text()
        context = source if contents is None else f"{source}\n{contents}"
        addition = f"\n\n{context}" if draft else context
        addition = normalize_editor_text(addition)
        validate_text(draft + addition)
        self.moveCursor(QTextCursor.MoveOperation.End)
        self.insertPlainText(addition)
        self.setFocus()

    def _insert_context(self, source, contents):
        try:
            self.append_context(source, contents)
        except ValueError as error:
            QMessageBox.warning(self, "Could not add context", str(error))


def file_selection(editor, path):
    """Use Qt offsets throughout, including for text containing surrogate pairs."""
    cursor = editor.textCursor()
    if not cursor.hasSelection():
        return None
    document = editor.document()
    start = document.findBlock(cursor.selectionStart()).blockNumber() + 1
    end = document.findBlock(cursor.selectionEnd() - 1).blockNumber() + 1
    location = f"{path}#L{start}"
    if end != start:
        location += f"-L{end}"
    return location, normalize_editor_text(cursor.selectedText())


def review_file(parent, name, contents):
    dialog, editor = _text_dialog(
        parent, "Attach text file", name, normalize_editor_text(contents),
        "Add whole file to draft", read_only=True,
    )
    buttons = dialog.findChild(QDialogButtonBox)
    selection = buttons.addButton("Add selection to draft", QDialogButtonBox.ButtonRole.ActionRole)
    selection.setAutoDefault(False)
    selection.setEnabled(False)
    editor.copyAvailable.connect(selection.setEnabled)
    selection.clicked.connect(lambda: dialog.done(_ACCEPT_SELECTION))
    try:
        result = dialog.exec()
        if result == _ACCEPT_SELECTION:
            return file_selection(editor, name)
        if result == QDialog.DialogCode.Accepted:
            return name, editor_text(editor)
        return None
    finally:
        dialog.deleteLater()


def confirm_text(parent, title, description, content, action, *, opt_in=None):
    """Show the exact reviewed text and make cancellation the default action."""
    dialog, _ = _text_dialog(parent, title, description, content, action, read_only=True, opt_in=opt_in)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    return dialog.exec() == QDialog.DialogCode.Accepted


def request_context(parent):
    dialog, editor = _text_dialog(
        parent, "Add context", "Paste or type context", "", "Add to draft", read_only=False
    )
    try:
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return editor_text(editor)
        return None
    finally:
        dialog.deleteLater()


def _text_dialog(parent, title, description, content, action, *, read_only, opt_in=None):
    dialog = QDialog(parent)
    dialog.setWindowTitle(title)
    dialog.resize(560, 400)
    layout = QVBoxLayout(dialog)
    label = plain_label(description)
    label.setWordWrap(True)
    layout.addWidget(label)
    editor = QPlainTextEdit(content)
    editor.setAccessibleName("Content preview" if read_only else "Context")
    editor.setReadOnly(read_only)
    layout.addWidget(editor, 1)

    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    confirm = buttons.addButton(action, QDialogButtonBox.ButtonRole.AcceptRole)
    cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
    confirm.setAutoDefault(False)
    cancel.setDefault(True)
    if opt_in is not None:
        checkbox = QCheckBox(opt_in)
        checkbox.setObjectName("reviewOptIn")
        confirm.setEnabled(False)
        checkbox.toggled.connect(confirm.setEnabled)
        layout.addWidget(checkbox)
    confirm.clicked.connect(dialog.accept)
    cancel.clicked.connect(dialog.reject)
    layout.addWidget(buttons, alignment=Qt.AlignmentFlag.AlignRight)
    return dialog, editor
