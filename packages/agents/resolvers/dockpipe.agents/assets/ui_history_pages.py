"""Session-only navigation for one provider query or message preview."""

from PySide6.QtWidgets import QHBoxLayout, QPushButton, QWidget

from ui_common import plain_label


class HistoryPages(QWidget):
    """Keep a bounded path back, committing each move only after a successful lookup."""

    BACK_LIMIT = 128

    def __init__(self, newer_label, older_label, request):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.newer = QPushButton(newer_label)
        self.older = QPushButton(older_label)
        self.label = plain_label("", "muted")
        for button in (self.newer, self.older):
            button.setAutoDefault(False)
        layout.addWidget(self.newer)
        layout.addStretch()
        layout.addWidget(self.label)
        layout.addStretch()
        layout.addWidget(self.older)
        self.newer.clicked.connect(lambda: request(-1))
        self.older.clicked.connect(lambda: request(1))
        self.reset()

    def reset(self):
        self._back = []
        self._current = None
        self._next = None
        self._number = 1
        self._refresh()

    def cursor(self, direction):
        if direction < 0:
            return self._back[-1]
        return self._next

    @property
    def current_cursor(self):
        """Cursor used for the currently displayed, successfully loaded page."""
        return self._current

    def accept(self, direction, next_cursor):
        if direction > 0:
            self._back.append(self._current)
            self._back = self._back[-self.BACK_LIMIT:]
            self._current = self._next
        elif direction < 0:
            self._current = self._back.pop()
        self._number += direction
        self._next = next_cursor
        if next_cursor in self._back or next_cursor == self._current:
            self._next = None
        self._refresh()

    def _refresh(self):
        self.newer.setEnabled(bool(self._back))
        self.older.setEnabled(self._next is not None)
        self.label.setText(f"Page {self._number}")
