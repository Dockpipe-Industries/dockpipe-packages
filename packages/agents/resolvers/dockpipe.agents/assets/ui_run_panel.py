"""Conversation activity, child steering, approvals, and questions."""

from dataclasses import dataclass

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


@dataclass(frozen=True)
class SteeringScope:
    conversation: str
    run_id: str
    provider: str
    parent: str
    label: str
    supports_images: bool


@dataclass(frozen=True)
class PendingRequest:
    conversation: str
    run_id: str
    provider: str
    parent: str
    kind: str
    request_id: str


class RunPanel(QWidget):
    """Present the conversation's runs and resolve actions against current state."""

    execute = Signal(str, object)
    answer = Signal(str, str, str, str)
    answer_fields = Signal(str, str, object)
    delegate = Signal()
    request_selected = Signal()
    transcript_requested = Signal(str)

    def __init__(self):
        super().__init__()
        self._providers = {}
        self._runs = {}
        self._conversation = None
        self._request_keys = []
        self._pressed_request = None
        self._steer_scope = None
        self._expire_steer = None
        self._approval_dialog = None
        self._question_dialog = None
        self._question_key = None
        self._title = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        heading = QHBoxLayout()
        heading.addWidget(plain_label("Activity", "threadTitle"), 1)
        self.next_request = QPushButton("Next request")
        self.next_request.setToolTip("Select a pending approval or question without answering it.")
        self.next_request.clicked.connect(self._next_request)
        self.next_request.hide()
        heading.addWidget(self.next_request)
        self.delegate_button = QPushButton("Delegate…")
        self.delegate_button.clicked.connect(self.delegate.emit)
        heading.addWidget(self.delegate_button)
        layout.addLayout(heading)
        self.worker_status = plain_label("", "muted")
        self.worker_status.setWordWrap(True)
        self.worker_status.hide()
        layout.addWidget(self.worker_status)

        self.runs = ActivityList(
            ("Agent", "Status", "Tokens", "Cost (USD)"), compact_footer_label="Cost (USD) · ",
        )
        self.runs.header().setStretchLastSection(False)
        self._table_width = 0
        self.runs.setAccessibleName("Conversation runs")
        self.runs.setToolTip("Double-click a run or press Enter to follow its transcript.")
        self.runs.itemActivated.connect(self._open_transcript)
        self.runs.setMinimumHeight(74)
        self.runs.setMaximumHeight(124)
        self.runs.currentItemChanged.connect(self._update_actions)
        layout.addWidget(self.runs, 1)

        self.details = plain_label("", "muted")
        self.details.setWordWrap(True)
        layout.addWidget(self.details)
        self.token_details = plain_label("", "muted")
        self.token_details.setWordWrap(True)
        self.token_details.setAccessibleName("Token details and context window")
        layout.addWidget(self.token_details)

        actions = QHBoxLayout()
        self.review = QPushButton("Review decision…")
        self.answer_button = QPushButton("Answer question…")
        for button in (self.review, self.answer_button):
            button.pressed.connect(self._remember_request)
            button.clicked.connect(self._open_pressed_request)
        self.steer = QPushButton("Steer…")
        self.steer.clicked.connect(self._steer)
        self.stop = QPushButton("Stop run")
        self.stop.setAccessibleName("Stop selected run")
        self.stop.setToolTip("Stop only the selected run.")
        self.stop_tree = QPushButton("Stop tree")
        self.stop_tree.setToolTip("Stop this lead turn and all of its workers. Other turns keep running.")
        self._pressed_stop = None
        for button in (self.stop, self.stop_tree):
            button.pressed.connect(self._remember_stop)
            button.clicked.connect(self._stop)
        for button in (self.review, self.answer_button, self.steer, self.stop, self.stop_tree):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self._update_actions()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_runs()

    def _fit_runs(self):
        self.runs.set_compact(self.width() < self._table_width)

    def update_runs(self, conversation,
        runs,
        providers,
        can_delegate,
        worker_options,
        budget_message,
    ):
        """Refresh available actions and return whether a new request arrived."""
        self.review.setEnabled(True)
        self.next_request.setEnabled(True)
        self.steer.setEnabled(True)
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
        if self.runs.replace_rows(rows):
            self._table_width = self.runs.table_width(rows, "Provider name · Worker 99")
            self._fit_runs()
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
            key = self._request_key(run)
            if key:
                requests.append(key)
        new_request = next((key for key in requests if key not in self._request_keys), None)
        self._request_keys = requests
        self.next_request.setVisible(bool(requests))
        self.next_request.setText("Next request" if len(requests) > 1 else "Find request")
        if self._approval_dialog is not None:
            reviewed = self._runs.get(self._approval_dialog.run_id, {})
            if not self._approval_dialog.matches(self._conversation, reviewed):
                self._approval_dialog.expire()
        if self._question_dialog is not None:
            self._question_dialog.verify(self._runs.get(self._question_key[1], {}))
        if new_request:
            self.select_run(new_request.run_id)
            return True
        return False

    def _request_key(self, run):
        status = run.get("status")
        if status not in ("approval", "question"):
            return None
        request = run.get(f"{status}_id")
        if not request:
            return None
        return PendingRequest(
            self._conversation, run["id"], run["provider"], run.get("parent", ""), status, request,
        )

    def _next_request(self):
        if not self._request_keys:
            return
        current = self._request_key(self._selected_run())
        index = 0
        if current in self._request_keys:
            index = (self._request_keys.index(current) + 1) % len(self._request_keys)
        if self.select_run(self._request_keys[index].run_id):
            self.request_selected.emit()

    def _remember_request(self):
        self._pressed_request = self._request_key(self._selected_run())

    def _open_pressed_request(self):
        # A new worker request can take selection while the button is held.
        pressed = self._pressed_request
        self._pressed_request = None
        if not pressed or pressed != self._request_key(self._selected_run()):
            return
        if self.sender() is self.review:
            self._review()
        elif self.sender() is self.answer_button:
            self._answer_question()

    def select_run(self, run_id):
        """Select a run by persisted identity within the current conversation."""
        for index in range(self.runs.topLevelItemCount()):
            item = self.runs.topLevelItem(index)
            if item.data(0, ITEM_DATA) == run_id:
                self.runs.setCurrentItem(item)
                self.runs.scrollToItem(item)
                return True
        return False

    def _open_transcript(self, item, _column):
        identity = item.data(0, ITEM_DATA)
        if identity in self._runs:
            self.transcript_requested.emit(identity)

    def selected_run_id(self):
        return self._selected_run().get("id")

    def _selected_run(self):
        item = self.runs.currentItem()
        return self._runs.get(item.data(0, ITEM_DATA), {}) if item else {}

    def _update_actions(self, *_):
        run = self._selected_run()
        status = run.get("status")
        self.review.setVisible(bool(run.get("approval_id")) and status == "approval")
        self.answer_button.setVisible(bool(run.get("question_id")) and status == "question")
        question_fields = run.get("question_fields") or ()
        self.answer_button.setText("Answer questions…" if len(question_fields) > 1 else "Answer question…")
        scope = self._steering_scope()
        self.steer.setVisible(scope is not None)
        if self._expire_steer and self._steer_scope != scope:
            self._expire_steer()
        selected, tree = self._stop_targets(run)
        self.stop.setVisible(bool(selected))
        self.stop_tree.setVisible(bool(tree))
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
        self._pressed_request = None
        self.next_request.setEnabled(False)
        if self._approval_dialog is not None:
            self._approval_dialog.expire()
        self.steer.setEnabled(False)
        if self._expire_steer:
            self._expire_steer()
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

    def _steering_scope(self):
        run = self._selected_run()
        provider = self._providers.get(run.get("provider"), {})
        capabilities = provider.get("capabilities", ())
        if (
            run.get("status") != "running" or run.get("source") in ("review", "compact")
            or run.get("detached_review") or provider.get("error") or "steer" not in capabilities
        ):
            return None

        name = provider_name(self._providers, run["provider"])
        role = worker_label(run) if run.get("parent") else "Turn"
        access = "Read-only" if run.get("read_only") else "Workspace write"
        label = f"{name} · {role} · {access}\nRun {run['id']}"
        return SteeringScope(
            self._conversation, run["id"], run["provider"], run.get("parent", ""), label,
            "image_steer" in capabilities,
        )

    def _steer(self):
        scope = self._steering_scope()
        if scope is None or self._expire_steer or not self.steer.isEnabled():
            return
        dialog, editor = _text_dialog(
            self, "Steer agent", scope.label, "", "Send instructions", read_only=False,
        )
        editor.setAccessibleName("Additional instructions")
        warning = plain_label("This selection expired. Copy your instructions and reopen Steer.", "muted")
        warning.setWordWrap(True)
        warning.hide()
        dialog.layout().insertWidget(1, warning)
        buttons = dialog.findChild(QDialogButtonBox)
        send = next(
            button for button in buttons.buttons()
            if buttons.buttonRole(button) == QDialogButtonBox.ButtonRole.AcceptRole
        )
        attachments = None
        if scope.supports_images:
            attachments = QCheckBox("Include images with these instructions")
            dialog.layout().insertWidget(dialog.layout().count() - 1, attachments)
            attachments.toggled.connect(
                lambda enabled: send.setText("Choose images…" if enabled else "Send instructions")
            )

        def expire():
            send.setEnabled(False)
            editor.setReadOnly(True)
            if attachments is not None:
                attachments.setEnabled(False)
            warning.show()

        self._steer_scope = scope
        self._expire_steer = expire
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if not send.isEnabled() or self._steering_scope() != scope:
                return
            text = editor_text(editor)
            with_images = attachments is not None and attachments.isChecked()
        finally:
            self._steer_scope = None
            self._expire_steer = None
            dialog.deleteLater()
        if text.strip():
            operation = "steer_images" if with_images else "steer"
            self.execute.emit(operation, (scope.run_id, text))

    def _stop_targets(self, run):
        """Keep a completed lead selectable while its workers are running."""
        if not run:
            return None, None
        root = run.get("parent") or run["id"]
        active_children = {
            item["id"] for item in self._runs.values()
            if item.get("parent") == root and item.get("status") in STOPPABLE_STATUSES
        }
        selected = run["id"] if run.get("status") in STOPPABLE_STATUSES else None
        if not run.get("parent"):
            if active_children:
                return None, root
            return selected, None

        lead_active = self._runs.get(root, {}).get("status") in STOPPABLE_STATUSES
        if selected and (lead_active or active_children - {selected}):
            return selected, root
        return selected, None

    def _stop_destination(self, button):
        run = self._selected_run()
        selected, tree = self._stop_targets(run)
        target = tree if button is self.stop_tree else selected
        return self._conversation, run.get("id"), target

    def _remember_stop(self):
        self._pressed_stop = self._stop_destination(self.sender())

    def _stop(self):
        # Polling can select a new pending request between press and release.
        destination = self._stop_destination(self.sender())
        pressed = self._pressed_stop
        self._pressed_stop = None
        if destination == pressed and destination[2]:
            self.execute.emit("cancel", (destination[2],))
