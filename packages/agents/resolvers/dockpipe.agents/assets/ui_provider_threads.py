"""Browse and explicitly manage threads in the selected provider's workspace index."""

from array import array
from concurrent.futures import CancelledError
from dataclasses import dataclass
import re

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

import backend
from backend import CombinedThreadPage, validate_title_search
from ui_common import BACKEND_ERRORS, plain_label
from ui_composer import confirm_text, normalize_editor_text
from ui_goal import edit_goal
from ui_history_pages import HistoryPages


# Allow the full 256-character literal plus nearby context and crop marks.
MAX_LIST_EXCERPT = 360
STACKED_WIDTH = 700
THREAD_TEXT_ROLE = Qt.ItemDataRole.UserRole.value + 1


@dataclass(frozen=True)
class ThreadActionTarget:
    thread: str
    expected: str
    archived: bool
    search: str
    cursor: str | None


class ProviderThreadsDialog(QDialog):
    """Keep only the current lookup and never adopt the provider's continuation."""

    def __init__(
        self, provider, inspect, parent, *, thread_action=None, local_link=None, open_link=None,
        goal_target=None, change_goal=None, workspace="", page_links=None,
    ):
        super().__init__(parent)
        self.provider_id = provider["id"]
        self.provider_name = provider["name"]
        self.inspect = inspect
        self.sections = frozenset(provider["inspect"])
        capabilities = provider.get("capabilities", ())
        self.paging = "thread_pages" in capabilities
        self.message_search = self.supports_message_search(provider)
        self.goal_changes = "goal_changes" in capabilities
        self._goal_target = goal_target
        self._change_goal = change_goal
        self._workspace = workspace
        self._goal_snapshot = None
        self.goal_preview = self.supports_goal_preview(provider)
        self.thread_actions = callable(thread_action) and self.supports_thread_actions(provider)
        self.archive_descendants = self.thread_actions and self.supports_archive_descendants(provider)
        self._thread_action = thread_action
        self._local_link = local_link
        self._page_links = page_links
        self._open_link = open_link
        self._selected_link = None
        self.future = None
        self._combined_page = None
        self._action_future = None
        self._pending_action = None
        self._action_notice = ""
        self._actions_blocked = False
        self._direction = 0
        self._section = None
        self._preview_section = None
        self._closed = False
        title = f"{provider['name']} · Provider threads"
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        layout.addWidget(plain_label(title, "threadTitle"))
        self.action_blocked_notice = plain_label("", "muted")
        self.action_blocked_notice.setWordWrap(True)
        self.action_blocked_notice.hide()
        layout.addWidget(self.action_blocked_notice)

        # Allow a wide filter row to shrink through the stacking breakpoint.
        filter_bar = QWidget()
        filter_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.filters = QBoxLayout(QBoxLayout.Direction.LeftToRight, filter_bar)
        self.filters.setContentsMargins(0, 0, 0, 0)
        search = QHBoxLayout()
        self.search_mode = QComboBox()
        self.search_mode.setAccessibleName("Search provider threads by")
        self.search_mode.addItem("Titles", "titles")
        self.both_lists = {"threads", "archived_threads"}.issubset(self.sections)
        if self.message_search:
            self.search_mode.addItem("Messages", "messages")
            if self.both_lists:
                self.search_mode.addItem("Messages · both lists", "all_messages")
        if self.both_lists:
            self.search_mode.addItem("Titles · both lists", "all_titles")
        self.search_mode.setVisible(self.search_mode.count() > 1)
        search.addWidget(self.search_mode)
        self.query = QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.returnPressed.connect(self.search)
        self.query.textChanged.connect(self._invalidate)
        search.addWidget(self.query, 1)
        self.filters.addLayout(search, 1)
        scope = QHBoxLayout()
        self.archived = QCheckBox("Archived only")
        self.archived.setChecked("threads" not in self.sections)
        self.archived.toggled.connect(self.search)
        scope.addWidget(self.archived)
        scope.addStretch()
        self.search_button = QPushButton("Search")
        self.search_button.setAutoDefault(False)
        self.search_button.clicked.connect(self.search)
        scope.addWidget(self.search_button)
        self.filters.addLayout(scope)
        layout.addWidget(filter_bar)

        panes = QSplitter(Qt.Orientation.Horizontal)
        self.panes = panes
        panes.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        panes.setMinimumWidth(320)
        panes.setChildrenCollapsible(False)
        left = QWidget()
        results = QVBoxLayout(left)
        results.setContentsMargins(0, 0, 0, 0)
        self.threads = QListWidget()
        self.threads.setAccessibleName("Provider threads in this workspace")
        self.threads.currentItemChanged.connect(self._selection_changed)
        self.threads.itemActivated.connect(self._open_default_preview)
        self.threads.setWordWrap(True)
        self.threads.setTextElideMode(Qt.TextElideMode.ElideNone)
        results.addWidget(self.threads)
        self.thread_pages = HistoryPages("Newer threads", "Older threads", self._list_threads)
        results.addWidget(self.thread_pages)
        self.thread_pages.setVisible(self.paging)
        self.preview_button = QPushButton("Preview selected thread")
        self.preview_button.setAutoDefault(False)
        self.preview_button.setEnabled(False)
        self.preview_button.clicked.connect(self.open_selected)
        self.match_button = QPushButton("Preview matches")
        self.match_button.setAutoDefault(False)
        self.match_button.setEnabled(False)
        self.match_button.clicked.connect(self.open_matches)
        self.match_button.hide()
        results.addWidget(self.match_button)
        results.addWidget(self.preview_button)
        self.local_button = QPushButton("Open linked chat")
        self.local_button.setAutoDefault(False)
        self.local_button.setVisible(callable(local_link) and callable(open_link))
        self.local_button.setEnabled(False)
        self.local_button.clicked.connect(self._open_local_chat)
        results.addWidget(self.local_button)
        self.goal_button = QPushButton("View goal")
        self.goal_button.setAutoDefault(False)
        self.goal_button.setVisible(self.goal_preview)
        self.goal_button.setEnabled(False)
        self.goal_button.clicked.connect(lambda: self._open_preview("thread_goal"))
        results.addWidget(self.goal_button)
        actions = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.archive_button = QPushButton()
        self.archive_button.setAutoDefault(False)
        self.archive_button.clicked.connect(self._archive_or_restore)
        actions.addWidget(self.archive_button)
        self.rename_button = QPushButton("Rename…")
        self.rename_button.setAutoDefault(False)
        self.rename_button.clicked.connect(lambda: self._review_thread_action("rename"))
        actions.addWidget(self.rename_button)
        results.addLayout(actions)
        panes.addWidget(left)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName("Read-only provider messages")
        self.preview.setPlaceholderText("Select a thread and choose Preview to read its recent messages.")
        right = QWidget()
        messages = QVBoxLayout(right)
        messages.setContentsMargins(0, 0, 0, 0)
        messages.addWidget(self.preview)
        self._match_starts = array("I")
        self._first_matches = []
        self._match_index = 0
        self._match_length = 0
        self.match_controls = QWidget()
        navigation = QHBoxLayout(self.match_controls)
        navigation.setContentsMargins(0, 0, 0, 0)
        self.match_position = plain_label("")
        navigation.addWidget(self.match_position, 1)
        self.previous_match = QPushButton("Previous")
        self.next_match = QPushButton("Next")
        for button, step, key in ((self.previous_match, -1, "Shift+F3"), (self.next_match, 1, "F3")):
            button.setAutoDefault(False)
            button.setAccessibleName(f"{button.text()} match on this page")
            button.setToolTip(f"{button.accessibleName()} ({key})")
            button.clicked.connect(lambda checked=False, delta=step: self._step_match(delta))
            shortcut = QShortcut(QKeySequence(key), button)
            shortcut.activated.connect(button.click)
            navigation.addWidget(button)
        self.match_controls.hide()
        messages.addWidget(self.match_controls)
        controls = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.goal_buttons = {}
        for operation, label in (
            ("save_paused", "Edit…"), ("pause", "Pause…"), ("complete", "Complete…"), ("clear", "Clear…"),
        ):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.hide()
            button.clicked.connect(lambda checked=False, action=operation: self._review_goal(action))
            self.goal_buttons[operation] = button
        for first, second in (("save_paused", "pause"), ("complete", "clear")):
            pair = QHBoxLayout()
            pair.addWidget(self.goal_buttons[first])
            pair.addWidget(self.goal_buttons[second])
            controls.addLayout(pair)
        messages.addLayout(controls)
        self._action_rows = {
            left: (actions, (self.archive_button, self.rename_button)),
            right: (controls, tuple(self.goal_buttons.values())),
        }
        for pane in self._action_rows:
            pane.installEventFilter(self)
        self.message_pages = HistoryPages("Later messages", "Earlier messages", self._read_thread)
        messages.addWidget(self.message_pages)
        self.message_pages.setVisible(self.paging)
        panes.addWidget(right)
        panes.setSizes([310, 500])
        if "thread_messages" not in self.sections:
            self.preview_button.hide()
            right.hide()
        layout.addWidget(panes, 1)
        self.status = plain_label("", "muted")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        footer = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        footer.rejected.connect(self.reject)
        for button in footer.buttons():
            button.setAutoDefault(False)
        layout.addWidget(footer)
        self._poll = QTimer(self)
        self._poll.setInterval(50)
        self._poll.timeout.connect(self.poll_result)
        self.finished.connect(self._finish)
        self.search_mode.currentIndexChanged.connect(self._change_search_mode)
        self._update_search_controls()
        if parent is not None and parent.width() < STACKED_WIDTH:
            self.resize(parent.width(), max(520, parent.height()))
        else:
            self.resize(850, 520)
        self.search()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest) and watched in self._action_rows:
            layout, buttons = self._action_rows[watched]
            widths = [button.minimumSizeHint().width() for button in buttons if not button.isHidden()]
            required = sum(widths) + max(0, len(widths) - 1) * layout.spacing()
            direction = QBoxLayout.Direction.LeftToRight
            if required > watched.contentsRect().width():
                direction = QBoxLayout.Direction.TopToBottom
            if layout.direction() != direction:
                layout.setDirection(direction)
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = event.size().width() < STACKED_WIDTH
        self.filters.setDirection(
            QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        )
        orientation = Qt.Orientation.Vertical if compact else Qt.Orientation.Horizontal
        if self.panes.orientation() != orientation:
            self.panes.setOrientation(orientation)
            self.panes.setSizes([400, 400] if compact else [310, 500])

    @staticmethod
    def supports_goal_preview(provider):
        sections = frozenset(provider.get("inspect", ()))
        return (
            "thread_goal" in provider.get("capabilities", ())
            and "thread_messages" in sections
            and bool(sections.intersection({"threads", "archived_threads"}))
        )

    @staticmethod
    def supports_message_search(provider):
        sections = frozenset(provider.get("inspect", ()))
        return (
            "thread_search" in provider.get("capabilities", ())
            and "thread_messages" in sections
            and bool(sections.intersection({"threads", "archived_threads"}))
        )

    @staticmethod
    def supports_thread_actions(provider):
        return (
            "thread_actions" in provider.get("capabilities", ())
            and {"threads", "archived_threads"}.issubset(provider.get("inspect", ()))
        )

    @staticmethod
    def supports_archive_descendants(provider):
        return (
            ProviderThreadsDialog.supports_thread_actions(provider)
            and "archive_descendants" in provider.get("capabilities", ())
        )

    def _searching_messages(self):
        return self.search_mode.currentData() in ("messages", "all_messages")

    def _combined_search(self):
        return self.search_mode.currentData() in ("all_titles", "all_messages")

    def _single_title_list(self):
        return self.search_mode.currentData() == "titles"

    def _change_search_mode(self, *_):
        self._update_search_controls()
        self._invalidate()

    def _update_search_controls(self):
        matching = self._searching_messages()
        self.archived.setVisible(self.both_lists and not self._combined_search())
        kind = "messages" if matching else "titles"
        archived = "archived " if "threads" not in self.sections else ""
        self.query.setPlaceholderText(f"Search {archived}{kind} in this workspace")
        self.query.setAccessibleName(f"Search {archived}provider thread {kind}")
        self.preview_button.setText("Preview full thread" if matching else "Preview selected thread")
        self.match_button.setVisible(matching)
        placeholder = (
            "Choose Preview matches to read excerpts, or Preview full thread to read recent messages."
            if matching
            else "Select a thread and choose Preview to read its recent messages."
        )
        self.preview.setPlaceholderText(placeholder)
        self._update_action_buttons()

    def _action_target(self):
        item = self.threads.currentItem()
        if (
            self._closed or self._pending_action or self.future is not None or not self.thread_actions
            or self._actions_blocked
            or not self._single_title_list() or item is None
        ):
            return None
        # Local labels never form part of the provider's reviewed metadata.
        expected = item.data(THREAD_TEXT_ROLE)
        try:
            backend.validate_thread_expected(expected)
        except ValueError:
            return None
        return ThreadActionTarget(
            item.data(Qt.ItemDataRole.UserRole), expected, self.archived.isChecked(),
            self.query.text().strip(), self.thread_pages.current_cursor,
        )

    def set_actions_blocked(self, reason):
        """Pause mutations while retaining the current lookup and preview."""
        self._actions_blocked = bool(reason)
        self.action_blocked_notice.setText(reason)
        self.action_blocked_notice.setVisible(self._actions_blocked)
        self._update_action_buttons()

    def _current_goal(self):
        item = self.threads.currentItem()
        if (
            self._goal_snapshot is None or self._closed or self._pending_action or self.future is not None
            or self._actions_blocked or item is None or self.archived.isChecked() or not self._single_title_list()
            or item.data(Qt.ItemDataRole.UserRole) != self._goal_snapshot[0]
        ):
            return None
        return self._goal_snapshot

    def _review_goal(self, action):
        snapshot = self._current_goal()
        if snapshot is None:
            return
        thread, expected = snapshot
        options = {}
        details = (
            f"Workspace · {self._workspace}\nProvider · {self.provider_name} ({self.provider_id})\n"
            f"Thread · {thread}\n\nCurrent goal\n{expected or 'No goal'}"
        )
        labels = {"pause": "Pause goal", "complete": "Complete goal", "clear": "Clear goal", "save_paused": "Save paused"}
        if action == "save_paused":
            options = edit_goal(self, expected)
            if options is None:
                return
            if self._current_goal() is not snapshot:
                self._show_stale_action()
                return
            budget = options["budget_action"] or ("keep current" if expected else "none")
            if budget == "set":
                budget = str(options["token_budget"])
            details += f"\n\nNew goal · Paused\nToken budget · {budget}\n\nObjective\n{options['objective']}"
        elif not expected:
            return

        description = (
            "This changes the native provider goal without starting a turn. Close other clients first. "
            "Concurrent changes could be overwritten."
        )
        if action == "clear":
            description += " Clearing removes the goal and its usage record."
        if not confirm_text(self, labels[action], description, details, labels[action]):
            return
        if self._current_goal() is not snapshot:
            self._show_stale_action()
            return
        self._pending_action = action
        self._set_page_controls(False)
        self.status.setText("Changing goal… The request can continue after this window closes.")
        try:
            self._action_future = self._change_goal(thread, expected, action, **options)
        except ValueError as error:
            self._action_finished(confirmed=False, rejection=str(error))
            return
        except BACKEND_ERRORS:
            self._action_finished(confirmed=False, rejection="Could not verify this goal. Refresh the thread list.")
            return
        if not self._closed:
            self._poll.start()

    def _update_action_buttons(self):
        existing = bool(self._goal_snapshot and self._goal_snapshot[1])
        self.goal_buttons["save_paused"].setText("Edit…" if existing else "Create goal…")
        for action, button in self.goal_buttons.items():
            shown = self._goal_snapshot is not None and (existing or action == "save_paused")
            button.setVisible(shown)
            button.setEnabled(shown and self._current_goal() is not None)
        visible = self.thread_actions and self._single_title_list()
        archived = self.archived.isChecked()
        enabled = self._action_target() is not None
        self.archive_button.setText("Restore…" if archived else "Archive with descendants…")
        archive_available = archived or self.archive_descendants
        self.archive_button.setVisible(visible and archive_available)
        self.archive_button.setEnabled(enabled and archive_available)
        self.rename_button.setVisible(visible and not archived)
        self.rename_button.setEnabled(enabled and not archived)

    def _cancel(self):
        self._combined_page = None
        self._poll.stop()
        self.thread_pages.setEnabled(True)
        self.message_pages.setEnabled(True)
        pending = self.future
        self.future = None
        if pending is not None:
            pending.cancel()

    def _invalidate(self):
        if self._pending_action and not self._closed:
            return
        self._cancel()
        self.threads.clear()
        self.thread_pages.reset()
        self.message_pages.reset()
        self._clear_preview()
        self._preview_section = None
        self._action_notice = ""
        self.status.setText("Press Enter to search.")
        self._update_action_buttons()

    def _finish(self):
        self._closed = True
        # The backend owns a dispatched mutation even after the browser closes.
        self._action_future = None
        self._invalidate()
        self.query.clear()

    def _selection_changed(self):
        if self._pending_action:
            return
        self._cancel()
        self._clear_preview()
        self._preview_section = None
        self.message_pages.reset()
        self._update_local_link()
        selected = self.threads.currentItem() is not None
        self.preview_button.setEnabled(selected and "thread_messages" in self.sections)
        self.goal_button.setEnabled(selected and self.goal_preview)
        self.match_button.setEnabled(selected and self._searching_messages())
        self._update_action_buttons()
        if self._combined_search():
            limit = 8 if self._searching_messages() else 32
            order = "Newest updates first." if self.provider_id == "codex" else "Active matches appear first."
            self.status.setText(f"Up to {limit} threads from each list per page. {order}")
        elif self._searching_messages():
            self.status.setText("Up to 8 matching threads per page. Message excerpts may be truncated.")
        else:
            self.status.setText("Up to 32 matches per page. Titles may include prompt excerpts.")

    @staticmethod
    def _label_thread(item, link):
        text = item.data(THREAD_TEXT_ROLE)
        if link is not None:
            kind = "Worker transcript" if link.worker_run else "Linked chat"
            mode = "read-only" if link.read_only else "writable"
            text = f"{kind} · {mode}\n{text}"
        item.setText(text)

    def _update_local_link(self):
        self._selected_link = None
        self.local_button.setEnabled(False)
        self.local_button.setText("Open linked chat")
        self.local_button.setToolTip("Only threads already linked to this workspace’s chats can be opened.")
        item = self.threads.currentItem()
        if self._closed or item is None or not callable(self._local_link) or not callable(self._open_link):
            return
        thread = item.data(Qt.ItemDataRole.UserRole)
        try:
            link = self._local_link(self.provider_id, thread)
        except BACKEND_ERRORS:
            self._label_thread(item, None)
            self.local_button.setToolTip("Could not check local history. Search again.")
            return
        self._label_thread(item, link)
        if link is not None:
            self._selected_link = (thread, link)
            mode = "read-only" if link.read_only else "writable"
            if link.worker_run:
                self.local_button.setText(f"Open worker transcript ({mode})")
            else:
                self.local_button.setText(f"Open linked chat ({mode} thread)")
            self.local_button.setToolTip("Open saved history without changing the lead or sending a message.")
            self.local_button.setEnabled(True)

    def _open_local_chat(self):
        if self._closed or self._pending_action or self._selected_link is None:
            return
        thread, link = self._selected_link
        item = self.threads.currentItem()
        if item is None or item.data(Qt.ItemDataRole.UserRole) != thread:
            return
        try:
            error = self._open_link(thread, link)
        except BACKEND_ERRORS:
            error = "Could not check local history. Search again."
        if error and not self._closed:
            self._selected_link = None
            self.local_button.setEnabled(False)
            if self.threads.currentItem() is item:
                self._label_thread(item, None)
            self.status.setText(error)

    def search(self):
        if self._closed or self._pending_action:
            return
        self._invalidate()
        query = self.query.text().strip()
        if self._searching_messages() and not query:
            self.status.setText("Enter text to search provider messages.")
            return
        try:
            validate_title_search(query)
        except ValueError:
            kind = "message" if self._searching_messages() else "title"
            self.status.setText(
                f"Use up to 256 UTF-8 bytes of {kind} text without control characters or directional marks."
            )
            return
        self._list_threads(0)

    def _list_threads(self, direction):
        section = "archived_threads" if self.archived.isChecked() else "threads"
        if self._searching_messages():
            section = f"search_{section}"
        self._load(section, direction, search=self.query.text().strip())

    def open_selected(self):
        self._open_preview("thread_messages")

    def open_matches(self):
        if self._searching_messages():
            self._open_preview("search_messages")

    def _open_default_preview(self):
        if self._searching_messages():
            self.open_matches()
        else:
            self.open_selected()

    def _open_preview(self, section):
        if self._closed or self._pending_action:
            return
        if section == "thread_goal" and not self.goal_preview:
            return
        self.message_pages.reset()
        self._clear_preview()
        self._preview_section = section
        self._read_thread(0)

    def _read_thread(self, direction):
        item = self.threads.currentItem()
        if self._closed or item is None or self._preview_section is None or "thread_messages" not in self.sections:
            return
        arguments = {"thread": item.data(Qt.ItemDataRole.UserRole)}
        if self._preview_section == "search_messages":
            arguments["search"] = self.query.text().strip()
        self._load(self._preview_section, direction, **arguments)

    def _load(self, section, direction, **arguments):
        if self._closed or self._pending_action:
            return
        self._cancel()
        self._direction = direction
        self._section = section
        reading = section in ("thread_messages", "search_messages", "thread_goal")
        self._pages = self.message_pages if reading else self.thread_pages
        cursor = self._pages.cursor(direction) if direction else None
        if not reading and self._combined_search():
            self._combined_page = CombinedThreadPage(
                cursor, messages=self._searching_messages(), chronological=self.provider_id == "codex",
            )
            self._load_next_scope()
            return
        if cursor is not None:
            arguments["cursor"] = cursor
        if section == "thread_goal":
            if self._goal_target is not None:
                arguments["reviewed_provider"] = self._goal_target
            self.message_pages.hide()
            self.status.setText("Reading the provider goal…")
        else:
            self.status.setText("Loading messages…" if reading else "Searching provider threads…")
        self._start_lookup(section, arguments)

    def _load_next_scope(self):
        position = self._combined_page.requests[0]
        section = position.section
        self._section = section
        scope = "active" if section == self._combined_page.active_section else "archived"
        self.status.setText(f"Searching {scope} provider threads…")
        arguments = {"search": self.query.text().strip()}
        if position.cursor is not None:
            arguments["cursor"] = position.cursor
        self._start_lookup(section, arguments)

    def _start_lookup(self, section, arguments):
        try:
            self.future = self.inspect(self.provider_id, section, **arguments)
        except BACKEND_ERRORS:
            self._combined_page = None
            self._show_error()
            return
        self.thread_pages.setEnabled(False)
        self.message_pages.setEnabled(False)
        self._update_action_buttons()
        self._poll.start()

    def _archive_or_restore(self):
        self._review_thread_action("restore" if self.archived.isChecked() else "archive")

    def _review_thread_action(self, action):
        target = self._action_target()
        if target is None or target.archived != (action == "restore"):
            return
        if action == "archive" and not self.archive_descendants:
            return
        title, updated = target.expected.split("\n", 1)
        name = None
        if action == "rename":
            name, entered = QInputDialog.getText(self, "Rename provider thread", "New title")
            if not entered:
                return
            try:
                backend.validate_thread_name(name)
            except ValueError as error:
                self.status.setText(str(error))
                return
            if self._action_target() != target:
                self._show_stale_action()
                return

        verb = action.capitalize()
        action_label = "Archive thread and eligible spawned descendants" if action == "archive" else verb
        details = (
            f"Provider · {self.provider_name}\nNative thread · {target.thread}\n"
            f"Current title or preview · {title}\nUpdated at (UTC) · {updated}\nAction · {action_label}"
        )
        if name is not None:
            details += f"\nNew title · {name}"
        description = (
            "This changes the provider’s thread index. Local chats, drafts, and history use a separate store. "
            "Other open provider sessions may be using this thread and may see the change."
        )
        review_options = {}
        dispatch_options = {}
        review_title = f"{verb} provider thread"
        confirm_label = f"{verb} thread"
        if action == "archive":
            review_title = "Archive provider thread and descendants"
            confirm_label = "Archive with descendants"
            description += (
                " Archiving can include all eligible spawned descendants, including threads in other workspaces. "
                "Restoring the parent may leave those descendants archived."
            )
            review_options["opt_in"] = "Include eligible descendants, even in other workspaces"
            dispatch_options["include_descendants"] = True
        elif action == "restore":
            description += " Restoring this thread may leave its descendants archived."
        if not confirm_text(self, review_title, description, details, confirm_label, **review_options):
            return
        if self._action_target() != target:
            self._show_stale_action()
            return

        self._pending_action = action
        self._set_page_controls(False)
        changing = "Archiving the provider thread and eligible descendants…" if action == "archive" else (
            "Changing the provider thread…"
        )
        self.status.setText(f"{changing} The provider request can continue after this window closes.")
        try:
            self._action_future = self._thread_action(
                self.provider_id, action, target.thread, target.expected,
                name=name, search=target.search, cursor=target.cursor, **dispatch_options,
            )
        except ValueError as error:
            self._action_finished(confirmed=False, rejection=str(error))
            return
        except BACKEND_ERRORS:
            self._action_finished(confirmed=False, rejection="Could not check the local workspace. Search again.")
            return
        if not self._closed:
            self._poll.start()

    def _show_stale_action(self):
        if not self._closed:
            self.status.setText("The selected thread or page changed. Select the thread and review the action again.")

    def _set_page_controls(self, enabled):
        for control in (
            self.search_mode, self.query, self.archived, self.search_button, self.threads,
            self.thread_pages, self.message_pages,
        ):
            control.setEnabled(enabled)
        self.local_button.setEnabled(enabled and self._selected_link is not None)
        if not enabled:
            self.preview_button.setEnabled(False)
            self.goal_button.setEnabled(False)
            self.match_button.setEnabled(False)
        self._update_action_buttons()

    def _poll_action(self):
        if self._action_future is None or not self._action_future.done():
            return
        try:
            confirmed = self._action_future.result() is None
        except backend.ConfirmedThreadActionShutdownError:
            self._action_finished(
                confirmed=True,
                warning="Provider shutdown is unconfirmed. Check running processes before continuing.",
            )
            return
        except (CancelledError, *BACKEND_ERRORS):
            confirmed = False
        self._action_finished(confirmed=confirmed)

    def _action_finished(self, *, confirmed, rejection="", warning=""):
        self._poll.stop()
        self._action_future = None
        action = self._pending_action
        self._pending_action = None
        if self._closed:
            return
        self._set_page_controls(True)
        if confirmed:
            messages = {
                "archive": "Archive confirmed. Eligible descendants may also be archived.",
                "restore": "Restore confirmed. Descendants may remain archived.",
                "rename": "Rename confirmed.",
                "save_paused": "Goal saved as paused.",
                "pause": "Goal paused.",
                "complete": "Goal marked complete.",
                "clear": "Goal cleared.",
            }
            notice = messages[action]
            if warning:
                self._invalidate()
                self.status.setText(f"{notice} {warning}")
                return
            self.search()
            if self.future is not None:
                self._action_notice = notice
                self.status.setText(f"{notice} Refreshing the first page…")
            else:
                self.status.setText(f"{notice} {self.status.text()}")
        else:
            self._invalidate()
            message = "Could not confirm the provider change. Search again to verify before taking another action."
            if action == "archive":
                message = (
                    "Could not confirm the archive. The thread and its descendants may have changed. "
                    "Search again to verify before taking another action."
                )
            elif action == "restore":
                message = (
                    "Could not confirm the restore. Descendants may remain archived. "
                    "Search again to verify before taking another action."
                )
            self.status.setText(rejection or message)

    def _clear_preview(self):
        self._goal_snapshot = None
        self._match_starts = array("I")
        self._first_matches.clear()
        self._match_index = 0
        self.match_controls.hide()
        self.match_position.clear()
        for button in self.goal_buttons.values():
            button.hide()
        self.message_pages.setVisible(self.paging)
        self.preview.setExtraSelections([])
        self.preview.clear()

    def _render_preview(self, rows, matching):
        """Index only message bodies. Qt positions are UTF-16 code units."""
        self._clear_preview()
        document = self.preview.document()
        cursor = QTextCursor(document)
        query = self.query.text().strip() if matching else ""
        pattern = re.compile(re.escape(query), re.IGNORECASE) if query else None
        self._match_length = len(query.encode("utf-16-le")) // 2
        for index, row in enumerate(rows):
            if index:
                cursor.insertText("\n\n")
            role = "You" if row["id"].startswith("user-") else "Assistant"
            cursor.insertText(role + "\n")
            start = cursor.position()
            text = normalize_editor_text(row["text"])
            cursor.insertText(text)
            if pattern is None:
                continue
            previous = 0
            offset = start
            single_units = cursor.position() - start == len(text)
            for number, found in enumerate(pattern.finditer(text)):
                if single_units:
                    offset = start + found.start()
                else:
                    offset += len(text[previous:found.start()].encode("utf-16-le")) // 2
                    previous = found.start()
                self._match_starts.append(offset)
                if number == 0:
                    self._first_matches.append(offset)
        if self._match_starts:
            self.match_controls.setVisible(len(self._match_starts) > 1)
            self._step_match(0)
        else:
            self.preview.setTextCursor(QTextCursor(document))

    def _step_match(self, delta):
        count = len(self._match_starts)
        if not count:
            return
        self._match_index = (self._match_index + delta) % count
        active = self._match_starts[self._match_index]
        self.match_position.setText(f"Match {self._match_index + 1} of {count}")
        # Keep painting bounded to one highlight per message plus the current
        # match, even when a single letter occurs thousands of times.
        highlights = []
        palette = self.preview.palette()
        secondary = palette.highlight().color()
        secondary.setAlpha(64)
        document = self.preview.document()
        for start in sorted(set(self._first_matches) | {active}):
            match = QTextCursor(document)
            match.setPosition(start)
            match.setPosition(start + self._match_length, QTextCursor.MoveMode.KeepAnchor)
            highlight = QTextEdit.ExtraSelection()
            highlight.cursor = match
            if start == active:
                highlight.format.setBackground(palette.highlight())
                highlight.format.setForeground(palette.highlightedText())
                highlight.format.setFontUnderline(True)
            else:
                highlight.format.setBackground(secondary)
            highlights.append(highlight)
        self.preview.setExtraSelections(highlights)
        anchor = QTextCursor(document)
        anchor.setPosition(active)
        self.preview.setTextCursor(anchor)
        self.preview.ensureCursorVisible()

    def _show_error(self):
        if self._section == "thread_goal":
            self.status.setText("Could not verify this goal. Check that provider goals are enabled or refresh the list.")
        elif self._section == "search_messages":
            self.status.setText("Could not preview matching messages. Retry Preview matches.")
        elif self._section == "thread_messages":
            self.status.setText("Could not preview this thread. It may have changed or be too large. Retry Preview.")
        elif self._combined_search() and self.provider_id == "codex":
            self.status.setText("Could not verify both lists. The index may have changed. Choose Search to start again.")
        elif self._searching_messages():
            self.status.setText(
                "Could not check this page. A thread may have changed or be too large. Retry or browse by title."
            )
        else:
            self.status.setText("Could not search provider threads. Check the provider setup and try again.")

    def poll_result(self):
        if self._pending_action:
            self._poll_action()
            return
        if self.future is None or not self.future.done():
            return
        self._poll.stop()
        self.thread_pages.setEnabled(True)
        self.message_pages.setEnabled(True)
        pending = self.future
        self.future = None
        self._update_action_buttons()
        notice = self._action_notice
        self._action_notice = ""
        page = self._combined_page
        self._combined_page = None
        try:
            rows = pending.result()
            next_cursor = getattr(rows, "next_cursor", None) if self.paging else None
            if page is not None:
                page.accept(rows, next_cursor)
                if page.requests:
                    self._combined_page = page
                    self._load_next_scope()
                    return
                rows = page.rows
                next_cursor = tuple(page.continuations) or None
        except CancelledError:
            self.status.setText("Lookup cancelled.")
            self._append_action_notice(notice)
            return
        except BACKEND_ERRORS:
            self._show_error()
            self._append_action_notice(notice)
            return
        self._pages.accept(self._direction, next_cursor)
        if self._section == "thread_goal":
            item = self.threads.currentItem()
            if item is None:
                return
            thread = item.data(Qt.ItemDataRole.UserRole)
            if rows and (len(rows) != 1 or rows[0]["id"] != thread or not rows[0]["text"].strip()):
                self._show_error()
                return
            if (
                self.goal_changes and self._goal_target is not None and callable(self._change_goal)
                and not self.archived.isChecked() and self._single_title_list()
            ):
                self._goal_snapshot = (thread, rows[0]["text"] if rows else "")
                self._update_action_buttons()
            if rows:
                self.preview.setPlainText(rows[0]["text"])
                self.status.setText("Provider snapshot. Choose View goal again to refresh.")
            else:
                self.status.setText("The provider reported no goal for this thread.")
            return
        if self._section in ("thread_messages", "search_messages"):
            matching = self._section == "search_messages"
            self._render_preview(rows, matching)
            if rows:
                label = "matching" if matching else "text"
                self.status.setText(f"Read-only preview of up to 64 {label} messages per page. Messages may be truncated.")
            elif self.message_pages.older.isEnabled():
                self.status.setText("No messages on this page. Try Earlier messages.")
            elif matching:
                self.status.setText("No matching messages on this page.")
            else:
                self.status.setText("No user or assistant text to preview.")
            return

        with QSignalBlocker(self.threads):
            self.threads.clear()
        self._selection_changed()
        links = {}
        if rows and callable(self._page_links):
            try:
                links = self._page_links(self.provider_id, [row["id"] for row in rows])
            except BACKEND_ERRORS:
                # Provider previews still work. Selection retries the local lookup.
                pass
        for row in rows:
            text = self._compact_thread_match(row["text"]) if self._searching_messages() else row["text"]
            if self._combined_search():
                text = f"{row['scope']} · {text}"
            item = QListWidgetItem()
            item.setData(THREAD_TEXT_ROLE, text)
            item.setData(Qt.ItemDataRole.UserRole, row["id"])
            self._label_thread(item, links.get(row["id"]))
            self.threads.addItem(item)
        if rows:
            self.threads.setCurrentRow(0)
        elif self.thread_pages.older.isEnabled() and page is not None and page.chronological:
            self.status.setText("Choose Older threads to continue checking both lists in update order.")
        elif self.thread_pages.older.isEnabled():
            self.status.setText("No matches on this page. Try Older threads.")
        elif self._direction:
            self.status.setText("No matching provider threads on this page.")
        else:
            self.status.setText("No matching provider threads in this workspace.")
        self._append_action_notice(notice)

    def _append_action_notice(self, notice):
        if notice:
            self.status.setText(f"{notice} {self.status.text()}")

    @staticmethod
    def _compact_thread_match(text):
        lines = text.split("\n", 2)
        if len(lines) < 3:
            return text
        title, timestamp, excerpt = lines
        if len(excerpt) > MAX_LIST_EXCERPT:
            excerpt = excerpt[:MAX_LIST_EXCERPT] + "…"
        return f"{title}\n{timestamp}\n{excerpt}"
