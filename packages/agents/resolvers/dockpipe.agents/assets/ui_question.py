"""Temporary review and confirmation for a single provider question."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QDialog, QDialogButtonBox, QPlainTextEdit, QStackedWidget, QVBoxLayout, QWidget

from ui_common import plain_label


MAX_ANSWER_BYTES = 4096


class QuestionDialog(QDialog):
    """Collect a non-secret answer and send it only after an explicit review."""

    answer = Signal(str, str)

    def __init__(self, name, conversation, run, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Answer agent question")
        self.resize(560, 440)
        self._expired = False
        self._reviewed = None
        self._submitting = False
        self._submission_failed = False

        layout = QVBoxLayout(self)
        heading = plain_label(f"{name} · {conversation}", "threadTitle")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        layout.addWidget(plain_label("Question"))
        prompt = QPlainTextEdit(run["question_text"])
        prompt.setReadOnly(True)
        prompt.setAccessibleName("Agent question")
        layout.addWidget(prompt, 1)

        layout.addWidget(plain_label("Your answer"))
        self.pages = QStackedWidget()
        self.entry = QWidget()
        entry_layout = QVBoxLayout(self.entry)
        entry_layout.setContentsMargins(0, 0, 0, 0)
        options = run["question_options"]
        self.choices = None
        self.editor = None
        if options:
            self.choices = QComboBox()
            self.choices.setAccessibleName("Choose one answer")
            self.choices.setPlaceholderText("Choose one answer")
            for option in options:
                self.choices.addItem(option["label"], option["id"])
            self.choices.setCurrentIndex(-1)
            self.options = options
            entry_layout.addWidget(self.choices)
            self.description = plain_label("", "muted")
            self.description.setWordWrap(True)
            entry_layout.addWidget(self.description)
            self.choices.currentIndexChanged.connect(self._update_choice)
        else:
            self.editor = QPlainTextEdit()
            self.editor.setAccessibleName("Answer text")
            self.editor.setPlaceholderText("Answer the question without including secrets")
            self.editor.textChanged.connect(self._update_controls)
            entry_layout.addWidget(self.editor)
        self.pages.addWidget(self.entry)

        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName("Review the answer before sending")
        self.pages.addWidget(self.preview)
        layout.addWidget(self.pages, 1)

        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QDialogButtonBox()
        self.review_button = buttons.addButton("Review answer…", QDialogButtonBox.ButtonRole.ActionRole)
        self.review_button.clicked.connect(self._review)
        self.back_button = buttons.addButton("Back", QDialogButtonBox.ButtonRole.ActionRole)
        self.back_button.clicked.connect(self._edit)
        self.send_button = buttons.addButton("Send answer", QDialogButtonBox.ButtonRole.AcceptRole)
        self.send_button.clicked.connect(self._submit)
        later = buttons.addButton("Review later", QDialogButtonBox.ButtonRole.RejectRole)
        later.clicked.connect(self.reject)
        for button in (self.review_button, self.back_button, self.send_button):
            button.setAutoDefault(False)
        later.setDefault(True)
        layout.addWidget(buttons)
        self._update_controls()
        (self.choices if options else self.editor).setFocus()

    def expire(self):
        """Disable submission and erase the local answer if the question changes."""
        if self._expired:
            return

        self._expired = True
        self._reviewed = None
        self.preview.clear()
        if self.editor is not None:
            self.editor.clear()
        if self.choices is not None:
            self.choices.setCurrentIndex(-1)
        self.entry.setEnabled(False)
        self._update_controls()

    def submission_failed(self):
        """Restore confirmation for the same pending question after a failed send."""
        if self._expired:
            return

        self._submitting = False
        self._submission_failed = True
        self._update_controls()

    def _update_choice(self, index):
        description = self.options[index].get("description") if index >= 0 else ""
        self.description.setText(description or "")
        self._update_controls()

    def _selection(self):
        if self.choices is not None:
            return self.choices.currentData() or "", ""
        return "", self.editor.toPlainText()

    def _valid_answer(self, choice, text):
        if self.choices is not None:
            return bool(choice)
        return bool(text.strip()) and "\0" not in text and len(text.encode("utf-8")) <= MAX_ANSWER_BYTES

    def _update_controls(self):
        reviewing = self.pages.currentWidget() is self.preview
        choice, text = self._selection()
        valid = not self._expired and self._valid_answer(choice, text)
        self.review_button.setVisible(not reviewing)
        self.review_button.setEnabled(valid)
        self.back_button.setVisible(reviewing)
        self.back_button.setEnabled(not self._expired and not self._submitting)
        self.send_button.setVisible(reviewing)
        self.send_button.setEnabled(reviewing and valid and not self._submitting)

        message = ""
        if self._expired:
            message = "This question is no longer active."
        elif self._submission_failed:
            message = "The answer could not be submitted. Try sending it again."
        elif reviewing:
            message = "The reviewed answer will be sent to the provider."
        elif self.editor is not None:
            count = len(text.encode("utf-8"))
            message = f"{count:,} / {MAX_ANSWER_BYTES:,} UTF-8 bytes"
        self.status.setText(message)

    def _review(self):
        choice, text = self._selection()
        if self._expired or not self._valid_answer(choice, text):
            return

        self._reviewed = (choice, text)
        self.preview.setPlainText(self.choices.currentText() if choice else text)
        self.pages.setCurrentWidget(self.preview)
        self._update_controls()
        self.send_button.setFocus()

    def _edit(self):
        self._reviewed = None
        self._submission_failed = False
        self.preview.clear()
        self.pages.setCurrentWidget(self.entry)
        self._update_controls()
        (self.choices if self.choices is not None else self.editor).setFocus()

    def _submit(self):
        choice, text = self._selection()
        if self._expired or self._submitting or self.pages.currentWidget() is not self.preview:
            return
        if self._reviewed != (choice, text) or not self._valid_answer(choice, text):
            self._edit()
            return

        self._submitting = True
        self._submission_failed = False
        self._update_controls()
        self.answer.emit(choice, text)
