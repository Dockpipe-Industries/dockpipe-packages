"""Edit a copy of a provider plan before adding it to a conversation draft."""

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from ui_common import plain_label


MAX_STEPS = 30
MAX_STEP_BYTES = 512


class PlanRevisionDialog(QDialog):
    """Keep an ordered proposal separate from provider-reported progress."""

    def __init__(self, preview, add_revision, parent):
        super().__init__(parent)
        self.setWindowTitle("Revise plan")
        self.resize(600, 440)
        self.original = [text for _, text in preview.steps]
        self.add_revision = add_revision

        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(preview.title))
        description = plain_label(
            "Edit a copy of the steps. Adding it to your draft leaves the original plan "
            "and its progress unchanged. Check the recipient before sending."
        )
        description.setWordWrap(True)
        layout.addWidget(description)

        self.steps = QListWidget()
        self.steps.setAccessibleName("Proposed steps in order")
        self.steps.setWordWrap(True)
        self.steps.addItems(self.original)
        layout.addWidget(self.steps, 1)

        actions = QHBoxLayout()
        self.insert_step = QPushButton("&Add step")
        self.remove_step = QPushButton("&Remove")
        self.move_up = QPushButton("Move &up")
        self.move_down = QPushButton("Move &down")
        for button in (self.insert_step, self.remove_step, self.move_up, self.move_down):
            button.setAutoDefault(False)
            actions.addWidget(button)
        layout.addLayout(actions)

        self.label = plain_label()
        self.editor = QLineEdit()
        self.editor.setAccessibleName("Selected step text")
        self.label.setBuddy(self.editor)
        layout.addWidget(self.label)
        layout.addWidget(self.editor)
        self.notice = plain_label("", "muted")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.apply = buttons.addButton("Add revision to draft", QDialogButtonBox.ButtonRole.ActionRole)
        self.apply.setAutoDefault(False)
        self.apply.clicked.connect(self._submit)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.steps.currentRowChanged.connect(self._select)
        self.editor.textEdited.connect(self._edit)
        self.insert_step.clicked.connect(self._insert)
        self.remove_step.clicked.connect(self._remove)
        self.move_up.clicked.connect(lambda: self._move(-1))
        self.move_down.clicked.connect(lambda: self._move(1))
        self.steps.setCurrentRow(0)

    def _select(self, row):
        if row < 0:
            return
        self.editor.setText(self.steps.item(row).text())
        self._refresh()

    def _edit(self, text):
        self.steps.currentItem().setText(text)
        self._refresh()

    def _insert(self):
        if self.steps.count() >= MAX_STEPS:
            return
        row = self.steps.currentRow() + 1
        self.steps.insertItem(row, QListWidgetItem(""))
        self.steps.setCurrentRow(row)
        self.editor.setFocus()

    def _remove(self):
        if self.steps.count() <= 1:
            return
        row = self.steps.currentRow()
        self.steps.takeItem(row)
        self.steps.setCurrentRow(min(row, self.steps.count() - 1))
        self._refresh()

    def _move(self, offset):
        row = self.steps.currentRow()
        destination = row + offset
        if not 0 <= destination < self.steps.count():
            return
        item = self.steps.takeItem(row)
        self.steps.insertItem(destination, item)
        self.steps.setCurrentRow(destination)
        self._refresh()

    def _proposal(self):
        steps = [self.steps.item(row).text() for row in range(self.steps.count())]
        for number, text in enumerate(steps, 1):
            if not text.strip():
                raise ValueError(f"Enter text for step {number} or remove it.")
            if len(text.encode("utf-8")) > MAX_STEP_BYTES:
                raise ValueError(f"Shorten step {number} to {MAX_STEP_BYTES} UTF-8 bytes or fewer.")
            if any(character in text for character in "\r\n\u2028\u2029"):
                raise ValueError(f"Keep step {number} on one line.")
        if steps == self.original:
            raise ValueError("Change at least one step to propose a revision.")
        return "\n".join(f"{index}. {step}" for index, step in enumerate(steps, 1))

    def _refresh(self):
        row = self.steps.currentRow()
        count = self.steps.count()
        self.label.setText(f"&Step {row + 1} of {count}")
        self.insert_step.setEnabled(count < MAX_STEPS)
        self.remove_step.setEnabled(count > 1)
        self.move_up.setEnabled(row > 0)
        self.move_down.setEnabled(row < count - 1)
        try:
            self._proposal()
        except ValueError as error:
            self.notice.setText(str(error))
            self.apply.setEnabled(False)
            return
        self.notice.setText("Only the proposed steps will be added to the draft.")
        self.apply.setEnabled(True)

    def _submit(self):
        try:
            self.add_revision(self._proposal())
        except ValueError as error:
            self.notice.setText(str(error))
            return
        self.accept()
