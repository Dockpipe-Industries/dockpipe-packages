"""Review a paused native goal without starting provider work."""

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)

from ui_common import plain_label


class GoalEditor(QDialog):
    def __init__(self, parent, expected):
        super().__init__(parent)
        self.setWindowTitle("Edit goal" if expected else "Create goal")
        self.resize(520, 340)
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label("Save as paused. This will not start a turn."))
        self.objective = QPlainTextEdit()
        self.objective.setAccessibleName("Objective")
        self.objective.setPlaceholderText("Objective (up to 3,072 UTF-8 bytes)")
        self.objective.setPlainText(expected.partition("\n\nObjective\n")[2])
        layout.addWidget(self.objective)
        form = QFormLayout()
        self.policy = QComboBox()
        self.policy.addItem("Keep current" if expected else "No budget", "")
        self.policy.addItem("Set token budget", "set")
        if expected:
            self.policy.addItem("Remove token budget", "remove")
        form.addRow("Token budget", self.policy)
        self.amount = QLineEdit()
        self.amount.setEnabled(False)
        self.amount.setPlaceholderText("Positive whole number")
        form.addRow("Tokens", self.amount)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.rejected.connect(self.reject)
        self.review = buttons.addButton("Review…", QDialogButtonBox.ButtonRole.ActionRole)
        self.review.setAutoDefault(False)
        self.review.clicked.connect(self.accept)
        layout.addWidget(buttons)
        self.policy.currentIndexChanged.connect(self._validate)
        self.objective.textChanged.connect(self._validate)
        self.amount.textChanged.connect(self._validate)
        self._validate()

    def _validate(self):
        setting = self.policy.currentData() == "set"
        self.amount.setEnabled(setting)
        amount = self.amount.text()
        objective = self.objective.toPlainText()
        valid = bool(objective.strip()) and objective == objective.strip() and len(objective.encode()) <= 3072
        if setting:
            valid = (
                valid and len(amount) <= 16 and amount.isascii() and amount.isdecimal()
                and 0 < int(amount) < 2 ** 53
            )
        self.review.setEnabled(valid)

    def changes(self):
        result = {"objective": self.objective.toPlainText(), "budget_action": self.policy.currentData()}
        if result["budget_action"] == "set":
            result["token_budget"] = int(self.amount.text())
        return result


def edit_goal(parent, expected):
    editor = GoalEditor(parent, expected)
    try:
        if editor.exec() == QDialog.DialogCode.Accepted:
            return editor.changes()
        return None
    finally:
        editor.deleteLater()
