"""Temporary review and confirmation for a provider's questions."""

from copy import deepcopy
import re

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QPlainTextEdit, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

from ui_common import RequestContext, plain_label, review_escapes, worker_label
from ui_question_field import QuestionField


def _inspectable_text(text):
    """Reveal nonprinting characters and spaces at line boundaries."""
    escapes = review_escapes(text)
    edges = re.compile(r"^ +|(?<! ) +$", re.MULTILINE)
    if not escapes and not edges.search(text):
        return ""
    if not escapes:
        escapes = str.maketrans({"\\": "\\\\"})
    return edges.sub(lambda match: r"\u0020" * len(match.group()), text.translate(escapes))


class QuestionDialog(QDialog):
    """Review all required, non-secret answers before a single submission."""

    answer = Signal(str, str)
    answers = Signal(object)

    def __init__(self, name, conversation, run, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        questions = run.get("question_fields") or ()
        self._form_response = bool(questions)
        self._multiple = len(questions) > 1
        self.setWindowTitle("Answer agent questions" if self._multiple else "Answer agent question")
        if self._multiple:
            # Fit two expanded answers on a desktop while retaining the
            # scroll area on smaller displays and for longer forms.
            available = self.screen().availableGeometry()
            self.resize(min(620, available.width() - 40), min(680, available.height() - 80))
        else:
            self.resize(560, 440)
        self._identity = deepcopy(self._request_identity(run))
        self._verified = True
        self._expired = False
        self._reviewed = None
        self._submitting = False
        self._submission_failed = False
        self.fields = []

        layout = QVBoxLayout(self)
        provider = f"{name} · {worker_label(run)}" if run.get("parent") else name
        self.heading = RequestContext(f"{provider} · {conversation}", "Provider and conversation", lines=2)
        layout.addWidget(self.heading)
        self.origin = RequestContext.for_run(run["conversation"], run, run["question_id"], "Question origin")
        layout.addWidget(self.origin)
        self.question_body = QWidget()
        body = QVBoxLayout(self.question_body)
        body.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.question_body, 1)
        self.pages = QStackedWidget()
        self._prompt_widgets = []

        if self._form_response:
            body.addWidget(plain_label("Provider questions" if self._multiple else "Provider question"))
            self.entry = self._form(questions)
        else:
            body.addWidget(plain_label("Question"))
            prompt = QPlainTextEdit(run["question_text"])
            prompt.setReadOnly(True)
            prompt.setTabChangesFocus(True)
            prompt.setAccessibleName("Agent question")
            self._prompt_widgets.append(prompt)
            body.addWidget(prompt, 1)
            body.addWidget(plain_label("Your answer"))
            question = {"id": "", "text": run["question_text"], "options": run["question_options"]}
            self.entry = self._input(question, "Answer")

        primary = self.fields[0]
        self.choices = primary.choices if not self._form_response else None
        self.editor = primary.editor if not self._form_response else None
        self.description = primary.description if not self._form_response else None
        self.pages.addWidget(self.entry)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setUndoRedoEnabled(False)
        self.preview.setTabChangesFocus(True)
        preview_label = "Review the answers before sending" if self._multiple else "Review the answer before sending"
        self.preview.setAccessibleName(preview_label)
        self.pages.addWidget(self.preview)
        body.addWidget(self.pages, 1)
        self._review_text = ""
        self._escaped_text = ""
        self.show_hidden = QCheckBox("Show hidden characters")
        self.show_hidden.setToolTip("Show Unicode escapes and double literal backslashes in this review only.")
        self.show_hidden.toggled.connect(self._display_review)
        self.show_hidden.hide()
        body.addWidget(self.show_hidden)

        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.defer_notice = plain_label(
            "Review later clears your entries and leaves the request pending.", "muted"
        )
        self.defer_notice.setWordWrap(True)
        layout.addWidget(self.defer_notice)
        buttons = QDialogButtonBox()
        self.incomplete_button = buttons.addButton("First incomplete", QDialogButtonBox.ButtonRole.ActionRole)
        self.incomplete_button.setAccessibleName("Go to the first incomplete answer")
        self.incomplete_button.clicked.connect(self._focus_incomplete)
        review_label = "Review answers…" if self._multiple else "Review answer…"
        self.review_button = buttons.addButton(review_label, QDialogButtonBox.ButtonRole.ActionRole)
        self.review_button.clicked.connect(self._review)
        self.back_button = buttons.addButton("Back", QDialogButtonBox.ButtonRole.ActionRole)
        self.back_button.clicked.connect(self._edit)
        send_label = "Send answers" if self._multiple else "Send answer"
        # An AcceptRole button can become the default when shown, causing
        # Enter in the preview to send answers without choosing Send.
        self.send_button = buttons.addButton(send_label, QDialogButtonBox.ButtonRole.ActionRole)
        self.send_button.clicked.connect(self._submit)
        self.dismiss_button = buttons.addButton("Review later", QDialogButtonBox.ButtonRole.RejectRole)
        self.dismiss_button.clicked.connect(self.reject)
        # Return in a choice field must never submit or discard the form.
        for button in buttons.buttons():
            button.setAutoDefault(False)
            button.setDefault(False)
        layout.addWidget(buttons)
        self.finished.connect(self.expire)
        self._update_controls()
        primary.focus_input()

    def _input(self, question, label):
        field = QuestionField(question, label, count_bytes=self._form_response)
        field.changed.connect(self._update_controls)
        self.fields.append(field)
        return field

    def _form(self, questions):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setAccessibleName("Provider question form")
        widget = QWidget()
        layout = QVBoxLayout(widget)
        for index, question in enumerate(questions, start=1):
            label = question.get("header") or f"Question {index}"
            title = plain_label(label, "threadTitle")
            title.setWordWrap(True)
            layout.addWidget(title)
            prompt = plain_label(question["text"])
            prompt.setWordWrap(True)
            layout.addWidget(prompt)
            self._prompt_widgets.extend((title, prompt))
            layout.addWidget(self._input(question, label))
        layout.addStretch()
        scroll.setWidget(widget)
        return scroll

    @staticmethod
    def _request_identity(run):
        return (
            run.get("conversation"), run.get("id"), run.get("provider"), run.get("parent"),
            run.get("question_id"), run.get("question_text"), run.get("question_options"),
            run.get("question_fields"), run.get("status_revision"),
        )

    def verify(self, run):
        """A changed prompt or option invalidates even a reused question ID."""
        if self._expired:
            return False
        if run.get("status") != "question" or self._identity != self._request_identity(run):
            self.expire()
            return False
        if not self._verified:
            self._verified = True
            self._update_controls()
        return True

    def suspend(self):
        """Keep the user's draft during a temporary loss of request state."""
        self._verified = False
        self._submitting = False
        self._update_controls()

    def expire(self, *_):
        """Disable submission and erase all reviewed and entered answers."""
        if self._expired:
            return

        self._expired = True
        self._identity = None
        self._reviewed = None
        self.question_body.hide()
        self._clear_review()
        for widget in self._prompt_widgets:
            widget.clear()
        for field in self.fields:
            field.expire()
        self.entry.setEnabled(False)
        self.dismiss_button.setText("Close")
        self._update_controls()
        if self.isVisible():
            self.dismiss_button.setFocus()
            self.resize(self.width(), self.sizeHint().height())

    def submission_failed(self):
        """Restore confirmation for the same pending question after a failed send."""
        if self._expired:
            return

        self._submitting = False
        self._submission_failed = True
        self._update_controls()

    def _selections(self):
        return tuple(field.selection() for field in self.fields)

    def _answer_count(self, selections):
        return sum(field.valid(*selection) for field, selection in zip(self.fields, selections))

    def _focus_incomplete(self):
        if self._expired or not self._multiple or self.pages.currentWidget() is not self.entry:
            return
        for field in self.fields:
            if not field.valid(*field.selection()):
                field.focus_input()
                self.entry.ensureWidgetVisible(field, 12, 40)
                return

    def _update_controls(self):
        reviewing = self.pages.currentWidget() is self.preview
        answered = self._answer_count(self._selections())
        valid = not self._expired and answered == len(self.fields)
        self.defer_notice.setVisible(not self._expired and not self._submitting)
        self.incomplete_button.setVisible(self._multiple and not reviewing and not self._expired and not valid)
        self.review_button.setVisible(not reviewing and not self._expired)
        self.review_button.setEnabled(valid)
        self.back_button.setVisible(reviewing and not self._expired)
        self.back_button.setEnabled(not self._expired and not self._submitting)
        self.send_button.setVisible(reviewing and not self._expired)
        self.send_button.setEnabled(reviewing and valid and self._verified and not self._submitting)

        message = ""
        if self._expired:
            message = "This question is no longer active."
        elif not self._verified:
            message = "Could not verify this question. Sending is paused until it can be checked again."
        elif self._submission_failed:
            message = "The answers could not be submitted. Try sending them again." if self._multiple else (
                "The answer could not be submitted. Try sending it again."
            )
        elif reviewing:
            message = "The reviewed answers will be sent together." if self._multiple else (
                "The reviewed answer will be sent to the provider."
            )
            if self.show_hidden.isChecked():
                message += " Unicode escapes and doubled backslashes are for display only."
        elif self._multiple:
            message = f"{answered} of {len(self.fields)} questions answered"
        elif self.editor is not None:
            message = self.fields[0].byte_count_text()
        self.status.setText(message)

    def _review(self):
        selections = self._selections()
        if self._expired or self._answer_count(selections) != len(self.fields):
            return

        self._reviewed = selections
        entries = []
        for field, selection in zip(self.fields, selections):
            answer = field.visible_answer(*selection)
            if self._form_response:
                answer = f"{field.label}\n{field.prompt}\n\n{answer}"
            entries.append(answer)
        self._review_text = "\n\n".join(entries)
        self._escaped_text = _inspectable_text(self._review_text)
        self.show_hidden.setVisible(bool(self._escaped_text))
        self.pages.setCurrentWidget(self.preview)
        self._display_review()
        self.preview.setFocus()

    def _display_review(self):
        self.preview.setPlainText(self._escaped_text if self.show_hidden.isChecked() else self._review_text)
        self._update_controls()

    def _clear_review(self):
        self._review_text = ""
        self._escaped_text = ""
        self.show_hidden.hide()
        self.show_hidden.setChecked(False)
        self.preview.clear()

    def _edit(self):
        self._reviewed = None
        self._submission_failed = False
        self._clear_review()
        self.pages.setCurrentWidget(self.entry)
        self._update_controls()
        self.fields[0].focus_input()

    def _submit(self):
        if self._expired or not self._verified or self._submitting or self.pages.currentWidget() is not self.preview:
            return
        selections = self._selections()
        if self._reviewed != selections or self._answer_count(selections) != len(self.fields):
            self._edit()
            return

        self._submitting = True
        self._submission_failed = False
        self._update_controls()
        if self._form_response:
            answers = []
            for field, (choice, text) in zip(self.fields, selections):
                answer = {"id": field.field_id}
                if choice:
                    answer["choice"] = choice
                else:
                    answer["text"] = text
                answers.append(answer)
            self.answers.emit(answers)
        else:
            self.answer.emit(*selections[0])
