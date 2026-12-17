"""Keyboard-accessible find bar for the rendered transcript."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut, QTextCursor, QTextDocument
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QPushButton, QWidget

from ui_common import plain_label


class TranscriptSearch(QWidget):
    """Find literal text in the transcript, wrapping in either direction."""

    def __init__(self, transcript):
        super().__init__()
        self.transcript = transcript
        self._selected_match = None
        self._follow_selection = True
        self.transcript.selectionChanged.connect(self._selection_changed)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.query = QLineEdit()
        self.query.setAccessibleName("Find in transcript")
        self.query.setPlaceholderText("Find in transcript")
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self._query_changed)
        self.query.returnPressed.connect(self.find_next)
        layout.addWidget(self.query, 1)

        self.status = plain_label("", "muted")
        layout.addWidget(self.status)

        self.previous = QPushButton("Previous")
        self.previous.clicked.connect(self.find_previous)
        layout.addWidget(self.previous)

        self.next = QPushButton("Next")
        self.next.clicked.connect(self.find_next)
        layout.addWidget(self.next)

        self.all_pages = QPushButton("All pages…")
        self.all_pages.setAccessibleName("Search this chat across all saved pages")
        layout.addWidget(self.all_pages)

        close = QPushButton("Close")
        close.setAccessibleName("Close transcript search")
        close.clicked.connect(self._close_search)
        layout.addWidget(close)

        self._connect_shortcut("Escape", self._close_search)
        self._connect_shortcut("F3", self.find_next)
        self._connect_shortcut("Shift+F3", self.find_previous)
        self._query_changed()
        self.hide()

    def open_search(self):
        """Open the find bar and focus the current search query."""
        self.transcript.set_searching(True)
        self.show()
        self.query.setFocus()
        self.query.selectAll()
        self.refresh_matches()

    def refresh_matches(self):
        """Recheck a visible query after streaming without leaving a valid match."""
        query = self.query.text()
        if not self.isVisible() or not query:
            return

        current = self.transcript.textCursor()
        if not self._follow_selection or (current.hasSelection() and not self._owns_selection(current)):
            match = self.transcript.document().find(query)
            self.status.setText("No matches" if match.isNull() else "")
            return

        if not current.hasSelection() or current.selectedText().casefold() != query.casefold():
            self._find(backward=False, restart=True)
        else:
            self.status.clear()

    def jump_to_latest(self):
        """Resume following replies without losing the current query."""
        self._selected_match = None
        self._follow_selection = False
        self.status.clear()
        self.transcript.moveCursor(QTextCursor.MoveOperation.End)
        scroll = self.transcript.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        self.transcript.setFocus()

    def find_next(self):
        """Select the next match after the current cursor."""
        self._find(backward=False)

    def find_previous(self):
        """Select the previous match before the current cursor."""
        self._find(backward=True)

    def _connect_shortcut(self, key, action):
        shortcut = QShortcut(QKeySequence(key), self)
        shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(action)

    def _query_changed(self, *_):
        self._follow_selection = True
        enabled = bool(self.query.text())
        self.previous.setEnabled(enabled)
        self.next.setEnabled(enabled)
        self._find(backward=False, restart=True)

    def _find(self, backward, restart=False):
        query = self.query.text()
        if not query:
            self.status.clear()
            if restart:
                self._clear_selection()
            return

        document = self.transcript.document()
        start = QTextCursor(document)
        if backward:
            start.movePosition(QTextCursor.MoveOperation.End)
        origin = start if restart else self.transcript.textCursor()
        options = QTextDocument.FindFlag.FindBackward if backward else QTextDocument.FindFlag(0)
        match = document.find(query, origin, options)
        if match.isNull() and not restart:
            match = document.find(query, start, options)
        if match.isNull():
            self.status.setText("No matches")
            if restart:
                self._clear_selection()
            return

        self.status.clear()
        self._follow_selection = True
        self._selected_match = self._selection_range(match)
        self.transcript.setTextCursor(match)
        self.transcript.ensureCursorVisible()

    def _owns_selection(self, cursor):
        return cursor.hasSelection() and self._selected_match == self._selection_range(cursor)

    def _selection_range(self, cursor):
        return self.transcript.selection_generation, cursor.selectionStart(), cursor.selectionEnd()

    def _selection_changed(self):
        if self.transcript.updating_messages or self._selected_match is None:
            return
        if not self._owns_selection(self.transcript.textCursor()):
            self._selected_match = None
            self._follow_selection = False

    def _clear_selection(self):
        cursor = self.transcript.textCursor()
        owned = self._owns_selection(cursor)
        self._selected_match = None
        if owned:
            cursor.clearSelection()
            self.transcript.setTextCursor(cursor)

    def hideEvent(self, event):
        super().hideEvent(event)
        if self.isHidden():
            self.transcript.set_searching(False)

    def _close_search(self):
        self.hide()
        self.transcript.setFocus()
