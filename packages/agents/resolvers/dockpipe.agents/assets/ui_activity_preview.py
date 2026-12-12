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


PLAN_STEP = re.compile(r"- \[(pending|inProgress|completed)\] (.+)")
STEP_STATUS = {"pending": "Pending", "inProgress": "In progress", "completed": "Completed"}


@dataclass(frozen=True)
class ActivityPreview:
    title: str
    kind: str
    body: str
    steps: tuple[tuple[str, str], ...] = ()


def activity_previews(messages, providers):
    """Recognize the headings and trailing step format emitted by Codex tool updates."""
    previews = []
    counts = {"plan": 0, "diff": 0}
    for message in messages:
        if message.get("role") != "tool" or message.get("provider") != "codex":
            continue

        heading, _, body = message.get("text", "").partition("\n")
        steps = ()
        if heading == "Plan update":
            kind = "plan"
            body, steps = _plan_details(body)
            if not steps:
                continue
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
    lines = body.split("\n")
    steps = []
    while lines:
        match = PLAN_STEP.fullmatch(lines[-1])
        if match is None:
            break

        status, step = match.groups()
        steps.append((STEP_STATUS[status], step))
        lines.pop()

    steps.reverse()
    return "\n".join(lines), tuple(steps)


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

    def __init__(self, previews, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Plan and diff previews")
        self.resize(660, 480)
        self.previews = previews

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
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.selector.currentIndexChanged.connect(self._show_update)
        self._show_update(self.selector.currentIndex())

    def _show_update(self, index):
        if index < 0:
            return

        preview = self.previews[index]
        if preview.kind == "diff":
            self.diff.setPlainText(preview.body)
            self.views.setCurrentWidget(self.diff)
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
            cursor.insertText(f"Step {number} · {status}", status_style)
            cursor.insertBlock()
            cursor.insertText(step, body_style)
        self.views.setCurrentWidget(self.plan)
