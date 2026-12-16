"""Steer a single running turn from Activity or its transcript."""

from dataclasses import dataclass

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QDialog, QPushButton

from ui_common import plain_label, provider_name, worker_label
from ui_composer import _text_dialog, editor_text


@dataclass(frozen=True)
class SteeringScope:
    conversation: str
    run_id: str
    provider: str
    parent: str
    label: str
    supports_images: bool
    status_revision: int


def steering_scope(conversation, run, providers):
    provider = providers.get(run.get("provider"), {})
    capabilities = provider.get("capabilities", ())
    if (
        run.get("status") != "running" or run.get("source") in ("review", "compact")
        or run.get("detached_review") or provider.get("error") or "steer" not in capabilities
    ):
        return None

    name = provider_name(providers, run["provider"])
    role = worker_label(run) if run.get("parent") else "Turn"
    access = "Read-only" if run.get("read_only") else "Workspace write"
    label = f"{name} · {role} · {access}\nRun {run['id']}"
    return SteeringScope(
        conversation, run["id"], run["provider"], run.get("parent", ""), label,
        "image_steer" in capabilities, run.get("status_revision", 0),
    )

class SteerButton(QPushButton):
    execute = Signal(str, object)

    def __init__(self, editor_parent):
        super().__init__("Steer…")
        self.setAutoDefault(False)
        self.hide()
        self._editor_parent = editor_parent
        self._scope = None
        self._pressed_scope = None
        self._expire_steer = None
        self.pressed.connect(self._remember_scope)
        self.clicked.connect(self._steer)

    def update_target(self, conversation, run, providers):
        scope = steering_scope(conversation, run, providers)
        if self._scope != scope:
            self._invalidate()
            self._scope = scope
        self.setVisible(scope is not None)

    def suspend(self):
        self.setEnabled(False)
        self._invalidate()

    def _invalidate(self):
        self._scope = None
        self._pressed_scope = None
        if self._expire_steer:
            self._expire_steer()

    def _remember_scope(self):
        self._pressed_scope = self._scope

    def _steer(self):
        scope = self._pressed_scope
        self._pressed_scope = None
        if scope is None or scope != self._scope or self._expire_steer or not self.isEnabled():
            return
        dialog, editor = _text_dialog(
            self._editor_parent, "Steer agent", scope.label, "", "Send instructions", read_only=False,
        )
        editor.setAccessibleName("Additional instructions")
        warning = plain_label("This selection expired. Copy your instructions and reopen Steer.", "muted")
        warning.setWordWrap(True)
        warning.hide()
        dialog.layout().insertWidget(1, warning)
        send = dialog.findChild(QPushButton, "confirmText")
        attachments = None
        if scope.supports_images:
            attachments = QComboBox()
            attachments.setAccessibleName("Steering attachment")
            attachments.addItem("Instructions only", "steer")
            attachments.addItem("Image files", "steer_images")
            attachments.addItem("Clipboard image", "steer_clipboard")
            dialog.layout().insertWidget(dialog.layout().count() - 1, attachments)

            def update_action():
                send.setDown(False)
                labels = {
                    "steer": "Send instructions",
                    "steer_images": "Choose images…",
                    "steer_clipboard": "Review clipboard image…",
                }
                send.setText(labels[attachments.currentData()])

            attachments.currentIndexChanged.connect(update_action)

        def expire():
            send.setEnabled(False)
            editor.setReadOnly(True)
            if attachments is not None:
                attachments.setEnabled(False)
            warning.show()

        self._expire_steer = expire
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            if not send.isEnabled() or self._scope != scope:
                return
            text = editor_text(editor)
            operation = attachments.currentData() if attachments is not None else "steer"
        finally:
            self._expire_steer = None
            dialog.deleteLater()
        if text.strip():
            self.execute.emit(operation, (scope.run_id, text, scope.status_revision))
