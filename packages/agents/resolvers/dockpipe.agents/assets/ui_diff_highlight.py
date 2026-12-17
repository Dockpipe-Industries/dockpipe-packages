"""Shared syntax colors for literal, selectable unified diffs."""

from PySide6.QtGui import QColor, QFont, QPalette, QSyntaxHighlighter, QTextCharFormat


class DiffHighlighter(QSyntaxHighlighter):
    """Highlight unified diff markers while preserving literal selectable text."""

    def __init__(self, editor, *, reviewed_file=False):
        super().__init__(editor.document())
        self._reviewed_file = reviewed_file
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
        # A prepared edit has one header pair. Inside a hunk, a line
        # that looks like a second file header is still a content change.
        path_header = line.startswith(("+++ ", "--- "))
        if self._reviewed_file and self.currentBlock().blockNumber() >= 2:
            path_header = False
        if path_header or line.startswith(("diff ", "index ", "@@")):
            style = self.heading
        elif line.startswith("+"):
            style = self.added
        elif line.startswith("-"):
            style = self.removed
        else:
            return

        self.setFormat(0, len(line.encode("utf-16-le")) // 2, style)
