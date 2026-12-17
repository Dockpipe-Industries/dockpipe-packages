"""Choose the native code-review scope before confirming a provider call."""

from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLineEdit, QPlainTextEdit, QVBoxLayout

import backend
from ui_common import plain_label
from ui_composer import editor_text


class CodeReviewDialog(QDialog):
    """Collect an explicit scope without starting a provider turn."""

    def __init__(self, parent, *, allow_detached=False):
        super().__init__(parent)
        self.setWindowTitle("Choose code review scope")
        self.resize(560, 380)
        self.target = None
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label("Review scope"))
        self.scope = QComboBox()
        self.scope.setAccessibleName("Review scope")
        self.scope.setPlaceholderText("Choose what to review")
        self.scope.addItem("Uncommitted changes", "uncommittedChanges")
        self.scope.addItem("Changes against a base branch", "baseBranch")
        self.scope.addItem("Changes in a commit", "commit")
        self.scope.addItem("Custom instructions", "custom")
        self.scope.setCurrentIndex(-1)
        layout.addWidget(self.scope)
        self.detached = QCheckBox("Review in a new chat using a copy of the read-only thread")
        self.detached.setVisible(allow_detached)
        layout.addWidget(self.detached)

        self.scope_note = plain_label("", "muted")
        self.scope_note.setWordWrap(True)
        layout.addWidget(self.scope_note)
        self.detail_label = plain_label("")
        layout.addWidget(self.detail_label)
        self.detail = QLineEdit()
        self.detail.setClearButtonEnabled(True)
        layout.addWidget(self.detail)
        self.instructions = QPlainTextEdit()
        self.instructions.setAccessibleName("Custom review instructions")
        self.instructions.setPlaceholderText("Describe what to review")
        layout.addWidget(self.instructions, 1)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        layout.addStretch()

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.review_button = buttons.addButton("Review scope…", QDialogButtonBox.ButtonRole.ActionRole)
        self.review_button.setAutoDefault(False)
        self.review_button.clicked.connect(self._validate)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setDefault(True)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.scope.currentIndexChanged.connect(self._update_scope)
        self.detail.textChanged.connect(self.status.clear)
        self.instructions.textChanged.connect(self.status.clear)
        self._update_scope()

    def _update_scope(self):
        kind = self.scope.currentData()
        self.detail.clear()
        self.instructions.clear()
        self.status.clear()
        show_detail = kind in ("baseBranch", "commit")
        self.detail_label.setVisible(show_detail)
        self.detail.setVisible(show_detail)
        self.instructions.setVisible(kind == "custom")
        self.review_button.setEnabled(kind is not None)
        if show_detail:
            label = "Base branch" if kind == "baseBranch" else "Full commit SHA"
            self.detail_label.setText(label)
            self.detail.setAccessibleName(label)
            self.detail.setPlaceholderText(label)
        untracked = kind == "uncommittedChanges"
        self.scope_note.setText("Includes staged, unstaged, and untracked files." if untracked else "")
        self.scope_note.setVisible(untracked)

    def _validate(self):
        kind = self.scope.currentData()
        if kind is None:
            return
        target = {"type": kind}
        if kind == "baseBranch":
            target["branch"] = self.detail.text()
        elif kind == "commit":
            target["sha"] = self.detail.text()
        elif kind == "custom":
            target["instructions"] = editor_text(self.instructions)
        try:
            self.target = backend.validate_review_target(target)
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.accept()


def review_scope_text(target):
    """Describe the validated scope, including the exact selected input."""
    kind = target["type"]
    if kind == "uncommittedChanges":
        return "Uncommitted changes · Staged, unstaged, and untracked files"
    if kind == "baseBranch":
        return f"Changes against base branch · {target['branch']}"
    if kind == "commit":
        return f"Changes in commit · {target['sha']}"
    return f"Custom instructions\n{target['instructions']}"
