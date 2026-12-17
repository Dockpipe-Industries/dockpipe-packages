"""Bounded plan and diff previews with explicit workspace actions."""

from dataclasses import dataclass
import re

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QFont, QFontDatabase, QKeySequence, QShortcut, QTextCharFormat, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
)

from diff_edit import quoted_git_paths, review_section
from history import PLAN_HEADING, review_heading
from ui_common import plain_label, provider_name, worker_label
from ui_composer import normalize_editor_text
from ui_diff_edit import DiffEditDialog
from ui_diff_file import DiffFilePreview
from ui_diff_highlight import DiffHighlighter
from ui_diff_text import DiffText, visible_path
from ui_plan_revision import PlanRevisionDialog


HUNK_HEADER = re.compile(
    r"@@ -(?P<old_line>[0-9]+)(?:,(?P<old_count>[0-9]{1,10}))? "
    r"\+(?P<new_line>[0-9]+)(?:,(?P<new_count>[0-9]{1,10}))? @@"
)
PLAN_STEP = re.compile(r"- \[(pending|inProgress|completed)\] ([^\r\n\u2028\u2029]+)")
STEP_STATUS = {"pending": "Pending", "inProgress": "In progress", "completed": "Completed"}


@dataclass(frozen=True)
class ActivityPreview:
    title: str
    kind: str
    body: str
    steps: tuple[tuple[str, str], ...] = ()
    writable_run: str = ""
    message_index: int = -1
    edit_notice: str = ""
    plain_plan: bool = False
    # Page positions and visible text can repeat as the transcript advances.
    source_run: str = ""
    sequence: int | None = None


def diff_preview(title, body, run_id, read_only, status, *, sequence, message_index=-1):
    """Offer review only for the latest patch from a successful writable run."""
    writable_run = ""
    if read_only != 0:
        notice = "This run had read-only access."
    elif status == "superseded":
        notice = "A newer diff replaced this patch. Check the run transcript and workspace for changes."
    elif status in ("running", "approval", "question", "cancelling"):
        notice = "This run is still active. Reopen the last diff after it finishes successfully."
    elif status == "success" and run_id:
        writable_run = run_id
        notice = ""
    else:
        notice = "This run did not confirm success. Check the workspace for changes before continuing."
    return ActivityPreview(
        title, "diff", body, writable_run=writable_run, message_index=message_index,
        edit_notice=notice, source_run=run_id, sequence=sequence,
    )


def activity_heading(message):
    """Return a linkable heading only for a recognized Codex tool update."""
    return review_heading(message.get("provider"), message.get("role"), message.get("text", ""))


def _update_title(label, message, providers):
    provider = provider_name(providers, message["provider"])
    title = f"{label} · {provider}"
    if message.get("parent"):
        title += f" · {worker_label(message)}"
    return title


def plan_preview(message, providers, *, label="Earlier plan", index=-1):
    heading = activity_heading(message)
    if heading not in ("Plan update", PLAN_HEADING):
        raise ValueError("The selected update is not a Codex plan.")
    body = message["text"][len(heading) + 1:]
    steps = ()
    if heading == PLAN_HEADING:
        body, steps = _plan_details(body)
    return ActivityPreview(
        _update_title(label, message, providers), "plan", body, steps, message_index=index,
        plain_plan=heading == "Plan update", source_run=message.get("run", ""), sequence=message.get("first_sequence"),
    )


def message_diff_preview(message, providers, *, label="Earlier diff", index=-1):
    if activity_heading(message) != "Diff update":
        raise ValueError("The selected update is not a Codex diff.")
    return diff_preview(
        _update_title(label, message, providers), message["text"].removeprefix("Diff update\n"),
        message.get("run", ""), message.get("read_only"), message.get("diff_status", message.get("status")),
        sequence=message.get("first_sequence"), message_index=index,
    )


def activity_previews(messages, providers):
    """Recognize Codex plan and diff tool updates."""
    previews = []
    counts = {"plan": 0, "diff": 0}
    for index, message in enumerate(messages):
        heading = activity_heading(message)
        if not heading:
            continue

        if heading in ("Plan update", PLAN_HEADING):
            counts["plan"] += 1
            label = f"Plan update {counts['plan']}"
            preview = plan_preview(message, providers, label=label, index=index)
        else:
            counts["diff"] += 1
            label = f"{heading} {counts['diff']}"
            preview = message_diff_preview(message, providers, label=label, index=index)
        previews.append(preview)
    previews.reverse()
    return previews


def _plan_details(body):
    plan, _, explanation = body.partition("\nExplanation\n")
    lines = plan.split("\n")
    if len(lines) > 30:
        return body, ()

    steps = []
    for line in lines:
        match = PLAN_STEP.fullmatch(line)
        if match is None:
            return body, ()

        status, step = match.groups()
        if not step.strip():
            return body, ()
        steps.append((STEP_STATUS[status], step))

    return explanation, tuple(steps)


class ActivityPreviewDialog(QDialog):
    """Show transcript updates and require a separate review before editing files."""

    edit_finished = Signal()
    edit_failed = Signal()

    def __init__(
        self, previews, parent, *, add_quote=None, add_revision=None, read_file=None, check_file=None,
        edit_file=None, workspace=None, steering=None,
    ):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Plan and diff previews")
        available = self.screen().availableGeometry()
        self.resize(min(820, available.width() - 40), min(700, available.height() - 40))
        self.previews = previews
        self._section_cache = None
        self.add_quote = add_quote
        self.add_revision = add_revision
        self.steering = steering
        self.edit_file = edit_file
        self._write_notice = ""
        self.latest_plan = next((item for item in previews if item.kind == "plan"), None)

        layout = QVBoxLayout(self)
        layout.addLayout(self._find_bar())

        selector = QHBoxLayout()
        label = plain_label("&Update")
        self.selector = QComboBox()
        self.selector.setAccessibleName("Choose a plan or diff update")
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.selector.setMinimumContentsLength(20)
        self.selector.addItems([preview.title for preview in previews])
        label.setBuddy(self.selector)
        selector.addWidget(label)
        selector.addWidget(self.selector, 1)
        layout.addLayout(selector)

        self.files = QComboBox()
        self.files.setAccessibleName("Select a file section in the diff preview")
        self.files.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.files.setMinimumContentsLength(20)
        self.files.activated.connect(lambda index: self._select_passage(self.files, index))
        layout.addWidget(self.files)

        self._hunk_targets = {}
        self._hunk_lines = {}
        self.passages = QComboBox()
        self.passages.setAccessibleName("Select a plan step or diff hunk")
        self.passages.activated.connect(lambda index: self._select_passage(self.passages, index))
        passage_row = QHBoxLayout()
        passage_row.addWidget(self.passages, 1)
        self.select_match = QPushButton("Select this hunk")
        self.select_match.setAutoDefault(False)
        self.select_match.clicked.connect(self._select_matching_section)
        self.select_match.hide()
        self.find_query.textChanged.connect(self._clear_match_action)
        passage_row.addWidget(self.select_match)
        layout.addLayout(passage_row)

        self.views = QStackedWidget()
        self.plan = QTextBrowser()
        self.plan.setAccessibleName("Read-only plan")
        self.plan.setOpenLinks(False)
        self.plan.setOpenExternalLinks(False)
        self.views.addWidget(self.plan)

        self.diff = DiffText(self._select_header)
        self.diff.setAccessibleName("Read-only diff")
        self.diff.setAccessibleDescription(
            "Double-click a file or hunk header or press Enter on it to select changes. "
            "F7 selects the next hunk. F8 selects the next file. Hold Shift to go back."
        )
        self.diff.hunk_requested.connect(self._select_hunk)
        self.diff.file_requested.connect(self._step_file)
        self.diff.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.diff.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.highlighter = DiffHighlighter(self.diff)
        self.views.addWidget(self.diff)
        self.panes = QSplitter(Qt.Orientation.Vertical)
        self.panes.setChildrenCollapsible(False)
        self.panes.addWidget(self.views)
        layout.addWidget(self.panes, 1)

        def check_current_file():
            check_file(self.previews[self.selector.currentIndex()])

        self.comparison = DiffFilePreview(read_file, check_current_file, workspace=workspace)
        self._comparison_section = None
        self.panes.addWidget(self.comparison)
        self.panes.setStretchFactor(0, 1)
        self.finished.connect(lambda _: self.comparison.reset())
        self.files.currentIndexChanged.connect(self._file_changed)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setAutoDefault(False)
        self.notice = plain_label("", "muted")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.whole_file = buttons.addButton("Select whole file", QDialogButtonBox.ButtonRole.ActionRole)
        self.whole_file.setAutoDefault(False)
        self.whole_file.setToolTip("Moves, creations and deletions require the complete file.")
        self.whole_file.clicked.connect(self._select_whole_file)
        self.whole_file.hide()
        self.apply_file = buttons.addButton("Apply file…", QDialogButtonBox.ButtonRole.ActionRole)
        self.revert_file = buttons.addButton("Revert file…", QDialogButtonBox.ButtonRole.ActionRole)
        self._pressed_edit = None
        self.finished.connect(self._cancel_press)
        for button, reverse in ((self.apply_file, False), (self.revert_file, True)):
            button.pressed.connect(lambda reverse=reverse: self._press_edit(reverse))
            button.clicked.connect(lambda checked=False, reverse=reverse: self._open_review(reverse))
            button.setAutoDefault(False)
            button.hide()
        revise_label = "Revise plan to steer…" if steering else "Revise plan…"
        self.revise_button = buttons.addButton(revise_label, QDialogButtonBox.ButtonRole.ActionRole)
        self.revise_button.setAutoDefault(False)
        self.revise_button.clicked.connect(self._revise)
        self.quote_button = buttons.addButton("Quote in draft", QDialogButtonBox.ButtonRole.ActionRole)
        self.quote_button.setAutoDefault(False)
        self.quote_button.clicked.connect(self._quote)
        self.plan.selectionChanged.connect(self._selection_changed)
        self.diff.selectionChanged.connect(self._selection_changed)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.selector.currentIndexChanged.connect(self._show_update)
        self._show_update(self.selector.currentIndex())

    def _find_bar(self):
        layout = QHBoxLayout()
        self.find_query = QLineEdit()
        self.find_query.setPlaceholderText("Find in this update")
        self.find_query.setAccessibleName("Find in this update")
        self.find_query.setClearButtonEnabled(True)
        self.find_query.setMaxLength(128)
        self.find_status = plain_label("", "muted")
        self.find_query.textChanged.connect(self.find_status.clear)
        self.find_query.returnPressed.connect(self._find)
        layout.addWidget(self.find_query, 1)
        layout.addWidget(self.find_status)

        for label, key, backward in (("Previous", "Shift+F3", True), ("Next", "F3", False)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.setAccessibleName(f"{label} match in this update")
            button.setToolTip(f"{label} match ({key})")
            button.clicked.connect(lambda checked=False, previous=backward: self._find(previous))
            layout.addWidget(button)
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(lambda previous=backward: self._find(previous))

        focus = QShortcut(QKeySequence.StandardKey.Find, self)
        focus.activated.connect(self.find_query.setFocus)
        focus.activated.connect(self.find_query.selectAll)
        escape = QShortcut(QKeySequence("Escape"), self.find_query)
        escape.setContext(Qt.ShortcutContext.WidgetShortcut)
        escape.activated.connect(lambda: self.views.currentWidget().setFocus())
        return layout

    def _find(self, backward=False):
        query = self.find_query.text()
        if not query:
            return

        viewer = self.views.currentWidget()
        document = viewer.document()
        flags = QTextDocument.FindFlag(0)
        start = QTextCursor(document)
        if backward:
            flags = QTextDocument.FindFlag.FindBackward
            start.movePosition(QTextCursor.MoveOperation.End)
        match = document.find(query, viewer.textCursor(), flags)
        if match.isNull():
            match = document.find(query, start, flags)

        # Even a match spanning a complete header is only a text selection.
        for selector in (self.files, self.passages):
            with QSignalBlocker(selector):
                selector.setCurrentIndex(0)
        if match.isNull():
            self.find_status.setText("No matches")
            match = viewer.textCursor()
            match.clearSelection()
        else:
            self.find_status.clear()
        with QSignalBlocker(viewer):
            viewer.setTextCursor(match)
        self._selection_changed()
        section = self._matching_section()
        if section is not None:
            selector, _ = section
            self.select_match.setText("Select this file" if selector is self.files else "Select this hunk")
            self.select_match.show()
        viewer.ensureCursorVisible()

    def _matching_section(self):
        if self.views.currentWidget() is not self.diff:
            return None
        cursor = self.diff.textCursor()
        if not cursor.hasSelection():
            return None

        # Removed and added text can look like a pair of file headers.
        # Always prefer the smaller target when a match is inside a hunk.
        for index in range(1, self.passages.count()):
            start, end = self.passages.itemData(index)
            if start <= cursor.selectionStart() and cursor.selectionEnd() <= end:
                return self.passages, index

        header = self.diff.document().findBlock(cursor.selectionStart()).text()
        if not header.startswith((
            "diff --git ", "--- ", "+++ ", "rename from ", "rename to ",
            "old mode ", "new mode ", "new file mode ", "deleted file mode ",
        )):
            return None
        for index in range(1, self.files.count()):
            start, end = self.files.itemData(index)
            if start <= cursor.selectionStart() and cursor.selectionEnd() <= end:
                return self.files, index
        return None

    def _select_matching_section(self):
        if not self.select_match.isVisible():
            return
        section = self._matching_section()
        if section is not None:
            selector, index = section
            selector.setCurrentIndex(index)
            self._select_passage(selector, index)

    def _show_update(self, index):
        self._cancel_press()
        if index < 0:
            return

        self.find_query.clear()
        self.notice.setText("Select text to quote in your draft. Check the recipient before sending.")
        self.notice.setVisible(self.add_quote is not None)
        self.quote_button.setVisible(self.add_quote is not None)
        self.quote_button.setEnabled(False)
        self._hunk_targets.clear()
        self._hunk_lines.clear()
        self.diff.hunk_blocks.clear()
        self.files.hide()
        self.files.clear()
        self.files.addItem("Select a file section…")
        self.passages.clear()
        self.passages.addItem("Select a passage…")
        preview = self.previews[index]
        self.revise_button.setVisible(self._can_revise(preview))
        if preview.kind == "diff":
            self.diff.setPlainText(preview.body)
            self.views.setCurrentWidget(self.diff)
            self._index_diff()
            self.files.setVisible(self.files.count() > 1)
            self.passages.setVisible(self.passages.count() > 1)
            self._selection_changed()
            return

        self.plan.clear()
        cursor = QTextCursor(self.plan.document())
        body_style = QTextCharFormat()
        status_style = QTextCharFormat()
        status_style.setFontWeight(QFont.Weight.DemiBold)
        if preview.body:
            cursor.insertText(preview.body, body_style)

        for number, (status, step) in enumerate(preview.steps, start=1):
            if cursor.position():
                cursor.insertBlock()
                cursor.insertBlock()
            start = cursor.position()
            title = f"Step {number} · {status}"
            cursor.insertText(title, status_style)
            cursor.insertBlock()
            cursor.insertText(step, body_style)
            self.passages.addItem(title, (start, cursor.position()))
        self.views.setCurrentWidget(self.plan)
        self.passages.setVisible(bool(preview.steps))
        self._selection_changed()

    def _index_diff(self):
        """Index displayed ranges only. A preview can stop mid-hunk."""
        git_sections = []
        file_hunk = 0
        unified_sections = []
        document = self.diff.document()
        block = document.begin()
        while block.isValid():
            line = block.text()
            if line.startswith("diff --git "):
                try:
                    quoted = quoted_git_paths(line)
                except ValueError:
                    quoted = None
                name = line.removeprefix("diff --git ")
                if quoted:
                    source, destination = quoted
                    name = source.path
                    if source.path != destination.path:
                        name += f" → {destination.path}"
                git_sections.append((block.position(), name))
                file_hunk = 0
            elif line.startswith("--- ") and block.next().text().startswith("+++ "):
                destination = block.next().text()[4:].split("\t", 1)[0]
                if destination == "/dev/null":
                    destination = line[4:].split("\t", 1)[0]
                unified_sections.append((block.position(), destination))

            header = HUNK_HEADER.match(line)
            if not header:
                block = block.next()
                continue

            # Counts distinguish file headers from removed and added lines
            # that happen to start with "--- " and "+++ ".
            removed = int(header.group("old_count") or 1)
            added = int(header.group("new_count") or 1)
            old_line = header.group("old_line")
            new_line = header.group("new_line")
            self._hunk_lines[self.passages.count()] = (
                int(old_line) if removed and len(old_line) <= 7 else 0,
                int(new_line) if added and len(new_line) <= 7 else 0,
            )
            self.diff.hunk_blocks.append(block.blockNumber())
            start = block.position()
            end = start + block.length() - 1
            block = block.next()
            while block.isValid():
                line = block.text()
                if line.startswith("-") and removed:
                    removed -= 1
                elif line.startswith("+") and added:
                    added -= 1
                elif line.startswith(" ") and removed and added:
                    removed -= 1
                    added -= 1
                elif not line.startswith("\\ "):
                    break
                end = block.position() + block.length() - 1
                block = block.next()
            file_hunk += 1
            label = f"Diff hunk {self.passages.count()}"
            if git_sections:
                number = len(git_sections)
                self._hunk_targets[self.passages.count()] = (number, file_hunk)
                label = f"File {number} · Hunk {file_hunk}"
            self.passages.addItem(label, (start, end))

        # A Git section includes its own --- / +++ pair and may have only
        # rename or mode metadata. Prefer its outer boundaries throughout.
        sections = git_sections or unified_sections
        for index, (start, name) in enumerate(sections):
            if index + 1 < len(sections):
                end = sections[index + 1][0] - 1
            else:
                end = document.characterCount() - 1
                if document.lastBlock().text() == "":
                    end -= 1
            name = visible_path(name)
            label = name if len(name) <= 100 else name[:48] + "…" + name[-48:]
            self.files.addItem(f"File {index + 1} · {label}", (start, end))

    def _step_file(self, previous):
        count = self.files.count() - 1
        if count <= 0:
            return
        cursor = self.diff.textCursor()
        position = cursor.selectionStart()
        index = count if previous else 1
        if position or cursor.hasSelection():
            for current in range(1, count + 1):
                start, end = self.files.itemData(current)
                if start <= position <= end:
                    step = -1 if previous else 1
                    index = (current - 1 + step) % count + 1
                    break
        self.files.setCurrentIndex(index)
        self._select_passage(self.files, index)

    def _select_hunk(self, index):
        self.passages.setCurrentIndex(index)
        self._select_passage(self.passages, index)

    def _select_header(self, position):
        for selector in (self.files, self.passages):
            for index in range(1, selector.count()):
                start, _ = selector.itemData(index)
                if start == position:
                    selector.setCurrentIndex(index)
                    self._select_passage(selector, index)
                    return True
        return False

    def _edit_target(self):
        if self.files.currentIndex() > 0:
            return self.files.currentIndex(), None
        cursor = self.diff.textCursor()
        if self.passages.currentData() != (cursor.selectionStart(), cursor.selectionEnd()):
            return 0, None
        return self._hunk_targets.get(self.passages.currentIndex(), (0, None))

    def _edit_section(self, number):
        if number <= 0:
            return None
        preview = self.previews[self.selector.currentIndex()]
        if self._section_cache is not None:
            previous, file_number, section = self._section_cache
            if previous is preview and file_number == number:
                return section
        try:
            section = review_section(preview.body, number)
        except ValueError:
            section = None
        self._section_cache = preview, number, section
        return section

    def select_reported_file(self, number):
        """Follow a worker report only when the rendered and recorded Git sections agree."""
        body = self.previews[self.selector.currentIndex()].body
        sections = sum(line.startswith("diff --git ") for line in body.split("\n"))
        if 1 <= number <= sections and self.files.count() == sections + 1:
            self.files.setCurrentIndex(number)
            self._select_passage(self.files, number)

    def _select_whole_file(self):
        number, hunk = self._edit_target()
        section = self._edit_section(number)
        if hunk is None or section is None or section.action == "write":
            return
        self.files.setCurrentIndex(number)
        self._select_passage(self.files, number)

    def set_write_notice(self, message):
        if self._write_notice == message:
            return
        self._write_notice = message
        if self.views.currentWidget() is self.diff:
            self._show_diff_hint()
            self._show_edit_actions()

    def _show_edit_actions(self):
        self._cancel_press()
        preview = self.previews[self.selector.currentIndex()]
        number, hunk = self._edit_target()
        section = self._edit_section(number)
        editable = (
            section is not None and section.action != "mode" and self.edit_file is not None
            and bool(preview.writable_run) and not self._write_notice
        )
        whole_file = editable and hunk is not None and section.action != "write"
        self.whole_file.setVisible(whole_file)
        editable = editable and not whole_file
        scope = "hunk" if hunk is not None else "file"
        if section and section.action == "write" and section.skipped_modes:
            scope = "hunk text only" if hunk is not None else "text only"
        if section and section.action == "move_edit" and section.skipped_modes:
            scope = "move and text"
        if section and section.action == "rename" and section.skipped_modes:
            scope = "rename only"
        self.apply_file.setText(f"Apply {scope}…")
        self.revert_file.setText(f"Revert {scope}…")
        self.apply_file.setVisible(editable)
        self.revert_file.setVisible(editable)

    def choose_file_path(self, reported, candidate):
        message = (
            "The reported path starts with the workspace folder. Which path should Dockpipe Files check?\n\n"
            f"Reported path\n{visible_path(reported)}\n\n"
            f"Without workspace prefix\n{visible_path(candidate)}\n\n"
            "The shorter path requires both file versions to match the diff. You’ll review before saving."
        )
        return self._choose_path(message, ("Use reported path", reported), ("Remove prefix", candidate))

    def choose_move_path(self, source, destination):
        message = (
            f"Move from\n{visible_path(source)}\n\nTo\n{visible_path(destination)}\n\n"
            "Choose Move and edit to review the whole change. If the file already moved, "
            "choose Destination text only to check and edit the destination without moving anything."
        )
        return self._choose_path(message, ("Move and edit", source), ("Destination text only", destination))

    def _choose_path(self, message, first, second):
        prompt = QMessageBox(self)
        prompt.setWindowTitle("Choose a file to check")
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setText(message)
        original = prompt.addButton(first[0], QMessageBox.ButtonRole.ActionRole)
        alternate = prompt.addButton(second[0], QMessageBox.ButtonRole.ActionRole)
        cancel = prompt.addButton(QMessageBox.StandardButton.Cancel)
        prompt.setDefaultButton(cancel)
        prompt.setEscapeButton(cancel)
        try:
            prompt.exec()
            if prompt.clickedButton() == original:
                return first[1]
            if prompt.clickedButton() == alternate:
                return second[1]
            return None
        finally:
            prompt.deleteLater()

    def _show_diff_hint(self):
        message = self.diff.accessibleDescription()
        preview = self.previews[self.selector.currentIndex()]
        if preview.edit_notice:
            message = preview.edit_notice + " " + message
        if preview.writable_run and self._write_notice:
            message = self._write_notice + " " + message
        number, hunk = self._edit_target()
        section = self._edit_section(number)
        if section:
            counts = section.line_counts(hunk)
            if counts:
                added, removed = counts
                scope = "File" if hunk is None else "Hunk"
                message = f"{scope} diff (+{added}, −{removed}). " + message
        if number > 0 and section is None:
            message = "Preview only. This file lacks a complete, supported Git change. " + message
        elif section and section.action == "mode":
            message = "Preview only. Agents cannot change file permissions. " + message
        elif section and section.action == "rename" and section.skipped_modes:
            message = "Apply and Revert rename the file only. Contents and permissions stay unchanged. " + message
        elif section and section.action == "move_edit" and section.skipped_modes:
            message = "Apply and Revert move the file and edit its text. Permissions stay unchanged. " + message
        elif section and section.skipped_modes:
            message = "Apply and Revert affect text only. Permissions stay unchanged. " + message
        if self.add_quote is not None:
            message += " Only selected text goes into a quote."
        self.notice.setText(message)
        self.notice.setVisible(self.add_quote is not None or self.edit_file is not None)

    def _cancel_press(self):
        self._pressed_edit = None

    def _press_edit(self, reverse):
        self._pressed_edit = (reverse, self.selector.currentIndex(), self._edit_target())

    def _open_review(self, reverse):
        pressed = self._pressed_edit
        self._cancel_press()
        if pressed == (reverse, self.selector.currentIndex(), self._edit_target()):
            self._edit(reverse)

    def _edit(self, reverse):
        preview = self.previews[self.selector.currentIndex()]
        number, hunk = self._edit_target()
        if self._write_notice or not self.edit_file or number <= 0 or not preview.writable_run:
            return
        section = self._edit_section(number)
        if section is None or section.action == "mode" or (hunk is not None and section.action != "write"):
            return
        self._show_diff_hint()
        try:
            operations = self.edit_file(preview, number, reverse, hunk)
            if operations is None:
                return
            prepare, save = operations
        except ValueError as error:
            self.comparison.discard_snapshot()
            self.notice.setText(str(error))
            self.edit_failed.emit()
            return
        passages = {
            original: index for index, (file_number, original) in self._hunk_targets.items()
            if file_number == number
        }
        dialog = DiffEditDialog(
            self, reverse, prepare, save, origin=preview.title, selectable_hunks=passages.keys(),
        )
        try:
            result = dialog.exec()
            # A timer tick during save may have observed the temporary writer.
            self.edit_finished.emit()
            if result == QDialog.DialogCode.Accepted:
                self.comparison.reset()
                self.passages.setCurrentIndex(0)
                self.files.setCurrentIndex(0)
                self._select_passage(self.files, 0)
                self._show_edit_actions()
                if dialog.review and dialog.review.edit.destination_only:
                    self.notice.setText("Dockpipe saved the destination text only. No files were moved.")
                elif dialog.review and dialog.review.edit.skipped_modes:
                    saved = {
                        "rename": "Dockpipe renamed the file without changing its contents.",
                        "move_edit": "Dockpipe moved the file and saved the text.",
                        "write": "Dockpipe saved the reviewed change to text only.",
                    }
                    self.notice.setText(saved[dialog.review.edit.action] + " Permissions were left unchanged.")
                else:
                    self.notice.setText("Dockpipe saved the reviewed change. Select the file again to check its contents.")
            elif dialog.selected_hunk is not None:
                if self.previews[self.selector.currentIndex()] is preview and self._edit_target() == (number, None):
                    self._select_hunk(passages[dialog.selected_hunk])
            elif dialog.failure_message:
                self.comparison.discard_snapshot()
                self.notice.setText(dialog.failure_message)
                self.edit_failed.emit()
        finally:
            dialog.deleteLater()

    def _file_changed(self, index):
        self._show_edit_actions()
        self._show_comparison(index)
        self.comparison.set_hunk_lines(0, 0)

    def _show_comparison(self, index):
        if index <= 0:
            self._comparison_section = None
            self.comparison.reset()
            return
        section = (self.selector.currentIndex(), index)
        if self._comparison_section == section:
            return
        self._comparison_section = section
        self._show_diff_hint()
        start, end = self.files.itemData(index)
        cursor = QTextCursor(self.diff.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.comparison.select(cursor.selectedText().replace("\u2029", "\n"))

    def _select_passage(self, selector, index):
        viewer = self.views.currentWidget()
        cursor = viewer.textCursor()
        refresh_target = False
        if index > 0:
            start, end = selector.itemData(index)
            # Keep the header visible when a selected change spans several screens.
            if viewer is self.diff:
                refresh_target = (cursor.selectionStart(), cursor.selectionEnd()) == (start, end)
                cursor.setPosition(end)
                cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
            else:
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        else:
            cursor.clearSelection()
        viewer.setTextCursor(cursor)
        # Confirming an exact manual selection changes the review target
        # without changing the range, so Qt may not emit selectionChanged.
        if refresh_target:
            self._selection_changed()
        viewer.setFocus()
        viewer.ensureCursorVisible()

    def _clear_match_action(self):
        # A held press on a hunk must not select a file after Find Next.
        self.select_match.setDown(False)
        self.select_match.hide()

    def _selection_changed(self):
        self._clear_match_action()
        cursor = self.views.currentWidget().textCursor()
        self.quote_button.setEnabled(bool(cursor.selectedText().strip()))
        for selector in (self.files, self.passages):
            if selector.currentData() != (cursor.selectionStart(), cursor.selectionEnd()):
                # Resolve the new file below before dropping a same-file snapshot.
                with QSignalBlocker(selector):
                    selector.setCurrentIndex(0)
        if self.views.currentWidget() is self.diff:
            self._show_diff_hint()
            number, hunk = self._edit_target()
            self._show_comparison(number)
            lines = self._hunk_lines[self.passages.currentIndex()] if hunk else (0, 0)
            self.comparison.set_hunk_lines(*lines)
        self._show_edit_actions()

    def _can_revise(self, preview):
        if self.add_revision is None or preview is not self.latest_plan:
            return False
        if self.steering and (preview.source_run != self.steering.run_id or preview.sequence is None):
            return False
        return bool(preview.steps) or preview.plain_plan

    def _revise(self):
        preview = self.previews[self.selector.currentIndex()]
        if not self._can_revise(preview):
            return

        def add_revision(proposal):
            self.add_revision(preview, proposal)

        editor = PlanRevisionDialog(preview, add_revision, self, steering=self.steering)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.accept()
        editor.deleteLater()

    def _quote(self):
        selected = self.views.currentWidget().textCursor().selectedText()
        if not selected.strip() or self.add_quote is None:
            return
        preview = self.previews[self.selector.currentIndex()]
        quoted = "\n".join("> " + line for line in normalize_editor_text(selected).split("\n"))
        try:
            self.add_quote(preview, quoted)
        except ValueError as error:
            self.notice.setText(str(error))
            return
        self.accept()
