"""Explicit workspace file searches and read-only text previews."""

from concurrent.futures import CancelledError

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from backend import validate_text, validate_title_search
from ui_common import BACKEND_ERRORS, plain_label
from ui_composer import MAX_ATTACHMENT_BYTES, editor_text, file_selection, normalize_editor_text


class WorkspaceFileSearchDialog(QDialog):
    """Keep search results and reviewed file text only in the open dialog."""

    def __init__(self, parent, lookup, read_text, add_context):
        super().__init__(parent)
        self.setWindowTitle("Find workspace file")
        self.resize(670, 520)
        self._lookup = lookup
        self._read_text = read_text
        self._add_context = add_context
        self._future = None
        self._reviewed_path = None
        self._closed = False

        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setAccessibleName("Workspace file search query")
        self.query.setPlaceholderText("Search workspace file names")
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.search)
        self.query.textChanged.connect(self._invalidate)
        controls.addWidget(self.query, 1)
        self.search_button = QPushButton("Search")
        self.search_button.setAutoDefault(False)
        self.search_button.clicked.connect(self.search)
        controls.addWidget(self.search_button)
        layout.addLayout(controls)

        self.results = QListWidget()
        self.results.setAccessibleName("Matching workspace file paths")
        self.results.currentItemChanged.connect(self._selection_changed)
        layout.addWidget(self.results, 1)

        actions = QHBoxLayout()
        self.path_button = QPushButton("Add path to draft")
        self.path_button.setAutoDefault(False)
        self.path_button.setEnabled(False)
        self.path_button.clicked.connect(self.add_path)
        actions.addWidget(self.path_button)
        self.preview_button = QPushButton("Preview text")
        self.preview_button.setAutoDefault(False)
        self.preview_button.setEnabled(False)
        self.preview_button.clicked.connect(self.preview_text)
        actions.addWidget(self.preview_button)
        actions.addStretch()
        layout.addLayout(actions)

        self.preview = QPlainTextEdit()
        self.preview.setAccessibleName("Workspace file text preview")
        self.preview.setReadOnly(True)
        self.preview.hide()
        layout.addWidget(self.preview, 1)
        attachments = QHBoxLayout()
        self.selection_button = QPushButton("Add selection to draft")
        self.selection_button.setAutoDefault(False)
        self.selection_button.setEnabled(False)
        self.preview.copyAvailable.connect(self.selection_button.setEnabled)
        self.selection_button.clicked.connect(self.attach_selection)
        self.selection_button.hide()
        attachments.addWidget(self.selection_button)
        self.attach_button = QPushButton("Add whole file to draft")
        self.attach_button.setAutoDefault(False)
        self.attach_button.clicked.connect(self.attach_text)
        self.attach_button.hide()
        attachments.addWidget(self.attach_button)
        layout.addLayout(attachments)

        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        footer = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        footer.rejected.connect(self.reject)
        footer.button(QDialogButtonBox.StandardButton.Close).setAutoDefault(False)
        layout.addWidget(footer)

        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self.poll_result)
        self.finished.connect(self._finish)
        self.query.setFocus()

    def _cancel(self):
        self._poll.stop()
        pending = self._future
        self._future = None
        if pending is not None:
            pending.cancel()

    def _invalidate(self):
        self._cancel()
        self.results.clear()
        self._selection_changed()

    def _finish(self):
        self._closed = True
        self._invalidate()
        self.query.clear()

    def _selection_changed(self):
        self._reviewed_path = None
        self.preview.clear()
        self.preview.hide()
        self.selection_button.hide()
        self.attach_button.hide()
        selected = self.results.currentItem() is not None
        self.path_button.setEnabled(selected)
        self.preview_button.setEnabled(selected)
        self.status.clear()

    def search(self):
        if self._closed:
            return
        self._invalidate()
        query = self.query.text().strip()
        try:
            validate_title_search(query)
            if not query:
                raise ValueError("Empty query")
        except ValueError:
            self.status.setText("Enter up to 256 UTF-8 bytes of file search text without control or directional marks.")
            return
        try:
            self._future = self._lookup(query)
        except BACKEND_ERRORS:
            self.status.setText("Could not search workspace files. Check the provider setup and try again.")
            return
        self.status.setText("Searching workspace files…")
        self._poll.start()

    def poll_result(self):
        if self._future is None or not self._future.done():
            return
        pending = self._future
        self._future = None
        self._poll.stop()
        try:
            rows = pending.result()
        except CancelledError:
            self.status.setText("Search cancelled.")
            return
        except BACKEND_ERRORS:
            self.status.setText("Could not search workspace files. Check the provider setup and try again.")
            return
        for row in rows[:64]:
            self.results.addItem(QListWidgetItem(row["text"]))
        if self.results.count():
            self.results.setCurrentRow(0)
            self.status.setText("Add a relative path or preview the selected file before attaching its text.")
        else:
            self.status.setText("No matching workspace files.")

    def _selected_path(self):
        item = self.results.currentItem()
        return item.text() if item is not None else None

    def add_path(self):
        path = self._selected_path()
        if path is not None:
            self._insert(path, None)

    def preview_text(self):
        path = self._selected_path()
        if path is None:
            return
        self._selection_changed()
        try:
            contents = self._read_text(path)
            validate_text(contents, MAX_ATTACHMENT_BYTES)
        except BACKEND_ERRORS:
            self.status.setText("Could not preview this file. Choose a workspace UTF-8 text file up to 32 KiB.")
            return
        self._reviewed_path = path
        self.preview.setPlainText(normalize_editor_text(contents))
        self.preview.show()
        self.selection_button.show()
        self.attach_button.show()
        self.status.setText("Review the file text before adding it to your unsent draft.")

    def attach_selection(self):
        path = self._selected_path()
        if path is not None and path == self._reviewed_path:
            selection = file_selection(self.preview, path)
            if selection is not None:
                self._insert(*selection)

    def attach_text(self):
        path = self._selected_path()
        if path is not None and path == self._reviewed_path:
            self._insert(path, editor_text(self.preview))

    def _insert(self, path, text):
        if self._closed:
            return
        try:
            self._add_context(path, text)
        except BACKEND_ERRORS as error:
            if not self._closed:
                self.status.setText(str(error))
            return
        self.accept()
