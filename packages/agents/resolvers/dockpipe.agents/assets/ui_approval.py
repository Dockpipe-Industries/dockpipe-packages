"""One-time review of a single provider action or delegation proposal."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from backend import WorkerSettings
from ui_composer import manual_worker_settings
from ui_common import REVIEW_ESCAPE_NOTICE, RequestContext, plain_label, review_escapes, worker_label, worker_scope


ACTION_TITLES = {
    "command_execution": "Run a command once",
    "workspace_change": "Apply workspace changes once",
    "delegation": "Start a billable read-only worker",
}


class ApprovalDialog(QDialog):
    """Keep the reviewed action bound to its original run across live refreshes."""

    DENIED = 2
    expired = Signal()

    def __init__(self, name, conversation_id, title, run, parent, *, choose_model=None, worker=None):
        super().__init__(parent)
        self.run_id = run["id"]
        self.request_id = run["approval_id"]
        self._identity = self._request_identity(conversation_id, run)
        self.setWindowTitle("Review agent request")
        self.resize(640, 520 if run.get("approval_kind") == "delegation" else 460)
        layout = QVBoxLayout(self)
        action = ACTION_TITLES.get(run.get("approval_kind"), "Review a one-time request")
        if run.get("approval_kind") == "delegation" and (run.get("worker_route") or {}).get("workspace_write"):
            action = "Start a billable worker with workspace write access"
        self.heading = plain_label(action, "threadTitle")
        self.heading.setWordWrap(True)
        layout.addWidget(self.heading)
        role = worker_label(run) if run.get("parent") else "Lead"
        self.source = RequestContext(f"{name} · {role} · {title}", "Provider, role and conversation", lines=2)
        layout.addWidget(self.source)
        self.origin = RequestContext.for_run(conversation_id, run, self.request_id, "Approval origin")
        layout.addWidget(self.origin)

        self.details = QPlainTextEdit()
        self.details.setAccessibleName("Approval action and scope")
        self.details.setReadOnly(True)
        self.details.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        scope = run.get("approval_text") or ""
        self.has_scope = bool(scope.strip())
        self._worker_route = None
        self._objective = ""
        if run.get("approval_kind") == "delegation":
            if self.has_scope and run.get("worker_route"):
                self._worker_route = dict(run["worker_route"])
                self._objective = scope
            else:
                self.has_scope = False
        self.character_notice = plain_label(REVIEW_ESCAPE_NOTICE, "muted")
        self.character_notice.setWordWrap(True)
        layout.addWidget(self.character_notice)
        layout.addWidget(self.details, 1)
        self.worker_settings = None
        self.browse_models = None
        manual = (
            worker and not worker.get("error")
            and {"model", "reasoning"}.intersection(worker.get("capabilities", ()))
        )
        if self._worker_route and (choose_model is not None or manual):
            self.browse_models = QPushButton()
            self.browse_models.setAutoDefault(False)
            if choose_model is None:
                self.browse_models.setText("Settings for this worker…")
                self.browse_models.setToolTip("Choose settings for this task without contacting the provider.")
            else:
                self.browse_models.setText("Choose model for this worker…")
                self.browse_models.setToolTip("Request models from this worker’s provider. This can contact its service.")
            self.browse_models.clicked.connect(lambda: self._choose_model(choose_model, worker))
            layout.addWidget(self.browse_models, alignment=Qt.AlignmentFlag.AlignLeft)
        self.capture_output = None
        if self._worker_route and self._worker_route.get("can_capture_output") is True:
            self.capture_output = QCheckBox("Capture this worker’s command output once")
            self.capture_output.setObjectName("workerCaptureOutput")
            warning = "Output may contain sensitive text. The preview stays in memory for this session."
            self.capture_output.setAccessibleDescription(warning)
            layout.addWidget(self.capture_output)
            description = plain_label(warning, "muted")
            description.setWordWrap(True)
            layout.addWidget(description)
        notice = "This decision applies only to the request shown above."
        if run.get("denial_ends_turn"):
            notice = "Deny ends this turn. You may need a new conversation to continue."
        self.notice = plain_label(notice)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)

        # Keep each decision independently reachable with Tab, including
        # when the review opens from a worker inside the Activity panel.
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.later = QPushButton("Review later")
        self.deny = QPushButton("Deny")
        self.allow = QPushButton("Allow once")
        for button in (self.later, self.deny, self.allow):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.allow.setEnabled(self.has_scope)
        self.allow.setAutoDefault(False)
        self.deny.setAutoDefault(False)
        self.later.setDefault(True)
        self.allow.clicked.connect(self.accept)
        self.deny.clicked.connect(lambda: self.done(self.DENIED))
        self.later.clicked.connect(self.reject)

        if self._worker_route:
            if self.capture_output is not None:
                self.capture_output.toggled.connect(self._refresh_worker_scope)
            self._refresh_worker_scope()
        else:
            self._show_scope(scope if self.has_scope else "No action details are available. Approval is disabled.")

    def _show_scope(self, scope):
        escapes = review_escapes(scope)
        self.character_notice.setVisible(bool(escapes))
        self.details.setPlainText(scope.translate(escapes) if escapes else scope)

    def _refresh_worker_scope(self):
        if self._worker_route is None:
            return
        # A press started against the previous scope cannot approve this one.
        self.allow.setDown(False)
        reviewed = dict(self._worker_route)
        if self.worker_settings is not None:
            reviewed.update(model=self.worker_settings.model, reasoning=self.worker_settings.reasoning)
        reviewed["capture_output"] = self.capture_output is not None and self.capture_output.isChecked()
        self._show_scope(f"{worker_scope(reviewed)}\n\nObjective\n{self._objective}")

    def _choose_model(self, choose_model, worker):
        route = self._worker_route
        if route is None:
            return
        current = self.worker_settings or WorkerSettings(route["model"], route["reasoning"])
        self.allow.setDown(False)
        try:
            if choose_model is None:
                selected = manual_worker_settings(self, worker, current)
            else:
                selected = choose_model(self, current, request=self)
        except ValueError as error:
            if self._identity is not None:
                self.notice.setText(str(error))
            return
        if self._identity is None or selected is None:
            return
        self.worker_settings = selected
        self._refresh_worker_scope()
        self.notice.setText("Check the model and effort above. These choices apply only to this worker.")

    @staticmethod
    def _request_identity(conversation_id, run):
        return (
            conversation_id, run.get("id"), run.get("provider"), run.get("parent"),
            run.get("status_revision"), run.get("approval_id"), run.get("approval_kind"), run.get("approval_text"),
            run.get("denial_ends_turn", False), dict(run.get("worker_route") or {}),
        )

    def matches(self, conversation_id, run):
        return run.get("status") == "approval" and self._identity == self._request_identity(conversation_id, run)

    def expire(self):
        """Discard stale details and keep the explanation visible until dismissed."""
        if self._identity is None:
            return
        self._identity = None
        self._worker_route = None
        self._objective = ""
        self.heading.setText("Request expired")
        self.source.clear()
        self.origin.clear()
        self.details.clear()
        self.character_notice.hide()
        self.worker_settings = None
        if self.browse_models is not None:
            self.browse_models.setEnabled(False)
        if self.capture_output is not None:
            self.capture_output.setChecked(False)
            self.capture_output.setEnabled(False)
        self.notice.setText("This request is no longer available. Close this window and check Activity.")
        self.allow.setEnabled(False)
        self.deny.setEnabled(False)
        self.later.setText("Close")
        self.expired.emit()
        self.later.setFocus()
