"""Transient read-only previews from the selected provider's workspace index."""

from concurrent.futures import CancelledError

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from backend import validate_title_search
from ui_common import BACKEND_ERRORS, plain_label
from ui_history_pages import HistoryPages


# Allow the full 256-character literal plus nearby context and crop marks.
MAX_LIST_EXCERPT = 360


class ProviderThreadsDialog(QDialog):
    """Keep only the current lookup and never adopt the provider's continuation."""

    def __init__(self, provider, inspect, parent):
        super().__init__(parent)
        self.provider_id = provider["id"]
        self.inspect = inspect
        self.sections = frozenset(provider["inspect"])
        capabilities = provider.get("capabilities", ())
        self.paging = "thread_pages" in capabilities
        self.message_search = self.supports_message_search(provider)
        self.future = None
        self._direction = 0
        self._section = None
        self._preview_section = None
        self._closed = False
        title = f"{provider['name']} · Provider threads"
        self.setWindowTitle(title)
        self.resize(850, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(title, "threadTitle"))

        filters = QHBoxLayout()
        self.search_mode = QComboBox()
        self.search_mode.setAccessibleName("Search provider threads by")
        self.search_mode.addItem("Titles", "titles")
        if self.message_search:
            self.search_mode.addItem("Messages", "messages")
        self.search_mode.setVisible(self.message_search)
        filters.addWidget(self.search_mode)
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.search)
        self.query.textChanged.connect(self._invalidate)
        filters.addWidget(self.query, 1)
        self.archived = QCheckBox("Archived only")
        self.archived.setChecked("threads" not in self.sections)
        self.archived.setVisible({"threads", "archived_threads"}.issubset(self.sections))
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
        self.threads.itemActivated.connect(self._open_default_preview)
        self.threads.setWordWrap(True)
        self.threads.setTextElideMode(Qt.TextElideMode.ElideNone)
        results.addWidget(self.threads)
        self.thread_pages = HistoryPages("Newer threads", "Older threads", self._list_threads)
        results.addWidget(self.thread_pages)
        self.thread_pages.setVisible(self.paging)
        self.preview_button = QPushButton("Preview selected thread")
        self.preview_button.setAutoDefault(False)
        self.preview_button.setEnabled(False)
        self.preview_button.clicked.connect(self.open_selected)
        self.match_button = QPushButton("Preview matches")
        self.match_button.setAutoDefault(False)
        self.match_button.setEnabled(False)
        self.match_button.clicked.connect(self.open_matches)
        self.match_button.hide()
        results.addWidget(self.match_button)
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
        self.search_mode.currentIndexChanged.connect(self._change_search_mode)
        self._update_search_controls()
        self.search()

    @staticmethod
    def supports_message_search(provider):
        sections = frozenset(provider.get("inspect", ()))
        return (
            "thread_search" in provider.get("capabilities", ())
            and "thread_messages" in sections
            and bool(sections.intersection({"threads", "archived_threads"}))
        )

    def _searching_messages(self):
        return self.search_mode.currentData() == "messages"

    def _change_search_mode(self, *_):
        self._update_search_controls()
        self._invalidate()

    def _update_search_controls(self):
        matching = self._searching_messages()
        kind = "messages" if matching else "titles"
        archived = "archived " if "threads" not in self.sections else ""
        self.query.setPlaceholderText(f"Search {archived}{kind} in this workspace")
        self.query.setAccessibleName(f"Search {archived}provider thread {kind}")
        self.preview_button.setText("Preview full thread" if matching else "Preview selected thread")
        self.match_button.setVisible(matching)
        placeholder = (
            "Choose Preview matches to read excerpts, or Preview full thread to read recent messages."
            if matching
            else "Select a thread and choose Preview to read its recent messages."
        )
        self.preview.setPlaceholderText(placeholder)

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
        self._clear_preview()
        self._preview_section = None
        self.status.setText("Press Enter to search.")

    def _finish(self):
        self._closed = True
        self._invalidate()
        self.query.clear()

    def _selection_changed(self):
        self._cancel()
        self._clear_preview()
        self._preview_section = None
        self.message_pages.reset()
        selected = self.threads.currentItem() is not None
        self.preview_button.setEnabled(selected and "thread_messages" in self.sections)
        self.match_button.setEnabled(selected and self._searching_messages())
        if self._searching_messages():
            self.status.setText("Up to 8 matching threads per page. Message excerpts may be truncated.")
        else:
            self.status.setText("Up to 32 matches per page. Titles may include prompt excerpts.")

    def search(self):
        if self._closed:
            return
        self._invalidate()
        query = self.query.text().strip()
        if self._searching_messages() and not query:
            self.status.setText("Enter text to search provider messages.")
            return
        try:
            validate_title_search(query)
        except ValueError:
            kind = "message" if self._searching_messages() else "title"
            self.status.setText(
                f"Use up to 256 UTF-8 bytes of {kind} text without control characters or directional marks."
            )
            return
        self._list_threads(0)

    def _list_threads(self, direction):
        section = "archived_threads" if self.archived.isChecked() else "threads"
        if self._searching_messages():
            section = f"search_{section}"
        self._load(section, direction, search=self.query.text().strip())

    def open_selected(self):
        self._open_preview("thread_messages")

    def open_matches(self):
        if self._searching_messages():
            self._open_preview("search_messages")

    def _open_default_preview(self):
        if self._searching_messages():
            self.open_matches()
        else:
            self.open_selected()

    def _open_preview(self, section):
        self.message_pages.reset()
        self._clear_preview()
        self._preview_section = section
        self._read_thread(0)

    def _read_thread(self, direction):
        item = self.threads.currentItem()
        if self._closed or item is None or self._preview_section is None or "thread_messages" not in self.sections:
            return
        arguments = {"thread": item.data(Qt.ItemDataRole.UserRole)}
        if self._preview_section == "search_messages":
            arguments["search"] = self.query.text().strip()
        self._load(self._preview_section, direction, **arguments)

    def _load(self, section, direction, **arguments):
        self._cancel()
        self._direction = direction
        self._section = section
        reading = section in ("thread_messages", "search_messages")
        self._pages = self.message_pages if reading else self.thread_pages
        if direction:
            cursor = self._pages.cursor(direction)
            if cursor is not None:
                arguments["cursor"] = cursor
        self.status.setText("Loading messages…" if reading else "Searching provider threads…")
        try:
            self.future = self.inspect(self.provider_id, section, **arguments)
        except BACKEND_ERRORS:
            self._show_error()
            return
        self.thread_pages.setEnabled(False)
        self.message_pages.setEnabled(False)
        self._poll.start()

    def _clear_preview(self):
        self.preview.setExtraSelections([])
        self.preview.clear()

    def _render_preview(self, rows, matching):
        """Highlight one hit per message without selecting text on the clipboard."""
        self._clear_preview()
        document = self.preview.document()
        cursor = QTextCursor(document)
        highlights = []
        query = self.query.text().strip() if matching else ""
        palette = self.preview.palette()
        for index, row in enumerate(rows):
            if index:
                cursor.insertText("\n\n")
            role = "You" if row["id"].startswith("user-") else "Assistant"
            cursor.insertText(role + "\n")
            start = cursor.position()
            cursor.insertText(row["text"])
            if query:
                match = document.find(query, start)
                if not match.isNull():
                    # Appending the next row must not extend a hit at the end.
                    match.setKeepPositionOnInsert(True)
                    highlight = QTextEdit.ExtraSelection()
                    highlight.cursor = match
                    highlight.format.setBackground(palette.highlight())
                    highlight.format.setForeground(palette.highlightedText())
                    highlights.append(highlight)
        self.preview.setExtraSelections(highlights)
        anchor = QTextCursor(document)
        if highlights:
            anchor.setPosition(highlights[0].cursor.selectionStart())
        self.preview.setTextCursor(anchor)
        self.preview.ensureCursorVisible()

    def _show_error(self):
        if self._section == "search_messages":
            self.status.setText("Could not preview matching messages. Retry Preview matches.")
        elif self._section == "thread_messages":
            self.status.setText("Could not preview this thread. It may have changed or be too large. Retry Preview.")
        elif self._searching_messages():
            self.status.setText(
                "Could not check this page. A thread may have changed or be too large. Retry or browse by title."
            )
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
        if self._section in ("thread_messages", "search_messages"):
            matching = self._section == "search_messages"
            self._render_preview(rows, matching)
            if rows:
                label = "matching" if matching else "text"
                self.status.setText(f"Read-only preview of up to 64 {label} messages per page. Messages may be truncated.")
            elif self.message_pages.older.isEnabled():
                self.status.setText("No messages on this page. Try Earlier messages.")
            elif matching:
                self.status.setText("No matching messages on this page.")
            else:
                self.status.setText("No user or assistant text to preview.")
            return

        with QSignalBlocker(self.threads):
            self.threads.clear()
        self._selection_changed()
        for row in rows:
            text = self._compact_thread_match(row["text"]) if self._searching_messages() else row["text"]
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, row["id"])
            self.threads.addItem(item)
        if rows:
            self.threads.setCurrentRow(0)
        elif self.thread_pages.older.isEnabled():
            self.status.setText("No matches on this page. Try Older threads.")
        elif self._direction:
            self.status.setText("No matching provider threads on this page.")
        else:
            self.status.setText("No matching provider threads in this workspace.")

    @staticmethod
    def _compact_thread_match(text):
        lines = text.split("\n", 2)
        if len(lines) < 3:
            return text
        title, timestamp, excerpt = lines
        excerpt = " ".join(excerpt.split())
        if len(excerpt) > MAX_LIST_EXCERPT:
            excerpt = excerpt[:MAX_LIST_EXCERPT - 1] + "…"
        return f"{title}\n{timestamp}\n{excerpt}"
