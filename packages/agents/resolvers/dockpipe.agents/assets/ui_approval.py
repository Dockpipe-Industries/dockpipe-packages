"""One-time review of a single provider action or delegation proposal."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout

from ui_common import plain_label, worker_label, worker_scope


ACTION_TITLES = {
    "command_execution": "Run a command once",
    "workspace_change": "Apply workspace changes once",
    "delegation": "Start a billable read-only worker",
}


class ApprovalDialog(QDialog):
    """Keep the reviewed action bound to its original run across live refreshes."""

    DENIED = 2

    def __init__(self, name, conversation_id, title, run, parent):
        super().__init__(parent)
        self.run_id = run["id"]
        self.request_id = run["approval_id"]
        self._identity = self._request_identity(conversation_id, run)
        self.setWindowTitle("Review agent request")
        self.resize(640, 460)
        layout = QVBoxLayout(self)
        action = ACTION_TITLES.get(run.get("approval_kind"), "Review a one-time request")
        if run.get("approval_kind") == "delegation" and (run.get("worker_route") or {}).get("workspace_write"):
            action = "Start a billable worker with workspace write access"
        self.heading = plain_label(action, "threadTitle")
        layout.addWidget(self.heading)
        role = worker_label(run) if run.get("parent") else "Lead"
        self.source = plain_label(f"{name} · {role} · {title}")
        self.source.setWordWrap(True)
        layout.addWidget(self.source)
        origin = f"Conversation {conversation_id}\nRun {self.run_id} · Request {self.request_id}"
        if run.get("parent"):
            origin += f"\nParent run {run['parent']}"
        self.origin = plain_label(origin, "muted")
        self.origin.setWordWrap(True)
        self.origin.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.origin)

        self.details = QPlainTextEdit()
        self.details.setAccessibleName("Approval action and scope")
        self.details.setReadOnly(True)
        self.details.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        scope = run.get("approval_text") or ""
        self.has_scope = bool(scope.strip())
        if run.get("approval_kind") == "delegation":
            route = run.get("worker_route")
            if route:
                scope = f"{worker_scope(route)}\n\nObjective\n{scope}"
            else:
                self.has_scope = False
        self.details.setPlainText(scope if self.has_scope else "No action details are available. Approval is disabled.")
        layout.addWidget(self.details, 1)
        notice = "This decision applies only to the request shown above."
        if run.get("denial_ends_turn"):
            notice = "Deny ends this turn. You may need a new conversation to continue."
        self.notice = plain_label(notice)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)

        buttons = QDialogButtonBox()
        self.allow = buttons.addButton("Allow once", QDialogButtonBox.ButtonRole.AcceptRole)
        self.deny = buttons.addButton("Deny", QDialogButtonBox.ButtonRole.DestructiveRole)
        self.later = buttons.addButton("Review later", QDialogButtonBox.ButtonRole.RejectRole)
        self.allow.setEnabled(self.has_scope)
        self.allow.setAutoDefault(False)
        self.deny.setAutoDefault(False)
        self.later.setDefault(True)
        self.allow.clicked.connect(self.accept)
        self.deny.clicked.connect(lambda: self.done(self.DENIED))
        self.later.clicked.connect(self.reject)
        layout.addWidget(buttons)

    @staticmethod
    def _request_identity(conversation_id, run):
        return (
            conversation_id, run.get("id"), run.get("provider"), run.get("parent"),
            run.get("approval_id"), run.get("approval_kind"), run.get("approval_text"),
            run.get("denial_ends_turn", False), dict(run.get("worker_route") or {}),
        )

    def matches(self, conversation_id, run):
        return run.get("status") == "approval" and self._identity == self._request_identity(conversation_id, run)

    def expire(self):
        """Discard stale details and keep the explanation visible until dismissed."""
        if self._identity is None:
            return
        self._identity = None
        self.heading.setText("Request expired")
        self.source.clear()
        self.origin.clear()
        self.details.clear()
        self.notice.setText("This request is no longer available. Close this window and check Activity.")
        self.allow.setEnabled(False)
        self.deny.setEnabled(False)
        self.later.setText("Close")
        self.later.setFocus()
