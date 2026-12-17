"""Keyboard navigation over the hunk boundaries indexed by each diff view."""

from bisect import bisect_left, bisect_right

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QPlainTextEdit


def visible_path(path):
    """Show nonprinting characters without changing the workspace path."""
    if path.isprintable():
        return path
    result = []
    for char in path:
        if char.isprintable():
            result.append(char)
        elif ord(char) <= 0xFFFF:
            result.append(f"\\u{ord(char):04X}")
        else:
            result.append(f"\\U{ord(char):08X}")
    return "".join(result)


class DiffText(QPlainTextEdit):
    """Navigate hunks and request whole-file navigation in the update viewer."""

    hunk_requested = Signal(int)
    file_requested = Signal(bool)

    def __init__(self, select_header=None):
        super().__init__()
        self.setReadOnly(True)
        self._select_header = select_header
        self.hunk_blocks = []

    def mouseDoubleClickEvent(self, event):
        if self._select_header and event.button() == Qt.MouseButton.LeftButton and not event.modifiers():
            cursor = self.cursorForPosition(event.position().toPoint())
            if self._select_header(cursor.block().position()):
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if self._select_header and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not event.modifiers():
            if self._select_header(self.textCursor().block().position()):
                event.accept()
                return
        modifiers = event.modifiers()
        if modifiers in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier):
            previous = modifiers == Qt.KeyboardModifier.ShiftModifier
            if event.key() == Qt.Key.Key_F8 and self._select_header:
                self.file_requested.emit(previous)
                event.accept()
                return
            if event.key() == Qt.Key.Key_F7 and self.hunk_blocks:
                self._step_hunk(previous=previous)
                event.accept()
                return
        super().keyPressEvent(event)

    def _step_hunk(self, *, previous):
        # A selected passage can span many blocks. Navigate from its header
        # in either direction, independent of the selection's orientation.
        start = self.textCursor().selectionStart()
        block = self.document().findBlock(start).blockNumber()
        if previous:
            index = bisect_left(self.hunk_blocks, block) - 1
        else:
            index = bisect_right(self.hunk_blocks, block)
        self.hunk_requested.emit(index % len(self.hunk_blocks) + 1)
