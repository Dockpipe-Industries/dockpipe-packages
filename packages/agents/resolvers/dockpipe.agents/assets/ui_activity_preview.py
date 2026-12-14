"""Bounded plan and diff previews with explicit workspace actions."""

from dataclasses import dataclass
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontDatabase, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
)

from diff_edit import quoted_git_paths, selected_section
from ui_common import plain_label, provider_name, worker_label
from ui_composer import normalize_editor_text
from ui_diff_edit import DiffEditDialog
from ui_diff_file import DiffFilePreview
from ui_diff_highlight import DiffHighlighter
from ui_plan_revision import PlanRevisionDialog


HUNK_HEADER = re.compile(r"@@ -[0-9]+(?:,([0-9]{1,10}))? \+[0-9]+(?:,([0-9]{1,10}))? @@")
PLAN_HEADING = "Plan update v1"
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


def activity_heading(message):
    """Return a linkable heading only for a recognized Codex tool update."""
    if message.get("role") != "tool" or message.get("provider") != "codex":
        return ""

    text = message.get("text", "")
    for heading in ("Plan update", PLAN_HEADING, "Diff update"):
        if text.startswith(heading + "\n") and len(text) > len(heading) + 1:
            return heading
    return ""


def activity_previews(messages, providers):
    """Recognize Codex plan and diff tool updates."""
    previews = []
    counts = {"plan": 0, "diff": 0}
    for index, message in enumerate(messages):
        heading = activity_heading(message)
        if not heading:
            continue

        body = message["text"][len(heading) + 1:]
        steps = ()
        if heading in ("Plan update", PLAN_HEADING):
            kind = "plan"
            if heading == PLAN_HEADING:
                body, steps = _plan_details(body)
            heading = "Plan update"
        else:
            kind = "diff"

        counts[kind] += 1
        provider = provider_name(providers, message["provider"])
        title = f"{heading} {counts[kind]} · {provider}"
        if message.get("parent"):
            title += f" · {worker_label(message)}"
        writable_run = ""
        if kind == "diff" and message.get("read_only", True) == 0:
            writable_run = message.get("run", "")
        previews.append(ActivityPreview(title, kind, body, steps, writable_run, index))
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


class DiffText(QPlainTextEdit):
    """Use the same indexed ranges as the file and passage selectors."""

    def __init__(self, select_header):
        super().__init__()
        self._select_header = select_header

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and not event.modifiers():
            cursor = self.cursorForPosition(event.position().toPoint())
            if self._select_header(cursor.block().position()):
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers():
            if self._select_header(self.textCursor().block().position()):
                event.accept()
                return
        super().keyPressEvent(event)


class ActivityPreviewDialog(QDialog):
    """Show transcript updates and require a separate review before editing files."""

    def __init__(
        self, previews, parent, *, add_quote=None, add_revision=None, read_file=None, check_file=None,
        edit_file=None,
    ):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Plan and diff previews")
        available = self.screen().availableGeometry()
        self.resize(min(820, available.width() - 40), min(700, available.height() - 40))
        self.previews = previews
        self.add_quote = add_quote
        self.add_revision = add_revision
        self.edit_file = edit_file
        self.latest_plan = next((item for item in previews if item.kind == "plan"), None)

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label("Provider updates", "muted"))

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
        self.passages = QComboBox()
        self.passages.setAccessibleName("Select a plan step or diff hunk")
        self.passages.activated.connect(lambda index: self._select_passage(self.passages, index))
        layout.addWidget(self.passages)

        self.views = QStackedWidget()
        self.plan = QTextBrowser()
        self.plan.setAccessibleName("Read-only plan")
        self.plan.setOpenLinks(False)
        self.plan.setOpenExternalLinks(False)
        self.views.addWidget(self.plan)

        self.diff = DiffText(self._select_header)
        self.diff.setAccessibleName("Read-only diff")
        self.diff.setAccessibleDescription("Double-click a file or hunk header or press Enter on it to select changes.")
        self.diff.setReadOnly(True)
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

        self.comparison = DiffFilePreview(read_file, check_current_file)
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
        self.apply_file.clicked.connect(lambda: self._edit(False))
        self.revert_file.clicked.connect(lambda: self._edit(True))
        for button in (self.apply_file, self.revert_file):
            button.setAutoDefault(False)
            button.hide()
        self.revise_button = buttons.addButton("Revise plan…", QDialogButtonBox.ButtonRole.ActionRole)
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

    def _show_update(self, index):
        if index < 0:
            return

        self.notice.setText("Select text to quote in your draft. Check the recipient before sending.")
        self.notice.setVisible(self.add_quote is not None)
        self.quote_button.setVisible(self.add_quote is not None)
        self.quote_button.setEnabled(False)
        self._hunk_targets.clear()
        self.files.hide()
        self.files.clear()
        self.files.addItem("Select a file section…")
        self.passages.clear()
        self.passages.addItem("Select a passage…")
        preview = self.previews[index]
        self.revise_button.setVisible(
            self.add_revision is not None and preview is self.latest_plan and bool(preview.steps)
        )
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
            removed = int(header.group(1) or 1)
            added = int(header.group(2) or 1)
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
            label = name if len(name) <= 100 else name[:48] + "…" + name[-48:]
            self.files.addItem(f"File {index + 1} · {label}", (start, end))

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

    def _requires_whole_file(self, number, hunk):
        if hunk is None:
            return False
        preview = self.previews[self.selector.currentIndex()]
        try:
            section = selected_section(preview.body, number)
        except ValueError:
            # An incomplete preview cannot establish the scope of an edit.
            return True
        return section.action != "write"

    def _select_whole_file(self):
        number, hunk = self._edit_target()
        if not self._requires_whole_file(number, hunk):
            return
        self.files.setCurrentIndex(number)
        self._select_passage(self.files, number)

    def _show_edit_actions(self):
        preview = self.previews[self.selector.currentIndex()]
        number, hunk = self._edit_target()
        editable = number > 0 and self.edit_file is not None and bool(preview.writable_run)
        whole_file = editable and self._requires_whole_file(number, hunk)
        self.whole_file.setVisible(whole_file)
        editable = editable and not whole_file
        scope = "hunk" if hunk is not None else "file"
        self.apply_file.setText(f"Apply {scope}…")
        self.revert_file.setText(f"Revert {scope}…")
        self.apply_file.setVisible(editable)
        self.revert_file.setVisible(editable)

    def choose_file_path(self, reported, candidate):
        prompt = QMessageBox(self)
        prompt.setWindowTitle("Choose a file to check")
        prompt.setTextFormat(Qt.TextFormat.PlainText)
        prompt.setText(
            "The reported path starts with the workspace folder. Which path should Dockpipe Files check?\n\n"
            f"Reported path\n{reported}\n\n"
            f"Without workspace prefix\n{candidate}\n\n"
            "The shorter path requires both file versions to match the diff. You’ll review before saving."
        )
        original = prompt.addButton("Use reported path", QMessageBox.ButtonRole.ActionRole)
        shorter = prompt.addButton("Remove prefix", QMessageBox.ButtonRole.ActionRole)
        cancel = prompt.addButton(QMessageBox.StandardButton.Cancel)
        prompt.setDefaultButton(cancel)
        prompt.setEscapeButton(cancel)
        try:
            prompt.exec()
            if prompt.clickedButton() == original:
                return reported
            if prompt.clickedButton() == shorter:
                return candidate
            return None
        finally:
            prompt.deleteLater()

    def _show_diff_hint(self):
        message = self.diff.accessibleDescription()
        if self.add_quote is not None:
            message += " Only selected text goes into a quote."
        self.notice.setText(message)
        self.notice.setVisible(self.add_quote is not None or self.edit_file is not None)

    def _edit(self, reverse):
        preview = self.previews[self.selector.currentIndex()]
        number, hunk = self._edit_target()
        if not self.edit_file or number <= 0 or not preview.writable_run:
            return
        if self._requires_whole_file(number, hunk):
            return
        self._show_diff_hint()
        try:
            operations = self.edit_file(preview, number, reverse, hunk)
            if operations is None:
                return
            prepare, save = operations
        except ValueError as error:
            self.notice.setText(str(error))
            return
        dialog = DiffEditDialog(self, reverse, prepare, save, origin=preview.title)
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.comparison.reset()
                self.passages.setCurrentIndex(0)
                self.files.setCurrentIndex(0)
                self._select_passage(self.files, 0)
                self._show_edit_actions()
                self.notice.setText("Dockpipe saved the reviewed change. Select the file again to check its contents.")
            elif dialog.failure_message:
                self.notice.setText(dialog.failure_message)
        finally:
            dialog.deleteLater()

    def _file_changed(self, index):
        self._show_edit_actions()
        if index <= 0:
            self.comparison.reset()
            return
        self._show_diff_hint()
        start, end = self.files.itemData(index)
        cursor = QTextCursor(self.diff.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.comparison.select(cursor.selectedText().replace("\u2029", "\n"))

    def _select_passage(self, selector, index):
        viewer = self.views.currentWidget()
        cursor = viewer.textCursor()
        if index > 0:
            start, end = selector.itemData(index)
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        else:
            cursor.clearSelection()
        viewer.setTextCursor(cursor)
        viewer.setFocus()
        viewer.ensureCursorVisible()

    def _selection_changed(self):
        if self.views.currentWidget() is self.diff:
            self._show_diff_hint()
        cursor = self.views.currentWidget().textCursor()
        self.quote_button.setEnabled(bool(cursor.selectedText().strip()))
        for selector in (self.files, self.passages):
            if selector.currentData() != (cursor.selectionStart(), cursor.selectionEnd()):
                selector.setCurrentIndex(0)
        self._show_edit_actions()

    def _revise(self):
        preview = self.previews[self.selector.currentIndex()]
        if self.add_revision is None or preview is not self.latest_plan or not preview.steps:
            return

        def add_revision(proposal):
            self.add_revision(preview, proposal)

        editor = PlanRevisionDialog(preview, add_revision, self)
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
