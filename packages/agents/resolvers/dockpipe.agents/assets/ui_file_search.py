"""Explicit workspace file searches and read-only text previews."""

from concurrent.futures import CancelledError

from PySide6.QtCore import QItemSelectionModel, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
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

    def __init__(self, parent, lookup, read_text, add_context, review_reference=None, *, multiple=False):
        super().__init__(parent)
        self.setWindowTitle("Find workspace file")
        self.resize(670, 520)
        self._lookup = lookup
        self._read_text = read_text
        self._add_context = add_context
        self._review_reference = review_reference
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
        self._multiple = multiple
        if multiple:
            self.results.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.results.itemSelectionChanged.connect(self._selection_changed)
        self.results.currentItemChanged.connect(self._selection_changed)
        layout.addWidget(self.results, 1)

        if multiple:
            references = QHBoxLayout()
            self.keep_button = QPushButton("Keep selected paths")
            self.keep_button.setAutoDefault(False)
            self.keep_button.setEnabled(False)
            self.keep_button.clicked.connect(self._keep_paths)
            references.addWidget(self.keep_button)
            self.kept = QListWidget()
            self.kept.setAccessibleName("Paths kept across searches for this message")
            self.kept.setMaximumHeight(self.kept.fontMetrics().height() * 5 + 8)
            self.kept.hide()
            references.addWidget(self.kept, 1)
            self.remove_button = QPushButton("Remove path")
            self.remove_button.setAutoDefault(False)
            self.remove_button.clicked.connect(self._remove_path)
            self.remove_button.hide()
            references.addWidget(self.remove_button)
            layout.addLayout(references)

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
        self.reference_button = QPushButton("Review send with @path…")
        self.reference_button.setVisible(review_reference is not None)
        self.reference_button.setAutoDefault(False)
        self.reference_button.setEnabled(False)
        self.reference_button.clicked.connect(self.review_reference)
        actions.addWidget(self.reference_button)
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

        for widget, key, handler in (
            (self.query, "Down", self._focus_results),
            (self.results, "Return", self.preview_text),
            (self.results, "Enter", self.preview_text),
        ):
            shortcut = QShortcut(QKeySequence(key), widget)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(handler)
        focus_query = QShortcut(QKeySequence("Ctrl+L"), self)
        focus_query.activated.connect(self._focus_query)

    def _focus_query(self):
        self.query.setFocus()
        self.query.selectAll()

    def _focus_results(self):
        if self.results.currentItem() is not None:
            self.results.setFocus()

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
        if self._multiple:
            self.kept.clear()
        self._invalidate()
        self.query.clear()

    def _kept_paths(self):
        if not self._multiple:
            return []
        return [self.kept.item(index).text() for index in range(self.kept.count())]

    def _reference_paths(self):
        paths = self._kept_paths()
        for item in sorted(self.results.selectedItems(), key=self.results.row):
            if item.text() not in paths:
                paths.append(item.text())
        return paths

    def _keep_paths(self):
        paths = self._reference_paths()
        if self._closed or not self.kept.count() < len(paths) <= 4:
            return
        self.kept.addItems(paths[self.kept.count():])
        self.kept.setCurrentRow(self.kept.count() - 1)
        self.kept.show()
        self.remove_button.show()
        self.results.clearSelection()
        self._focus_query()

    def _remove_path(self):
        if self._closed or self.kept.currentRow() < 0:
            return
        removed = self.kept.takeItem(self.kept.currentRow())
        for item in self.results.selectedItems():
            if item.text() == removed.text():
                item.setSelected(False)
        self.kept.setVisible(self.kept.count() > 0)
        self.remove_button.setVisible(self.kept.count() > 0)
        self._selection_changed()

    def _selection_changed(self):
        self._reviewed_path = None
        self.preview.clear()
        self.preview.hide()
        self.selection_button.hide()
        self.attach_button.hide()
        selected = self.results.currentItem() is not None
        self.path_button.setEnabled(selected)
        self.preview_button.setEnabled(selected)
        count = len(self._reference_paths())
        if self._multiple:
            self.keep_button.setEnabled(self.kept.count() < count <= 4)
            label = f"Review send with {count} paths…" if count > 1 else "Review send with @path…"
            self.reference_button.setText(label)
        self.reference_button.setEnabled(self._review_reference is not None and 1 <= count <= 4)
        self.status.clear()
        if count > 4:
            self.status.setText("Select at most four files for one message.")
        elif self._multiple and count:
            self.status.setText(f"{count} selected for reference. Preview and Add path use the current file.")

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
            if self._multiple and self.kept.count():
                # A new search must never silently add its top match to the message.
                self.results.setCurrentRow(0, QItemSelectionModel.SelectionFlag.NoUpdate)
                self.status.setText("Kept paths stay in the message. Click a match or press Space to include it.")
            elif self._multiple:
                self.results.setCurrentRow(0)
                self.status.setText("Use Ctrl or Shift to select up to four references. Enter previews the current file.")
            else:
                self.results.setCurrentRow(0)
                self.status.setText("Down focuses the results. Enter previews a file. Ctrl+L returns to the query.")
        else:
            self.status.setText("No matching workspace files.")

    def has_selected_path(self, path):
        return not self._closed and self._reference_selection() == path

    def _reference_selection(self):
        paths = self._reference_paths()
        if not 1 <= len(paths) <= 4:
            return None
        if len(paths) == 1:
            return paths[0]
        return tuple(paths)

    def _selected_path(self):
        item = self.results.currentItem()
        return item.text() if item is not None else None

    def review_reference(self):
        path = self._reference_selection()
        if self._closed or path is None or self._review_reference is None:
            return
        try:
            if self._review_reference(path):
                self.accept()
        except BACKEND_ERRORS as error:
            if not self._closed:
                self.status.setText(str(error))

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
