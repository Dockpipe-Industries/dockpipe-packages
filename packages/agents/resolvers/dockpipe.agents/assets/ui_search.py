"""Explicit, local message search across conversations in this workspace."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from history import validate_search_query
from ui_common import BACKEND_ERRORS, plain_label


class WorkspaceSearch(QDialog):
    """Show one bounded local result set and open an explicitly chosen match."""

    def __init__(self, parent, search, open_hit, *, conversation=None):
        super().__init__(parent)
        self._conversation = conversation
        if conversation is None:
            self.setWindowTitle("Search workspace messages")
            description = "Search stored messages in open and archived chats."
            query_label = "Text to find in workspace messages"
        else:
            self.setWindowTitle("Search this chat")
            description = "Search saved messages in this chat, including earlier pages."
            query_label = "Text to find in this chat"
        self.resize(710, 460)
        self._search = search
        self._open_hit = open_hit
        self._hits = ()
        self._pending = None
        self._pages = [None]
        self._cancelled = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agents-history")

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(description, "muted"))

        search_controls = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setAccessibleName(query_label)
        self.query.setPlaceholderText("Text to find")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self._clear_results)
        self.query.returnPressed.connect(self._start_search)
        search_controls.addWidget(self.query, 1)
        self.search_button = QPushButton("Search")
        self.search_button.setAutoDefault(False)
        self.search_button.setEnabled(False)
        self.search_button.clicked.connect(self._start_search)
        search_controls.addWidget(self.search_button)
        layout.addLayout(search_controls)

        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.results = QListWidget()
        self.results.setAccessibleName("Matching workspace messages")
        self.results.setWordWrap(True)
        self.results.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.results.currentRowChanged.connect(self._selection_changed)
        self.results.itemActivated.connect(self._activate)
        layout.addWidget(self.results, 1)

        controls = QHBoxLayout()
        self.newer = QPushButton("Newer")
        self.older = QPushButton("Older")
        for button in (self.newer, self.older):
            button.setAutoDefault(False)
            button.setEnabled(False)
            controls.addWidget(button)
        self.newer.clicked.connect(self._newer_page)
        self.older.clicked.connect(self._older_page)
        controls.addStretch()
        self.open_button = QPushButton("Open match")
        self.open_button.setAutoDefault(False)
        self.open_button.setEnabled(False)
        self.open_button.clicked.connect(self._activate)
        controls.addWidget(self.open_button)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        controls.addWidget(close)
        layout.addLayout(controls)

        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._collect_results)
        self.finished.connect(self._finish)
        self.query.setFocus()

    def _clear_results(self):
        self._stop_search()
        self._pages = [None]
        self._reset_page()

    def _reset_page(self):
        self.older.setEnabled(False)
        self.newer.setEnabled(False)
        self._hits = ()
        self.results.clear()
        self.status.clear()
        self.search_button.setEnabled(bool(self.query.text().strip()))

    def _stop_search(self):
        self._timer.stop()
        if self._pending is not None:
            self._cancelled.set()
            self._pending.cancel()
            self._pending = None

    def _start_search(self):
        if self._pending is not None:
            return
        self._pages = [None]
        self._load_page()

    def _older_page(self):
        if self._pending is None and self._hits and self.older.isEnabled():
            self._pages.append(self._hits[-1].sequence)
            self._load_page()

    def _newer_page(self):
        if self._pending is None and len(self._pages) > 1:
            self._pages.pop()
            self._load_page()

    def _load_page(self):
        self._reset_page()
        query = self.query.text()
        try:
            validate_search_query(query)
        except ValueError as error:
            self.status.setText(str(error))
            return

        self.status.setText("Searching local messages…")
        self.search_button.setEnabled(False)
        self._cancelled = Event()
        options = {}
        if self._conversation is not None:
            options["conversation"] = self._conversation
        if self._pages[-1] is not None:
            options["before"] = self._pages[-1]
        self._pending = self._executor.submit(self._search, query, self._cancelled, **options)
        self._timer.start()

    def _collect_results(self):
        if self._pending is None or not self._pending.done():
            return
        future = self._pending
        self._pending = None
        self._timer.stop()
        self.search_button.setEnabled(True)
        self.newer.setEnabled(len(self._pages) > 1)

        try:
            result = future.result()
        except BACKEND_ERRORS as error:
            self.status.setText(f"Search failed · {error}")
            return

        self._hits = result.hits
        for hit in self._hits:
            title = hit.title or "Untitled chat"
            if hit.archived:
                title += " · Archived"
            self.results.addItem(QListWidgetItem(f"{title}\n{hit.excerpt}"))
        if self._hits:
            self.results.setCurrentRow(0)
            count = len(self._hits)
            status = "1 match" if count == 1 else f"{count} matches"
        else:
            status = "No matches found"
        self.older.setEnabled(result.has_older)
        if result.has_older or len(self._pages) > 1:
            status = f"Page {len(self._pages)} · {status}"
        if result.scan_limited:
            status += " · Search reached its scan limit"
        self.status.setText(status)

    def _selection_changed(self, row):
        self.open_button.setEnabled(0 <= row < len(self._hits))

    def _activate(self):
        row = self.results.currentRow()
        if not 0 <= row < len(self._hits):
            return
        problem = self._open_hit(self._hits[row])
        if problem:
            self.status.setText(problem)
            return
        self.accept()

    def _finish(self):
        self._stop_search()
        self._executor.shutdown(wait=False, cancel_futures=True)
