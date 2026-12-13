"""Read-only views of the bounded plan and diff text already in the transcript."""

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
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
)

from ui_common import plain_label, provider_name
from ui_composer import normalize_editor_text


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
        previews.append(ActivityPreview(title, kind, body, steps))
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
    """Review updates from the current conversation without filesystem access."""

    def __init__(self, previews, parent, *, add_quote=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Plan and diff previews")
        self.resize(660, 480)
        self.previews = previews
        self.add_quote = add_quote

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label("Provider updates · Read-only", "muted"))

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

        self.passages = QComboBox()
        self.passages.setAccessibleName("Select a plan step or diff hunk")
        self.passages.activated.connect(self._select_passage)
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
        layout.addWidget(self.views, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.notice = plain_label("", "muted")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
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
        self.passages.clear()
        self.passages.addItem("Select a passage…")
        preview = self.previews[index]
        if preview.kind == "diff":
            self.diff.setPlainText(preview.body)
            self.views.setCurrentWidget(self.diff)
            self._index_hunks()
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

    def _index_hunks(self):
        """Index displayed ranges only. A preview can stop mid-hunk."""
        block = self.diff.document().begin()
        while block.isValid():
            header = HUNK_HEADER.match(block.text())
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
            self.passages.addItem(f"Diff hunk {self.passages.count()}", (start, end))

    def _select_passage(self, index):
        viewer = self.views.currentWidget()
        cursor = viewer.textCursor()
        if index > 0:
            start, end = self.passages.itemData(index)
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
        if self.passages.currentData() != (cursor.selectionStart(), cursor.selectionEnd()):
            self.passages.setCurrentIndex(0)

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
