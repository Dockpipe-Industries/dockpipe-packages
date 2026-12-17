"""Style literal assistant replies without parsing HTML or changing search offsets."""

import re

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QPainter, QPalette, QSyntaxHighlighter, QTextCharFormat,
    QTextCursor, QTextFormat,
)

from ui_common import text_color


class ReplyHighlighter(QSyntaxHighlighter):
    REPLY = QTextFormat.Property.UserProperty.value + 1
    CLOSED = 0
    FENCE = re.compile(r" {0,3}(`{3,})([^`]*)")
    HEADING = re.compile(r" {0,3}#{1,6}[ \t]+\S")

    def __init__(self, editor):
        super().__init__(editor.document())
        palette = editor.palette()
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.code = QTextCharFormat()
        self.code.setFontFamilies([fixed.family()])
        self.marker = QTextCharFormat(self.code)
        self.marker.setForeground(QColor(text_color(palette, QPalette.ColorRole.Text, QPalette.ColorRole.Base, 0.72)))
        self.heading = QTextCharFormat()
        self.heading.setFontWeight(QFont.Weight.Bold)

    def highlightBlock(self, line):
        # Every sender label starts a fresh block without the reply property.
        # Positive states carry the opening fence length across streamed lines.
        self.setCurrentBlockState(-1)
        block = self.currentBlock()
        if not block.blockFormat().boolProperty(self.REPLY):
            return

        width = self.previousBlockState()
        fence = self.FENCE.fullmatch(line)
        if width > 0:
            if fence and len(fence[1]) >= width and not fence[2].strip(" \t"):
                self.setCurrentBlockState(self.CLOSED)
                style = self.marker
            else:
                self.setCurrentBlockState(width)
                style = self.code
        elif fence:
            self.setCurrentBlockState(len(fence[1]))
            style = self.marker
        elif self.HEADING.match(line):
            style = self.heading
        else:
            return

        self.setFormat(0, block.length() - 1, style)

    @staticmethod
    def paint_samples(editor):
        """Shade only visible rows, including blank lines and wrapped code."""
        viewport = editor.viewport()
        block = editor.cursorForPosition(viewport.rect().topLeft()).block()
        margin = max(0, editor.document().documentMargin() - 9)
        fill = text_color(editor.palette(), QPalette.ColorRole.Text, QPalette.ColorRole.Base, 0.06)
        with QPainter(viewport) as painter:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(fill))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            while block.isValid():
                top = editor.cursorRect(QTextCursor(block)).top()
                if top >= viewport.height():
                    break
                if block.userState() < 0:
                    block = block.next()
                    continue

                start = max(-12, top - 3)
                while block.userState() > 0 and block.next().isValid() and block.next().userState() >= 0:
                    if editor.cursorRect(QTextCursor(block)).top() >= viewport.height():
                        break
                    block = block.next()
                cursor = QTextCursor(block)
                cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                bottom = min(viewport.height() + 12, editor.cursorRect(cursor).bottom() + 4)
                rect = QRectF(margin, start, viewport.width() - 2 * margin, bottom - start)
                painter.drawRoundedRect(rect, 7, 7)
                block = block.next()

    @classmethod
    def code_at(cls, block):
        """Return only a complete fenced sample, without either delimiter."""
        if not block.isValid() or block.userState() < 0:
            return None
        if block.userState() == cls.CLOSED:
            block = block.previous()
        while block.previous().isValid() and block.previous().userState() > 0:
            block = block.previous()

        lines = []
        block = block.next()
        while block.isValid() and block.userState() > 0:
            lines.append(block.text())
            block = block.next()
        if block.isValid() and block.userState() == cls.CLOSED:
            return "\n".join(lines)
        return None
