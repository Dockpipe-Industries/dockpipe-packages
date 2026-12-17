"""Conversation activity, child steering, approvals, and questions."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ui_activity import ActivityList, ITEM_DATA
from ui_approval import ApprovalDialog
from ui_common import (
    LIVE_STATUSES,
    STOPPABLE_STATUSES,
    plain_label,
    provider_name,
    reported_cost_label,
    run_total_label,
    status_label,
    context_window_label,
    usage_label,
    usage_subset_label,
    usage_tooltip,
    worker_row_labels,
    worker_options_label,
)
from ui_question import QuestionDialog
from ui_request import PendingRequest, question_label
from ui_steering import SteerButton


class RunPanel(QWidget):
    """Present the conversation's runs and resolve actions against current state."""

    execute = Signal(str, object)
    answer = Signal(str, str, str, str)
    answer_fields = Signal(str, str, object)
    delegate = Signal()
    request_selected = Signal()
    transcript_requested = Signal(str)
    budget_worker_requested = Signal(str, str)
    output_requested = Signal(str)
    retry_requested = Signal(str)

    def __init__(self, *, worker_model_picker=None):
        super().__init__()
        self._worker_model_picker = worker_model_picker
        self._providers = {}
        self._runs = {}
        self._conversation = None
        self._lead = None
        self._allow_retry_guidance = False
        self._request_keys = []
        self._action_scope = None
        self._pressed_request = None
        self._approval_dialog = None
        self._question_dialog = None
        self._question_key = None
        self._title = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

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
        self._budget_target = None
        self._pressed_budget_target = None
        self.inspect_budget = QPushButton("View worker transcript")
        self.inspect_budget.pressed.connect(self._press_budget_worker)
        self.inspect_budget.clicked.connect(self._inspect_budget_worker)
        self.inspect_budget.hide()
        layout.addWidget(self.inspect_budget)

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
        self.token_details.setAccessibleName("Run total, token details and context window")
        self.command_output = QPushButton("Command output…")
        self.command_output.setToolTip("View captured output for the selected run.")
        self._pressed_output = None
        self.command_output.pressed.connect(self._remember_output)
        self.command_output.clicked.connect(self._open_output)
        self.retry_text = QPushButton("Review retry…")
        self.retry_text.setToolTip("Review only the failed prompt text for the current lead. Keep the draft unchanged.")
        self._pressed_retry = None
        self.retry_text.pressed.connect(self._remember_retry)
        self.retry_text.clicked.connect(self._open_retry)

        actions = QHBoxLayout()
        actions.setSpacing(2)
        self.review = QPushButton("Review decision…")
        self.answer_button = QPushButton("Answer question…")
        for button in (self.review, self.answer_button):
            button.pressed.connect(self._remember_request)
            button.clicked.connect(self._open_pressed_request)
        self.steer = SteerButton(self)
        self.steer.execute.connect(self.execute.emit)
        self.stop = QPushButton("Stop run")
        self.stop.setAccessibleName("Stop selected run")
        self.stop.setToolTip("Stop only the selected run. Other turns and delegated workers keep running.")
        self.stop_tree = QPushButton("Stop tree")
        self.stop_tree.setToolTip("Stop this lead turn and all of its workers. Other turns keep running.")
        self._pressed_stop = None
        for button in (self.stop, self.stop_tree):
            button.pressed.connect(self._remember_stop)
            button.clicked.connect(self._stop)
        for button in (self.review, self.answer_button, self.steer, self.stop, self.stop_tree):
            actions.addWidget(button)
        actions.addWidget(self.retry_text)
        actions.addStretch(1)
        layout.addLayout(actions)
        # Keep pending decisions near the run list even when usage wraps.
        layout.addWidget(self.command_output, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.token_details)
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
        unconfirmed_run="",
    ):
        """Refresh available actions and return whether a new request arrived."""
        self.review.setEnabled(True)
        self.next_request.setEnabled(True)
        self.steer.setEnabled(True)
        self.answer_button.setEnabled(True)
        self._conversation = conversation.get("id")
        self._lead = conversation.get("lead")
        self._allow_retry_guidance = not conversation.get("archived") and not conversation.get("native_fork_blocked")
        self._title = conversation.get("title", "")
        self._providers = providers
        self._runs = {run["id"]: run for run in runs}
        labels = worker_row_labels(runs)
        rows = []
        for run in runs:
            name = provider_name(providers, run["provider"])
            kind = labels.get(run["id"], "Turn")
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
            elif run.get("source") == "unsent_prompt":
                kind = "Read-only · Not sent" if run.get("read_only") else "Turn · Not sent"
            elif run.get("source") == "unsent_worker":
                kind += " · Objective not sent"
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
        message = budget_message or ""
        if self.delegate_button.isEnabled() and conversation.get("both"):
            if any(run["status"] in LIVE_STATUSES for run in runs):
                message = worker_options_label(providers, worker_options)
        self.worker_status.setText(message)
        self.worker_status.setVisible(bool(message))
        target = (self._conversation, unconfirmed_run) if unconfirmed_run and self._conversation else None
        if target != self._budget_target:
            self._pressed_budget_target = None
            self._budget_target = target
        self.inspect_budget.setVisible(bool(target))
        self.inspect_budget.setEnabled(bool(target))
        self.inspect_budget.setAccessibleDescription(budget_message if target else "")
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
        return PendingRequest.from_run(self._conversation, run)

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
        expected = self.review if pressed.kind == "approval" else self.answer_button
        if self.sender() is expected:
            self.open_request(pressed)

    def open_request(self, request):
        """Review this exact request without changing the Activity selection."""
        run = self._runs.get(request.run_id, {})
        if request != self._request_key(run):
            return
        if request.kind == "approval":
            self._review(run)
        elif request.kind == "question":
            self._answer_question(run)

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

    def _remember_output(self):
        self._pressed_output = (self._conversation, self.selected_run_id())

    def _remember_retry(self):
        self._pressed_retry = (self._conversation, self._lead, self.selected_run_id())

    def _open_retry(self):
        pressed = self._pressed_retry
        self._pressed_retry = None
        if not self.retry_text.isHidden() and pressed == (self._conversation, self._lead, self.selected_run_id()):
            self.retry_requested.emit(self.selected_run_id())

    def _open_output(self):
        target = self._pressed_output
        self._pressed_output = None
        run = self._selected_run()
        if run.get("has_command_output") and target == (self._conversation, run["id"]):
            self.output_requested.emit(run["id"])

    def selected_run_id(self):
        return self._selected_run().get("id")

    def _selected_run(self):
        item = self.runs.currentItem()
        return self._runs.get(item.data(0, ITEM_DATA), {}) if item else {}

    def _update_actions(self, *_):
        run = self._selected_run()
        status = run.get("status")
        scope = (
            self._conversation, self._lead, run.get("id"), status, run.get("status_revision", 0),
            self._request_key(run),
        )
        if scope != self._action_scope:
            self._expire_presses()
            self._action_scope = scope
        if not run.get("has_command_output"):
            self._pressed_output = None
        self.command_output.setVisible(bool(run.get("has_command_output")))
        self.review.setVisible(bool(run.get("approval_id")) and status == "approval")
        self.answer_button.setVisible(bool(run.get("question_id")) and status == "question")
        self.answer_button.setText(question_label(run))
        self.steer.update_target(self._conversation, run, self._providers)
        selected, tree = self._stop_targets(run)
        self.stop.setVisible(bool(selected))
        self.stop_tree.setVisible(bool(tree))
        offer_retry = False
        if status == "approval":
            details = "Review the request to see the action and its scope."
        elif status == "question":
            details = "Review the question before sending your answer."
        elif run.get("parent"):
            objective = " ".join((run.get("objective") or "").split())
            details = self.details.fontMetrics().elidedText(objective, Qt.TextElideMode.ElideRight, self.width())
        elif (
            self._allow_retry_guidance and status == "failure"
            and run.get("read_only") and run.get("source") == "prompt"
        ):
            provider = run["provider"]
            name = provider_name(self._providers, provider)
            available = self._providers.get(provider)
            if not available or available.get("error"):
                details = f"Check what ran. Open Settings → Provider setup to check {name} before retrying."
            elif "read_only" not in available.get("capabilities", ()):
                details = f"Check what ran. {name} no longer offers read-only requests."
            elif provider != self._lead:
                details = (
                    f"Check what ran. To retry only with {name}, make it the lead, "
                    "then select its latest failed read-only prompt."
                )
            else:
                latest = next((
                    item["id"] for item in self._runs.values()
                    if not item.get("parent") and item.get("read_only") and item["provider"] == self._lead
                ), None)
                offer_retry = latest == run["id"] and not any(
                    item["status"] in LIVE_STATUSES for item in self._runs.values()
                )
                if offer_retry:
                    details = f"Check what ran. Choose Review retry to send the prompt text to {name} only."
                else:
                    details = "Retry requires an idle chat and the lead’s latest read-only turn."
        else:
            details = ""
        self.retry_text.setVisible(offer_retry)
        self.retry_text.setEnabled(offer_retry)
        if not offer_retry:
            self._pressed_retry = None
        if status == "unknown":
            guidance = "Check the original provider session and workspace before retrying."
            details = f"{details}\n{guidance}" if details else guidance
        if run.get("rate_limit_reached"):
            details = (details + " Provider reported an account limit.").strip()
        self.details.setText(details)
        self.details.setVisible(bool(details))
        counts = (run.get("input"), run.get("output"), run.get("run_tokens"))
        total = run_total_label(run) if any(value is not None for value in counts) else ""
        token_details = "\n".join(filter(None, (total, usage_subset_label(run), context_window_label(run))))
        self.token_details.setText(token_details)
        self.token_details.setAccessibleDescription(token_details)
        self.token_details.setToolTip(usage_tooltip(run))
        self.token_details.setVisible(bool(token_details))

    def _press_budget_worker(self):
        self._pressed_budget_target = self._budget_target

    def _inspect_budget_worker(self):
        pressed = self._pressed_budget_target
        self._pressed_budget_target = None
        if pressed and pressed == self._budget_target:
            self.budget_worker_requested.emit(*pressed)

    def _expire_presses(self):
        self._pressed_budget_target = None
        self._pressed_retry = None
        self._pressed_request = None
        self._pressed_stop = None
        self._pressed_output = None

    def suspend_requests(self):
        """Prevent decisions when a live snapshot cannot be verified."""
        self._expire_presses()
        self.next_request.setEnabled(False)
        self.inspect_budget.setEnabled(False)
        self.retry_text.setEnabled(False)
        if self._approval_dialog is not None:
            self._approval_dialog.expire()
        self.steer.suspend()
        self.review.setEnabled(False)
        self.answer_button.setEnabled(False)
        if self._question_dialog is not None:
            self._question_dialog.suspend()

    def verify_question(self, run):
        dialog = self._question_dialog
        return dialog is not None and dialog.verify(run)

    def _review(self, run):
        if self._approval_dialog is not None or run.get("status") != "approval":
            return
        if not run.get("approval_id") or not self.review.isEnabled():
            return

        name = provider_name(self._providers, run.get("provider"))
        revision = run.get("status_revision", 0)
        choose_model = None
        worker = None
        if run.get("approval_kind") == "delegation" and run.get("worker_route"):
            identifier = run["worker_route"]["provider"]
            worker = self._providers.get(identifier)
            if self._worker_model_picker:
                choose_model = self._worker_model_picker(identifier)
        dialog = ApprovalDialog(
            name, self._conversation, self._title, run, self, choose_model=choose_model, worker=worker,
        )
        self._approval_dialog = dialog
        try:
            decision = dialog.exec()
            if decision not in (QDialog.DialogCode.Accepted, ApprovalDialog.DENIED):
                return
            if dialog.matches(self._conversation, self._runs.get(dialog.run_id, {})):
                allow = decision == QDialog.DialogCode.Accepted
                if allow and not dialog.has_scope:
                    return
                args = (dialog.run_id, dialog.request_id, allow, revision)
                if allow:
                    capture = dialog.capture_output is not None and dialog.capture_output.isChecked()
                    if dialog.worker_settings is not None:
                        args += (capture, dialog.worker_settings)
                    elif capture:
                        args += (True,)
                self.execute.emit("decide", args)
        finally:
            self._approval_dialog = None
            dialog.deleteLater()

    def _answer_question(self, run):
        if self._question_dialog is not None or not self.answer_button.isEnabled():
            return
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
            return selected, root if active_children else None

        lead_active = self._runs.get(root, {}).get("status") in STOPPABLE_STATUSES
        if selected and (lead_active or active_children - {selected}):
            return selected, root
        return selected, None

    def _stop_destination(self, button):
        run = self._selected_run()
        selected, tree = self._stop_targets(run)
        if button is self.stop_tree:
            return self._conversation, run.get("id"), "cancel_tree", tree
        return self._conversation, run.get("id"), "cancel_run", selected

    def _remember_stop(self):
        self._pressed_stop = self._stop_destination(self.sender())

    def _stop(self):
        # Polling can select a new pending request between press and release.
        destination = self._stop_destination(self.sender())
        pressed = self._pressed_stop
        self._pressed_stop = None
        if destination != pressed:
            return
        _, _, operation, target = destination
        if target:
            self.execute.emit(operation, (target,))
