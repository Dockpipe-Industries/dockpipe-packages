"""Conversation activity, child steering, and approval review."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ui_activity import ActivityList, ITEM_DATA
from ui_common import plain_label, provider_name, status_label, usage_label


class RunPanel(QWidget):
    """Present the conversation's runs and resolve actions against current state."""

    execute = Signal(str, object)
    delegate = Signal()

    def __init__(self):
        super().__init__()
        self._providers = {}
        self._runs = {}
        self._conversation = None
        self._conversation_lead = None
        self._approval_id = None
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

        self.runs = ActivityList(("Agent", "Status", "Tokens"))
        self.runs.setAccessibleName("Conversation runs")
        self.runs.setMinimumHeight(74)
        self.runs.setMaximumHeight(124)
        self.runs.currentItemChanged.connect(self._update_actions)
        layout.addWidget(self.runs, 1)

        self.details = plain_label("", "muted")
        layout.addWidget(self.details)

        actions = QHBoxLayout()
        self.review = QPushButton("Review decision…")
        self.review.clicked.connect(self._review)
        self.steer = QPushButton("Steer…")
        self.steer.clicked.connect(self._steer)
        self.stop = QPushButton("Stop selected")
        self.stop.clicked.connect(self._stop)
        for button in (self.review, self.steer, self.stop):
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        self._update_actions()

    def update_runs(self, conversation, runs, providers):
        """Refresh available actions and return whether a new approval arrived."""
        self._conversation = conversation.get("id")
        self._conversation_lead = conversation.get("lead")
        self._title = conversation.get("title", "")
        self._providers = providers
        self._runs = {run["id"]: run for run in runs}
        rows = []
        for run in runs:
            name = provider_name(providers, run["provider"])
            kind = "Worker" if run.get("parent") else "Turn"
            values = (
                f"{name} · {kind}",
                status_label(run.get("status")),
                usage_label(run),
            )
            rows.append((run["id"], values))
        self.runs.replace_rows(rows)
        self.delegate_button.setEnabled(
            bool(self._conversation)
            and not conversation.get("archived")
            and any(
                not run.get("parent")
                and run["provider"] == self._conversation_lead
                and run["status"] in {"running", "success", "approval"}
                for run in runs
            )
            and any(
                "read_only" in provider.get("capabilities", []) and not provider.get("error")
                for provider in providers.values()
                if conversation.get("both") or provider["id"] == self._conversation_lead
            )
        )
        self._update_actions()

        request = next((run for run in runs if run.get("approval_id") and run["status"] == "approval"), None)
        approval_id = request.get("approval_id") if request else None
        changed = approval_id != self._approval_id
        self._approval_id = approval_id
        if changed and request:
            self.select_run(request["id"])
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
        self.steer.setVisible("steer" in capabilities and status == "running")
        self.stop.setVisible(status in {"running", "approval"})
        if status == "approval":
            details = "Review the request to see the action and its scope."
        elif run.get("parent"):
            objective = " ".join((run.get("objective") or "").split())
            details = self.details.fontMetrics().elidedText(objective, Qt.TextElideMode.ElideRight, self.width())
        else:
            details = ""
        self.details.setText(details)
        self.details.setVisible(bool(details))

    def _review(self):
        run = self._selected_run()
        approval_id = run.get("approval_id")
        if not approval_id or run.get("status") != "approval":
            return

        name = provider_name(self._providers, run.get("provider"))
        dialog = QDialog(self)
        dialog.setWindowTitle("Review agent request")
        dialog.resize(550, 400)
        layout = QVBoxLayout(dialog)
        layout.addWidget(plain_label(f"{name} · {self._title}", "threadTitle"))
        origin = plain_label(f"Conversation {self._conversation} · Run {run['id']} · Request {approval_id}")
        origin.setWordWrap(True)
        layout.addWidget(origin)
        details = QPlainTextEdit(run.get("approval_text") or "This provider requested approval.")
        details.setAccessibleName("Approval action and scope")
        details.setReadOnly(True)
        layout.addWidget(details, 1)
        buttons = QDialogButtonBox()
        allow = buttons.addButton("Allow once", QDialogButtonBox.ButtonRole.AcceptRole)
        deny = buttons.addButton("Deny", QDialogButtonBox.ButtonRole.DestructiveRole)
        later = buttons.addButton("Review later", QDialogButtonBox.ButtonRole.RejectRole)
        allow.setAutoDefault(False)
        deny.setAutoDefault(False)
        later.setDefault(True)
        allow.clicked.connect(dialog.accept)
        deny.clicked.connect(lambda: dialog.done(2))
        later.clicked.connect(dialog.reject)
        layout.addWidget(buttons)
        decision = dialog.exec()
        if decision:
            self.execute.emit("decide", (run["id"], approval_id, decision == QDialog.DialogCode.Accepted))

    def _steer(self):
        run = self._selected_run()
        text, accepted = QInputDialog.getMultiLineText(self, "Steer agent", "Send additional instructions")
        if accepted and text.strip():
            self.execute.emit("steer", (run["id"], text.strip()))

    def _stop(self):
        run = self._selected_run()
        if run.get("id"):
            self.execute.emit("cancel", (run["id"],))
