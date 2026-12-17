"""Owner-only terminal viewer. This surface cannot execute commands."""

from array import array
from bisect import bisect_left

from PySide6.QtCore import QRegularExpression, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QFontDatabase, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
)

from history import ActiveFocus, AlertFocus
from ui_common import (
    BACKEND_ERRORS, REQUEST_STATUSES, STOPPABLE_STATUSES, plain_label, provider_name, status_label, worker_label,
)


class TerminalDialog(QDialog):
    transcript_requested = Signal(str)
    return_to_chat = Signal()
    activity_requested = Signal(str)
    alert_requested = Signal(object)
    stop_requested = Signal(str)

    def __init__(self, parent, backend, conversation, providers, *, run_id=None):
        super().__init__(parent)
        self.backend = backend
        self.cid = conversation["id"]
        self.providers = providers
        self.setWindowTitle("Command output")
        self.resize(780, 520)
        layout = QVBoxLayout(self)
        self.title = plain_label(conversation["title"], "surfaceTitle")
        self.title.setAccessibleName(conversation["title"])
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.title)
        privacy = plain_label("Read-only · May contain sensitive text · Available only during this session")
        privacy.setWordWrap(True)
        layout.addWidget(privacy)
        shell_hint = plain_label("For an interactive shell, choose Show beside → Terminal in Dockpipe.", "muted")
        shortcut = (
            "F6 returns to chat. On supported launchers, press F6 in chat to return to Dockpipe, "
            "then Ctrl+Shift+F6 to focus the running shell."
        )
        shell_hint.setToolTip(shortcut)
        shell_hint.setAccessibleDescription(shortcut)
        shell_hint.setWordWrap(True)
        layout.addWidget(shell_hint)
        self.runs = QComboBox()
        self.runs.setAccessibleName("Command output by task")
        self._output_order = []
        shortcuts = []
        for key, step in (("Ctrl+PgUp", -1), ("Ctrl+PgDown", 1)):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(lambda direction=step: self._switch_output(direction))
            shortcuts.append(shortcut.key().toString(QKeySequence.SequenceFormat.NativeText))
        hint = f"Previous output ({shortcuts[0]}) · Next output ({shortcuts[1]})"
        self.runs.setToolTip(hint)
        self.runs.setAccessibleDescription(hint)
        self.selection = QHBoxLayout()
        self.runs.setMinimumWidth(1)
        picker = QHBoxLayout()
        picker.addWidget(self.runs, 1)
        self.show_transcript = QPushButton("Transcript")
        self.show_transcript.setAccessibleName("View selected run transcript")
        self.show_transcript.setToolTip("Open this run’s transcript without changing the selection in Activity.")
        self.show_transcript.setAutoDefault(False)
        self.show_transcript.setEnabled(False)
        self._pressed_transcript = None
        self.show_transcript.pressed.connect(self._remember_transcript)
        self.show_transcript.clicked.connect(self._open_transcript)
        picker.addWidget(self.show_transcript)
        self.selection.addLayout(picker, 1)
        actions = QHBoxLayout()
        self.selection.addLayout(actions)
        self._statuses = {}
        self._worker_labels = {}
        self.run_status = plain_label("")
        actions.addWidget(self.run_status)
        self.stop_run = QPushButton("Stop run")
        self.stop_run.setToolTip("Stop this provider turn only. Other runs and delegated workers keep running.")
        self.stop_run.setAutoDefault(False)
        self.stop_run.hide()
        self._pressed_stop = None
        self.stop_run.pressed.connect(self._remember_stop)
        self.stop_run.clicked.connect(self._stop_selected)
        actions.addWidget(self.stop_run)
        self.show_activity = QPushButton("Show in Activity")
        self.show_activity.setToolTip("Open this run in Activity to review requests, steer or stop it.")
        self.show_activity.setAutoDefault(False)
        self.show_activity.setEnabled(False)
        self._pressed_run = None
        self.show_activity.pressed.connect(self._remember_run)
        self.show_activity.clicked.connect(self._open_activity)
        actions.addWidget(self.show_activity)
        layout.addLayout(self.selection)
        self._requests = {}
        self._running = {}
        self._waiting = set()
        self._alert = None
        self._pressed_alert = None
        attention = QHBoxLayout()
        self.alert_label = plain_label("")
        self.alert_label.setWordWrap(True)
        attention.addWidget(self.alert_label, 1)
        self.next_run = QPushButton("Next run")
        self.next_run.setAutoDefault(False)
        self.next_run.setToolTip("Cycle through waiting requests and running tasks without switching output.")
        self.next_run.clicked.connect(self._next_run)
        self.next_run.hide()
        attention.addWidget(self.next_run)
        self.show_request = QPushButton("View request")
        self.show_request.setAutoDefault(False)
        self.show_request.setToolTip("Open this task in Activity without answering or approving anything.")
        self.show_request.pressed.connect(self._remember_alert)
        self.show_request.clicked.connect(self._open_alert)
        attention.addWidget(self.show_request)
        layout.addLayout(attention)
        self.alert_label.hide()
        self.show_request.hide()
        self.search = QHBoxLayout()
        entry = QHBoxLayout()
        self.search.addLayout(entry, 1)
        navigation = QHBoxLayout()
        self.search.addLayout(navigation)
        self._match_starts = None
        self.query = QLineEdit()
        # Allow a wide search row to shrink past the compact layout threshold.
        self.query.setMinimumWidth(1)
        self.query.setAccessibleName("Find in command output")
        self.query.setPlaceholderText("Find in this run · Enter to pause and search")
        self.query.setMaxLength(512)
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self._find)
        self.query.textChanged.connect(self._query_changed)
        entry.addWidget(self.query, 1)
        self.match_case = QToolButton()
        self.match_case.setText("Aa")
        self.match_case.setAccessibleName("Match case in command output")
        self.match_case.setToolTip("Match case")
        self.match_case.setCheckable(True)
        self.match_case.toggled.connect(lambda: self._query_changed(self.query.text()))
        entry.addWidget(self.match_case)
        self.find_status = plain_label("")
        navigation.addWidget(self.find_status, 1)
        self.previous_match = QPushButton("Previous")
        self.next_match = QPushButton("Next")
        for button, key in ((self.previous_match, "Shift+F3"), (self.next_match, "F3")):
            button.setAutoDefault(False)
            button.setEnabled(False)
            button.setAccessibleName(f"{button.text()} match in this run")
            button.setToolTip(f"{button.accessibleName()} ({key})")
            shortcut = QShortcut(QKeySequence(key), button)
            shortcut.activated.connect(button.click)
            navigation.addWidget(button)
        self.previous_match.clicked.connect(lambda: self._find(backward=True))
        self.next_match.clicked.connect(self._find)
        self.find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        self.find_shortcut.activated.connect(self._focus_search)
        layout.addLayout(self.search)
        self.output = QPlainTextEdit()
        self.output.selectionChanged.connect(self.find_status.clear)
        self.output.setReadOnly(True)
        self.output.setUndoRedoEnabled(False)
        self.output.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.output.setAccessibleName("Command output")
        self.runs.setPlaceholderText("Choose a run")
        layout.addWidget(self.output)
        self.limit_notice = plain_label("")
        self.limit_notice.setWordWrap(True)
        self.limit_notice.hide()
        layout.addWidget(self.limit_notice)
        self.pending_capture = plain_label("")
        self.pending_capture.setWordWrap(True)
        self.pending_capture.hide()
        layout.addWidget(self.pending_capture)
        self.clear_notice = plain_label("Captures changed. Review the list before clearing all previews.")
        self.clear_notice.setWordWrap(True)
        self.clear_notice.hide()
        layout.addWidget(self.clear_notice)
        self.controls = QHBoxLayout()
        playback = QHBoxLayout()
        self.controls.addLayout(playback, 1)
        self.pause_display = QPushButton("Pause display")
        self.pause_display.setAutoDefault(False)
        self.pause_display.setCheckable(True)
        self.pause_display.setToolTip("Pausing affects only this preview. Resume jumps to the latest output.")
        self.pause_display.toggled.connect(self._toggle_pause)
        playback.addWidget(self.pause_display)
        self.pending = plain_label("")
        self.pending.setMinimumWidth(1)
        playback.addWidget(self.pending, 1)
        self.show_latest = QPushButton("Show latest")
        self.show_latest.setToolTip("New output arrived. Clear the selection and follow this run.")
        self.show_latest.setAutoDefault(False)
        self.show_latest.hide()
        self.show_latest.clicked.connect(self._follow_output)
        playback.addWidget(self.show_latest)
        self.output.verticalScrollBar().valueChanged.connect(self._check_following)
        self.output.selectionChanged.connect(self._check_following)
        dismissal = QHBoxLayout()
        self.controls.addLayout(dismissal)
        self.clear_run = QPushButton("Clear preview")
        self.clear_run.setAccessibleName("Clear selected run output")
        self.clear_run.setAutoDefault(False)
        self.clear_run.setToolTip("Discard this run’s preview and ignore later output. The run keeps working.")
        self._pressed_clear = None
        self.clear_run.pressed.connect(self._remember_clear)
        self.clear_run.clicked.connect(self._clear_selected)
        dismissal.addWidget(self.clear_run)
        self.clear_output = QPushButton("Clear all")
        self.clear_output.setAccessibleName("Clear all command output in this chat")
        self.clear_output.setAutoDefault(False)
        self.clear_output.setToolTip("Discard previews and stop collecting output for current runs in this chat.")
        self._capture_targets = {}
        self._pressed_all = None
        self.clear_output.pressed.connect(self._remember_all)
        self.clear_output.clicked.connect(self._clear)
        dismissal.addWidget(self.clear_output)
        close = QPushButton("Close")
        close.setToolTip("Close this preview (Esc). F6 also closes the run transcript.")
        # Only the embedded chat can request host focus. Keep that a separate gesture.
        leave_preview = QShortcut(QKeySequence("F6"), self)
        leave_preview.setAutoRepeat(False)
        leave_preview.activated.connect(self._return_to_chat)
        close.setAutoDefault(False)
        close.clicked.connect(self.accept)
        dismissal.addWidget(close)
        layout.addLayout(self.controls)
        self._options = []
        self._selected = run_id
        self._preview_identity = None
        self._awaiting_selection = False
        self._text = ""
        self.runs.currentIndexChanged.connect(self.refresh)
        self.runs.activated.connect(lambda: self._output_order.clear())
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self._finished)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = event.size().width()
        margins = self.layout().contentsMargins() + self.title.contentsMargins()
        available = width - margins.left() - margins.right()
        self.title.setText(self.title.fontMetrics().elidedText(
            self.title.accessibleName(), Qt.TextElideMode.ElideMiddle, available,
        ))
        compact = width < max(600, self.fontMetrics().horizontalAdvance("M") * 52)
        direction = QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        for row in (self.selection, self.search, self.controls):
            if row.direction() != direction:
                row.setStretch(0, 0 if compact else 1)
                row.setDirection(direction)

    def _return_to_chat(self):
        self.return_to_chat.emit()
        self.reject()

    def _finished(self):
        self.timer.stop()
        self._pressed_alert = None
        self.query.setText("")
        self.query.setEnabled(False)
        self.match_case.setChecked(False)
        self.match_case.setEnabled(False)
        self.clear_output.setEnabled(False)
        self.pending_capture.hide()
        self.limit_notice.hide()
        self.clear_notice.hide()
        self._pressed_all = None
        self._capture_targets = {}
        self.clear_run.setEnabled(False)
        self._output_order.clear()
        self._pressed_transcript = None
        self._pressed_clear = None
        self._pressed_run = None
        self._pressed_stop = None
        self._text = ""
        self.output.clear()

    def _focus_search(self):
        if not self.refresh() or not self.query.isEnabled():
            return
        if self.output.hasFocus():
            cursor = self.output.textCursor()
            length = cursor.selectionEnd() - cursor.selectionStart()
            if 0 < length <= self.query.maxLength():
                selected = cursor.selectedText()
                if "\u2028" not in selected and "\u2029" not in selected:
                    self.query.setText(selected)
        self.query.setFocus()
        self.query.selectAll()

    def _query_changed(self, text):
        self._match_starts = None
        self.find_status.clear()
        self.previous_match.setEnabled(bool(text))
        self.next_match.setEnabled(bool(text))

    def _index_matches(self, text):
        # Only retain UTF-16 positions for this paused preview. Qt reports
        # offsets in the same units as QTextCursor, including after emoji.
        pattern = QRegularExpression(QRegularExpression.escape(text))
        if not self.match_case.isChecked():
            pattern.setPatternOptions(QRegularExpression.PatternOption.CaseInsensitiveOption)
        # Qt's toPlainText() turns nonbreaking spaces into ordinary spaces.
        # Search the exact preview frozen by Pause display.
        matches = pattern.globalMatch(self._text)
        positions = array("I")
        while matches.hasNext():
            positions.append(matches.next().capturedStart())
        return positions

    def _find(self, *, backward=False):
        if not self.isVisible() or not self.refresh():
            return
        text = self.query.text()
        if not text or not self.runs.currentData():
            return
        self.pause_display.setChecked(True)
        if self._match_starts is None:
            self._match_starts = self._index_matches(text)
        positions = self._match_starts
        cursor = self.output.textCursor()
        if not positions:
            cursor.clearSelection()
            self.output.setTextCursor(cursor)
            self.find_status.setText("No match")
            return
        if backward:
            index = bisect_left(positions, cursor.selectionStart()) - 1
        else:
            index = bisect_left(positions, cursor.selectionEnd())
        wrapped = not 0 <= index < len(positions)
        index %= len(positions)
        start = positions[index]
        length = len(text.encode("utf-16-le", errors="surrogatepass")) // 2
        cursor.setPosition(start)
        cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
        self.output.setTextCursor(cursor)
        self.output.ensureCursorVisible()
        count = f"{index + 1}/{len(positions)}"
        self.find_status.setText(f"Wrapped · {count}" if wrapped else count)

    def set_capture_available(self, available):
        if self._selected is not None:
            return
        if available:
            self.output.setPlaceholderText("Before sending, choose + → Capture lead command output once.")
        else:
            self.output.setPlaceholderText("No command output captured for this chat.")

    def open_output(self):
        if self.refresh():
            self.show()
            self.timer.start(400)

    def _remember_transcript(self):
        self._pressed_transcript = self.runs.currentData()

    def _open_transcript(self):
        run_id = self._pressed_transcript
        self._pressed_transcript = None
        if not run_id or not self.isVisible() or not self.refresh():
            return
        if self.runs.currentData() == run_id:
            self.transcript_requested.emit(run_id)

    def _remember_run(self):
        self._pressed_run = self.runs.currentData()

    def set_run_statuses(self, runs):
        statuses = {}
        self._requests = {}
        self._running = {}
        for run in runs:
            if run["conversation"] != self.cid:
                continue
            statuses[run["id"]] = (run["status"], run.get("status_revision"))
            if run.get("worker_number"):
                self._worker_labels[run["id"]] = worker_label(run)
            if run["status"] not in STOPPABLE_STATUSES or "status_revision" not in run:
                continue
            role = worker_label(run) if run.get("parent") else "Chat"
            name = provider_name(self.providers, run["provider"])
            label = f"{name} · {role} · {status_label(run['status'])}"
            if run["status"] in REQUEST_STATUSES:
                self._requests[AlertFocus(self.cid, run["id"], run["status_revision"])] = label
            else:
                self._running[ActiveFocus(self.cid, run["id"])] = label
        # A worker can finish one question and ask another between refreshes.
        selected = self.runs.currentData()
        if statuses.get(selected) != self._statuses.get(selected):
            self._pressed_stop = None
            self._pressed_run = None
            self._pressed_transcript = None
        self._statuses = statuses
        for index, (rid, provider, worker) in enumerate(self._options):
            if worker and rid in self._worker_labels:
                label = self._run_label(rid, provider, worker)
                if self.runs.itemText(index) != label:
                    self.runs.setItemText(index, label)
        self._worker_labels = {
            rid: label for rid, label in self._worker_labels.items()
            if rid in statuses or self.runs.findData(rid) >= 0
        }
        self._update_run_controls()

    def _run_label(self, rid, provider, worker):
        role = self._worker_labels.get(rid, "Worker") if worker else "Chat"
        return f"{provider_name(self.providers, provider)} · {role} · {rid[:12]}"

    def _next_run(self):
        self._update_run_controls(advance=True)

    def _switch_output(self, step):
        current = self.runs.currentData()
        if not current or self.runs.view().isVisible() or len(self._options) < 2:
            return
        if not self._output_order:
            self._output_order.extend(rid for rid, _, _ in self._options)
        index = self._output_order.index(current)
        target = self._output_order[(index + step) % len(self._output_order)]
        self.runs.setCurrentIndex(self.runs.findData(target))

    def _update_run_controls(self, *, advance=False):
        selected = self.runs.currentData()
        status, _ = self._statuses.get(selected, (None, None))
        self.run_status.setText(status_label(status) if status else "")
        self.stop_run.setVisible(status in STOPPABLE_STATUSES)
        waiting = [item for item in self._requests if item.run != selected]
        links = waiting + [item for item in self._running if item.run != selected]
        new_request = any(item not in self._waiting for item in waiting)
        self._waiting = set(waiting)
        index = links.index(self._alert) if self._alert in links else 0
        if new_request and isinstance(self._alert, ActiveFocus):
            index = 0
        if advance and links:
            index = (index + 1) % len(links)
        alert = links[index] if links else None
        if alert != self._alert:
            self._pressed_alert = None
            self._alert = alert
        running = isinstance(alert, ActiveFocus)
        label = self._running[alert] if running else self._requests.get(alert, "")
        if len(links) > 1:
            label = f"{index + 1} of {len(links)} · {label} · {alert.run[:12]}"
        if running and waiting:
            label += f" · {len(waiting)} waiting"
        self.alert_label.setText(label)
        self.next_run.setVisible(len(links) > 1)
        self.show_request.setText("View run" if running else "View request")
        self.alert_label.setVisible(alert is not None)
        self.show_request.setVisible(alert is not None)

    def _remember_alert(self):
        self._pressed_alert = self._alert

    def _open_alert(self):
        alert = self._pressed_alert
        self._pressed_alert = None
        if alert is not None and alert == self._alert and self.isVisible():
            self.alert_requested.emit(alert)

    def _remember_stop(self):
        self._pressed_stop = self.runs.currentData()

    def _stop_selected(self):
        run_id = self._pressed_stop
        self._pressed_stop = None
        if not run_id or not self.isVisible() or not self.refresh():
            return
        status, _ = self._statuses.get(run_id, (None, None))
        if self.runs.currentData() == run_id and status in STOPPABLE_STATUSES:
            self.stop_requested.emit(run_id)

    def _open_activity(self):
        run_id = self._pressed_run
        self._pressed_run = None
        if not run_id or not self.refresh() or self.runs.currentData() != run_id:
            return
        alert = next((item for item in self._requests if item.run == run_id), None)
        if alert is not None:
            self.alert_requested.emit(alert)
        else:
            self.activity_requested.emit(run_id)

    def _remember_clear(self):
        self.clear_notice.hide()
        self._pressed_clear = (self.runs.currentData(), self._preview_identity)

    def _clear_selected(self):
        target = self._pressed_clear
        self._pressed_clear = None
        if target is None or not self.isVisible() or target != (self.runs.currentData(), self._preview_identity):
            return
        try:
            self.backend.clear_run_output(self.cid, *target)
        except BACKEND_ERRORS:
            self.reject()
            return
        self.refresh()

    def _remember_all(self):
        self.clear_notice.hide()
        self._pressed_all = self._capture_targets

    def _clear(self):
        targets = self._pressed_all
        self._pressed_all = None
        if not targets or not self.isVisible():
            return
        try:
            cleared = self.backend.clear_terminal_output(self.cid, expected=targets)
        except BACKEND_ERRORS:
            self.reject()
            return
        if self.refresh() and not cleared and self._capture_targets:
            self.clear_notice.show()

    def _check_following(self):
        scroll = self.output.verticalScrollBar()
        if scroll.value() == scroll.maximum() and not self.output.textCursor().hasSelection():
            self.show_latest.hide()

    def _follow_output(self):
        self.output.moveCursor(QTextCursor.MoveOperation.End)
        scroll = self.output.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        self.show_latest.hide()

    def _toggle_pause(self, paused):
        self.show_latest.hide()
        self.pause_display.setText("Resume display" if paused else "Pause display")
        if paused:
            return

        self.pending.clear()
        self.query.setText("")
        self.match_case.setChecked(False)
        if self.refresh():
            self._follow_output()

    def refresh(self):
        requested = self.runs.currentData() or self._selected
        try:
            options, selected, text, notice, targets = self.backend.terminal_preview(self.cid, requested)
            identity = targets.get(selected)
        except BACKEND_ERRORS:
            self.reject()
            return False

        # Bind every picker row to the capture it advertised, even if a
        # different run was selected when a preview expired and restarted.
        expired = {
            rid for rid, _, _ in self._options
            if self._capture_targets.get(rid) is not targets.get(rid)
        }
        if expired:
            self.runs.hidePopup()
        if selected in expired or (
            selected == self._selected and self._preview_identity is not None and identity is not self._preview_identity
        ):
            self.runs.hidePopup()
            with QSignalBlocker(self.runs):
                self.runs.setCurrentIndex(-1)
            selected = None
        if self._awaiting_selection and self.runs.currentData() is None:
            selected = None
        self._awaiting_selection = selected is None and (self._awaiting_selection or requested is not None)
        self._preview_identity = identity if selected is not None else None
        self.limit_notice.setText(notice if selected is not None else "")
        self.limit_notice.setVisible(selected is not None and bool(notice))

        # A streaming worker can become the newest row between press and release.
        if self._options != options and self.runs.view().isVisible():
            if set(self._options).issubset(options):
                options = self._options
            else:
                self.runs.hidePopup()
        if not self.runs.view().isVisible():
            self._capture_targets = targets
        if expired or set(self._options) != set(options):
            self._output_order.clear()
        if self._options != options:
            self._options = options
            with QSignalBlocker(self.runs):
                self.runs.clear()
                for rid, provider, worker in options:
                    self.runs.addItem(self._run_label(rid, provider, worker), rid)
                self.runs.setCurrentIndex(self.runs.findData(selected))
        self._update_run_controls()
        pending = sum(identity is None for identity in self._capture_targets.values())
        if pending:
            runs = "1 run" if pending == 1 else f"{pending} runs"
            self.pending_capture.setText(
                f"Waiting for output from {runs}. Clear all stops capture without stopping runs."
            )
        self.pending_capture.setVisible(bool(pending))
        self.clear_output.setEnabled(bool(self._capture_targets))
        if not self._capture_targets:
            self.clear_notice.hide()
        self.clear_run.setEnabled(selected is not None)
        self.show_activity.setEnabled(selected is not None)
        self.show_transcript.setEnabled(selected is not None)
        self.pause_display.setEnabled(selected is not None)
        self.query.setEnabled(selected is not None)
        self.match_case.setEnabled(selected is not None)
        if selected is None or selected != self._selected:
            self.show_latest.hide()
            self._pressed_clear = None
            self._pressed_stop = None
            self._pressed_run = None
            self._pressed_transcript = None
            self.query.setText("")
            self.match_case.setChecked(False)
        if self.pause_display.isChecked() and (selected is None or selected != self._selected):
            with QSignalBlocker(self.pause_display):
                self.pause_display.setChecked(False)
            self.pause_display.setText("Pause display")
            self.pending.clear()

        if selected is None:
            self._selected = None
            self.output.clear()
            self._text = ""
            if self._awaiting_selection:
                self.output.setPlaceholderText("Output for this run is no longer available.")
            return True

        if self.pause_display.isChecked():
            self.pending.setText("New output" if text != self._text else "")
            return True

        if self._selected == selected and self._text == text:
            return True
        scroll = self.output.verticalScrollBar()
        position = scroll.value()
        cursor = self.output.textCursor()
        same_run = self._selected == selected and text.startswith(self._text)
        follow = not same_run or (position == scroll.maximum() and not cursor.hasSelection())
        if same_run:
            anchor, end = cursor.anchor(), cursor.position()
            tail = QTextCursor(self.output.document())
            tail.movePosition(QTextCursor.MoveOperation.End)
            tail.insertText(text[len(self._text):])
            if anchor != end:
                cursor.setPosition(anchor)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                self.output.setTextCursor(cursor)
        else:
            self.output.setPlainText(text)
        self._selected = selected
        self._text = text
        scroll.setValue(scroll.maximum() if follow else position)
        self.show_latest.setVisible(not follow)
        return True
