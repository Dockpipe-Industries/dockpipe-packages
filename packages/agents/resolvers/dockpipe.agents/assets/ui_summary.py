"""Review the bounded worker reports and the exact message for the lead."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QPlainTextEdit,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ui_common import plain_label, status_label


class SummaryDialog(QDialog):
    def __init__(self, parent, description, review):
        super().__init__(parent)
        self.setWindowTitle("Review worker reports")
        self.reports = review.reports
        available = self.screen().availableGeometry()
        self.resize(min(700, available.width() - 40), min(620, available.height() - 40))

        layout = QVBoxLayout(self)
        scope = plain_label(description)
        scope.setWordWrap(True)
        layout.addWidget(scope)

        completed = sum(report.status == "success" for report in self.reports)
        overview = f"Workers completed: {completed} of {len(self.reports)}"
        if review.retry_notice:
            overview += "\n" + review.retry_notice
        self.overview = plain_label(overview)
        self.overview.setWordWrap(True)
        layout.addWidget(self.overview)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        reports = QWidget()
        self.tabs.addTab(reports, "Worker reports")
        panel = QVBoxLayout(reports)
        self.selector = QComboBox()
        self.selector.setAccessibleName("Worker report to preview")
        self.selector.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        for report in self.reports:
            self.selector.addItem(f"Worker {report.worker} · {report.provider} · {status_label(report.status)}")
        panel.addWidget(self.selector)
        panel.addWidget(plain_label("Objective"))
        self.objective = self._viewer("Reviewed worker objective")
        panel.addWidget(self.objective, 1)
        panel.addWidget(plain_label("Response"))
        self.answer = self._viewer("Reviewed worker response")
        self.answer.setPlaceholderText("No response text was recorded.")
        panel.addWidget(self.answer, 2)
        self.selector.currentIndexChanged.connect(self._show_report)
        self._show_report(0)

        self.prompt = self._viewer("Exact message to the lead")
        self.prompt.setPlainText(review.prompt)
        self.tabs.addTab(self.prompt, "Exact prompt")
        notice = plain_label("All listed reports will be sent. Choosing a worker only changes the preview.", "muted")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        send = buttons.addButton("Ask lead to summarize", QDialogButtonBox.ButtonRole.AcceptRole)
        send.setAutoDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons, alignment=Qt.AlignmentFlag.AlignRight)

    @staticmethod
    def _viewer(name):
        editor = QPlainTextEdit()
        editor.setReadOnly(True)
        editor.setAccessibleName(name)
        editor.setTabChangesFocus(True)
        return editor

    def _show_report(self, index):
        report = self.reports[index]
        self.objective.setPlainText(report.objective)
        self.answer.setPlainText(report.answer)


def confirm_summary(parent, description, review):
    dialog = SummaryDialog(parent, description, review)
    try:
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
