"""Explicit, transient workspace comparison for a selected Git diff section."""

from bisect import bisect_right

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QKeySequence, QShortcut, QTextCursor, QTextFormat
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLineEdit, QPlainTextEdit, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)

from diff_edit import normalize_git_headers, selected_section, workspace_candidate
from ui_common import plain_label, review_escapes
from ui_diff_text import visible_path
from workspace_files import prepared_page_offsets, relative_parts


def comparison_path(section):
    """Accept a matching Git header and destination before any hunk."""
    lines = section.split("\n")
    if not lines or not lines[0].startswith("diff --git "):
        return None
    try:
        normalize_git_headers(lines)
    except ValueError:
        return None
    for index, line in enumerate(lines[1:], 1):
        if line.startswith(("@@", "diff ")):
            return None
        if not line.startswith("--- "):
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ b/"):
            return None
        path = lines[index + 1][6:]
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


class ProposedFilePreview(QWidget):
    """Display only the bytes already prepared for this file operation."""

    def __init__(self):
        super().__init__()
        self._content = b""
        self._offsets = []
        self._match = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.size_label = plain_label("")
        self.size_label.setWordWrap(True)
        row.addWidget(self.size_label, 1)
        self.pages = QComboBox()
        self.pages.setAccessibleName("Proposed file page")
        self.pages.currentIndexChanged.connect(self._show_page)
        row.addWidget(self.pages)
        layout.addLayout(row)
        layout.addLayout(self._search_bar())
        self.text = QPlainTextEdit()
        self.text.selectionChanged.connect(self.search_status.clear)
        self.text.setReadOnly(True)
        self.text.setUndoRedoEnabled(False)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.text.setAccessibleName("Proposed file contents")
        self.text.setPlaceholderText("The resulting file will be empty.")
        layout.addWidget(self.text, 1)
        self.notice = plain_label("", "muted")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)

    def _search_bar(self):
        row = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setAccessibleName("Find exact text across preview pages")
        self.query.setPlaceholderText("Find exact text")
        self.query.setClearButtonEnabled(True)
        self.query.setMaxLength(128)
        self.query.textChanged.connect(self._reset_search)
        row.addWidget(self.query, 1)
        self.search_status = plain_label("", "muted")
        row.addWidget(self.search_status)
        for label, key, action in (
            ("Previous", "Shift+F3", self._previous_match),
            ("Next", "F3", self._next_match),
        ):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.setToolTip(f"{label} match ({key})")
            button.clicked.connect(action)
            row.addWidget(button)
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)
        focus = QShortcut(QKeySequence.StandardKey.Find, self)
        focus.activated.connect(self.query.setFocus)
        focus.activated.connect(self.query.selectAll)
        # Consume Enter here so it cannot trigger the dialog's default button.
        for key in ("Return", "Enter"):
            submit = QShortcut(QKeySequence(key), self.query)
            submit.setContext(Qt.ShortcutContext.WidgetShortcut)
            submit.activated.connect(self._next_match)
        return row

    def _reset_search(self):
        if self._match is not None:
            cursor = self.text.textCursor()
            cursor.clearSelection()
            self.text.setTextCursor(cursor)
        self._match = None
        self.search_status.clear()

    def _previous_match(self):
        self._find(backward=True)

    def _next_match(self):
        self._find(backward=False)

    def _find(self, *, backward):
        if not self.query.text() or not self._offsets:
            self.query.setFocus()
            return
        try:
            needle = self.query.text().encode("utf-8")
        except UnicodeEncodeError:
            # The input limit counts UTF-16 units and can split a surrogate pair.
            self.search_status.setText("Incomplete text")
            return
        # Advance by one possible start, so overlapping matches work in
        # either direction. A UTF-8 needle cannot start on a continuation byte.
        if backward:
            end = len(self._content)
            if self._match is not None:
                end = self._match + len(needle) - 1
            position = self._content.rfind(needle, 0, end)
            if position < 0:
                position = self._content.rfind(needle)
        else:
            start = self._match + 1 if self._match is not None else 0
            position = self._content.find(needle, start)
            if position < 0:
                position = self._content.find(needle)
        if position < 0:
            self.search_status.setText("No match")
            return
        index = bisect_right(self._offsets, position) - 1
        with QSignalBlocker(self.pages):
            self.pages.setCurrentIndex(index)
        self._show_page(index, match=(position, position + len(needle)))
        self._match = position
        line = self._content.count(b"\n", 0, position) + 1
        self.search_status.setText(f"Line {line:,}")

    def display(self, content, line=None, hunk_label="", *, before=False):
        self._version = "Before save" if before else "Result"
        self.text.setAccessibleName("File contents before saving" if before else "Proposed file contents")
        self.text.setPlaceholderText("The file is empty." if before else "The resulting file will be empty.")
        self._content = content
        self._offsets = prepared_page_offsets(content)
        count = len(self._offsets) - 1
        with QSignalBlocker(self.pages):
            self.pages.clear()
            for number in range(1, count + 1):
                self.pages.addItem(f"Page {number} of {count}")
        self.pages.setVisible(count > 1)
        self.jump_to_line(line, hunk_label)

    def jump_to_line(self, line, hunk_label=""):
        self._target_line = line
        self._hunk_label = hunk_label
        self._target_page, self._target_block = self._locate(line)
        with QSignalBlocker(self.pages):
            self.pages.setCurrentIndex(self._target_page)
        self._show_page(self._target_page)

    def _locate(self, line):
        if not line or not self._content:
            return 0, None
        # Count Git line breaks in the prepared bytes. A page can begin
        # mid-line, or exactly at the first byte after an LF.
        remaining = line - 1
        for index, start in enumerate(self._offsets[:-1]):
            end = self._offsets[index + 1]
            breaks = self._content.count(b"\n", start, end)
            if remaining < breaks or (remaining == breaks and not self._content.endswith(b"\n", start, end)):
                return index, remaining
            remaining -= breaks
        return len(self._offsets) - 2, None

    def _show_page(self, index, *, match=None):
        self._reset_search()
        if not 0 <= index < len(self._offsets) - 1:
            return
        start, end = self._offsets[index:index + 2]
        # Include the rest of a match that straddles two prepared pages.
        if match:
            end = max(end, match[1])
        text = self._content[start:end].decode("utf-8")
        escapes = review_escapes(text, preserve="\n\t")
        if escapes:
            self.notice.setText("This page uses Unicode escapes for hidden characters and doubles literal backslashes.")
        self.notice.setVisible(bool(escapes))
        self.text.setPlainText(text.translate(escapes) if escapes else text)
        self.text.setExtraSelections([])
        label = f"{self._version} · {len(self._content):,} bytes"
        if index == self._target_page and self._target_line:
            if self._hunk_label:
                label += f" · {self._hunk_label}"
            cursor = self.text.textCursor()
            if self._target_block is None:
                label += " · End of file"
                cursor.movePosition(QTextCursor.MoveOperation.End)
            else:
                label += f" · Line {self._target_line:,}"
                cursor = QTextCursor(self.text.document().findBlockByNumber(self._target_block))
                _highlight_line(self.text, cursor)
            self.text.setTextCursor(cursor)
            self.text.centerCursor()
        self.size_label.setText(label)
        if match:
            # Search original bytes, then map both ends through the same
            # display escapes and UTF-16 positions used by Qt.
            def cursor_position(offset):
                prefix = self._content[start:offset].decode("utf-8")
                return len(prefix.translate(escapes).encode("utf-16-le")) // 2

            cursor = self.text.textCursor()
            cursor.setPosition(cursor_position(match[0]))
            cursor.setPosition(cursor_position(match[1]), QTextCursor.MoveMode.KeepAnchor)
            self.text.setTextCursor(cursor)
            self.text.centerCursor()

    def clear(self):
        self._content = b""
        self._offsets = []
        self._hunk_label = ""
        self.query.clear()
        self._reset_search()
        self.size_label.clear()
        self.pages.clear()
        self.text.setExtraSelections([])
        self.text.clear()
        self.hide()


def _highlight_line(editor, cursor):
    highlight = QTextEdit.ExtraSelection()
    highlight.cursor = cursor
    background = editor.palette().highlight().color()
    background.setAlpha(55)
    highlight.format.setBackground(background)
    highlight.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
    editor.setExtraSelections([highlight])


class DiffFilePreview(QWidget):
    """Drop pending reads when the selected section or update changes."""

    def __init__(self, read_file, check_target, *, workspace=None):
        super().__init__()
        self.read_file = read_file
        self.check_target = check_target
        self.workspace = workspace
        self.pending = None
        self.timer = QTimer(self)
        self.timer.setInterval(50)
        self.timer.timeout.connect(self._finish)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.side = QComboBox()
        self.side.currentIndexChanged.connect(self._select_side)
        row.addWidget(self.side)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setAccessibleName("Current workspace file path")
        row.addWidget(self.path, 1)
        self.old_line = QPushButton()
        self.new_line = QPushButton()
        self.old_line.setToolTip("Go to the hunk start in the current file using the original line number.")
        self.new_line.setToolTip("Go to the hunk start in the current file using the resulting line number.")
        for button in (self.old_line, self.new_line):
            button.setAutoDefault(False)
            row.addWidget(button)
        self.old_line.clicked.connect(lambda: self._jump_to_hunk(self._old_line))
        self.new_line.clicked.connect(lambda: self._jump_to_hunk(self._new_line))
        self.open_button = QPushButton("View current file")
        self.open_button.setAutoDefault(False)
        self.open_button.clicked.connect(self._open)
        row.addWidget(self.open_button)
        layout.addLayout(row)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        navigation = QHBoxLayout()
        navigation.addWidget(self.status, 1)
        self.jump = QLineEdit()
        self.jump.setPlaceholderText("Page L42 /text")
        self.jump.setAccessibleName("Go to workspace file page, line or text")
        self.jump.setToolTip(
            "Enter a page, L42 for line 42, or /text to find an exact match. "
            "Press Enter again for the next match. Line and text searches scan up to 1 MiB."
        )
        self.jump.setFixedWidth(self.jump.fontMetrics().horizontalAdvance("Page L42 /text") + 24)
        self.jump.returnPressed.connect(self._jump_to_page)
        navigation.addWidget(self.jump)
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
        self._old_line = 0
        self._new_line = 0
        self.side.clear()
        self.side.hide()
        self._select_path(None)
        self.hide()

    def _select_side(self, index):
        if index >= 0:
            self._select_path(self.side.itemData(index))

    def _offer_paths(self, description, first, second, *, default):
        self.side.setAccessibleName(description)
        for label, path in (first, second):
            self.side.addItem(label, path)
        self.side.setCurrentIndex(default)
        self.side.show()

    def _select_path(self, path):
        self.discard_snapshot()
        self.selected_path = path
        self.path.setText(visible_path(path or ""))

    def discard_snapshot(self):
        """Drop displayed and in-flight pages without changing the selected path."""
        self.timer.stop()
        self.pending = None
        self._clear_page()
        self.status.clear()
        self.status.hide()
        self.open_button.setEnabled(True)

    def select(self, section):
        self.reset()
        if self.read_file is None:
            return
        path = comparison_path(section)
        if path:
            candidate = None
            if self.workspace is not None:
                try:
                    change = selected_section(section, 1)
                except ValueError:
                    # A partial preview may still have matching file headers.
                    pass
                else:
                    if change.path == path:
                        candidate = workspace_candidate(self.workspace, change)
            if candidate:
                self._offer_paths(
                    "Workspace path to inspect",
                    ("Reported path", path),
                    ("Without prefix", candidate),
                    default=0,
                )
            else:
                self._select_path(path)
            self.show()
            return

        try:
            change = selected_section(section, 1)
        except ValueError:
            return
        if change.action in ("create", "delete", "mode"):
            # A deletion has no destination. Metadata-only changes have no hunks.
            self._select_path(change.path)
        elif change.action in ("rename", "move_edit"):
            self._offer_paths(
                "Workspace path for moved file",
                ("Source", change.path),
                ("Destination", change.destination),
                default=1,
            )
        else:
            return
        self.show()

    def set_hunk_lines(self, old_line, new_line):
        self._old_line = old_line
        self._new_line = new_line
        shared = old_line == new_line
        self.old_line.setText(f"Hunk L{old_line}" if shared else f"Old L{old_line}")
        self.new_line.setText(f"New L{new_line}")
        self._show_hunk_lines()

    def _show_hunk_lines(self):
        available = self.page is not None and bool(self.page.text)
        self.old_line.setVisible(available and self._old_line > 0)
        self.new_line.setVisible(available and self._new_line > 0 and self._new_line != self._old_line)

    def _jump_to_hunk(self, line):
        if self.page is not None and line > 0:
            self._load(None, self.page.version, line=line)

    def _clear_page(self):
        self.page = None
        self._show_hunk_lines()
        self.search_origin = None
        self.jump.clear()
        self.jump.hide()
        self.previous.hide()
        self.next_page.hide()
        self.text.setExtraSelections([])
        self.text.clear()
        self.text.hide()

    def _open(self):
        self._load(0, None)

    def _jump_to_page(self):
        if self.page is None:
            return
        if self.jump.text().startswith("/"):
            query = self.jump.text()[1:]
            if not 1 <= len(query) <= 128:
                self.status.setText("Enter 1 to 128 characters after /.")
                return
            self._load(None, self.page.version, find=query)
            return
        number = self.jump.text().strip()
        if number.startswith(("l", "L")):
            digits = number[1:]
            if not (digits.isascii() and digits.isdecimal() and len(digits) <= 7 and int(digits)):
                self.status.setText("Enter a line number like L42.")
                self.jump.selectAll()
                return
            self._load(None, self.page.version, line=int(digits))
            return
        digits = number.isascii() and number.isdecimal() and len(number) <= len(str(self.page.count))
        target = int(number) if digits else 0
        if not 1 <= target <= self.page.count:
            self.status.setText(f"Enter a page from 1 to {self.page.count}.")
            self.jump.selectAll()
            return
        self._load(target - 1, self.page.version)

    def _move(self, direction):
        if self.page is None:
            return
        index = self.page.index + direction
        if 0 <= index < self.page.count:
            self._load(index, self.page.version)

    def _load(self, index, version, *, line=None, find=None):
        if not self.selected_path or self.pending is not None:
            return
        previous = self.page
        self._clear_page()
        self.status.show()
        try:
            self.check_target()
            if find is not None:
                after = previous.match_byte if previous.match == find else -1
                self.pending = self.read_file(self.selected_path, index, version, find=find, after=after)
                self.search_origin = (previous, find)
            elif line is None:
                self.pending = self.read_file(self.selected_path, index, version)
            else:
                self.pending = self.read_file(self.selected_path, index, version, line=line)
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
        search = self.search_origin
        self.search_origin = None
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
        if page is None and search is not None:
            page, query = search
            self._show_page(page)
            self.status.setText(f"No match in first 1 MiB · Page {page.index + 1} of {page.count}")
            self.jump.setText("/" + query)
            self.jump.setFocus()
            return
        self._show_page(page)
        if page.line_number is not None:
            self._show_location(page)

    def _show_page(self, page):
        self.page = page
        self._show_hunk_lines()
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
        self.jump.setVisible(bool(page.text))

    def _show_location(self, page):
        # Qt collapses CRLF and indexes text in UTF-16 code units.
        prefix = page.text[:page.line_offset].replace("\r\n", "\n")
        cursor = self.text.textCursor()
        cursor.setPosition(len(prefix.encode("utf-16-le")) // 2)
        self.text.setTextCursor(cursor)
        self.text.centerCursor()
        self.status.setText(f"Line {page.line_number} · Page {page.index + 1} of {page.count} · Read-only")
        if not page.match:
            _highlight_line(self.text, cursor)
            self.text.setFocus()
            return
        highlight = QTextEdit.ExtraSelection()
        highlight.cursor = cursor
        end = cursor.position() + len(page.match.encode("utf-16-le")) // 2
        highlight.cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        highlight.format.setBackground(self.text.palette().highlight())
        highlight.format.setForeground(self.text.palette().highlightedText())
        self.text.setExtraSelections([highlight])
        self.jump.setText("/" + page.match)
        self.jump.setFocus()
