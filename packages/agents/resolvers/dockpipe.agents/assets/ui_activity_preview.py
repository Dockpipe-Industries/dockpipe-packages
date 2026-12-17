"""Bounded plan and diff previews with explicit workspace actions."""

from dataclasses import dataclass
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette, QSyntaxHighlighter, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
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


def activity_previews(messages, providers):
    """Recognize Codex plan and diff tool updates."""
    previews = []
    counts = {"plan": 0, "diff": 0}
    for message in messages:
        if message.get("role") != "tool" or message.get("provider") != "codex":
            continue

        heading, _, body = message.get("text", "").partition("\n")
        steps = ()
        if heading in ("Plan update", PLAN_HEADING) and body:
            kind = "plan"
            if heading == PLAN_HEADING:
                body, steps = _plan_details(body)
            heading = "Plan update"
        elif heading == "Diff update" and body:
            kind = "diff"
        else:
            continue

        counts[kind] += 1
        provider = provider_name(providers, message["provider"])
        title = f"{heading} {counts[kind]} · {provider}"
        if message.get("parent"):
            title += f" · {worker_label(message)}"
        writable_run = ""
        if kind == "diff" and message.get("read_only", True) == 0:
            writable_run = message.get("run", "")
        previews.append(ActivityPreview(title, kind, body, steps, writable_run))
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


class DiffHighlighter(QSyntaxHighlighter):
    """Highlight unified diff markers while preserving literal selectable text."""

    def __init__(self, editor):
        super().__init__(editor.document())
        palette = editor.palette()
        dark = palette.color(QPalette.ColorRole.Base).lightness() < 128
        self.added = self._format("#86d59a" if dark else "#12683b")
        self.removed = self._format("#f6a2a9" if dark else "#a12638")
        self.heading = QTextCharFormat()
        self.heading.setFontWeight(QFont.Weight.DemiBold)

    @staticmethod
    def _format(color):
        style = QTextCharFormat()
        style.setForeground(QColor(color))
        return style

    def highlightBlock(self, line):
        if line.startswith(("diff ", "index ", "@@", "+++ ", "--- ")):
            style = self.heading
        elif line.startswith("+"):
            style = self.added
        elif line.startswith("-"):
            style = self.removed
        else:
            return

        self.setFormat(0, len(line.encode("utf-16-le")) // 2, style)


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

        self.diff = QPlainTextEdit()
        self.diff.setAccessibleName("Read-only diff")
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
            self.notice.setText("Only the selected diff text goes into the draft. Check the recipient before sending.")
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

    def _edit_target(self):
        if self.files.currentIndex() > 0:
            return self.files.currentIndex(), None
        cursor = self.diff.textCursor()
        if self.passages.currentData() != (cursor.selectionStart(), cursor.selectionEnd()):
            return 0, None
        number, hunk = self._hunk_targets.get(self.passages.currentIndex(), (0, None))
        if hunk is not None:
            preview = self.previews[self.selector.currentIndex()]
            try:
                section = selected_section(preview.body, number)
            except ValueError:
                return 0, None
            if section.action == "move_edit":
                return 0, None
        return number, hunk

    def _show_edit_actions(self):
        preview = self.previews[self.selector.currentIndex()]
        number, hunk = self._edit_target()
        editable = number > 0 and self.edit_file is not None and bool(preview.writable_run)
        scope = "hunk" if hunk is not None else "file"
        self.apply_file.setText(f"Apply {scope}…")
        self.revert_file.setText(f"Revert {scope}…")
        self.apply_file.setVisible(editable)
        self.revert_file.setVisible(editable)

    def _edit(self, reverse):
        preview = self.previews[self.selector.currentIndex()]
        number, hunk = self._edit_target()
        if not self.edit_file or number <= 0 or not preview.writable_run:
            return
        try:
            prepare, save = self.edit_file(preview, number, reverse, hunk)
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
        finally:
            dialog.deleteLater()

    def _file_changed(self, index):
        self._show_edit_actions()
        if index <= 0:
            self.comparison.reset()
            return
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
