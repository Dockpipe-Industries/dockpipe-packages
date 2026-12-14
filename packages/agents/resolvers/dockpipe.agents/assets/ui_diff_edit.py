"""Review a single file operation without blocking Qt during Dockpipe I/O."""

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFontDatabase, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QPlainTextEdit,
    QVBoxLayout,
)

from ui_common import plain_label
from ui_composer import begin_file_read
from ui_diff_highlight import DiffHighlighter


class DiffEditDialog(QDialog):
    def __init__(self, parent, reverse, prepare, save, *, origin):
        super().__init__(parent)
        self.action = "Revert" if reverse else "Apply"
        self.setWindowTitle(f"{self.action} file changes")
        self.resize(660, 500)
        self.save = save
        self.review = None
        self.failure_message = ""
        self.pending = None
        self.writing = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._finish)

        layout = QVBoxLayout(self)
        self.origin = plain_label(origin)
        self.origin.setWordWrap(True)
        layout.addWidget(self.origin)
        self.status = plain_label("Checking the current file with Dockpipe Files…")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        navigation = QHBoxLayout()
        self.summary = plain_label("")
        self.summary.hide()
        navigation.addWidget(self.summary)
        navigation.addStretch()
        self.jump = QComboBox()
        self.jump.setAccessibleName("Jump to a hunk in the reviewed file")
        self.jump.setToolTip("Jump without changing which hunks will be saved.")
        self.jump.activated.connect(self._jump_to_hunk)
        self.jump.hide()
        navigation.addWidget(self.jump)
        layout.addLayout(navigation)
        self.diff = QPlainTextEdit()
        self.diff.setReadOnly(True)
        self.diff.setAccessibleName("Changes to save")
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.highlighter = DiffHighlighter(self.diff, reviewed_file=True)
        layout.addWidget(self.diff)
        self.consent = QCheckBox("Save these changes to the workspace file on disk.")
        self.consent.setEnabled(False)
        layout.addWidget(self.consent)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.buttons.rejected.connect(self.reject)
        self.commit = self.buttons.addButton(f"{self.action} changes", QDialogButtonBox.ButtonRole.ActionRole)
        self.commit.setAutoDefault(False)
        self.commit.setEnabled(False)
        self.consent.toggled.connect(self.commit.setEnabled)
        self.commit.clicked.connect(self._save)
        layout.addWidget(self.buttons)
        self._start(prepare, None)

    def _start(self, operation, argument):
        try:
            self.pending = begin_file_read(operation, argument)
        except ValueError as error:
            self._stop(str(error))
            return
        self.timer.start(60)

    def _stop(self, message):
        self.writing = False
        self.failure_message = message
        self.status.setText(message)
        self.consent.hide()
        self.buttons.clear()
        self.buttons.addButton(QDialogButtonBox.StandardButton.Close)

    def _finish(self):
        if not self.pending.done():
            return
        self.timer.stop()
        try:
            result = self.pending.result()
        except (OSError, ValueError) as error:
            self._stop(str(error))
            return
        if self.writing:
            self.writing = False
            self.accept()
            return
        self.review = result
        edit = self.review.edit
        scope = "all displayed changes"
        if self.review.hunk is not None:
            scope = f"only hunk {self.review.hunk} in this file"
            self.setWindowTitle(f"{self.action} one hunk")
        if edit.action == "move_edit":
            self.setWindowTitle(f"{self.action} · Move and edit file")
            self.status.setText(
                f"Move {edit.path} to {edit.destination} and edit it?\n"
                "Dockpipe Files moves first, then writes. If the write fails, the file stays at the destination."
            )
            self.consent.setText("Move this file and save all displayed changes at the destination.")
            self.commit.setText("Move and edit")
        elif edit.action == "rename":
            self.setWindowTitle(f"{self.action} · Rename file")
            self.status.setText(
                f"Rename {edit.path} to {edit.destination}?\n"
                "The diff has no original content. This moves the current file without overwriting another file."
            )
            self.consent.setText("Move the current workspace file to the displayed destination.")
            self.commit.setText("Rename file")
        elif edit.action == "delete":
            self.setWindowTitle(f"{self.action} · Delete file")
            self.status.setText(
                f"Delete {edit.path} from disk?\n"
                "This removes the entire file without using the trash. Check for unsaved edits."
            )
            self.consent.setText("Delete the entire workspace file shown here.")
            self.commit.setText("Delete file")
        elif edit.action == "create":
            self.setWindowTitle(f"{self.action} · Create file")
            self.status.setText(
                f"Create {edit.path} on disk?\n"
                "Dockpipe Files uses its default permissions and will refuse an existing path."
            )
            self.consent.setText("Create a new workspace file with the displayed contents.")
            self.commit.setText("Create file")
        else:
            self.status.setText(
                f"{self.action} {scope} · {edit.path}?\n"
                "Review the result below. Minus lines will be removed and plus lines added. "
                "Check for unsaved edits in other windows."
            )
        self.diff.setPlainText(edit.preview)
        self._index_preview()
        self.consent.setEnabled(True)

    def _index_preview(self):
        """Count only the prepared edit, in the direction about to be saved."""
        added = removed = 0
        headers = []
        block = self.diff.document().begin()
        while block.isValid():
            text = block.text()
            if text.startswith("@@ "):
                headers.append(block.blockNumber())
            elif headers and text.startswith("+"):
                added += 1
            elif headers and text.startswith("-"):
                removed += 1
            block = block.next()
        if not headers:
            return
        self.summary.setText(f"Lines added · {added}    Lines removed · {removed}")
        self.summary.show()
        if len(headers) > 1:
            self.jump.addItem("Jump to hunk…")
            for index, number in enumerate(headers, 1):
                self.jump.addItem(f"Hunk {index} of {len(headers)}", number)
            self.jump.show()

    def _jump_to_hunk(self, index):
        number = self.jump.itemData(index)
        if number is None:
            return
        block = self.diff.document().findBlockByNumber(number)
        cursor = QTextCursor(block)
        self.diff.setTextCursor(cursor)
        self.diff.centerCursor()
        self.diff.setFocus()
        self.jump.setCurrentIndex(0)

    def _save(self):
        if self.writing or not self.review or not self.consent.isChecked():
            return
        try:
            operation = self.save()
        except ValueError as error:
            self._stop(str(error))
            return
        self.writing = True
        self.consent.setEnabled(False)
        self.commit.setEnabled(False)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setEnabled(False)
        self.status.setText("Saving the reviewed file through Dockpipe Files…")
        self._start(operation, self.review)

    def reject(self):
        if not self.writing:
            self.timer.stop()
            super().reject()
