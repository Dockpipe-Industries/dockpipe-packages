"""Conversation activity, child steering, approvals, and questions."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ui_activity import ActivityList, ITEM_DATA
from ui_approval import ApprovalDialog
from ui_common import (
    STOPPABLE_STATUSES,
    plain_label,
    provider_name,
    reported_cost_label,
    status_label,
    context_window_label,
    usage_label,
    usage_subset_label,
    usage_tooltip,
    worker_label,
)
from ui_composer import _text_dialog, editor_text
from ui_question import QuestionDialog


class RunPanel(QWidget):
    """Present the conversation's runs and resolve actions against current state."""

    execute = Signal(str, object)
    answer = Signal(str, str, str, str)
    answer_fields = Signal(str, str, object)
    delegate = Signal()

    def __init__(self):
        super().__init__()
        self._providers = {}
        self._runs = {}
        self._conversation = None
        self._request_keys = set()
        self._approval_dialog = None
        self._question_dialog = None
        self._question_key = None
        self._title = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        heading = QHBoxLayout()
        heading.addWidget(plain_label("Activity", "threadTitle"), 1)
        self.delegate_button = QPushButton("Delegate…")
        self.delegate_button.clicked.connect(self.delegate.emit)
        heading.addWidget(self.delegate_button)
        layout.addLayout(heading)
        self.worker_status = plain_label("", "muted")
        self.worker_status.setWordWrap(True)
        self.worker_status.hide()
        layout.addWidget(self.worker_status)

        self.runs = ActivityList(("Agent", "Status", "Tokens", "Cost (USD)"))
        self.runs.setAccessibleName("Conversation runs")
        self.runs.setMinimumHeight(74)
        self.runs.setMaximumHeight(124)
        self.runs.currentItemChanged.connect(self._update_actions)
        layout.addWidget(self.runs, 1)

        self.details = plain_label("", "muted")
        layout.addWidget(self.details)
        self.token_details = plain_label("", "muted")
        self.token_details.setWordWrap(True)
        self.token_details.setAccessibleName("Token details and context window")
        layout.addWidget(self.token_details)

        actions = QHBoxLayout()
        self.review = QPushButton("Review decision…")
        self.review.clicked.connect(self._review)
        self.answer_button = QPushButton("Answer question…")
        self.answer_button.clicked.connect(self._answer_question)
        self.steer = QPushButton("Steer…")
        self.steer.clicked.connect(self._steer)
        self.stop = QPushButton("Stop selected")
        self.stop.clicked.connect(self._stop)
        for button in (self.review, self.answer_button, self.steer, self.stop):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self._update_actions()

    def update_runs(self, conversation,
        runs,
        providers,
        can_delegate,
        worker_options,
        budget_message,
    ):
        """Refresh available actions and return whether a new request arrived."""
        self.review.setEnabled(True)
        self.answer_button.setEnabled(True)
        self._conversation = conversation.get("id")
        self._title = conversation.get("title", "")
        self._providers = providers
        self._runs = {run["id"]: run for run in runs}
        rows = []
        for run in runs:
            name = provider_name(providers, run["provider"])
            kind = worker_label(run) if run.get("parent") else "Turn"
            if run.get("detached_review"):
                kind = "Detached review"
            elif run.get("source") == "unsent_compact":
                kind = "Unsent context compaction"
            elif run.get("source") == "compact":
                kind = "Context compaction"
            elif run.get("source") == "review":
                kind = "Read-only review"
            elif run.get("source") == "summary":
                kind = "Worker synthesis"
            elif run.get("source") == "unsent_summary":
                kind = "Unsent synthesis"
            elif not run.get("parent") and run.get("read_only") and run.get("source") in ("prompt", "fork"):
                kind = "Read-only turn"
            values = (
                f"{name} · {kind}",
                status_label(run.get("status")),
                usage_label(run),
                reported_cost_label(run),
            )
            rows.append((run["id"], values))
        self.runs.replace_rows(rows)
        for index in range(self.runs.topLevelItemCount()):
            item = self.runs.topLevelItem(index)
            run = self._runs.get(item.data(0, ITEM_DATA), {})
            item.setToolTip(2, usage_tooltip(run))
            if item.text(3) == "—":
                item.setToolTip(3, "No cost reported for this run.")
            else:
                item.setToolTip(3, "Provider estimate for this run, rounded to the nearest millionth of a US dollar. Actual charges may differ.")
        self.delegate_button.setEnabled(can_delegate and bool(worker_options) and not budget_message)
        self.worker_status.setText(budget_message or "")
        self.worker_status.setVisible(bool(budget_message))
        self._update_actions()

        requests = []
        for run in runs:
            status = run["status"]
            approval_id = run.get("approval_id")
            question_id = run.get("question_id")
            if status == "approval" and approval_id:
                requests.append(("approval", run["id"], approval_id))
            elif status == "question" and question_id:
                requests.append(("question", run["id"], question_id))
        new_request = next((key for key in requests if key not in self._request_keys), None)
        self._request_keys = set(requests)
        if self._approval_dialog is not None:
            reviewed = self._runs.get(self._approval_dialog.run_id, {})
            if not self._approval_dialog.matches(self._conversation, reviewed):
                self._approval_dialog.expire()
        if self._question_dialog is not None:
            self._question_dialog.verify(self._runs.get(self._question_key[1], {}))
        if new_request:
            self.select_run(new_request[1])
            return True
        return False

    def select_run(self, run_id):
        """Select a run by persisted identity within the current conversation."""
        for index in range(self.runs.topLevelItemCount()):
            item = self.runs.topLevelItem(index)
            if item.data(0, ITEM_DATA) == run_id:
                self.runs.setCurrentItem(item)
                return True
        return False

    def _selected_run(self):
        item = self.runs.currentItem()
        return self._runs.get(item.data(0, ITEM_DATA), {}) if item else {}

    def _update_actions(self, *_):
        run = self._selected_run()
        status = run.get("status")
        provider = self._providers.get(run.get("provider"), {})
        capabilities = provider.get("capabilities", [])
        self.review.setVisible(bool(run.get("approval_id")) and status == "approval")
        self.answer_button.setVisible(bool(run.get("question_id")) and status == "question")
        question_fields = run.get("question_fields") or ()
        self.answer_button.setText("Answer questions…" if len(question_fields) > 1 else "Answer question…")
        fixed_scope = run.get("source") in ("review", "compact") or run.get("detached_review")
        self.steer.setVisible("steer" in capabilities and status == "running" and not fixed_scope)
        self.stop.setVisible(status in STOPPABLE_STATUSES)
        if status == "approval":
            details = "Review the request to see the action and its scope."
        elif status == "question":
            details = "Review the question before sending your answer."
        elif run.get("parent"):
            objective = " ".join((run.get("objective") or "").split())
            details = self.details.fontMetrics().elidedText(objective, Qt.TextElideMode.ElideRight, self.width())
        else:
            details = ""
        if run.get("rate_limit_reached"):
            details = (details + " Provider reported an account limit.").strip()
        self.details.setText(details)
        self.details.setVisible(bool(details))
        token_details = "\n".join(filter(None, (usage_subset_label(run), context_window_label(run))))
        self.token_details.setText(token_details)
        self.token_details.setToolTip(usage_tooltip(run))
        self.token_details.setVisible(bool(token_details))

    def suspend_requests(self):
        """Prevent decisions when a live snapshot cannot be verified."""
        if self._approval_dialog is not None:
            self._approval_dialog.expire()
        self.review.setEnabled(False)
        self.answer_button.setEnabled(False)
        if self._question_dialog is not None:
            self._question_dialog.suspend()

    def verify_question(self, run):
        dialog = self._question_dialog
        return dialog is not None and dialog.verify(run)

    def _review(self):
        run = self._selected_run()
        if self._approval_dialog is not None or run.get("status") != "approval":
            return
        if not run.get("approval_id") or not self.review.isEnabled():
            return

        name = provider_name(self._providers, run.get("provider"))
        dialog = ApprovalDialog(name, self._conversation, self._title, run, self)
        self._approval_dialog = dialog
        try:
            decision = dialog.exec()
            if decision not in (QDialog.DialogCode.Accepted, ApprovalDialog.DENIED):
                return
            if dialog.matches(self._conversation, self._runs.get(dialog.run_id, {})):
                allow = decision == QDialog.DialogCode.Accepted
                if allow and not dialog.has_scope:
                    return
                self.execute.emit("decide", (dialog.run_id, dialog.request_id, allow))
        finally:
            self._approval_dialog = None
            dialog.deleteLater()

    def _answer_question(self):
        if self._question_dialog is not None or not self.answer_button.isEnabled():
            return
        run = self._selected_run()
        question_id = run.get("question_id")
        if run.get("status") != "question" or not question_id:
            return
        fields = run.get("question_fields")
        if fields is None:
            if not run.get("question_text") or not isinstance(run.get("question_options"), list):
                return
        elif not self._valid_question_fields(fields):
            return

        run_id = run["id"]
        name = provider_name(self._providers, run.get("provider"))
        dialog = QuestionDialog(name, self._title, run, self)
        dialog.answer.connect(lambda choice, text: self.answer.emit(run_id, question_id, choice, text))
        dialog.answers.connect(lambda answers: self.answer_fields.emit(run_id, question_id, answers))
        self._question_dialog = dialog
        self._question_key = ("question", run_id, question_id)
        try:
            dialog.exec()
        finally:
            self._question_dialog = None
            self._question_key = None

    @staticmethod
    def _valid_question_fields(fields):
        if not isinstance(fields, list) or not 1 <= len(fields) <= 8:
            return False
        identifiers = set()
        for field in fields:
            if not isinstance(field, dict):
                return False
            identifier = field.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in identifiers:
                return False
            if not isinstance(field.get("text"), str) or not field["text"]:
                return False
            if not isinstance(field.get("options"), list):
                return False
            allow_other = field.get("allow_other", False)
            if not isinstance(allow_other, bool) or (allow_other and not field["options"]):
                return False
            identifiers.add(identifier)
        return len(fields) > 1 or fields[0].get("allow_other") is True

    def finish_answer(self, run_id, question_id, *, submitted=False, pending=False):
        """Update only the dialog that holds the answer to this question."""
        dialog = self._question_dialog
        if dialog is None or self._question_key != ("question", run_id, question_id):
            return

        if pending:
            dialog.submission_failed()
        else:
            dialog.expire()
            if submitted:
                self._question_dialog = None
                self._question_key = None
                dialog.accept()

    def _steer(self):
        run = self._selected_run()
        if not run:
            return
        dialog, editor = _text_dialog(
            self, "Steer agent", "Send additional instructions to this run.", "", "Send instructions", read_only=False,
        )
        provider = self._providers.get(run["provider"], {})
        attachments = None
        if "image_steer" in provider.get("capabilities", ()):
            attachments = QCheckBox("Include images with these instructions")
            dialog.layout().insertWidget(dialog.layout().count() - 1, attachments)
            buttons = dialog.findChild(QDialogButtonBox)
            send = next(
                button for button in buttons.buttons()
                if buttons.buttonRole(button) == QDialogButtonBox.ButtonRole.AcceptRole
            )
            attachments.toggled.connect(
                lambda enabled: send.setText("Choose images…" if enabled else "Send instructions")
            )
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            text = editor_text(editor)
            with_images = attachments is not None and attachments.isChecked()
        finally:
            dialog.deleteLater()
        if text.strip():
            operation = "steer_images" if with_images else "steer"
            self.execute.emit(operation, (run["id"], text))

    def _stop(self):
        run = self._selected_run()
        if run.get("id"):
            self.execute.emit("cancel", (run["id"],))
