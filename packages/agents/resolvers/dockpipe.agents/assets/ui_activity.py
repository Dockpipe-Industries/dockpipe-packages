"""Activity list shared by the conversation pane and the dashboard widgets."""

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QMenu,
    QToolButton,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from ui_common import (
    BACKEND_ERRORS,
    LIVE_STATUSES,
    REQUEST_STATUSES,
    AgentsSurface,
    plain_label,
    provider_name,
    reported_cost_label,
    request_host_focus,
    status_label,
    worker_label,
    worker_row_labels,
    usage_label,
    usage_tooltip,
)


ITEM_DATA = Qt.ItemDataRole.UserRole
DASHBOARD_TITLES = {
    "active": "Active agents",
    "attention": "Needs attention",
    "recent": "Recent conversations",
}
ACTIVITY_FILTERS = {
    "active": (("Workers", "workers"), ("Running", "running"), ("Stopping", "cancelling")),
    "attention": (("Paused", "paused"), ("Failed", "failure"), ("Unknown", "unknown"), ("Not sent", "unsent")),
    "recent": (("Active", "active"), ("Idle", "idle"), ("Not sent", "unsent")),
}
EMPTY_MESSAGES = {
    "active": "No agents are running.",
    "attention": "No conversations need attention.",
    "recent": "No recent conversations.",
}


class ActivityList(QTreeWidget):
    """Retain keyboard selection as activity changes."""

    def __init__(self, headings, *, compact_footer_label=""):
        super().__init__()
        self._compact_footer_label = compact_footer_label
        self.setHeaderLabels(headings)
        self.setRootIsDecorated(False)
        self.setAlternatingRowColors(True)
        self.setUniformRowHeights(True)
        header = self.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, len(headings)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self._rows = None
        self._compact = False

    def table_width(self, rows, maximum_title):
        """Measure the visible columns, reserving room for a vertical scrollbar."""
        metrics = self.fontMetrics()
        header = self.headerItem()
        widths = [metrics.horizontalAdvance(header.text(i)) for i in range(self.columnCount())]
        title_limit = metrics.horizontalAdvance(maximum_title)
        for _, values in rows:
            for index, value in enumerate(values):
                width = metrics.horizontalAdvance(value)
                if index == 0:
                    width = min(width, title_limit)
                widths[index] = max(widths[index], width)

        scrollbar = self.verticalScrollBar().sizeHint().width()
        return 2 * self.frameWidth() + scrollbar + sum(width + 8 for width in widths)

    def set_compact(self, compact):
        if self._compact == compact:
            return

        self._compact = compact
        self.setHeaderHidden(compact)
        for column in range(1, self.columnCount()):
            self.setColumnHidden(column, compact)
        for index, (_, values) in enumerate(self._rows or []):
            self._format_row(self.topLevelItem(index), values)

    def _format_row(self, item, values):
        title = values[0]
        if self._compact:
            details = " · ".join(values[1:3])
            if len(values) == 4:
                details += f"\n{self._compact_footer_label}{values[3]}"
            title = f"{title}\n{details}"
        item.setText(0, title)
        item.setToolTip(0, title)
        item.setData(0, Qt.ItemDataRole.AccessibleDescriptionRole, None)

    def replace_rows(self, rows, *, select_first=True):
        """Replace changed rows and recover the selected identity when possible."""
        if rows == self._rows:
            return False

        current = self.currentItem()
        cursor = current.data(0, ITEM_DATA) if current else None
        selected = current is not None and current.isSelected()
        offset = self.verticalScrollBar().value()
        with QSignalBlocker(self):
            self.clear()
            for identity, values in rows:
                item = QTreeWidgetItem(values)
                item.setData(0, ITEM_DATA, identity)
                self._format_row(item, values)
                self.addTopLevelItem(item)
                if identity == cursor:
                    if selected:
                        self.setCurrentItem(item)
                    else:
                        # Keep Space available after a label change without
                        # restoring authorization to open a replaced alert.
                        self.setCurrentItem(item, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
            if offset:
                # Qt resets the scroll range on clear and normally recomputes it later.
                self.doItemsLayout()
                self.verticalScrollBar().setValue(offset)
            if self.currentItem() is None and self.topLevelItemCount():
                if select_first:
                    self.setCurrentItem(self.topLevelItem(0))
                else:
                    # Restore a keyboard cursor for Space without authorizing Enter.
                    visible = self.itemAt(0, 0) or self.topLevelItem(0)
                    self.setCurrentItem(visible, 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        self._rows = rows
        return True


class DashboardWidget(AgentsSurface):
    """Show persisted activity and deep-link to the owning conversation."""

    def __init__(self, backend, view):
        super().__init__()
        self.backend = backend
        self.view = view
        title = DASHBOARD_TITLES[view]
        self.setWindowTitle(title)
        self.setMinimumSize(275, 165)
        self.resize(440, 270)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)
        header = QHBoxLayout()
        self.heading = plain_label(title, "surfaceTitle")
        self.heading.setAccessibleName(title)
        self.heading.setToolTip(title)
        header.addWidget(self.heading)
        self.provider_filter = QComboBox()
        self.provider_filter.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.provider_filter.setMinimumContentsLength(4)
        self.provider_filter.setMinimumWidth(1)
        role = "lead" if view == "recent" else "run provider"
        self.provider_filter.setAccessibleName(f"Filter {title} by {role}")
        self.provider_filter.currentIndexChanged.connect(self._filter_changed)
        header.addWidget(self.provider_filter, 1)
        self.filter_menu = QToolButton()
        self.filter_menu.setText("Filters")
        self.filter_menu.setAccessibleName(f"Filters for {title}")
        self.filter_menu.setToolTip("Show waiting requests, clear filters or manage saved filters for this widget.")
        self.filter_menu.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.filter_menu)
        waiting_label = "Show waiting across leads" if view == "recent" else "Show waiting across providers"
        self.show_waiting = menu.addAction(waiting_label, lambda: self._change_filters(None, "waiting"))
        self.clear_filters = menu.addAction("Clear current filters", lambda: self._change_filters(None, None))
        menu.addSeparator()
        self.save_filters = menu.addAction("Save current filters", self._save_filters)
        self.restore_filters = menu.addAction("Restore saved filters", self._restore_filters)
        self.forget_filters = menu.addAction("Forget saved filters", self._forget_filters)
        self.filter_menu.setMenu(menu)
        header.addWidget(self.filter_menu)
        root.addLayout(header)
        self.hidden_rows = plain_label("", "muted")
        self.hidden_rows.setWordWrap(True)
        self.hidden_rows.hide()
        root.addWidget(self.hidden_rows)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        if view == "recent":
            headings = ("Conversation", "Lead", "Updated")
        else:
            headings = ("Conversation", "Provider", "Status", "Tokens")
        self.activity = ActivityList(headings)
        self._table_width = 400
        if view != "recent":
            self.activity.header().setStretchLastSection(False)
        self._initial_selection = True
        self.activity.setAccessibleName(title)
        self.activity.itemActivated.connect(self._open_item)
        self.activity.itemSelectionChanged.connect(self._selection_changed)
        root.addWidget(self.activity, 1)

        footer = QHBoxLayout()
        self.show_titles = QCheckBox("Show chat titles")
        self.show_titles.setAccessibleName("Show chat titles")
        self.show_titles.setToolTip("Show chat titles in this widget")
        self.show_titles.toggled.connect(self.refresh)
        footer.addWidget(self.show_titles, 1)
        self.activity_filter = QComboBox()
        self.activity_filter.setAccessibleName(f"Filter {title} by activity")
        self.activity_filter.addItem("All chats" if view == "recent" else "All tasks", None)
        self.activity_filter.addItem("Waiting", "waiting")
        self.activity_filter.addItem("Approvals", "approval")
        self.activity_filter.addItem("Questions", "question")
        for label, value in ACTIVITY_FILTERS[view]:
            self.activity_filter.addItem(label, value)
        self.activity_filter.currentIndexChanged.connect(self._filter_changed)
        footer.addWidget(self.activity_filter)
        self.open_button = QPushButton("Open conversation")
        self.open_button.setAccessibleName("Open conversation")
        self.open_button.setEnabled(False)
        self._pressed_destination = None
        self.open_button.pressed.connect(self._capture_destination)
        self.open_button.clicked.connect(self._open_current)
        footer.addWidget(self.open_button)
        root.addLayout(footer)

        self._destination_revisions = {}
        self._usage_details = {}
        self._worker_progress = {}
        self._workspace_name = ""
        self._showing_workspace = False
        self._link_error = ""
        self._timer = QTimer(self)
        self._timer.setInterval(400)
        self._revision = None
        self._timer.timeout.connect(self._poll)
        self._saved_filters = (None, None)
        self._load_filters = True
        self._restore_on_load = True
        self._update_filter_menu()

    def _update_filter_menu(self):
        current = self.provider_filter.currentData(), self.activity_filter.currentData()
        saved = any(self._saved_filters)
        self.show_waiting.setEnabled(current != (None, "waiting"))
        self.clear_filters.setEnabled(any(current))
        self.save_filters.setEnabled(any(current) and current != self._saved_filters)
        self.restore_filters.setEnabled(saved and current != self._saved_filters)
        self.forget_filters.setEnabled(saved)

    def _save_filters(self):
        self._store_filters(self.provider_filter.currentData(), self.activity_filter.currentData())

    def _forget_filters(self):
        self._store_filters(None, None)

    def _store_filters(self, provider, activity):
        self._pressed_destination = None
        try:
            self.backend.save_dashboard_filters(self.view, provider, activity)
        except BACKEND_ERRORS:
            self._link_error = "Could not update saved filters. Try again."
        else:
            self._saved_filters = provider, activity
            self._link_error = ""
            self._update_filter_menu()
        self._update_status()

    def _set_filter_controls(self, provider, activity):
        with QSignalBlocker(self.provider_filter), QSignalBlocker(self.activity_filter):
            if provider and self.provider_filter.findData(provider) < 0:
                # Keep a missing provider selected even when it has no current tasks.
                self.provider_filter.addItem(provider, provider)
            self.provider_filter.setCurrentIndex(self.provider_filter.findData(provider) if provider else 0)
            self.activity_filter.setCurrentIndex(self.activity_filter.findData(activity) if activity else 0)

    def _change_filters(self, provider, activity):
        self._set_filter_controls(provider, activity)
        self._filter_changed()

    def _restore_filters(self):
        self._change_filters(*self._saved_filters)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.height() < 210:
            self.layout().setContentsMargins(8, 3, 8, 3)
            self.layout().setSpacing(2)
        else:
            self.layout().setContentsMargins(12, 10, 12, 10)
            self.layout().setSpacing(6)
        self._fit_activity()
        self._update_usage_details()
        if self._showing_workspace:
            self._update_status()

    def _fit_activity(self):
        short_titles = {"active": "Active", "attention": "Attention", "recent": "Recent"}
        compact_title = self.width() < 400 and not self.provider_filter.isHidden()
        self.filter_menu.setText("…" if self.width() < 400 else "Filters")
        self.show_titles.setText("Titles" if self.width() < 360 else "Show chat titles")
        self.heading.setText(short_titles[self.view] if compact_title else DASHBOARD_TITLES[self.view])
        self.activity.set_compact(self.width() < self._table_width)
        self.open_button.setText("Open" if self.width() < 400 else "Open conversation")

    def _task_table_width(self, rows):
        margins = self.layout().contentsMargins()
        table = self.activity.table_width(rows, "Worker 9 · Chat 00000000")
        return max(400, margins.left() + margins.right() + table)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        self._pressed_destination = None
        super().hideEvent(event)

    def refresh(self):
        """Always recheck explicit requests, including clicks, shows and privacy changes."""
        self._refresh(None)

    def _poll(self):
        self._refresh(self._revision)

    def _refresh(self, revision):
        try:
            if self._load_filters:
                self._saved_filters = self.backend.dashboard_filters(self.view)
                self._load_filters = False
                if self._restore_on_load and any(self._saved_filters):
                    self._initial_selection = False
                    self._set_filter_controls(*self._saved_filters)
                self._update_filter_menu()
            snapshot = self.backend.dashboard_snapshot(
                recent=self.view == "recent",
                show_titles=self.show_titles.isChecked(),
                unchanged_since=revision,
            )
            if snapshot is None:
                return
            self._revision = snapshot.get("revision")
        except BACKEND_ERRORS as error:
            self._revision = None
            self._initial_selection = False
            self.hidden_rows.hide()
            self._show_notice(f"Activity unavailable · {error}")
            self._usage_details.clear()
            self._worker_progress.clear()
            self.activity.replace_rows([])
            self._update_open_button()
            return

        previous = self._destination_revisions
        workspace = snapshot.get("workspace")
        self._workspace_name = ""
        if workspace:
            self._workspace_name = Path(workspace).name or "Current workspace"
        rows = self._dashboard_rows(snapshot)
        selected = self._selected_item()
        if selected is not None:
            identity = selected.data(0, ITEM_DATA)
            if previous.get(identity) != self._destination_revisions.get(identity):
                self.activity.clearSelection()
                self._link_error = ""
        # Once a destination disappears, require a new choice even after
        # an empty result or a temporary database error.
        changed = self.activity.replace_rows(rows, select_first=self._initial_selection)
        if changed and self.view != "recent":
            self._table_width = self._task_table_width(rows)
        self._fit_activity()
        self._update_usage_details()
        if rows:
            self._initial_selection = False
        self._update_status()
        self._update_open_button()

    def _show_notice(self, message):
        self._showing_workspace = False
        self.status.setToolTip("")
        self.status.setAccessibleName("")
        self.status.setText(message)
        self.status.show()

    def _update_status(self):
        item = self._selected_item()
        if self._link_error:
            self._show_notice(self._link_error)
        elif not self.activity.topLevelItemCount():
            if self.provider_filter.currentData() or self.activity_filter.currentData():
                self._show_notice("No matches for this filter.")
            else:
                self._show_notice(EMPTY_MESSAGES[self.view])
        elif item is None:
            self._show_notice("Select a row by click or Space.")
        else:
            self._showing_workspace = True
            progress = self._worker_progress.get(item.data(0, ITEM_DATA), "")
            full = " · ".join(filter(None, (self._workspace_name, progress)))
            self.status.setToolTip(full)
            self.status.setAccessibleName(full)
            margins = self.layout().contentsMargins()
            available = self.width() - margins.left() - margins.right()
            metrics = self.status.fontMetrics()
            if progress:
                available -= metrics.horizontalAdvance(" · " + progress)
            name = metrics.elidedText(self._workspace_name, Qt.TextElideMode.ElideMiddle, max(0, available))
            self.status.setText(" · ".join(filter(None, (name, progress))))
            self.status.setVisible(bool(full))

    def _update_usage_details(self):
        column = 2 if self.view == "recent" else 3
        columns = (0, column) if self.activity.isHeaderHidden() else (column,)
        for index in range(self.activity.topLevelItemCount()):
            item = self.activity.topLevelItem(index)
            details = self._usage_details.get(item.data(0, ITEM_DATA), "")
            for target in columns:
                description = details
                if target == 0:
                    description = item.text(0)
                    if details:
                        description += "\n" + details
                if item.data(target, Qt.ItemDataRole.AccessibleDescriptionRole) != description:
                    item.setData(target, Qt.ItemDataRole.AccessibleDescriptionRole, description)
                    item.setToolTip(target, description)

    @staticmethod
    def _delivery_status(run):
        if run.get("writes_paused") and run["status"] == "success":
            return "Writes paused · File edit reserved"
        status = status_label(run.get("status"))
        if run.get("writes_paused"):
            outcome = "Unknown" if run["status"] == "unknown" else status
            status = f"Writes paused · {outcome}"
        if run.get("unsent"):
            status += " · Not sent"
        return status

    def _filter_changed(self):
        # A delayed initial read can still populate Restore saved filters,
        # but the user's choice in this window takes precedence.
        self._restore_on_load = False
        self._update_filter_menu()
        self._pressed_destination = None
        self._initial_selection = False
        self._link_error = ""
        self.activity.clearSelection()
        self.refresh()

    def _matches_activity(self, row, activity):
        if activity == "unsent":
            run = row.get("latest_run") if self.view == "recent" else row
            return bool(run and run.get("unsent"))
        if self.view == "recent":
            if activity in ("waiting", "approval", "question"):
                return bool(row.get(f"{activity}_count"))
            active = bool(row.get("active_count"))
            return active if activity == "active" else not active
        if activity == "waiting":
            return row["status"] in REQUEST_STATUSES
        if activity == "workers":
            return bool(row.get("parent"))
        if activity == "paused":
            return bool(row.get("writes_paused"))
        return row["status"] == activity

    def _filter_rows(self, rows, providers, field):
        selected = self.provider_filter.currentData()
        identifiers = set(providers)
        identifiers.update(row[field] for row in rows if row.get(field))
        if selected:
            # A removed provider or an empty result must not silently widen the filter.
            identifiers.add(selected)
        all_label = "All leads" if self.view == "recent" else "All providers"
        choices = [(all_label, None)]
        for identifier in sorted(identifiers):
            choices.append((provider_name(providers, identifier), identifier))
        picker = self.provider_filter
        current = [(picker.itemText(i), picker.itemData(i)) for i in range(picker.count())]
        if choices != current:
            picker.hidePopup()
            with QSignalBlocker(picker):
                picker.clear()
                for label, identifier in choices:
                    picker.addItem(label, identifier)
                picker.setCurrentIndex(picker.findData(selected) if selected else 0)
        picker.setToolTip(f"{picker.accessibleName()} · {picker.currentText()}")
        picker.setVisible(len(identifiers) > 1 or bool(selected))

        activity = self.activity_filter.currentData()
        self.activity_filter.setToolTip(
            f"{self.activity_filter.accessibleName()} · {self.activity_filter.currentText()}"
        )
        if not selected and not activity:
            self.hidden_rows.hide()
            return rows
        visible = []
        hidden = []
        for row in rows:
            provider_matches = not selected or row.get(field) == selected
            if provider_matches and (not activity or self._matches_activity(row, activity)):
                visible.append(row)
            else:
                hidden.append(row)
        if hidden:
            notes = [f"{len(hidden)} hidden"]
            if self.view == "recent":
                waiting = sum(row.get("waiting_count", 0) for row in hidden)
            else:
                waiting = sum(row.get("status") in REQUEST_STATUSES for row in hidden)
            if waiting:
                notes.append(f"{waiting} waiting")
            if any(row.get("writes_paused") for row in hidden):
                notes.append("Writes paused")
            self.hidden_rows.setText(" · ".join(notes))
        self.hidden_rows.setVisible(bool(hidden))
        return visible

    def _dashboard_rows(self, snapshot):
        self._destination_revisions = {}
        self._worker_progress.clear()
        self._usage_details.clear()
        providers = {provider["id"]: provider for provider in snapshot.get("providers", [])}
        conversations = {
            item["id"]: item
            for item in snapshot.get("conversations", [])
            if not item.get("archived")
        }
        if self.view == "recent":
            return self._recent_rows(conversations, providers)

        statuses = LIVE_STATUSES if self.view == "active" else REQUEST_STATUSES | {"failure", "unknown"}
        visible = [
            run for run in snapshot.get("runs", [])
            if run["conversation"] in conversations and (
                run.get("status") in statuses or (self.view == "attention" and run.get("writes_paused"))
            )
        ]
        labels = worker_row_labels(visible)
        visible = self._filter_rows(visible, providers, "provider")
        rows = []
        for run in visible:
            conversation = conversations[run["conversation"]]
            title = self._chat_title(conversation)
            if run.get("parent"):
                title = f"{labels[run['id']]} · {title}"
            values = (
                title,
                provider_name(providers, run.get("provider")),
                self._delivery_status(run),
            )
            identity = (run["conversation"], run["id"])
            if self.view == "attention" or run["status"] in REQUEST_STATUSES:
                self._destination_revisions[identity] = run["status_revision"]
            self._record_usage(identity, run)
            rows.append((identity, values + (usage_label(run),)))
        return rows

    def _record_usage(self, identity, run):
        self._usage_details[identity] = (
            f"Latest token counts · {usage_tooltip(run)}\n"
            f"Estimated cost · {reported_cost_label(run)} USD\n— means not reported"
        )
        if run.get("unsent") and self.view != "recent":
            self._usage_details[identity] = self._delivery_status(run) + "\n" + self._usage_details[identity]
        counts = run.get("worker_counts", {})
        total = sum(counts.values())
        if total > 1:
            succeeded = counts.get("success", 0)
            self._worker_progress[identity] = f"Workers · {succeeded}/{total} succeeded"
            breakdown = [
                f"{counts[key]} {label}"
                for key, label in (
                    ("active", "active"), ("success", "succeeded"), ("failure", "failed"),
                    ("cancelled", "cancelled"), ("unknown", "unknown"),
                )
                if counts.get(key)
            ]
            self._usage_details[identity] += "\nWorkers on this turn · " + " · ".join(breakdown)
            active = run.get("active_worker_counts", {})
            if active:
                states = [
                    f"{active[key]} {label}"
                    for key, label in (
                        ("approval", "awaiting approval"), ("question", "awaiting an answer"),
                        ("running", "running"), ("cancelling", "stopping"),
                    )
                    if active.get(key)
                ]
                self._usage_details[identity] += "\nActive workers · " + " · ".join(states)

    def _recent_rows(self, conversations, providers):
        by_update = sorted(conversations.values(), key=lambda item: item.get("updated", 0), reverse=True)
        rows = []
        for item in self._filter_rows(by_update[:20], providers, "lead"):
            updated = item.get("updated")
            date = datetime.fromtimestamp(updated).strftime("%b %d, %H:%M") if updated else "—"
            values = (
                self._chat_title(item),
                provider_name(providers, item.get("lead")),
                date,
            )
            identity = (item["id"], "")
            self._destination_revisions[identity] = item["routing_revision"]
            latest = item.get("latest_run")
            if latest:
                self._record_usage(identity, latest)
                provider = provider_name(providers, latest.get("provider"))
                role = worker_label(latest) if latest.get("worker_number") else "Chat"
                status = self._delivery_status(latest)
                heading = f"Last run · {provider} · {role} · {status}"
                active = item.get("active_count", 0)
                waiting = item.get("waiting_count", 0)
                activity = f"{active} active"
                if waiting:
                    activity += f" · {waiting} waiting"
                    approvals = item.get("approval_count", 0)
                    questions = item.get("question_count", 0)
                    if approvals or questions:
                        heading = f"Approvals · {approvals} · Questions · {questions}\n{heading}"
                if active:
                    heading = f"This chat · {activity}\n{heading}"
                self._usage_details[identity] = heading + "\n" + self._usage_details[identity]
                progress = self._worker_progress.get(identity)
                if progress and active:
                    indicator = f"{waiting} waiting" if waiting else activity
                    self._worker_progress[identity] = f"{progress} · {indicator}"
                elif active and (waiting or active > 1 or latest["status"] not in LIVE_STATUSES):
                    self._worker_progress[identity] = activity
                elif not progress:
                    self._worker_progress[identity] = f"{role} · {status}"
            rows.append((identity, values))
        return rows

    def _chat_title(self, conversation):
        if self.show_titles.isChecked():
            return conversation.get("title") or "Untitled conversation"
        return f"Chat {conversation['id'][:8]}"

    def _selected_item(self):
        # Qt can focus the first row without selecting it when tabbing in.
        item = self.activity.currentItem()
        if item is not None and item.isSelected():
            return item
        return None

    def _selection_changed(self):
        self._pressed_destination = None
        self._revision = None
        self._link_error = ""
        self._update_status()
        self._update_open_button()

    def _update_open_button(self, *_):
        # Rebuilding rows blocks selection signals, including on a failed read.
        if self._pressed_destination != self._destination():
            self._pressed_destination = None
        self.open_button.setEnabled(self._selected_item() is not None)

    def _destination(self):
        item = self._selected_item()
        if item is None:
            return None
        identity = item.data(0, ITEM_DATA)
        return identity, self._destination_revisions.get(identity)

    def _capture_destination(self):
        self._pressed_destination = self._destination()

    def _open_current(self):
        destination = self._pressed_destination
        self._pressed_destination = None
        if destination is not None and destination == self._destination():
            self._open_item(self._selected_item())

    def _open_item(self, item, *_):
        if not item.isSelected():
            return
        conversation_id, run_id = item.data(0, ITEM_DATA)
        # The displayed row can leave this view between timer ticks. Capture
        # its identity before refresh, which can replace all Qt items.
        self.refresh()
        current = self._selected_item()
        if current is None or current.data(0, ITEM_DATA) != (conversation_id, run_id):
            return
        try:
            revision = self._destination_revisions.get((conversation_id, run_id))
            if self.view == "recent":
                self.backend.focus(conversation_id, widget="recent", recent_revision=revision)
            elif revision is not None:
                self.backend.focus(conversation_id, run_id, alert_revision=revision)
            else:
                self.backend.focus(conversation_id, run_id, widget=self.view)
        except BACKEND_ERRORS as error:
            self._link_error = str(error)
            self.refresh()
        else:
            self._link_error = ""
            self._request_chat_focus()

    def _request_chat_focus(self):
        # The link is already saved locally. Only the launch ID belongs in
        # workflow output. Older launchers can still pick up the queued link.
        try:
            request_host_focus()
        except (OSError, ValueError):
            self._show_notice("Link saved. Open Agents to view the conversation.")
