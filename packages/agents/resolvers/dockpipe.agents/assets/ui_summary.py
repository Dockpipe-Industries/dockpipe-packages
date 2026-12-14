"""Review the bounded worker reports and the exact message for the lead."""

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ui_activity_preview import ActivityPreview, ActivityPreviewDialog
from ui_common import plain_label, requested_settings_label, status_label


class SummaryDialog(QDialog):
    def __init__(self, parent, description, review):
        super().__init__(parent)
        self.setWindowTitle("Review worker reports")
        self.original = review
        self.review = review
        self.status_only = set(review.status_only)
        self.reports = review.reports
        self.evidence = review.evidence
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
        self.share_text = QCheckBox("Share this worker’s objective and response with the lead")
        self.share_text.clicked.connect(self._change_sharing)
        self.share_text.setVisible(len(self.reports) > 1)
        panel.addWidget(self.share_text)
        self.details = plain_label("", "muted")
        self.details.setWordWrap(True)
        panel.addWidget(self.details)
        self.view_patch = QPushButton("View reported patch…")
        self.view_patch.setAutoDefault(False)
        self.view_patch.clicked.connect(self._view_patch)
        panel.addWidget(self.view_patch, alignment=Qt.AlignmentFlag.AlignLeft)
        panel.addWidget(plain_label("Objective"))
        self.objective = self._viewer("Reviewed worker objective")
        panel.addWidget(self.objective, 1)
        self.response_label = plain_label("Response")
        self.response_label.setWordWrap(True)
        panel.addWidget(self.response_label)
        self.answer = self._viewer("Reviewed worker response")
        self.answer.setPlaceholderText("No response text was recorded.")
        panel.addWidget(self.answer, 2)
        self.selector.currentIndexChanged.connect(self._show_report)
        self._show_report(0)

        if any(item.files for item in self.evidence):
            self.files = self._viewer("Files reported by workers, local preview only")
            lines = [
                "Latest Codex diff per worker. File contents and disk state are unverified.",
                "This list stays local. Check the exact prompt for paths in objectives and answers.",
            ]
            for report, item in zip(self.reports, self.evidence, strict=True):
                lines.append("")
                lines.append(f"Worker {report.worker} · {report.provider} · {status_label(report.status)}")
                lines.extend(item.files or ("No structured file report available.",))
            self.files.setPlainText("\n".join(lines))
            self.tabs.addTab(self.files, "Reported files")

        self.prompt = self._viewer("Exact message to the lead")
        self.tabs.addTab(self.prompt, "Exact prompt")
        self.notice = plain_label("", "muted")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.send = buttons.addButton("Ask lead to summarize", QDialogButtonBox.ButtonRole.AcceptRole)
        self.send.setAutoDefault(False)
        self._update_prompt()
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

    def _change_sharing(self, checked):
        worker = self.reports[self.selector.currentIndex()].worker
        if checked:
            self.status_only.discard(worker)
        else:
            self.status_only.add(worker)
        self._update_prompt()

    def _update_prompt(self):
        self.review = None
        self.send.setEnabled(False)
        self.prompt.clear()
        try:
            self.review = replace(self.original, status_only=frozenset(self.status_only))
        except ValueError as error:
            self.notice.setText(str(error))
            return
        self.prompt.setPlainText(self.review.prompt)
        if self.status_only:
            workers = ", ".join(str(number) for number in sorted(self.status_only))
            self.notice.setText(f"Status only for workers {workers}. The lead still receives their number and provider.")
        else:
            self.notice.setText("All worker reports will be sent. Check Exact prompt before sending.")
        self.send.setEnabled(True)

    def _view_patch(self):
        index = self.selector.currentIndex()
        if index < 0 or not self.evidence[index].diff_body:
            return
        report = self.reports[index]
        title = f"Worker {report.worker} · {report.provider} · {status_label(report.status)} · Unverified diff"
        preview = ActivityPreview(title, "diff", self.evidence[index].diff_body)
        ActivityPreviewDialog([preview], self).exec()

    def _show_report(self, index):
        report = self.reports[index]
        self.share_text.setChecked(report.worker not in self.status_only)
        item = self.evidence[index]
        access = "Read-only" if item.read_only else "Workspace write"
        tokens = "Token total unavailable"
        if type(item.run_tokens) is int and item.run_tokens >= 0:
            tokens = f"{item.run_tokens:,} tokens reported for this run"
        settings = requested_settings_label(item.requested_model, item.requested_reasoning)
        details = f"{access} · {tokens}\n{settings}"
        if item.edit_events:
            details += "\nClaude file tool events · " + " · ".join(item.edit_events)
            details += "\nPaths unavailable. Changes on disk are unverified."
        self.view_patch.setVisible(bool(item.diff_body))
        if item.diff_body:
            details += "\nReported patch stays local. Changes on disk are unverified."
        elif item.diff_digest:
            details += "\nPatch exceeds the local review limit. Open the run transcript to inspect it."
        self.details.setText(details)
        self.objective.setPlainText(report.objective)
        label = "Response"
        if report.status != "success" and report.answer:
            label = f"Response · {status_label(report.status)} · Verify claims before relying on them."
        self.response_label.setText(label)
        self.answer.setAccessibleName(label)
        self.answer.setPlainText(report.answer)


def confirm_summary(parent, description, review):
    dialog = SummaryDialog(parent, description, review)
    try:
        if dialog.exec() == QDialog.DialogCode.Accepted:
            return dialog.review
        return None
    finally:
        dialog.deleteLater()
