"""Review profile-wide skill changes separately from selecting a prompt skill."""

from concurrent.futures import CancelledError

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QVBoxLayout

from backend import ConfirmedThreadActionShutdownError, skill_setting_state
from ui_common import BACKEND_ERRORS, plain_label


class SkillSettingsDialog(QDialog):
    def __init__(self, parent, provider, workspace, inspect, change, confirm):
        super().__init__(parent)
        self.setWindowTitle("Skill settings")
        self.resize(570, 400)
        self._provider = provider
        self._workspace = workspace
        self._inspect = inspect
        self._change = change
        self._confirm = confirm
        self._future = None
        self._writing = False
        self._closed = False

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(f"{provider} · Skill settings", "threadTitle"))
        guidance = plain_label(
            "Changes affect this provider profile across workspaces. Only uniquely named user and "
            "repository skills are listed, up to 64. Use Skills to view the full catalog.", "muted",
        )
        guidance.setWordWrap(True)
        layout.addWidget(guidance)
        self.blocked_notice = plain_label("", "muted")
        self.blocked_notice.setWordWrap(True)
        self.blocked_notice.hide()
        layout.addWidget(self.blocked_notice)
        self.skills = QListWidget()
        self.skills.setAccessibleName("Skill name, scope and current state")
        self.skills.currentItemChanged.connect(self._selection_changed)
        layout.addWidget(self.skills, 1)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.refresh_button = buttons.addButton("Refresh", QDialogButtonBox.ButtonRole.ActionRole)
        self.review_button = buttons.addButton("Review change…", QDialogButtonBox.ButtonRole.ActionRole)
        self.refresh_button.setAutoDefault(False)
        self.review_button.setAutoDefault(False)
        self.refresh_button.clicked.connect(self._load)
        self.review_button.clicked.connect(self._review)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self._finish_request)
        self.finished.connect(self._close)
        self._load()

    def _close(self):
        self._closed = True
        self._poll.stop()
        if self._future is not None and not self._writing:
            self._future.cancel()

    def set_actions_blocked(self, notice):
        if self.blocked_notice.text() == notice:
            return
        self.blocked_notice.setText(notice)
        self.blocked_notice.setVisible(bool(notice))
        self._selection_changed()

    def _selection_changed(self):
        item = self.skills.currentItem()
        self.review_button.setEnabled(item is not None and self._future is None and not self.blocked_notice.text())
        if item is None:
            self.review_button.setText("Review change…")
            return
        enabled = skill_setting_state(item.data(Qt.ItemDataRole.UserRole), item.text())
        self.review_button.setText("Review disabling…" if enabled else "Review enabling…")

    def _load(self):
        if self._closed or self._future is not None:
            return
        self.skills.clear()
        self._selection_changed()
        self.status.setText("Loading skill settings…")
        try:
            self._future = self._inspect()
        except BACKEND_ERRORS:
            self.status.setText("Could not load settings. Reopen the catalog and check the provider.")
            return
        self.refresh_button.setEnabled(False)
        self._poll.start()

    def _review(self):
        item = self.skills.currentItem()
        if self._closed or self._future is not None or item is None or self.blocked_notice.text():
            return
        identifier = item.data(Qt.ItemDataRole.UserRole)
        label = item.text()
        enable = not skill_setting_state(identifier, label)
        action = "Enable" if enable else "Disable"
        description = (
            f"Provider · {self._provider}\nWorkspace · {self._workspace}\nCurrent skill · {label}\n\n"
            f"{action} this skill for the provider profile? This can affect all workspaces and "
            "future skills at the same path. The provider cannot prevent a concurrent file replacement. "
            "Existing conversations may retain earlier instructions."
        )
        if not self._confirm("Review skill setting", description, f"{action} for profile"):
            return
        if self._closed or self._future is not None or self.blocked_notice.text() or self.skills.currentItem() is not item:
            return
        if item.text() != label or item.data(Qt.ItemDataRole.UserRole) != identifier:
            return
        try:
            self._future = self._change(identifier, label, enable)
        except BACKEND_ERRORS:
            self.status.setText("Could not start the change. Check active work and Workspace settings, then refresh.")
            return
        self._writing = True
        self.skills.clear()
        self.refresh_button.setEnabled(False)
        self.status.setText("Verifying the change. Closing this window will not undo it.")
        self._poll.start()

    def _finish_request(self):
        if self._closed or self._future is None or not self._future.done():
            return
        self._poll.stop()
        future, self._future = self._future, None
        writing, self._writing = self._writing, False
        self.refresh_button.setEnabled(True)
        try:
            result = future.result()
        except ConfirmedThreadActionShutdownError:
            self.status.setText("Skill change verified. Check that the provider process has stopped before continuing.")
            return
        except BACKEND_ERRORS + (CancelledError,):
            if writing:
                self.status.setText("Change not confirmed. Refresh and check Workspace settings before trying again.")
            else:
                self.status.setText("Could not read skill settings. Check the provider and refresh.")
            return
        if writing:
            self.status.setText("Change verified. Refresh to see the latest profile settings.")
            return
        for row in result:
            item = QListWidgetItem(row["text"])
            item.setData(Qt.ItemDataRole.UserRole, row["id"])
            self.skills.addItem(item)
        if result:
            self.status.setText(f"Skill settings loaded · {len(result)}")
        else:
            self.status.setText("No editable skills in this workspace.")
        self._selection_changed()
