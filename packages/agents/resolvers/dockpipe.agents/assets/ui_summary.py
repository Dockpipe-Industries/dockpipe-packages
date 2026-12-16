"""Review the bounded worker reports and the exact message for the lead."""

from dataclasses import replace

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from diff_edit import REPORT_DIFF_FILES
from ui_activity_preview import ActivityPreview, ActivityPreviewDialog
from ui_common import DIFF_UNAVAILABLE, format_cost_micros, plain_label, requested_settings_label, status_label
from ui_diff_text import DiffText, visible_path


def _reported_amount(value: int | None) -> bool:
    return type(value) is int and value >= 0


def _usage_subtotal(evidence):
    count = len(evidence)
    tokens = [item.run_tokens for item in evidence if _reported_amount(item.run_tokens)]
    costs = [item.cost_usd_micros for item in evidence if _reported_amount(item.cost_usd_micros)]
    subtotal = f"{sum(tokens):,}" if tokens else "—"
    estimate = format_cost_micros(sum(costs) if costs else None)
    return f"{subtotal} tokens ({len(tokens)} of {count}) · {estimate} USD ({len(costs)} of {count})"


def _worker_usage(reports, evidence):
    """Sum only reported run totals, independently for each metric and provider."""
    groups = {}
    for report, item in zip(reports, evidence, strict=True):
        groups.setdefault(report.provider, []).append((report, item))

    lines = [
        "Worker usage · Local only",
        "Each subtotal shows how many workers reported that value. A dash means unavailable.",
        "Failed or interrupted runs may have partial figures. Costs are estimates. Lead calls are excluded.",
    ]
    if len(groups) > 1:
        lines.extend(["", f"All providers · {len(evidence)} workers", _usage_subtotal(evidence)])
    for provider, workers in groups.items():
        count = len(workers)
        unit = "worker" if count == 1 else "workers"
        lines.extend(["", f"{provider} · {count} {unit}"])
        lines.append(_usage_subtotal([item for _, item in workers]))
        for report, item in workers:
            amount = f"{item.run_tokens:,}" if _reported_amount(item.run_tokens) else "—"
            cost = format_cost_micros(item.cost_usd_micros)
            status = status_label(report.status)
            lines.append(f"Worker {report.worker} · {status} · {amount} tokens · {cost} USD")
            settings = requested_settings_label(item.requested_model, item.requested_reasoning)
            lines.append("    " + settings.replace("\n", " · "))
    return "\n".join(lines)


class ReportText(QPlainTextEdit):
    """Leave room for review controls before expanding into spare space."""

    def sizeHint(self):
        size = super().sizeHint()
        size.setHeight(self.minimumSizeHint().height())
        return size


class ReviewScope(QTextEdit):
    """Wrap long workspace names without changing the selectable text."""

    def __init__(self, description):
        super().__init__()
        self.setAccessibleName("Worker review scope")
        self.setReadOnly(True)
        self.setTabChangesFocus(True)
        self.setFrameShape(QTextEdit.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit_scope)
        self.setPlainText(description)

    def _fit_scope(self, size):
        self.setFixedHeight(int(size.height()) + 1)


class SummaryDialog(QDialog):
    def __init__(
        self, parent, description, review, *, local_only=False, workspace_review=None, transcript_review=None, lead_review=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Review worker reports")
        self.original = review
        self._workspace_review = workspace_review
        self._transcript_review = transcript_review
        self._failed_file_reviews = set()
        self._reports_to_recheck = {
            report.worker for report, item in zip(review.reports, review.evidence, strict=True)
            if item.patch_save_attempted
        }
        self._expired = False
        self.local_only = local_only
        self.request_fields = getattr(review, "request_fields", ()) if local_only else ()
        self.review = review
        self.status_only = set() if local_only else set(review.status_only)
        self.omitted_objectives = set() if local_only else set(review.omitted_objectives)
        self.omitted_answers = set() if local_only else set(review.omitted_answers)
        self.shared_file_warnings = set() if local_only else set(review.shared_file_warnings)
        self.reports = review.reports
        self.evidence = review.evidence
        available = self.screen().availableGeometry()
        self.resize(min(700, available.width() - 40), min(620, available.height() - 40))

        frame = QVBoxLayout(self)
        frame.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setAccessibleName("Worker report review")
        frame.addWidget(self.scroll)
        body = QWidget()
        layout = QVBoxLayout(body)
        self.scroll.setWidget(body)
        self.scope = ReviewScope(description)
        layout.addWidget(self.scope)
        self.view_lead = QPushButton("Lead · Last turn…")
        self.view_lead.setAutoDefault(False)
        self.view_lead.setToolTip(
            "Inspect the last local lead attempt for this access mode, including failed or unsent turns. "
            "Provider history may differ. Viewing it adds nothing to the prompt."
        )
        layout.addWidget(self.view_lead, alignment=Qt.AlignmentFlag.AlignLeft)
        if lead_review is None or local_only:
            self.view_lead.hide()
        else:
            self.view_lead.clicked.connect(lambda: lead_review(self))

        completed = sum(report.status == "success" for report in self.reports)
        overview = f"Workers completed: {completed} of {len(self.reports)}"
        missing = [
            f"Worker {report.worker} ({report.provider})"
            for report, item in zip(self.reports, self.evidence, strict=True)
            if item.missing_patch_preview
        ]
        if missing:
            overview += "\nNo patch preview for " + ", ".join(missing) + ". Check the workspace in Dockpipe Git."
        if review.retry_notice:
            overview += "\n" + review.retry_notice
        if not local_only and review.previous_status_only:
            workers = ", ".join(f"Worker {number}" for number in sorted(review.previous_status_only))
            overview += f"\nPrevious review · Status only for {workers}. Check sharing before retrying."
        if not local_only and any(review.previous_omissions):
            overview += "\nPrevious review omitted some fields. Check Exact prompt before retrying."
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
        for report, item in zip(self.reports, self.evidence, strict=True):
            status = status_label(report.status)
            if item.unsent:
                status += " · Objective not sent"
            if self.request_fields:
                status += " · " + self.request_fields[self.selector.count()]
            self.selector.addItem(f"Worker {report.worker} · {report.provider} · {status}")
        panel.addWidget(self.selector)
        self.share_text = QCheckBox()
        self.share_text.setToolTip("Clear to send only the worker number, provider and status to the lead.")
        if not local_only:
            self.share_text.clicked.connect(self._change_sharing)
        self.share_text.setVisible(not local_only and (len(self.reports) > 1 or self.evidence[0].unsent))
        panel.addWidget(self.share_text)
        self.fields = QComboBox()
        self.fields.addItems(["Objective and response", "Response only", "Objective only"])
        self.fields.setToolTip("The lead still receives the worker number, provider and status.")
        if not local_only:
            self.fields.currentIndexChanged.connect(self._change_fields)
        panel.addWidget(self.fields)
        self.share_warning = QCheckBox()
        if not local_only:
            self.share_warning.clicked.connect(self._change_warning)
        panel.addWidget(self.share_warning)
        self.details = plain_label("", "muted")
        self.details.setWordWrap(True)
        panel.addWidget(self.details)
        self.view_transcript = QPushButton("View worker transcript…")
        self.view_transcript.setAutoDefault(False)
        self.view_transcript.setVisible(transcript_review is not None)
        self._pressed_transcript = None
        self.view_transcript.pressed.connect(self._remember_transcript)
        self.view_transcript.clicked.connect(self._view_transcript)
        panel.addWidget(self.view_transcript, alignment=Qt.AlignmentFlag.AlignLeft)
        self.view_patch = QPushButton("View reported patch…")
        self.view_patch.setAutoDefault(False)
        self._pressed_patch = None
        self.view_patch.pressed.connect(self._remember_patch)
        self.view_patch.clicked.connect(self._view_patch)
        panel.addWidget(self.view_patch, alignment=Qt.AlignmentFlag.AlignLeft)
        self.review_workspace = QPushButton("Review for Apply or Revert…")
        self.review_workspace.setAutoDefault(False)
        self.review_workspace.setToolTip(
            "Open this worker’s patch. Apply and Revert require separate confirmation."
        )
        self._pressed_workspace = None
        self.review_workspace.pressed.connect(self._remember_workspace)
        self.review_workspace.clicked.connect(self._open_workspace)
        panel.addWidget(self.review_workspace, alignment=Qt.AlignmentFlag.AlignLeft)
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

        if any(item.files or item.diff_unavailable for item in self.evidence):
            self._file_links = {}
            self.files = DiffText(self._open_file_line)
            self.files.setAccessibleName("Files reported by workers, local preview only")
            self.files.setTabChangesFocus(True)
            lines = ["Latest Codex diff per worker. File contents and disk state are unverified."]
            if not local_only:
                lines.append("This list stays local. Check the exact prompt for paths in objectives and answers.")
            if any(item.diff_body for item in self.evidence):
                lines.append("Double-click or press Enter on a file to view its patch, or on a worker for the full diff.")
            for index, (report, item) in enumerate(zip(self.reports, self.evidence, strict=True)):
                lines.append("")
                if item.diff_body:
                    self._file_links[len(lines)] = (index, None)
                lines.append(f"Worker {report.worker} · {report.provider} · {status_label(report.status)}")
                if item.diff_unavailable:
                    lines.append(DIFF_UNAVAILABLE)
                elif item.files:
                    for number, description in enumerate(item.files, 1):
                        if number <= REPORT_DIFF_FILES and item.diff_body.startswith("diff --git "):
                            self._file_links[len(lines)] = (index, number)
                        lines.append(visible_path(description))
                else:
                    lines.append("No structured file report available.")
            self.files.setPlainText("\n".join(lines))
            self.tabs.addTab(self.files, "Reported files")
            if any(number and self._can_review_workspace(index) for index, number in self._file_links.values()):
                self.review_file = QPushButton("Review file for Apply or Revert…")
                self.review_file.setAutoDefault(False)
                self.review_file.setToolTip("Select a file line from a successful writable worker.")
                layout.addWidget(self.review_file, alignment=Qt.AlignmentFlag.AlignLeft)
                self.review_file.pressed.connect(self._remember_file)
                self.review_file.clicked.connect(self._open_reported_file)
                self.files.cursorPositionChanged.connect(self._update_file_action)
                self.files.selectionChanged.connect(self._update_file_action)
                self.tabs.currentChanged.connect(self._update_file_action)
                self._update_file_action()

        if len(self.reports) > 1:
            self.usage = self._viewer("Worker usage by provider, local only")
            self.usage.setPlainText(_worker_usage(self.reports, self.evidence))
            self.tabs.addTab(self.usage, "Usage")

        if local_only:
            buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
            buttons.rejected.connect(self.reject)
            layout.addWidget(buttons)
            return

        self.prompt = self._viewer("Exact message to the lead")
        self.tabs.addTab(self.prompt, "Exact prompt")
        self.tabs.currentChanged.connect(self._size_prompt_tab)
        self.notice = plain_label("", "muted")
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.recheck_prompt = QCheckBox("I rechecked the exact prompt.")
        self.recheck_prompt.clicked.connect(self._confirm_prompt)
        layout.addWidget(self.recheck_prompt)
        self.recheck_prompt.setHidden(not self._reports_to_recheck)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.send = buttons.addButton("Ask lead to summarize", QDialogButtonBox.ButtonRole.AcceptRole)
        self.send.setAutoDefault(False)
        self._update_prompt()
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons, alignment=Qt.AlignmentFlag.AlignRight)

    def _size_prompt_tab(self):
        # The worker controls on the other tab can push confirmation below
        # the viewport. The exact prompt already scrolls its own content.
        policy = self.tabs.sizePolicy()
        if self.tabs.currentWidget() is self.prompt:
            policy.setVerticalPolicy(QSizePolicy.Policy.Ignored)
            self.tabs.setMinimumHeight(self.prompt.minimumHeight() + self.tabs.tabBar().sizeHint().height() + 12)
        else:
            policy.setVerticalPolicy(QSizePolicy.Policy.Expanding)
            self.tabs.setMinimumHeight(0)
        self.tabs.setSizePolicy(policy)

    @staticmethod
    def _viewer(name):
        editor = ReportText()
        editor.setMinimumHeight(editor.fontMetrics().lineSpacing() * 4)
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
            self.shared_file_warnings.discard(worker)
        self.share_warning.setChecked(worker in self.shared_file_warnings)
        self.share_warning.setEnabled(checked)
        self.fields.setEnabled(checked)
        self._update_prompt()

    def _change_fields(self, index):
        worker = self.reports[self.selector.currentIndex()].worker
        self.omitted_objectives.discard(worker)
        self.omitted_answers.discard(worker)
        if index == 1:
            self.omitted_objectives.add(worker)
        elif index == 2:
            self.omitted_answers.add(worker)
        self._update_prompt()

    def _change_warning(self, checked):
        worker = self.reports[self.selector.currentIndex()].worker
        if checked:
            self.shared_file_warnings.add(worker)
        else:
            self.shared_file_warnings.discard(worker)
        self._update_prompt()

    def _confirm_prompt(self, checked):
        self.send.setEnabled(checked and self.review is not None and not self._expired)

    def _update_prompt(self):
        self.review = None
        self.send.setDown(False)
        self.send.setEnabled(False)
        # A held press belongs to the prompt that was visible when it began.
        self.recheck_prompt.setDown(False)
        self.recheck_prompt.setChecked(False)
        self.recheck_prompt.setEnabled(False)
        self.prompt.clear()
        if self._expired:
            self.recheck_prompt.hide()
            self.notice.setText("The worker reports or workspace access changed. Reopen the reports before sending.")
            return
        try:
            self.review = replace(
                self.original,
                status_only=frozenset(self.status_only),
                omitted_objectives=frozenset(self.omitted_objectives - self.status_only),
                omitted_answers=frozenset(self.omitted_answers - self.status_only),
                shared_file_warnings=frozenset(self.shared_file_warnings),
            )
        except ValueError as error:
            self.notice.setText(str(error))
            return
        self.recheck_prompt.setEnabled(True)
        self.prompt.setPlainText(self.review.prompt)
        excerpts = self.review.shared_excerpts
        empty_reports = self.review.empty_response_reports
        if self.status_only:
            workers = ", ".join(str(number) for number in sorted(self.status_only))
            notice = f"Status only for workers {workers}. The lead still receives their number and provider."
        elif self.review.omitted_answers or self.review.omitted_objectives:
            notice = "Check Exact prompt before sending. Shared text may mention withheld details."
        elif excerpts or empty_reports:
            notice = "Check Exact prompt before sending."
        else:
            notice = "All objectives and responses will be sent. Check Exact prompt before sending."
        if excerpts:
            notice += "\nSending only the beginning and end of " + ", ".join(excerpts) + "."
        for omitted, label in (
            (self.review.omitted_objectives, "Objectives withheld"),
            (self.review.omitted_answers, "Responses withheld"),
        ):
            if omitted:
                workers = ", ".join(str(number) for number in sorted(omitted))
                notice += f"\n{label} for workers {workers}."
        if self.shared_file_warnings:
            workers = ", ".join(str(number) for number in sorted(self.shared_file_warnings))
            notice += f"\nSharing file warnings for workers {workers}."
        objectives_only = [
            f"Worker {report.worker} ({report.provider})"
            for report in empty_reports if report.worker not in self.review.omitted_objectives
        ]
        if objectives_only:
            notice += "\nThe lead will receive objectives without response text from " + ", ".join(objectives_only) + "."
        unverified = [
            f"Worker {report.worker} ({report.provider})"
            for report, item in zip(self.reports, self.evidence, strict=True)
            if report.worker not in self.status_only and report.worker not in self.omitted_answers
            and report.has_response_text
            and (report.status != "success" or item.has_failed_edit or item.has_declined_edit)
        ]
        if unverified:
            notice += "\nThe lead will receive unverified responses from " + ", ".join(unverified) + "."
        unconfirmed = [
            f"Worker {report.worker} ({report.provider})"
            for report, item in zip(self.reports, self.evidence, strict=True)
            if item.has_unconfirmed_edit
        ]
        if unconfirmed:
            notice += "\nUnconfirmed file changes from " + ", ".join(unconfirmed) + ". Check the workspace."
        changes = self.review.changed_shared_fields
        if changes:
            notice = (
                "Text differs from the previous attempt for " + ", ".join(changes) + ". "
                "Check Exact prompt for newly included details.\n" + notice
            )
        self.recheck_prompt.setHidden(not (changes or self._reports_to_recheck or self._failed_file_reviews))
        if self._reports_to_recheck:
            workers = ", ".join(f"Worker {number}" for number in sorted(self._reports_to_recheck))
            notice = f"Workspace activity changed. Recheck file claims in reports from {workers}.\n" + notice
        if self._failed_file_reviews:
            workers = ", ".join(f"Worker {number}" for number in sorted(self._failed_file_reviews))
            notice = f"File review failed for {workers}. Check the workspace and recheck the exact prompt.\n" + notice
        self.notice.setText(notice)
        self.send.setEnabled(self.recheck_prompt.isHidden())

    def _can_review_workspace(self, index):
        if self._workspace_review is None or not 0 <= index < len(self.reports):
            return False
        report = self.reports[index]
        item = self.evidence[index]
        return (
            report.provider == "codex" and report.status == "success" and not item.read_only
            and bool(item.diff_body) and item.diff_sequence is not None
        )

    def _remember_workspace(self):
        self._pressed_workspace = self.selector.currentIndex()

    def _reported_file_target(self):
        if self.tabs.currentWidget() is not self.files:
            return None
        cursor = self.files.textCursor()
        block = self.files.document().findBlock(cursor.selectionStart())
        if cursor.selectionEnd() >= block.position() + block.length():
            return None
        link = self._file_links.get(block.blockNumber())
        if link and link[1] and self._can_review_workspace(link[0]):
            return link
        return None

    def _update_file_action(self):
        self._pressed_file = None
        self.review_file.setDown(False)
        self.review_file.setVisible(self.tabs.currentWidget() is self.files)
        target = self._reported_file_target()
        self.review_file.setEnabled(target is not None)
        label = "Review file for Apply or Revert…"
        if target:
            worker = self.reports[target[0]].worker
            label = f"Worker {worker} · Review file for Apply or Revert…"
        self.review_file.setText(label)

    def _remember_file(self):
        self._pressed_file = self._reported_file_target()

    def _open_reported_file(self):
        pressed = self._pressed_file
        self._pressed_file = None
        if pressed and self.isVisible() and pressed == self._reported_file_target():
            self._review_worker_patch(*pressed)

    def _open_workspace(self):
        index = self.selector.currentIndex()
        pressed = self._pressed_workspace
        self._pressed_workspace = None
        if pressed != index or not self.isVisible() or not self._can_review_workspace(index):
            return
        self._review_worker_patch(index)

    def _matches_after_review(self, refreshed, index):
        if refreshed is None:
            return False
        if refreshed.writer_generation == self.original.writer_generation:
            return refreshed == self.original
        expected = replace(self.original, writer_generation=refreshed.writer_generation)
        if refreshed == expected:
            return True
        # A save can change only this worker's local attempt and confirmation.
        # All other evidence, including the diff sequence, must still match.
        if len(refreshed.evidence) != len(expected.evidence):
            return False
        evidence = list(expected.evidence)
        evidence[index] = replace(
            evidence[index], patch_save_attempted=True,
            patch_confirmation=refreshed.evidence[index].patch_confirmation,
        )
        return refreshed == replace(expected, evidence=tuple(evidence))

    def _review_worker_patch(self, index, file_number=None):
        if self.local_only:
            self.reject()
            self._workspace_review(index, file_number)
            return

        # A file row can belong to a different worker than the report selector.
        worker = self.reports[index].worker

        def mark_failed():
            # Preparation can fail before a writer is reserved.
            self._failed_file_reviews.add(worker)

        self.send.setDown(False)
        self.send.setEnabled(False)
        refreshed = self._workspace_review(index, file_number, on_review_failure=mark_failed)
        # A fresh review can carry exclusions forward only for the same
        # reports, recipient, session and access. Never reuse an old grant.
        if not self._matches_after_review(refreshed, index):
            self._expired = True
        elif self._failed_file_reviews or refreshed.writer_generation != self.original.writer_generation:
            if refreshed.writer_generation != self.original.writer_generation:
                self._reports_to_recheck.add(worker)
            self.original = refreshed
            self.shared_file_warnings.clear()
            self.share_warning.setChecked(False)
            if self.evidence != refreshed.evidence:
                self.evidence = refreshed.evidence
                if index == self.selector.currentIndex():
                    self._show_report(index)
            self.recheck_prompt.show()
            self.tabs.setCurrentWidget(self.prompt)
        self._update_prompt()
        if self._expired:
            self.scroll.ensureWidgetVisible(self.notice)
        elif not self.recheck_prompt.isHidden():
            self.prompt.setFocus()
            self.scroll.ensureWidgetVisible(self.prompt)

    def _remember_transcript(self):
        self._pressed_transcript = self.selector.currentIndex()

    def _view_transcript(self):
        index = self.selector.currentIndex()
        pressed = self._pressed_transcript
        self._pressed_transcript = None
        if index >= 0 and pressed == index and self._transcript_review is not None:
            self._transcript_review(self, index)

    def _remember_patch(self):
        self._pressed_patch = self.selector.currentIndex()

    def _view_patch(self):
        index = self.selector.currentIndex()
        pressed = self._pressed_patch
        self._pressed_patch = None
        if index < 0 or pressed != index or not self.evidence[index].diff_body:
            return
        self._open_patch(index)

    def _open_file_line(self, position):
        block = self.files.document().findBlock(position)
        link = self._file_links.get(block.blockNumber())
        if link is None:
            return False
        self._open_patch(*link)
        return True

    def _open_patch(self, index, number=None):
        report = self.reports[index]
        title = f"Worker {report.worker} · {report.provider} · {status_label(report.status)} · Unverified diff"
        preview = ActivityPreview(title, "diff", self.evidence[index].diff_body)
        dialog = ActivityPreviewDialog([preview], self)
        if number is not None:
            dialog.select_reported_file(number)
        dialog.exec()

    def _show_report(self, index):
        report = self.reports[index]
        # A held Space key or mouse press belongs to the previous worker.
        self._pressed_transcript = None
        self.view_transcript.setDown(False)
        self.view_transcript.setAccessibleName(f"View Worker {report.worker} transcript")
        self._pressed_patch = None
        self.view_patch.setDown(False)
        self._pressed_workspace = None
        self.review_workspace.setDown(False)
        self.review_workspace.setVisible(self._can_review_workspace(index))
        self.share_text.setDown(False)
        self.share_text.setText(f"Share Worker {report.worker}’s report")
        self.share_text.setChecked(report.worker not in self.status_only)
        self.fields.setAccessibleName(f"Worker {report.worker} fields to share with the lead")
        self.fields.setVisible(not self.local_only and bool(report.answer.strip()))
        self.fields.setEnabled(report.worker not in self.status_only)
        selection = 0
        if report.worker in self.omitted_objectives:
            selection = 1
        elif report.worker in self.omitted_answers:
            selection = 2
        self.fields.blockSignals(True)
        self.fields.setCurrentIndex(selection)
        self.fields.blockSignals(False)
        item = self.evidence[index]
        if item.unsent:
            self.share_text.setText(f"Share Worker {report.worker}’s unsent objective with the lead")
        self.share_warning.setDown(False)
        self.share_warning.setText(f"Share Worker {report.worker}’s file warning")
        self.share_warning.setAccessibleName(f"Share Worker {report.worker}’s file warning with the lead")
        self.share_warning.setToolTip(item.file_warning)
        self.share_warning.setAccessibleDescription(item.file_warning)
        self.share_warning.setVisible(bool(item.file_warning) and not self.local_only)
        self.share_warning.setChecked(report.worker in self.shared_file_warnings)
        self.share_warning.setEnabled(report.worker not in self.status_only)
        access = "Read-only" if item.read_only else "Workspace write"
        tokens = "Token total unavailable"
        if _reported_amount(item.run_tokens):
            tokens = f"{item.run_tokens:,} tokens reported for this run"
        settings = requested_settings_label(item.requested_model, item.requested_reasoning)
        details = f"{access} · {tokens}\n{settings}"
        if _reported_amount(item.cost_usd_micros):
            cost = format_cost_micros(item.cost_usd_micros)
            details += f"\nEstimated cost · {cost} USD"
        if item.patch_confirmation:
            confirmation = item.patch_confirmation
            direction = "Revert" if confirmation.reverse else "Apply"
            details += f"\nDockpipe Files confirmed {direction} · File {confirmation.section}"
            if confirmation.destination_only:
                details += " · Destination text only"
            if confirmation.hunk is not None:
                details += f" · Hunk {confirmation.hunk}"
            details += ". Check the current files."
        elif item.patch_save_attempted:
            details += "\nApply or Revert was attempted after this report. Check the current files."
        if report.objective_truncated or report.answer_truncated:
            if report.objective_truncated:
                details += "\nObjective shortened."
            if report.answer_truncated:
                details += "\nResponse shortened."
            details += " Open the run transcript for the full text."
        if item.unsent:
            details += "\nThe objective was not sent to this worker."
        if item.steering_requests:
            details += f"\nSteering requests: {item.steering_requests}. Delivery unconfirmed."
            if item.steering_images:
                details += f" Images not saved: {item.steering_images}."
            details += " Check the run transcript for instructions given after the original objective."
        if item.denial_notice:
            details += "\n" + item.denial_notice
        if item.edit_events:
            counts = " · ".join(f"{name} {count}" for name, count in item.edit_events)
            if report.provider == "codex":
                details += "\nCodex file changes · " + counts
                if not item.diff_body:
                    details += "\nChanges on disk are unverified."
            else:
                details += "\nClaude file tool events · " + counts
                details += "\nPaths unavailable. Changes on disk are unverified."
            if item.has_unconfirmed_edit:
                details += "\nA file tool has no confirmed outcome. Check the workspace."
        self.view_patch.setVisible(bool(item.diff_body))
        if item.diff_unavailable:
            details += "\n" + DIFF_UNAVAILABLE
        elif item.diff_body:
            details += "\nReported patch stays local. Changes on disk are unverified."
            if self._can_review_workspace(index) and not self.local_only:
                details += "\nReview for Apply or Revert keeps your text selections here. Nothing is sent."
        elif item.diff_digest:
            details += "\nPatch exceeds the local review limit. Open the run transcript to inspect it."
        if self.request_fields:
            details = f"In the synthesis request · {self.request_fields[index]}\n" + details
        self.details.setText(details)
        self.objective.setPlainText(report.objective)
        label = "Response"
        if not report.has_response_text:
            label = "Response · No worker text in this preview"
        elif report.status != "success":
            label = f"Response · {status_label(report.status)} · Verify claims before relying on them."
        elif item.has_failed_edit:
            label = "Response · A file tool failed during this turn. Check the workspace before relying on this report."
        elif item.has_declined_edit:
            label = "Response · A file change was declined. Check the workspace before relying on this report."
        elif item.has_unconfirmed_edit:
            label = "Response · A file tool outcome is unconfirmed. Check the workspace before relying on this report."
        self.response_label.setText(label)
        self.answer.setAccessibleName(label)
        self.answer.setPlainText(report.answer)


def confirm_summary(parent, description, review, *, workspace_review=None, transcript_review=None, lead_review=None):
    dialog = SummaryDialog(
        parent, description, review, workspace_review=workspace_review, transcript_review=transcript_review,
        lead_review=lead_review,
    )
    try:
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.send.isEnabled():
            return dialog.review
        return None
    finally:
        dialog.deleteLater()
