"""Activity list shared by the conversation pane and the dashboard widgets."""

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QItemSelectionModel, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QHeaderView,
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
    request_host_focus,
    status_label,
    worker_label,
    usage_label,
)


ITEM_DATA = Qt.ItemDataRole.UserRole
DASHBOARD_TITLES = {
    "active": "Active agents",
    "attention": "Needs attention",
    "recent": "Recent conversations",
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
            if select_first and self.currentItem() is None and self.topLevelItemCount():
                self.setCurrentItem(self.topLevelItem(0))
        self.verticalScrollBar().setValue(offset)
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
        root.setSpacing(8)
        root.addWidget(plain_label(title, "surfaceTitle"))
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        headings = ("Conversation", "Provider", "Updated" if view == "recent" else "Status")
        if view != "recent":
            headings += ("Tokens",)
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
        self.show_titles.toggled.connect(self.refresh)
        footer.addWidget(self.show_titles, 1)
        self.open_button = QPushButton("Open conversation")
        self.open_button.setAccessibleName("Open conversation")
        self.open_button.clicked.connect(self._open_current)
        footer.addWidget(self.open_button)
        root.addLayout(footer)

        self._alert_revisions = {}
        self._usage_details = {}
        self._link_error = ""
        self._timer = QTimer(self)
        self._timer.setInterval(400)
        self._revision = None
        self._timer.timeout.connect(self._poll)
        self.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_activity()
        self._update_usage_details()

    def _fit_activity(self):
        self.activity.set_compact(self.width() < self._table_width)
        self.open_button.setText("Open" if self.width() < 400 else "Open conversation")

    def _task_table_width(self, rows):
        margins = self.layout().contentsMargins()
        table = self.activity.table_width(rows, "Chat 00000000 · Worker 9")
        return max(400, margins.left() + margins.right() + table)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def refresh(self):
        """Always recheck explicit requests, including clicks, shows and privacy changes."""
        self._refresh(None)

    def _poll(self):
        self._refresh(self._revision)

    def _refresh(self, revision):
        try:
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
            self.status.setText(f"Activity unavailable · {error}")
            self.status.show()
            self._usage_details.clear()
            self.activity.replace_rows([])
            self._update_open_button()
            return

        previous = self._alert_revisions
        rows = self._dashboard_rows(snapshot)
        selected = self._selected_item()
        if self.view == "attention" and selected is not None:
            identity = selected.data(0, ITEM_DATA)
            if previous.get(identity) != self._alert_revisions.get(identity):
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
        status = self._link_error
        if not status:
            status = self._status_text(snapshot, rows)
        self.status.setText(status)
        self.status.setVisible(bool(status))
        self._update_open_button()

    def _status_text(self, snapshot, rows):
        if rows and self._selected_item() is None:
            return "Select a conversation with a click or Space."
        workspace = snapshot.get("workspace")
        if workspace and rows:
            return Path(workspace).name or "Current workspace"
        if not rows:
            return EMPTY_MESSAGES[self.view]
        return ""

    def _update_usage_details(self):
        if self.view == "recent":
            return
        columns = (0, 3) if self.activity.isHeaderHidden() else (3,)
        for index in range(self.activity.topLevelItemCount()):
            item = self.activity.topLevelItem(index)
            details = self._usage_details.get(item.data(0, ITEM_DATA), "")
            for column in columns:
                if item.data(column, Qt.ItemDataRole.AccessibleDescriptionRole) != details:
                    item.setData(column, Qt.ItemDataRole.AccessibleDescriptionRole, details)
                    item.setToolTip(column, details)

    def _dashboard_rows(self, snapshot):
        providers = {provider["id"]: provider for provider in snapshot.get("providers", [])}
        conversations = {
            item["id"]: item
            for item in snapshot.get("conversations", [])
            if not item.get("archived")
        }
        if self.view == "recent":
            return self._recent_rows(conversations, providers)

        self._alert_revisions = {}
        self._usage_details.clear()
        statuses = LIVE_STATUSES if self.view == "active" else REQUEST_STATUSES | {"failure", "unknown"}
        rows = []
        for run in snapshot.get("runs", []):
            conversation = conversations.get(run["conversation"])
            if not conversation or run.get("status") not in statuses:
                continue

            title = self._chat_title(conversation)
            if run.get("parent"):
                title = f"{title} · {worker_label(run)}"
            values = (
                title,
                provider_name(providers, run.get("provider")),
                status_label(run.get("status")),
            )
            identity = (run["conversation"], run["id"])
            if self.view == "attention":
                self._alert_revisions[identity] = run["status_revision"]
            counters = usage_label(run)
            total = run.get("run_tokens")
            reported = f"{total:,}" if type(total) is int and total >= 0 else "—"
            self._usage_details[identity] = (
                f"Latest token counts · {counters}\nRun total · {reported}\n— means not reported"
            )
            rows.append((identity, values + (counters,)))
        return rows

    def _recent_rows(self, conversations, providers):
        by_update = sorted(conversations.values(), key=lambda item: item.get("updated", 0), reverse=True)
        rows = []
        for item in by_update[:20]:
            updated = item.get("updated")
            date = datetime.fromtimestamp(updated).strftime("%b %d, %H:%M") if updated else "—"
            values = (
                self._chat_title(item),
                provider_name(providers, item.get("lead")),
                date,
            )
            rows.append(((item["id"], ""), values))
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
        self._revision = None
        self._link_error = ""
        self._update_open_button()

    def _update_open_button(self, *_):
        self.open_button.setEnabled(self._selected_item() is not None)

    def _open_current(self):
        item = self._selected_item()
        if item is not None:
            self._open_item(item)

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
            if self.view == "attention":
                revision = self._alert_revisions[(conversation_id, run_id)]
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
            self.status.setText("Link saved. Open Agents to view the conversation.")
