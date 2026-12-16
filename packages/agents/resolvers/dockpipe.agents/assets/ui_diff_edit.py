"""Review a single file operation without blocking Qt during Dockpipe I/O."""

from bisect import bisect_right

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFontDatabase, QKeySequence, QShortcut, QTextCursor, QTextOption
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QPlainTextEdit,
    QToolButton,
    QVBoxLayout,
)

from diff_edit import NO_NEWLINE, MoveContentError, ReviewHistoryError, ReviewReadError
from ui_common import plain_label, review_escapes
from ui_composer import begin_file_read
from ui_diff_file import ProposedFilePreview
from ui_diff_highlight import DiffHighlighter
from ui_diff_text import DiffText, visible_path


def _show_hidden_characters(preview):
    """Disambiguate literal escapes and invisible characters in hunk content only."""
    header, separator, hunks = preview.partition("\n@@ ")
    escapes = review_escapes(hunks, preserve="\n\t")
    if not escapes:
        return preview

    lines = hunks.split("\n")
    for index, line in enumerate(lines):
        if line.startswith((" ", "+", "-")):
            lines[index] = line.translate(escapes)
    return header + separator + "\n".join(lines)


def _label_line_endings(preview):
    """Label content before Qt normalizes carriage returns in the editor."""
    lines = preview.split("\n")
    in_hunk = False
    for index, line in enumerate(lines):
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk or not line.startswith((" ", "+", "-")):
            continue

        no_newline = index + 1 < len(lines) and lines[index + 1] == NO_NEWLINE
        if line.endswith("\r"):
            ending = "CR" if no_newline else "CRLF"
            line = line[:-1]
        else:
            ending = "none" if no_newline else "LF"
        lines[index] = f"{line[0]} [{ending}] {line[1:]}"
    return "\n".join(lines)


class DiffEditDialog(QDialog):
    def __init__(self, parent, reverse, prepare, save, *, origin, selectable_hunks=()):
        super().__init__(parent)
        self.action = "Revert" if reverse else "Apply"
        self.setWindowTitle(f"{self.action} file changes")
        self.resize(660, 500)
        self.save = save
        self.review = None
        self.failure_message = ""
        self.pending = None
        self.writing = False
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._finish)

        layout = QVBoxLayout(self)
        self.origin = plain_label(origin)
        self.origin.setWordWrap(True)
        layout.addWidget(self.origin)
        self.status = QPlainTextEdit()
        self.status.setAccessibleName("File operation and review scope")
        self.status.setReadOnly(True)
        self.status.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.status.setMaximumHeight(8 * self.status.fontMetrics().lineSpacing() + 12)
        self.status.setPlainText("Checking the current file with Dockpipe Files…")
        layout.addWidget(self.status, 1)
        overview = QHBoxLayout()
        self.summary = plain_label("")
        self.summary.setWordWrap(True)
        self.summary.hide()
        overview.addWidget(self.summary, 1)
        self.selectable_hunks = selectable_hunks
        self.selected_hunk = None
        self._pressed_hunk = None
        self.select_hunk = QToolButton()
        self.select_hunk.setToolTip("Close without saving and select this original hunk for a fresh review.")
        self.select_hunk.pressed.connect(self._remember_hunk)
        self.select_hunk.clicked.connect(self._select_hunk)
        self.select_hunk.hide()
        overview.addWidget(self.select_hunk)
        self.show_result = QToolButton()
        self.show_result.setText("Preview result")
        self.show_result.setToolTip("Inspect the proposed file, including unchanged lines. This clears consent.")
        self.show_result.setCheckable(True)
        self.show_result.toggled.connect(self._toggle_result)
        self.show_result.hide()
        overview.addWidget(self.show_result)
        layout.addLayout(overview)
        navigation = QHBoxLayout()
        self.whitespace = QToolButton()
        self.whitespace.setText("Show whitespace")
        self.whitespace.setToolTip("Mark spaces and tabs in the diff and file previews without changing the file.")
        self.whitespace.setCheckable(True)
        self.whitespace.toggled.connect(self._show_whitespace)
        self.whitespace.hide()
        navigation.addWidget(self.whitespace)
        self.before = QToolButton()
        self.before.setText("Before save")
        self.before.setToolTip("Compare with the workspace bytes checked for this edit.")
        self.before.setCheckable(True)
        self.before.clicked.connect(self._display_version)
        self.before.hide()
        navigation.addWidget(self.before)
        navigation.addStretch()
        self.jump = QComboBox()
        self.jump.setAccessibleName("Jump to a hunk in the reviewed file")
        self.jump.setToolTip("Jump without changing which hunks will be saved.")
        self.jump.activated.connect(self._jump_to_hunk)
        self.jump.hide()
        navigation.addWidget(self.jump)
        layout.addLayout(navigation)
        self.diff = DiffText()
        self.diff.hunk_requested.connect(self._jump_to_hunk)
        self.diff.setAccessibleName("Changes to save")
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.highlighter = DiffHighlighter(self.diff, reviewed_file=True)
        layout.addWidget(self.diff, 2)
        self.result_preview = ProposedFilePreview()
        for key, step in (("F7", 1), ("Shift+F7", -1)):
            shortcut = QShortcut(QKeySequence(key), self.result_preview)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda direction=step: self._step_result(direction))
        self.result_preview.hide()
        layout.addWidget(self.result_preview, 2)
        self.finished.connect(self.result_preview.clear)
        self.consequence = plain_label()
        self.consequence.setWordWrap(True)
        self.consequence.hide()
        layout.addWidget(self.consequence)
        self.consent = QCheckBox("Save these changes to the workspace file on disk.")
        self.consent.setEnabled(False)
        layout.addWidget(self.consent)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        self.buttons.rejected.connect(self.reject)
        self.commit = self.buttons.addButton(f"{self.action} changes", QDialogButtonBox.ButtonRole.ActionRole)
        self.commit.setAutoDefault(False)
        self.commit.setEnabled(False)
        self.consent.toggled.connect(self.commit.setEnabled)
        self.commit.clicked.connect(self._save)
        layout.addWidget(self.buttons)
        self._start(prepare, None)

    def _start(self, operation, argument):
        try:
            self.pending = begin_file_read(operation, argument)
        except ValueError as error:
            self._stop(error)
            return
        self.timer.start(60)

    def _stop(self, error):
        self.writing = False
        self.show_result.hide()
        message = str(error) or "Could not confirm the change. Check the current file before trying again."
        self.failure_message = message.translate(review_escapes(message))
        self.status.setPlainText(self.failure_message)
        if isinstance(error, (MoveContentError, ReviewHistoryError)):
            recovery = error.recovery
        elif isinstance(error, ReviewReadError):
            recovery = "No change was sent. Check the path in Files and open a fresh review."
        elif self.review is None:
            recovery = "Review unavailable. Check the file details above."
        elif self.review.edit.action in ("move_edit", "rename"):
            recovery = "Move or edit not confirmed. Check both paths in Files before trying again."
        else:
            recovery = "Save not confirmed. Check the file in Files before trying again."
        self.consequence.setText(recovery)
        self.consequence.show()
        self.consent.setChecked(False)
        self.consent.hide()
        self.buttons.clear()
        self.buttons.addButton(QDialogButtonBox.StandardButton.Close)

    def _finish(self):
        if not self.pending.done():
            return
        self.timer.stop()
        try:
            result = self.pending.result()
        except (OSError, ValueError) as error:
            self._stop(error)
            return
        if self.writing:
            self.writing = False
            self.accept()
            return
        self.review = result
        edit = self.review.edit
        path = visible_path(edit.path)
        destination = visible_path(edit.destination)
        scope = "all displayed changes"
        if self.review.hunk is not None:
            scope = f"only hunk {self.review.hunk} in this file"
            self.setWindowTitle(f"{self.action} one hunk")
        if edit.action == "move_edit":
            self.setWindowTitle(f"{self.action} · Move and edit file")
            self.status.setPlainText(f"Move {path} to {destination} and edit it?")
            consequence = (
                "Dockpipe Files moves first, then writes. If the write fails, the file stays at the destination."
            )
            if edit.skipped_modes:
                old_mode, new_mode = edit.skipped_modes
                consequence += f" The reported Git mode change ({old_mode} → {new_mode}) is excluded."
                self.consent.setText("Move the file and save the text changes.\nLeave permissions unchanged.")
            else:
                self.consent.setText("Move this file and save all displayed changes\nat the destination.")
            self.commit.setText("Move and edit")
        elif edit.action == "rename":
            self.setWindowTitle(f"{self.action} · Rename file")
            self.status.setPlainText(f"Rename {path} to {destination}?")
            consequence = (
                "The diff has no original content. This moves the current file without overwriting another file."
            )
            if edit.skipped_modes:
                old_mode, new_mode = edit.skipped_modes
                consequence += f" The reported Git mode change ({old_mode} → {new_mode}) is excluded."
                self.consent.setText("Rename the current file only.\nLeave contents and permissions unchanged.")
            else:
                self.consent.setText("Move the current workspace file\nto the displayed destination.")
            self.commit.setText("Rename file")
        elif edit.action == "delete":
            self.setWindowTitle(f"{self.action} · Delete file")
            self.status.setPlainText(f"Delete {path} from disk?")
            consequence = "This removes the entire file without using the trash. Check for unsaved edits."
            self.consent.setText("Delete the entire workspace file shown here.")
            self.commit.setText("Delete file")
        elif edit.action == "create":
            self.setWindowTitle(f"{self.action} · Create file")
            self.status.setPlainText(f"Create {path} on disk?")
            consequence = "Dockpipe Files uses its default permissions and will refuse an existing path."
            self.consent.setText("Create a new workspace file with the displayed contents.")
            self.commit.setText("Create file")
        elif edit.destination_only:
            self.setWindowTitle(f"{self.action} · Destination text only")
            self.status.setPlainText(f"{self.action} text changes in {path}?")
            consequence = "Only the destination is checked and updated. No file will move."
            if edit.skipped_modes:
                old_mode, new_mode = edit.skipped_modes
                consequence += f" The reported Git mode change ({old_mode} → {new_mode}) is excluded."
            self.consent.setText("Save the reviewed text at the destination only.")
            self.commit.setText("Save destination text")
        elif edit.skipped_modes:
            old_mode, new_mode = edit.skipped_modes
            label = "text only"
            scope = "all text changes"
            if self.review.hunk is not None:
                label = "hunk text only"
                scope = f"only the text of hunk {self.review.hunk}"
            self.setWindowTitle(f"{self.action} {label}")
            self.status.setPlainText(f"{self.action} {scope} in {path}?")
            consequence = (
                f"The reported Git mode change ({old_mode} → {new_mode}) is excluded. "
                "The file keeps its current permissions."
            )
            self.consent.setText("Save the displayed text changes only.\nLeave permissions unchanged.")
            self.commit.setText(f"{self.action} {label}")
        else:
            self.status.setPlainText(f"{self.action} {scope} · {path}?")
            consequence = "Minus lines will be removed and plus lines added. Check for unsaved edits in other windows."
            if edit.ambiguous_starts:
                starts = edit.ambiguous_starts
                location = f"line {starts[0]}"
                if len(starts) > 1:
                    location = f"{len(starts)} locations, starting at line {starts[0]}"
                    lines = ", ".join(str(start) for start in starts)
                    self.status.appendPlainText(f"Check hunks starting on current file lines {lines}.")
                    self.status.moveCursor(QTextCursor.MoveOperation.Start)
                consequence = (
                    f"Both versions match at {location}. Without Git blob IDs, Agents cannot tell "
                    "if the change already happened. Saving could remove another copy."
                )
                self.consent.setText("I checked the current file.\nSave the displayed changes to disk.")
        if edit.remaining_hunks:
            numbers = ", ".join(str(number) for number in edit.remaining_hunks)
            self.status.setPlainText(f"{self.action} remaining changes · {path}?\nOriginal hunk numbers · {numbers}")
            self.commit.setText(f"{self.action} remaining changes")
        if edit.abbreviated_review:
            consequence += " Git supplied abbreviated IDs. Only the supplied digits were verified."
        self.consequence.setText(consequence)
        self.consequence.show()
        self.consent.setAccessibleDescription(consequence)
        preview = edit.preview
        self._index_preview(preview)
        if path != edit.path or destination != edit.destination:
            header, separator, hunks = preview.partition("\n@@ ")
            header = "\n".join(visible_path(line) for line in header.split("\n"))
            preview = header + separator + hunks
            self.status.setPlainText(
                self.status.toPlainText() + "\nNonprinting characters in file names appear as Unicode escapes."
            )
        if "\r" in preview:
            preview = _label_line_endings(preview)
            self.status.setPlainText(self.status.toPlainText() + "\nBracketed line endings are shown for review only.")
        displayed = _show_hidden_characters(preview)
        if displayed != preview:
            self.status.setPlainText(
                self.status.toPlainText() + "\nIn hunk text, nonprinting Unicode characters appear as \\uXXXX or \\UXXXXXXXX "
                "and literal backslashes as \\\\. These labels are for review only."
            )
        self.diff.setPlainText(displayed)
        if self.selectable_hunks and edit.action == "write" and self.review.hunk is None and len(self._headers) > 1:
            self.diff.cursorPositionChanged.connect(self._update_hunk_choice)
            self._update_hunk_choice()
        if edit.action == "delete":
            self.show_result.setText("Preview before deletion")
            self.show_result.setToolTip("Inspect the file to be deleted. This clears consent.")
        elif edit.action == "rename":
            self.show_result.setText("Preview current file")
            self.show_result.setToolTip("Inspect the workspace file to be moved. This clears consent.")
        self.preview_label = self.show_result.text()
        self.show_result.setVisible(edit.action in ("write", "create", "move_edit") or edit.source_content is not None)
        self.consent.setEnabled(True)

    def _toggle_result(self, visible):
        self.consent.setChecked(False)
        self.consent.setEnabled(not visible)
        edit = self.review.edit
        self.show_result.setText("Back to diff" if visible else self.preview_label)
        source_only = edit.action in ("delete", "rename")
        self.before.setChecked(source_only)
        self.before.setVisible(visible and not source_only and edit.source_content is not None)
        self.diff.setVisible(not visible)
        self.whitespace.setVisible(visible or not self.summary.isHidden())
        if visible:
            self.result_preview.show()
            self._display_version()
        else:
            self.jump.setVisible(self.jump.count() > 0)
            self.result_preview.clear()
            self.diff.centerCursor()
            self.diff.setFocus()

    def _preview_lines(self):
        edit = self.review.edit
        return edit.source_lines if self.before.isChecked() else edit.result_lines

    def _display_version(self):
        edit = self.review.edit
        before = self.before.isChecked()
        content = edit.source_content if before else edit.result
        index = self._current_hunk()
        lines = self._preview_lines()
        can_jump = self.jump.count() > 0 and len(lines) == len(self._headers)
        self.jump.setVisible(can_jump)
        line = lines[index] if lines else None
        label = ""
        if can_jump:
            label = self.jump.itemText(index + 1)
        elif self.review.hunk is not None:
            label = f"Original hunk {self.review.hunk}"
        elif len(edit.remaining_hunks) == 1:
            label = f"Original hunk {edit.remaining_hunks[0]}"
        self.result_preview.display(content, line, label, before=before)
        self.result_preview.text.setFocus()

    def _current_hunk(self):
        block = self.diff.textCursor().blockNumber()
        return max(0, bisect_right(self._headers, block) - 1)

    def _original_hunk(self):
        index = self._current_hunk()
        remaining = self.review.edit.remaining_hunks
        return remaining[index] if remaining else index + 1

    def _update_hunk_choice(self):
        self._pressed_hunk = None
        number = self._original_hunk()
        self.select_hunk.setText(f"Select hunk {number}")
        self.select_hunk.setVisible(number in self.selectable_hunks)

    def _remember_hunk(self):
        self._pressed_hunk = self._original_hunk()

    def _select_hunk(self):
        number = self._pressed_hunk
        self._pressed_hunk = None
        if self.writing or self.failure_message or number not in self.selectable_hunks:
            return
        if number != self._original_hunk():
            return
        self.consent.setChecked(False)
        self.selected_hunk = number
        self.reject()

    def _step_result(self, direction):
        if not self.jump.isVisible():
            return
        index = (self._current_hunk() + direction) % len(self._headers)
        self._jump_to_hunk(index + 1)

    def _show_whitespace(self, visible):
        marker = QTextOption.Flag.ShowTabsAndSpaces
        for editor in (self.diff, self.result_preview.text):
            document = editor.document()
            options = document.defaultTextOption()
            if visible:
                options.setFlags(options.flags() | marker)
            else:
                options.setFlags(options.flags() & ~marker)
            document.setDefaultTextOption(options)

    def _index_preview(self, preview):
        """Count only the prepared edit, in the direction about to be saved."""
        added = removed = 0
        headers = []
        show_whitespace = False
        for number, text in enumerate(preview.split("\n")):
            if text.startswith("@@ "):
                headers.append(number)
            elif headers and text.startswith(("+", "-")):
                if text.startswith("+"):
                    added += 1
                else:
                    removed += 1
                if "\t" in text or text.endswith((" ", " \r")):
                    show_whitespace = True
        self._headers = headers
        if not headers:
            return
        self.whitespace.setChecked(show_whitespace)
        self.whitespace.show()
        self.summary.setText(f"Lines added · {added}    Lines removed · {removed}")
        self.summary.show()
        if len(headers) > 1:
            self.diff.hunk_blocks = headers
            self.diff.setAccessibleDescription("F7 and Shift+F7 move between hunks without changing the save scope.")
            self.result_preview.text.setAccessibleDescription(self.diff.accessibleDescription())
            self.jump.setToolTip(self.diff.accessibleDescription())
            self.jump.addItem("Jump to hunk…")
            for index, number in enumerate(headers, 1):
                if self.review.edit.remaining_hunks:
                    label = f"Original hunk {self.review.edit.remaining_hunks[index - 1]}"
                else:
                    label = f"Hunk {index} of {len(headers)}"
                self.jump.addItem(label, number)
            self.jump.show()

    def _jump_to_hunk(self, index):
        number = self.jump.itemData(index)
        if number is None:
            return
        block = self.diff.document().findBlockByNumber(number)
        cursor = QTextCursor(block)
        self.diff.setTextCursor(cursor)
        if self.show_result.isChecked():
            self.result_preview.jump_to_line(self._preview_lines()[index - 1], self.jump.itemText(index))
            self.result_preview.text.setFocus()
        else:
            self.diff.centerCursor()
            self.diff.setFocus()
        self.jump.setCurrentIndex(0)

    def _save(self):
        if self.writing or not self.review or self.show_result.isChecked() or not self.consent.isChecked():
            return
        try:
            operation = self.save()
        except ValueError as error:
            self._stop(error)
            return
        self.writing = True
        self.select_hunk.setEnabled(False)
        self.show_result.setEnabled(False)
        self.consent.setEnabled(False)
        self.commit.setEnabled(False)
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setEnabled(False)
        self.status.setPlainText("Saving the reviewed file through Dockpipe Files…")
        self._start(operation, self.review)

    def reject(self):
        if not self.writing:
            self.timer.stop()
            super().reject()
