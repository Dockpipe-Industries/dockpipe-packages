"""Explicit, local message search across conversations in this workspace."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from history import UNSENT_SOURCES, validate_search_query
from ui_common import BACKEND_ERRORS, plain_label, worker_labels_by_run


def _message_origin(hit, worker_labels):
    """Identify the recorded run even if its resolver is no longer installed."""
    parts = [hit.provider or "Agents"]
    if hit.worker_number is not None:
        parts.append(worker_labels[hit.run])
    if hit.source in ("summary", "unsent_summary") and hit.role == "assistant":
        parts.append("Synthesis")
    else:
        roles = {"user": "Prompt", "assistant": "Reply", "tool": "Tool", "system": "Status"}
        parts.append(roles.get(hit.role, "Message"))
    if hit.read_only:
        parts.append("Read-only")
    if hit.role == "user" and hit.source in UNSENT_SOURCES:
        parts.append("Not sent")
    if hit.role == "tool":
        parts.append(f"#{hit.sequence}")
    return " · ".join(parts)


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
        hint = plain_label(description, "muted")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.search_controls = self._control_bar(layout)
        self.query = QLineEdit()
        self.query.setAccessibleName(query_label)
        self.query.setPlaceholderText("Text to find")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self._clear_results)
        self.query.returnPressed.connect(self._start_search)
        self.search_controls.addWidget(self.query)
        filters = QHBoxLayout()
        self.kind = QComboBox()
        self.kind.setAccessibleName("Filter saved messages by type")
        self.kind.addItem("All messages", None)
        self.kind.addItem("Prompts", "user")
        self.kind.addItem("Unsent prompts", "unsent")
        self.kind.addItem("Replies", "assistant")
        self.kind.addItem("Worker replies", "worker")
        self.kind.addItem("Writable worker replies", "writer")
        self.kind.addItem("Synthesis", "summary")
        self.kind.addItem("Tool activity", "tool")
        self.kind.addItem("Plan updates", "plan")
        self.kind.addItem("Diff updates", "diff")
        self.kind.addItem("Worker diffs", "worker_diff")
        self.kind.addItem("Status", "system")
        self.kind.currentIndexChanged.connect(self._clear_results)
        filters.addWidget(self.kind)
        self.search_button = QPushButton("Search")
        self.search_button.setAutoDefault(False)
        self.search_button.setEnabled(False)
        self.search_button.clicked.connect(self._start_search)
        filters.addWidget(self.search_button)
        self.search_controls.addLayout(filters)

        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.results = QListWidget()
        self.results.setAccessibleName("Matching workspace messages")
        self.results.setWordWrap(True)
        self.results.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.results.currentRowChanged.connect(self._selection_changed)
        self.results.itemActivated.connect(self._activate_item)
        layout.addWidget(self.results, 1)

        self.controls = self._control_bar(layout)
        pages = QHBoxLayout()
        self.newer = QPushButton("Newer")
        self.older = QPushButton("Older")
        for button in (self.newer, self.older):
            button.setAutoDefault(False)
            button.setEnabled(False)
            pages.addWidget(button)
        self.newer.clicked.connect(self._newer_page)
        self.older.clicked.connect(self._older_page)
        self.controls.addLayout(pages)
        actions = QHBoxLayout()
        self.open_button = QPushButton("Open match")
        self.open_button.setAutoDefault(False)
        self.open_button.setEnabled(False)
        self.open_button.clicked.connect(self._activate)
        actions.addWidget(self.open_button)
        close = QPushButton("Close")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        self.controls.addLayout(actions)

        self._timer = QTimer(self)
        self._timer.setInterval(45)
        self._timer.timeout.connect(self._collect_results)
        self.finished.connect(self._finish)
        self.query.setFocus()

    @staticmethod
    def _control_bar(layout):
        bar = QWidget()
        bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        controls = QBoxLayout(QBoxLayout.Direction.LeftToRight, bar)
        controls.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(bar)
        return controls

    def resizeEvent(self, event):
        super().resizeEvent(event)
        stacked = self.width() < 500
        direction = QBoxLayout.Direction.TopToBottom if stacked else QBoxLayout.Direction.LeftToRight
        self.search_controls.setDirection(direction)
        self.search_controls.setStretch(0, 0 if stacked else 1)
        self.controls.setDirection(direction)

    def _clear_results(self):
        self._stop_search()
        self._pages = [None]
        self._reset_page()

    def _reset_page(self):
        self.open_button.setDown(False)
        self.open_button.setEnabled(False)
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
        if self.kind.currentData() is not None:
            options["kind"] = self.kind.currentData()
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
        worker_labels = worker_labels_by_run(
            (hit.conversation, f"Worker {hit.worker_number}", hit.run)
            for hit in self._hits if hit.worker_number is not None
        )
        for hit in self._hits:
            title = hit.title or "Untitled chat"
            if hit.archived:
                title += " · Archived"
            origin = _message_origin(hit, worker_labels)
            self.results.addItem(QListWidgetItem(f"{title}\n{origin}\n{hit.excerpt}"))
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
        # A held Open match must not follow the selection to another worker.
        self.open_button.setDown(False)
        self.open_button.setEnabled(0 <= row < len(self._hits))

    def _activate_item(self, item):
        if item is self.results.currentItem():
            self._activate()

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
