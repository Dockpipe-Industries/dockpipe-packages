"""Owner-only terminal viewer. This surface cannot execute commands."""

from PySide6.QtCore import QSignalBlocker, QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QComboBox, QDialog, QHBoxLayout, QPlainTextEdit, QPushButton, QVBoxLayout

from ui_common import BACKEND_ERRORS, plain_label, provider_name


class TerminalDialog(QDialog):
    def __init__(self, parent, backend, conversation, providers):
        super().__init__(parent)
        self.backend = backend
        self.cid = conversation["id"]
        self.providers = providers
        self.setWindowTitle("Command output")
        self.resize(780, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(conversation["title"], "surfaceTitle"))
        layout.addWidget(plain_label("Read-only · May contain sensitive text · Available only during this session"))
        self.runs = QComboBox()
        self.runs.setAccessibleName("Command output by task")
        layout.addWidget(self.runs)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setUndoRedoEnabled(False)
        self.output.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.output.setAccessibleName("Command output")
        self.output.setPlaceholderText("To collect a preview, select command output below the draft before sending.")
        layout.addWidget(self.output)
        controls = QHBoxLayout()
        self.clear_output = QPushButton("Clear this chat’s output")
        self.clear_output.clicked.connect(self._clear)
        controls.addWidget(self.clear_output)
        controls.addStretch()
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        controls.addWidget(close)
        layout.addLayout(controls)
        self._options = []
        self._selected = None
        self._text = ""
        self.runs.currentIndexChanged.connect(self.refresh)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self.timer.stop)
        self.refresh()
        self.timer.start(400)

    def _clear(self):
        try:
            self.backend.clear_terminal_output(self.cid)
        except BACKEND_ERRORS:
            self.reject()
            return
        self.refresh()

    def refresh(self):
        try:
            options, selected, text = self.backend.terminal_output(self.cid, self.runs.currentData())
        except BACKEND_ERRORS:
            self.reject()
            return

        if self._options != options:
            self._options = options
            with QSignalBlocker(self.runs):
                self.runs.clear()
                for rid, provider, worker in options:
                    name = provider_name(self.providers, provider)
                    role = "Worker" if worker else "Chat"
                    self.runs.addItem(f"{name} · {role} · {rid[:12]}", rid)
                self.runs.setCurrentIndex(self.runs.findData(selected))
        self.clear_output.setEnabled(bool(options))
        if self._selected == selected and self._text == text:
            return
        scroll = self.output.verticalScrollBar()
        position = scroll.value()
        follow = self._selected != selected or position == scroll.maximum()
        self._selected = selected
        self._text = text
        self.output.setPlainText(text)
        scroll.setValue(scroll.maximum() if follow else position)
