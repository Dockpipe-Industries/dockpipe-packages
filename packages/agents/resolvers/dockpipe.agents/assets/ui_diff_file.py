"""Explicit, transient workspace comparison for a selected Git diff section."""

from PySide6.QtCore import QTimer
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from ui_common import plain_label
from workspace_files import relative_parts


def comparison_path(section):
    """Accept a matching unquoted Git header and destination before any hunk."""
    lines = section.split("\n")
    if not lines or not lines[0].startswith("diff --git "):
        return None
    for index, line in enumerate(lines[1:], 1):
        if line.startswith(("@@", "diff ")):
            return None
        if not line.startswith("--- "):
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ b/"):
            return None
        path = lines[index + 1][6:]
        if " " in path:
            path = path.removesuffix("\t")
            if line.startswith("--- a/"):
                line = line.removesuffix("\t")
        if lines[0] != f"diff --git a/{path} b/{path}":
            return None
        if line not in ("--- /dev/null", f"--- a/{path}"):
            return None
        try:
            relative_parts(path)
        except ValueError:
            return None
        return path
    return None


class DiffFilePreview(QWidget):
    """Drop pending reads when the selected section or update changes."""

    def __init__(self, read_file, check_target):
        super().__init__()
        self.read_file = read_file
        self.check_target = check_target
        self.pending = None
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._finish)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setAccessibleName("Current workspace file path")
        row.addWidget(self.path, 1)
        self.open_button = QPushButton("View current file")
        self.open_button.setAutoDefault(False)
        self.open_button.clicked.connect(self._open)
        row.addWidget(self.open_button)
        layout.addLayout(row)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        navigation = QHBoxLayout()
        navigation.addWidget(self.status, 1)
        self.previous = QPushButton("Previous page")
        self.next_page = QPushButton("Next page")
        for button in (self.previous, self.next_page):
            button.setAutoDefault(False)
            navigation.addWidget(button)
        self.previous.clicked.connect(lambda: self._move(-1))
        self.next_page.clicked.connect(lambda: self._move(1))
        layout.addLayout(navigation)
        self.text = QPlainTextEdit()
        self.text.setAccessibleName("Current workspace file, read-only")
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        layout.addWidget(self.text)
        self.reset()

    def reset(self):
        self.timer.stop()
        self.pending = None
        self._clear_page()
        self.selected_path = None
        self.path.clear()
        self.status.hide()
        self.open_button.setEnabled(True)
        self.hide()

    def select(self, section):
        self.reset()
        if self.read_file is None:
            return
        path = comparison_path(section)
        if path:
            self.selected_path = path
            self.path.setText(path)
            self.show()

    def _clear_page(self):
        self.page = None
        self.previous.hide()
        self.next_page.hide()
        self.text.clear()
        self.text.hide()

    def _open(self):
        self._load(0, None)

    def _move(self, direction):
        if self.page is None:
            return
        index = self.page.index + direction
        if 0 <= index < self.page.count:
            self._load(index, self.page.version)

    def _load(self, index, version):
        if not self.selected_path or self.pending is not None:
            return
        self._clear_page()
        self.status.show()
        try:
            self.check_target()
            self.pending = self.read_file(self.selected_path, index, version)
        except ValueError as error:
            self.status.setText(str(error))
            return
        self.open_button.setEnabled(False)
        self.status.setText("Reading current workspace file…")
        self.timer.start()

    def _finish(self):
        if self.pending is None or not self.pending.done():
            return
        self.timer.stop()
        pending = self.pending
        self.pending = None
        self.open_button.setEnabled(True)
        try:
            self.check_target()
            page = pending.result()
        except ValueError as error:
            self.status.setText(str(error))
            return
        except OSError:
            self.status.setText("Could not read the current workspace file.")
            return
        self.page = page
        if page.count > 1:
            self.status.setText(f"Workspace · Page {page.index + 1} of {page.count} · Read-only")
            self.previous.setEnabled(page.index > 0)
            self.next_page.setEnabled(page.index + 1 < page.count)
            self.previous.show()
            self.next_page.show()
        elif page.text:
            self.status.setText("Current workspace snapshot · Read-only")
        else:
            self.status.setText("Current file is empty.")
        self.text.setPlainText(page.text)
        self.text.show()
