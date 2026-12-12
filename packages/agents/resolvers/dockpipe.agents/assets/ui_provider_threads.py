"""Transient read-only previews from the selected provider's workspace index."""

from concurrent.futures import CancelledError

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from backend import validate_title_search
from ui_common import BACKEND_ERRORS, plain_label
from ui_history_pages import HistoryPages


class ProviderThreadsDialog(QDialog):
    """Keep only the current lookup and never adopt the provider's continuation."""

    def __init__(self, provider, inspect, parent):
        super().__init__(parent)
        self.provider_id = provider["id"]
        self.inspect = inspect
        self.sections = frozenset(provider["inspect"])
        self.paging = "thread_pages" in provider.get("capabilities", ())
        self.future = None
        self._direction = 0
        self._reading = False
        self._closed = False
        title = f"{provider['name']} · Provider threads"
        self.setWindowTitle(title)
        self.resize(850, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(title, "threadTitle"))

        filters = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText("Search titles in this workspace")
        self.query.setAccessibleName("Search provider thread titles")
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.search)
        self.query.textChanged.connect(self._invalidate)
        filters.addWidget(self.query, 1)
        self.archived = QCheckBox("Archived only")
        self.archived.setChecked("threads" not in self.sections)
        self.archived.setVisible({"threads", "archived_threads"}.issubset(self.sections))
        if "threads" not in self.sections:
            self.query.setPlaceholderText("Search archived titles in this workspace")
            self.query.setAccessibleName("Search archived provider thread titles")
        self.archived.toggled.connect(self.search)
        filters.addWidget(self.archived)
        self.search_button = QPushButton("Search")
        self.search_button.setAutoDefault(False)
        self.search_button.clicked.connect(self.search)
        filters.addWidget(self.search_button)
        layout.addLayout(filters)

        panes = QSplitter(Qt.Orientation.Horizontal)
        panes.setChildrenCollapsible(False)
        left = QWidget()
        results = QVBoxLayout(left)
        results.setContentsMargins(0, 0, 0, 0)
        self.threads = QListWidget()
        self.threads.setAccessibleName("Provider threads in this workspace")
        self.threads.currentItemChanged.connect(self._selection_changed)
        self.threads.itemActivated.connect(self.open_selected)
        results.addWidget(self.threads)
        self.thread_pages = HistoryPages("Newer threads", "Older threads", self._list_threads)
        results.addWidget(self.thread_pages)
        self.thread_pages.setVisible(self.paging)
        self.preview_button = QPushButton("Preview selected thread")
        self.preview_button.setAutoDefault(False)
        self.preview_button.setEnabled(False)
        self.preview_button.clicked.connect(self.open_selected)
        results.addWidget(self.preview_button)
        panes.addWidget(left)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName("Read-only provider messages")
        self.preview.setPlaceholderText("Select a thread and choose Preview to read its recent messages.")
        right = QWidget()
        messages = QVBoxLayout(right)
        messages.setContentsMargins(0, 0, 0, 0)
        messages.addWidget(self.preview)
        self.message_pages = HistoryPages("Later messages", "Earlier messages", self._read_thread)
        messages.addWidget(self.message_pages)
        self.message_pages.setVisible(self.paging)
        panes.addWidget(right)
        panes.setSizes([310, 500])
        if "thread_messages" not in self.sections:
            self.preview_button.hide()
            right.hide()
        layout.addWidget(panes, 1)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        footer = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        footer.rejected.connect(self.reject)
        for button in footer.buttons():
            button.setAutoDefault(False)
        layout.addWidget(footer)
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self.poll_result)
        self.finished.connect(self._finish)
        self.search()

    def _cancel(self):
        self._poll.stop()
        self.thread_pages.setEnabled(True)
        self.message_pages.setEnabled(True)
        pending = self.future
        self.future = None
        if pending is not None:
            pending.cancel()

    def _invalidate(self):
        self._cancel()
        self.threads.clear()
        self.thread_pages.reset()
        self.message_pages.reset()
        self.preview.clear()
        self.status.setText("Press Enter to search.")

    def _finish(self):
        self._closed = True
        self._invalidate()
        self.query.clear()

    def _selection_changed(self):
        self._cancel()
        self.preview.clear()
        self.message_pages.reset()
        selected = self.threads.currentItem() is not None
        self.preview_button.setEnabled(selected and "thread_messages" in self.sections)
        self.status.setText("Up to 32 matches per page. Titles may include prompt excerpts.")

    def search(self):
        if self._closed:
            return
        self._invalidate()
        query = self.query.text().strip()
        try:
            validate_title_search(query)
        except ValueError:
            self.status.setText("Use up to 256 UTF-8 bytes of title text without control characters or directional marks.")
            return
        self._list_threads(0)

    def _list_threads(self, direction):
        section = "archived_threads" if self.archived.isChecked() else "threads"
        self._load(section, direction, search=self.query.text().strip())

    def open_selected(self):
        self.message_pages.reset()
        self.preview.clear()
        self._read_thread(0)

    def _read_thread(self, direction):
        item = self.threads.currentItem()
        if self._closed or item is None or "thread_messages" not in self.sections:
            return
        self._load("thread_messages", direction, thread=item.data(Qt.ItemDataRole.UserRole))

    def _load(self, section, direction, **arguments):
        self._cancel()
        self._direction = direction
        self._reading = section == "thread_messages"
        self._pages = self.message_pages if self._reading else self.thread_pages
        if direction:
            cursor = self._pages.cursor(direction)
            if cursor is not None:
                arguments["cursor"] = cursor
        self.status.setText("Loading messages…" if self._reading else "Searching provider threads…")
        try:
            self.future = self.inspect(self.provider_id, section, **arguments)
        except BACKEND_ERRORS:
            self._show_error()
            return
        self.thread_pages.setEnabled(False)
        self.message_pages.setEnabled(False)
        self._poll.start()

    def _show_error(self):
        if self._reading:
            self.status.setText("Could not preview this thread. It may have changed or be too large. Retry Preview.")
        else:
            self.status.setText("Could not search provider threads. Check the provider setup and try again.")

    def poll_result(self):
        if self.future is None or not self.future.done():
            return
        self._poll.stop()
        self.thread_pages.setEnabled(True)
        self.message_pages.setEnabled(True)
        pending = self.future
        self.future = None
        try:
            rows = pending.result()
        except CancelledError:
            self.status.setText("Lookup cancelled.")
            return
        except BACKEND_ERRORS:
            self._show_error()
            return
        next_cursor = getattr(rows, "next_cursor", None) if self.paging else None
        self._pages.accept(self._direction, next_cursor)
        if self._reading:
            messages = []
            for row in rows:
                role = "You" if row["id"].startswith("user-") else "Assistant"
                messages.append(f"{role}\n{row['text']}")
            self.preview.setPlainText("\n\n".join(messages))
            if messages:
                self.status.setText("Read-only preview of up to 64 text messages per page. Messages may be truncated.")
            else:
                self.status.setText("No user or assistant text to preview.")
            return

        with QSignalBlocker(self.threads):
            self.threads.clear()
        self._selection_changed()
        for row in rows:
            item = QListWidgetItem(row["text"])
            item.setData(Qt.ItemDataRole.UserRole, row["id"])
            self.threads.addItem(item)
        if rows:
            self.threads.setCurrentRow(0)
        elif self.thread_pages.older.isEnabled():
            self.status.setText("No matches on this page. Try Older threads.")
        else:
            self.status.setText("No matching provider threads in this workspace.")
