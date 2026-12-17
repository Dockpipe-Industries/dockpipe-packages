"""One transient provider-question answer control."""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QCheckBox, QComboBox, QPlainTextEdit, QVBoxLayout, QWidget

from ui_common import plain_label
from ui_composer import editor_text


MAX_ANSWER_BYTES = 4096


class QuestionField(QWidget):
    """Collect an explicit option choice or a bounded, plain-text answer."""

    changed = Signal()

    def __init__(self, field, label, *, count_bytes=False):
        super().__init__()
        self.field_id = field["id"]
        self.label = label
        self.prompt = field["text"]
        self.options = field["options"]
        self.choices = None
        self.editor = None
        self.description = None
        self.custom_answer = None
        self._byte_count = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if self.options:
            self.choices = QComboBox()
            self.choices.setAccessibleName(f"{label} · Choose one answer")
            self.choices.setPlaceholderText("Choose one answer")
            self.choices.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            self.choices.setMinimumContentsLength(18)
            for option in self.options:
                self.choices.addItem(option["label"], option["id"])
            self.choices.setCurrentIndex(-1)
            layout.addWidget(self.choices)
            self.description = plain_label("", "muted")
            self.description.setWordWrap(True)
            layout.addWidget(self.description)
            self.choices.currentIndexChanged.connect(self._update_choice)
            if field.get("allow_other") is True:
                self.custom_answer = QCheckBox("Write your own answer")
                self.custom_answer.setAccessibleName(f"{label} · Write your own answer")
                self.custom_answer.toggled.connect(self._toggle_custom)
                layout.addWidget(self.custom_answer)
        if self.choices is None or self.custom_answer is not None:
            self.editor = QPlainTextEdit()
            self.editor.setTabChangesFocus(True)
            self.editor.setAccessibleName(f"{label} · Answer text")
            self.editor.setPlaceholderText("Answer without including secrets")
            layout.addWidget(self.editor)
            if count_bytes:
                self.editor.setFixedHeight(92)
                self._byte_count = plain_label("", "muted")
                layout.addWidget(self._byte_count)
            self.editor.textChanged.connect(self._update_text)
            self._update_text()
            if self.custom_answer is not None:
                self._show_custom_editor(False)

    def _update_choice(self, index):
        description = self.options[index].get("description") if index >= 0 and not self._using_custom() else ""
        self.description.setText(description or "")
        self.changed.emit()

    def _update_text(self):
        if self._byte_count is not None:
            self._byte_count.setText(self.byte_count_text())
        self.changed.emit()

    def _using_custom(self):
        return self.custom_answer is not None and self.custom_answer.isChecked()

    def _show_custom_editor(self, enabled):
        self.editor.setVisible(enabled)
        if self._byte_count is not None:
            self._byte_count.setVisible(enabled)

    def _toggle_custom(self, enabled):
        self.choices.setEnabled(not enabled)
        self.choices.setCurrentIndex(-1)
        if not enabled:
            self.editor.clear()
        self._show_custom_editor(enabled)
        if enabled:
            self.editor.setFocus()
        self.changed.emit()

    def byte_count_text(self):
        count = len(editor_text(self.editor).encode("utf-8"))
        return f"{count:,} / {MAX_ANSWER_BYTES:,} UTF-8 bytes"

    def focus_input(self):
        if self.choices is None or self._using_custom():
            self.editor.setFocus()
        else:
            self.choices.setFocus()

    def expire(self):
        """Release the field's private copy without modifying the provider snapshot."""
        if self.custom_answer is not None:
            self.custom_answer.setChecked(False)
            self.custom_answer.setAccessibleName("")
        if self.choices is not None:
            self.choices.hidePopup()
            self.choices.clear()
            self.choices.setAccessibleName("")
            self.description.clear()
        if self.editor is not None:
            self.editor.clear()
            self.editor.setAccessibleName("")
        self.field_id = ""
        self.label = ""
        self.prompt = ""
        self.options = []

    def selection(self):
        if self.choices is not None and not self._using_custom():
            return self.choices.currentData() or "", ""
        return "", editor_text(self.editor)

    def valid(self, choice, text):
        if self.choices is not None and not self._using_custom():
            return bool(choice) and not text
        return not choice and bool(text.strip()) and "\0" not in text and len(text.encode("utf-8")) <= MAX_ANSWER_BYTES

    def visible_answer(self, choice, text):
        if choice:
            return self.choices.currentText()
        if self._using_custom():
            return f"Custom text answer\n{text}"
        return text
