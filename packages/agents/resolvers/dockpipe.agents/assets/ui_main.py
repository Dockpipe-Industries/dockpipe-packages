"""Qt entry point for the Agents conversation and dashboard surfaces."""

from concurrent.futures import CancelledError
from functools import partial
from pathlib import Path
from sys import platform

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QActionGroup, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from backend import DETACHED_REVIEW_CAPABILITIES, ImageSendTarget, PartialStartError, SkillReview, WorkerSettings, unsupported_saved_settings
from diff_edit import selected_section, workspace_candidate
from ui_activity import DASHBOARD_TITLES, DashboardWidget
from ui_summary import confirm_summary
from ui_activity_preview import ActivityPreviewDialog, activity_previews
from ui_provider_setup import ProviderSetupDialog
from ui_provider_threads import ProviderThreadsDialog
from ui_catalog import CATALOG_EFFORT_LABELS, CATALOG_SECTIONS, EFFORT_LABELS, ProviderCatalogDialog
from ui_common import (
    BACKEND_ERRORS,
    LIVE_STATUSES,
    REQUEST_STATUSES,
    STOPPABLE_STATUSES,
    AgentsSurface,
    plain_label,
    provider_name,
    request_host_focus,
    worker_scope,
)
from ui_composer import Composer, begin_file_read, confirm_text, normalize_editor_text, worker_objective
from ui_file_search import WorkspaceFileSearchDialog
from ui_find import TranscriptSearch
from ui_image import confirm_image, confirm_images, load_clipboard_image, load_image, load_images
from ui_native_fork import NativeForkDialog
from ui_notifications import ChatNotifications
from ui_review import CodeReviewDialog, review_scope_text
from ui_request import PendingRequest
from ui_run_panel import RunPanel
from ui_search import WorkspaceSearch
from ui_skill import SkillPicker, SkillSendTarget
from ui_skill_settings import SkillSettingsDialog
from ui_threads import ThreadSidebar
from ui_terminal import TerminalDialog
from ui_transcript import EarlierMessages, RunTranscript, Transcript
from worker_budget import MAX_TOKEN_THRESHOLD


INTERRUPTED_ACTION_NOTICE = (
    "New turns and provider thread changes are paused. Verify the interrupted provider action in Workspace settings."
)
UNCONFIRMED_FORK_NOTICE = "This fork is awaiting provider confirmation. New messages in this chat are paused."


class ChatBody(QWidget):
    """Let the scroll area shrink the editors before introducing overflow."""

    def heightForWidth(self, width):
        # Wrapped setup text gives the layout a preferred height for each
        # width. Only its minimum should force a scrollbar in the host.
        return self.layout().minimumHeightForWidth(width)


class ConversationWindow(AgentsSurface):
    """Own the view state for one workspace-scoped conversation surface."""

    def __init__(self, backend, conversation_id=None):
        super().__init__()
        self.backend = backend
        self.conversation_id = conversation_id
        self._snapshot = {}
        self._conversations = {}
        self._providers = {}
        self._messages = []
        self._messages_conversation = None
        self._flash_source = None
        self._activity_previews = []
        self._transcript_available = False
        self._runs = []
        self._linked_run = None
        self._pending_focus = None
        self._run_transcript = None
        self._command_output = None
        self._last_prompt = ""
        self._draft_pending = False
        self._model_dirty = False
        self._lead_shown = None
        self._catalog = None
        self._catalog_target = None
        self._file_search = None
        self._file_search_target = None
        self._skill_picker = None
        self._skill_target = None
        self._fork_recovery = None
        self._recovered_fork = None
        self.setWindowTitle("Agents")
        self.resize(1000, 690)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self.setProperty("chat", True)
        self._create_workspace_controls()

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        # Let the host cross the sidebar breakpoint in one resize.
        splitter.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        splitter.setMinimumWidth(300)
        self._wide_sidebar_visible = None
        self.sidebar = ThreadSidebar()
        self.sidebar.create.connect(self._create_thread)
        self.sidebar.opened.connect(self._open_thread)
        self.splitter = splitter
        splitter.addWidget(self.sidebar)
        self.chat_panel = QWidget()
        self._populate_chat_panel()
        self.chat_panel.installEventFilter(self)
        splitter.addWidget(self.chat_panel)
        self.show_threads.toggled.connect(self._sync_history)
        self.show_activity.clicked.connect(self._return_to_chat)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([225, 750])
        root.addWidget(splitter, 1)

        self.flash = plain_label("", "error")
        self.flash.setWordWrap(True)
        self.flash.hide()
        root.addWidget(self.flash)

        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(350)
        self._draft_timer.timeout.connect(self._save_draft)
        self._poll = QTimer(self)
        self._poll.setInterval(400)
        self._poll.timeout.connect(self.refresh)
        self._bind_shortcuts()
        self.refresh()
        if not self._conversations:
            self.show_threads.setChecked(False)
            self.composer.setFocus()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._size_chat_inputs()
        if self.run_panel.isVisible() and (
            event.size().height() < event.oldSize().height() or event.size().width() < event.oldSize().width()
        ):
            self._request_scroll.start(0)
        # Leave room for the model picker and composer beside a host tool.
        # Keep Chats available without replacing the active run's Stop button.
        if event.size().width() < 800:
            if self._wide_sidebar_visible is None:
                self._wide_sidebar_visible = self.show_threads.isChecked()
                self.show_threads.setChecked(False)
        elif self._wide_sidebar_visible is not None:
            self.show_threads.setChecked(self._wide_sidebar_visible)
            self._wide_sidebar_visible = None
        self._sync_history()

    def _sync_history(self):
        # Use the same search and list in place of the transcript when a
        # second column would squeeze the message controls out of view.
        compact = self.width() < 600
        visible = self.show_threads.isChecked()
        beside = self.splitter.indexOf(self.sidebar) >= 0
        focus = QApplication.focusWidget()
        restore = visible and focus is not None and self.sidebar.isAncestorOf(focus)
        if compact and beside:
            self._split_sizes = self.splitter.sizes()
            self.chat_panel.layout().insertWidget(1, self.sidebar, 1)
        elif not compact and not beside:
            self.splitter.insertWidget(0, self.sidebar)
            self.splitter.setStretchFactor(0, 0)
            self.splitter.setStretchFactor(1, 1)
            self.splitter.setSizes(self._split_sizes)

        self.sidebar.setVisible(visible)
        self.new_chat.setVisible(not visible and not self.conversation_id)
        self.chat_scroll.setVisible(not (compact and visible))
        self._sync_latest_button()
        self.composer_actions.setVisible(not (compact and visible) or not self.stop.isHidden())
        if restore:
            focus.setFocus()

    def _sync_latest_button(self):
        scroll = self.transcript.verticalScrollBar()
        paused = scroll.value() < scroll.maximum() and not self.transcript.following_replies()
        self.latest_button.setVisible(not self.chat_scroll.isHidden() and paused)

    def _return_to_chat(self):
        if self.width() < 600:
            self.show_threads.setChecked(False)

    def eventFilter(self, watched, event):
        if watched is self.title:
            if event.type() == QEvent.Type.Resize:
                self._fit_title()
        elif watched is self.chat_panel:
            if event.type() != QEvent.Type.Resize:
                return super().eventFilter(watched, event)
            # The sidebar can narrow the conversation even in a wide window.
            self._fit_prompt_width()
            compact = event.size().width() < 520
            self.latest_button.setText("↓" if compact else "↓ Latest")
            gear = compact and self.workspace_options.fontMetrics().inFontUcs4(ord("⚙"))
            self.workspace_options.setText("⚙" if gear else "Settings")
        elif watched is self.composer_actions:
            if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
                self._fit_composer(watched.width())
        elif self.composer.isReadOnly() and self.composer.isEnabled() and not self.conversation_id:
            clicked = event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton
            typing = event.type() == QEvent.Type.KeyPress and (
                bool(event.text() and event.text().isprintable()) or event.matches(QKeySequence.StandardKey.Paste)
            )
            if clicked or typing or event.type() == QEvent.Type.InputMethod:
                self._create_thread()
                return not self.conversation_id
        return super().eventFilter(watched, event)

    def _fit_title(self):
        title = self.title.toolTip()
        self.title.setText(self.title.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, self.title.width()))

    def _fit_composer(self, width):
        # Keep the model field usable when the host divider leaves only a
        # narrow strip beside a tool. Reuse the editors and their selections.
        stacked_width = 510
        narrow = width < stacked_width
        direction = QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight
        if self.routing.direction() != direction:
            self.routing.setDirection(direction)
            self.lead.setMaximumWidth(stacked_width if narrow else 225)

        buttons = (self.context, self.stop, self.broadcast, self.send_read_only, self.send)
        needed = sum(button.sizeHint().width() + 6 for button in buttons if not button.isHidden())
        inline = width >= 460 + needed
        horizontal = QBoxLayout.Direction.LeftToRight
        vertical = QBoxLayout.Direction.TopToBottom
        self.message_controls.setDirection(horizontal if inline else vertical)
        self.message_controls.setStretch(0, 1 if inline else 0)
        self.send_controls.setDirection(vertical if width < needed + 20 else horizontal)
        separator = "\n" if width < 510 else " "
        label = f"Capture command output once{separator}(may contain sensitive text)"
        if self.capture_output.text() != label:
            self.capture_output.setText(label)

    def _create_workspace_controls(self):
        self.show_threads = QPushButton("Chats")
        self.show_threads.setAccessibleName("Toggle chat history")
        self.show_threads.setCheckable(True)
        self.show_threads.setChecked(True)
        self.workspace_options = QPushButton("Settings")
        self.workspace_options.setAccessibleName("Workspace settings")
        settings = QMenu(self.workspace_options)
        self.workspace = settings.addSection("Workspace settings")
        self.notifications = ChatNotifications(self)
        self.notify_action = settings.addAction("Desktop notifications while chat is open")
        self.notify_action.setCheckable(True)
        self.notify_action.triggered.connect(self._toggle_notifications)
        settings.addAction("Search workspace messages…", self._open_workspace_search)
        settings.addSeparator()
        self.provider_setup = settings.addAction("Provider setup…", self._open_provider_setup)
        self.default_action = settings.addAction("Set default lead…", self._set_default_lead)
        settings.addAction("Worker token threshold…", self._set_worker_token_threshold)
        self.confirm_writer = settings.addAction("Confirm previous writer stopped…", self._confirm_writer_stopped)
        self.confirm_action = settings.addAction(
            "Confirm interrupted provider action stopped…", self._confirm_action_stopped,
        )
        settings.addAction("Review archived chat cleanup…", self._review_retention)
        self.workspace_options.setMenu(settings)

    def _toggle_notifications(self, enabled):
        if not enabled:
            self.notifications.disable()
            return
        try:
            baseline = self.backend.snapshot()
        except BACKEND_ERRORS as error:
            self.notify_action.setChecked(False)
            self._show_error(str(error))
            return
        if not self.notifications.enable(baseline):
            self.notify_action.setChecked(False)
            self._show_error("Desktop notifications require a system tray with message support.")

    def _populate_chat_panel(self):
        panel_layout = QVBoxLayout(self.chat_panel)
        panel_layout.setContentsMargins(10, 6, 12, 10)
        panel_layout.setSpacing(4)

        toolbar = QHBoxLayout()
        toolbar.addWidget(self.show_threads)
        self.new_chat = QPushButton("+ New chat")
        self.new_chat.setObjectName("chatControl")
        self.new_chat.clicked.connect(self._create_thread)
        shortcut = QKeySequence(QKeySequence.StandardKey.New)
        self.new_chat.setToolTip(shortcut.toString(QKeySequence.SequenceFormat.NativeText))
        toolbar.addWidget(self.new_chat)
        self.title = plain_label("", "threadTitle")
        self.title.installEventFilter(self)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        toolbar.addWidget(self.title, 1)

        self.latest_button = QPushButton("↓ Latest")
        self.latest_button.setObjectName("chatControl")
        self.latest_button.hide()
        toolbar.addWidget(self.latest_button)
        self.show_activity = QPushButton("Activity")
        self.show_activity.setCheckable(True)
        toolbar.addWidget(self.show_activity)

        self.thread_options = QPushButton("•••")
        self.thread_options.setAccessibleName("Chat options")
        self.thread_options.setToolTip("Chat options")
        menu = QMenu(self.thread_options)
        menu.setToolTipsVisible(True)
        self.find_transcript = menu.addAction("Find in transcript", self._focus_transcript_search)
        self.find_transcript.setShortcut(QKeySequence.StandardKey.Find)
        self.find_chat = menu.addAction("Search this chat…", self._open_chat_search)
        self.find_chat.setShortcut(QKeySequence("Ctrl+Alt+F"))
        self.addAction(self.find_chat)
        self.jump_latest = menu.addAction("Jump to latest message")
        self.jump_latest.setShortcut(QKeySequence("Ctrl+Alt+End"))
        self.addAction(self.jump_latest)
        self.fork = menu.addAction("Fork selected text into new draft…", self._fork_selection)
        self.fork_native_thread = menu.addAction("Fork provider thread…", self._fork_provider_thread)
        self.recover_native_fork = menu.addAction("Recover provider fork…", self._recover_provider_fork)
        self.read_only_action = menu.addAction("Send read-only…", self._send_read_only)
        self.view_terminal = menu.addAction("Command output…", self._open_terminal)
        self.view_run = menu.addAction("View selected run…", self._view_selected_run)
        self.review_updates = menu.addAction("Review plans and diffs…", self._open_activity_previews)
        self.start_review = menu.addAction("Start code review…", self._start_code_review)
        self.compact_context = menu.addAction("Compact context…", self._compact_context)
        self.compact_context.setToolTip("Shorten the lead’s context in an idle single-provider chat.")
        menu.addSeparator()
        self.rename = menu.addAction("Rename…", self._rename_thread)
        self.archive = menu.addAction("Archive", self._toggle_archive)
        self.delete = menu.addAction("Delete local conversation…", self._delete_thread)
        menu.addSeparator()
        self.dual = menu.addAction("Enable multiple providers…", self._toggle_dual)
        self.reasoning_menu = menu.addMenu("Reasoning effort")
        self.reasoning_group = QActionGroup(self.reasoning_menu)
        self.reasoning_group.setExclusive(True)
        self.reasoning_group.triggered.connect(self._select_reasoning)
        self.reasoning_actions = {}
        self.reset_unsupported = menu.addAction("Reset unsupported settings…", self._reset_unsupported_settings)
        self.catalog_menu = menu.addMenu("Provider catalog")
        self.catalog_actions = {}
        for section, label in CATALOG_SECTIONS.items():
            action = self.catalog_menu.addAction(label)
            action.triggered.connect(lambda checked=False, selected=section: self._open_catalog(selected))
            self.catalog_actions[section] = action
        self.retry = menu.addAction("Restore last prompt", self._restore_prompt)
        self.copy_prompt = menu.addAction("Copy last prompt to new draft…", self._copy_last_prompt)
        self.summarize = menu.addAction("Summarize worker results…", self._summarize)
        self.thread_options.setMenu(menu)
        toolbar.addWidget(self.thread_options)
        toolbar.addWidget(self.workspace_options)
        for button in (self.show_threads, self.show_activity, self.thread_options, self.workspace_options):
            button.setObjectName("chatControl")
        panel_layout.addLayout(toolbar)

        # The host can shrink an embedded chat below the content minimum.
        # Keep navigation and Stop visible while the body scrolls.
        self.chat_scroll = QScrollArea()
        self.chat_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self.chat_scroll.setWidgetResizable(True)
        body = ChatBody()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.chat_scroll.setWidget(body)
        body.setAutoFillBackground(False)
        self.chat_scroll.viewport().setAutoFillBackground(False)
        panel_layout.addWidget(self.chat_scroll, 1)

        setup_row = QHBoxLayout()
        self.setup = plain_label("", "muted")
        self.setup.setWordWrap(True)
        setup_row.addWidget(self.setup, 1)
        self.setup_button = QPushButton("Provider setup…")
        self.setup_button.clicked.connect(self._open_provider_setup)
        setup_row.addWidget(self.setup_button)
        layout.addLayout(setup_row)

        self.welcome = self._welcome_panel()
        layout.addWidget(self.welcome, 1)
        self.conversation_body = ChatBody()
        layout.addWidget(self.conversation_body, 1)
        layout = QVBoxLayout(self.conversation_body)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.transcript = Transcript(open_run=self._open_run_transcript, open_preview=self._open_linked_preview)
        self.transcript.setObjectName("chatHistory")
        self.transcript.set_history_loader(self.backend.messages)
        self.transcript.setMinimumHeight(90)
        self.transcript.selectionChanged.connect(self._refresh_fork_action)
        self.transcript_search = TranscriptSearch(self.transcript)
        self.jump_latest.triggered.connect(self.transcript_search.jump_to_latest)
        self.latest_button.setAccessibleName(self.jump_latest.text())
        self.latest_button.setToolTip(f"{self.jump_latest.text()} ({self.jump_latest.shortcut().toString()})")
        self.latest_button.clicked.connect(self.jump_latest.trigger)
        scroll = self.transcript.verticalScrollBar()
        self.transcript.selectionChanged.connect(self._sync_latest_button)
        scroll.valueChanged.connect(self._sync_latest_button)
        scroll.rangeChanged.connect(self._sync_latest_button)
        self.transcript_search.all_pages.clicked.connect(self._open_chat_search)
        layout.addWidget(self.transcript_search)
        layout.addWidget(self.transcript.earlier_button)
        layout.addWidget(self.transcript, 1)

        self.run_panel = RunPanel()
        self.transcript.request_selected.connect(self.run_panel.open_request)
        self.run_panel.transcript_requested.connect(self._open_run_transcript)
        self._request_scroll = QTimer(self)
        self._request_scroll.setSingleShot(True)
        self._request_scroll.timeout.connect(self._reveal_pending_action)
        self.run_panel.request_selected.connect(lambda: self._request_scroll.start(0))
        self.run_panel.execute.connect(self._run_action)
        self.run_panel.answer.connect(self._answer_question)
        self.run_panel.answer_fields.connect(self._answer_questions)
        self.run_panel.delegate.connect(self._delegate)
        self.run_panel.hide()
        self.show_activity.toggled.connect(self.run_panel.setVisible)
        self.show_activity.toggled.connect(self.view_run.setVisible)
        self.view_run.setVisible(False)
        self.show_activity.toggled.connect(self._size_activity_controls)
        layout.addWidget(self.run_panel)

        self.composer_actions = QWidget()
        self.composer_actions.setObjectName("messageBox")
        self.composer_actions.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.composer_actions.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        message_layout = QVBoxLayout(self.composer_actions)
        message_layout.setContentsMargins(10, 5, 10, 8)
        message_layout.setSpacing(4)
        self.composer = Composer()
        self.composer.setObjectName("draft")
        self.composer.installEventFilter(self)
        self.composer.viewport().installEventFilter(self)
        self.composer.textChanged.connect(self._draft_changed)
        message_layout.addWidget(self.composer)

        self.routing = QHBoxLayout()
        self.lead = QComboBox()
        self.lead.setAccessibleName("Conversation lead")
        self.lead.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.lead.setMinimumContentsLength(13)
        self.lead.setMaximumWidth(225)
        self.lead.activated.connect(self._change_lead)
        self.routing.addWidget(self.lead)

        models = QHBoxLayout()
        self.model = QLineEdit()
        self.model.setAccessibleName("Lead model")
        self.model.setPlaceholderText("Provider default model")
        self.model.setClearButtonEnabled(True)
        self.model.textEdited.connect(self._mark_model_dirty)
        self.model.editingFinished.connect(self._save_model)
        models.addWidget(self.model, 1)

        self.browse_models = QPushButton("Models…")
        self.browse_models.setAccessibleName("Browse models")
        self.browse_models.clicked.connect(lambda: self._open_catalog("models"))
        models.addWidget(self.browse_models)
        self.routing.addLayout(models)
        self.message_controls = QHBoxLayout()
        self.route_controls = QWidget()
        self.routing.setContentsMargins(0, 0, 0, 0)
        self.route_controls.setLayout(self.routing)
        self.message_controls.addWidget(self.route_controls)

        self.capture_output = QCheckBox()
        self.capture_output.hide()
        self.capture_output.setToolTip("Preview in Chat options → Command output. Kept in memory until cleared or evicted.")
        self._capture_target = None
        message_layout.addWidget(self.capture_output)

        message_layout.addLayout(self.message_controls)
        self.send_controls = QHBoxLayout()
        self.message_controls.addLayout(self.send_controls)
        self.context = QPushButton("+")
        self.context.setObjectName("chatContext")
        self.context.setAccessibleName("Context")
        self.context.setToolTip("Add context or capture command output")
        context_menu = QMenu(self.context)
        self.capture_action = context_menu.addAction("Capture lead command output once (may contain sensitive text)")
        self.capture_action.setCheckable(True)
        self.capture_action.toggled.connect(self.capture_output.setChecked)
        self.capture_output.toggled.connect(self.capture_action.setChecked)
        self.capture_output.toggled.connect(self.capture_output.setVisible)
        context_menu.addAction("Add text…", self.composer.add_context)
        context_menu.addAction("Attach text file…", self.composer.attach_file)
        self.find_workspace_file = context_menu.addAction("Find workspace file…", self._open_file_search)
        self.find_workspace_file.setShortcut(QKeySequence("Ctrl+P"))
        self.find_workspace_file.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        self.find_workspace_file.setAutoRepeat(False)
        self.composer.addAction(self.find_workspace_file)
        self.send_image = context_menu.addAction("Send image…", self._send_image)
        self.clipboard_image = context_menu.addAction("Review clipboard image…", self._review_clipboard_image)
        self.send_skill = context_menu.addAction("Send with skill…", self._open_skill_picker)
        self.context.setMenu(context_menu)
        context_actions = QHBoxLayout()
        context_actions.addWidget(self.context)
        context_actions.addStretch(1)
        self.send_controls.addLayout(context_actions)

        self.stop = QPushButton("Stop all")
        self.stop.clicked.connect(self._stop_all)
        context_actions.addWidget(self.stop)

        self.broadcast = QPushButton("Send to both…")
        self.broadcast.clicked.connect(self._broadcast)
        context_actions.addWidget(self.broadcast)

        lead_actions = QHBoxLayout()
        self.send_controls.addLayout(lead_actions)

        self.send_read_only = QPushButton("Send read-only…")
        self.send_read_only.clicked.connect(self._send_read_only)
        lead_actions.addWidget(self.send_read_only)

        self.send = QPushButton("Send")
        self.send.setObjectName("primary")
        self.send.setToolTip("Send to the lead agent (Ctrl+Enter)")
        self.send.clicked.connect(self._send)
        lead_actions.addWidget(self.send)
        self.composer_actions.installEventFilter(self)
        self._fit_composer(self.width())
        self.composer_row = QHBoxLayout()
        self.composer_row.addWidget(self.composer_actions)
        panel_layout.addLayout(self.composer_row)
        panel_layout.addStretch()

    def _welcome_panel(self):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setSpacing(12)
        layout.addStretch()
        self.welcome_title = plain_label("", "chatGreeting")
        self.welcome_hint = plain_label("", "muted")
        for label in (self.welcome_title, self.welcome_hint):
            label.setWordWrap(True)
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(label)

        self.browse_archived = QPushButton("Browse archived chats")
        self.browse_archived.clicked.connect(self._browse_archived)
        layout.addWidget(self.browse_archived, 0, Qt.AlignmentFlag.AlignHCenter)
        return panel

    def _browse_archived(self):
        self.sidebar.search.clear()
        self.sidebar.archived.setChecked(True)
        self._focus_search()

    def _refresh_welcome(self, conversation):
        self.welcome.setVisible(not conversation)
        self.new_chat.setVisible(not conversation and not self.show_threads.isChecked())
        self.conversation_body.setVisible(bool(conversation))
        if self.composer.isReadOnly() == bool(conversation):
            self.composer.setReadOnly(not conversation)
        self.lead.setVisible(bool(conversation))
        self.context.setVisible(bool(conversation))
        self.send.setVisible(bool(conversation))
        self.show_activity.setVisible(bool(conversation))
        self.thread_options.setVisible(bool(conversation))
        title = conversation.get("title") or "New conversation"
        self.title.setToolTip(title if conversation else "")
        self._fit_title()
        if conversation:
            return

        ready = self._ready_providers()
        self.browse_archived.setVisible(any(item.get("archived") for item in self._conversations.values()))
        if ready:
            self.welcome_title.setText("What are we working on?")
            names = [item.get("name") or item["id"] for item in ready]
            if len(names) == 1:
                self.welcome_hint.setText(f"Chat with {names[0]} in this workspace.")
            elif len(names) == 2:
                self.welcome_hint.setText(f"Choose {names[0]} or {names[1]} to lead your chat.")
            else:
                self.welcome_hint.setText(f"Choose a lead from {len(names)} available providers.")
        else:
            self.welcome_title.setText("Start a draft")
            self.welcome_hint.setText("You can write a draft here and connect a provider before sending.")

    def _size_chat_inputs(self):
        compact = self.show_activity.isChecked() or self.height() < 440 or self.width() < 510
        self.transcript.setMinimumHeight(64 if compact else 90)
        self.transcript.greeting.setVisible(
            not compact and bool(self.conversation_id) and not self._messages
        )
        self.composer.set_compact(compact)
        # Keep the first prompt together. As soon as a transcript, activity
        # or setup guidance needs the space, give it the full conversation.
        centered = not compact and not self._messages and not self._runs and self.setup.isHidden()
        panel = self.chat_panel.layout()
        bottom = panel.count() - 1
        stretch = 1 if centered else 0
        if panel.stretch(bottom) != stretch:
            panel.setStretch(bottom, stretch)
        self._fit_prompt_width()

    def _fit_prompt_width(self):
        panel = self.chat_panel.layout()
        width = self.chat_panel.width() - panel.contentsMargins().left() - panel.contentsMargins().right()
        centered = panel.stretch(panel.count() - 1)
        inset = max(0, (width - 760 + 1) // 2) if centered else 0
        if self.composer_row.contentsMargins().left() != inset:
            self.composer_row.setContentsMargins(inset, 0, inset, 0)

    def _size_activity_controls(self, expanded):
        self._size_chat_inputs()
        if expanded:
            self._request_scroll.start(0)

    def _reveal_pending_action(self):
        # Wait for the expanded layout and scroll range. Only reveal the
        # action, leaving keyboard focus and the decision with the user.
        for button in (self.run_panel.review, self.run_panel.answer_button):
            if button.isVisible():
                self.chat_scroll.ensureWidgetVisible(button, 0, 6)
                break

    def _focus_host(self):
        try:
            request_host_focus()
        except (OSError, ValueError):
            self._show_error("Could not return focus to Dockpipe. Select the workspace toolbar.")

    def _bind_shortcuts(self):
        focus_host = QShortcut(QKeySequence("F6"), self)
        focus_host.setAutoRepeat(False)
        focus_host.activated.connect(self._focus_host)

        shortcuts = (
            (QKeySequence.StandardKey.New, self._create_thread),
            (QKeySequence("Ctrl+Shift+F"), self._focus_search),
            (QKeySequence("Ctrl+Shift+H"), self._open_workspace_search),
        )
        for sequence, handler in shortcuts:
            shortcut = QShortcut(sequence, self)
            shortcut.activated.connect(handler)

        # A draft must never be sent while navigating or editing another field.
        for widget, sequence, handler in (
            (self.composer, "Ctrl+Return", self._send),
            (self.composer, "Ctrl+Enter", self._send),
            (self.sidebar.search, "Down", lambda: self.sidebar.move_match(1)),
            (self.sidebar.search, "Up", lambda: self.sidebar.move_match(-1)),
            (self.sidebar.search, "Return", self._open_search_match),
            (self.sidebar.search, "Enter", self._open_search_match),
            (self.sidebar.search, "Escape", self._leave_search),
        ):
            shortcut = QShortcut(QKeySequence(sequence), widget)
            shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
            shortcut.setAutoRepeat(False)
            shortcut.activated.connect(handler)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self._poll.start()

    def closeEvent(self, event):
        unsaved = []
        if not self._save_draft():
            unsaved.append("draft")
        if not self._save_model():
            unsaved.append("model")
        if unsaved:
            fields = " and ".join(unsaved)
            if not self._confirm(
                f"Discard unsaved {fields}?",
                f"The {fields} could not be saved. Keep the chat open to edit or retry.",
                "Discard and close",
            ):
                event.ignore()
                return
            self._draft_pending = False
            self._model_dirty = False

        self.composer.cancel_attachment()
        if self._fork_recovery is not None:
            _, lookup = self._fork_recovery
            self._fork_recovery = None
            lookup.cancel()
        super().closeEvent(event)

    def hideEvent(self, event):
        # A window manager may unmap a minimized chat without closing the surface.
        self._close_run_transcript()
        self._close_command_output()
        if not event.spontaneous() or not self.notify_action.isChecked():
            self._poll.stop()
            self.notifications.disable()
            self.notify_action.setChecked(False)
        self._close_catalog()
        self._close_file_search()
        self._close_skill_picker()
        self._save_model()
        self._save_draft()
        super().hideEvent(event)

    def refresh(self, *, selected_chat=None):
        """Refresh local state before applying a chat selection or dashboard deep link."""
        modal_open = QApplication.activeModalWidget() is not None
        recovery_ready = self._fork_recovery is not None and self._fork_recovery[1].done()
        try:
            if selected_chat is not None:
                # Hold the observed dashboard link until the manual selection succeeds.
                focus = self.backend.take_focus(strict=True)
                if focus:
                    self._pending_focus = focus
            self._snapshot = self.backend.snapshot()
            if selected_chat is None and not modal_open:
                focus = self.backend.take_focus()
                if focus:
                    self._pending_focus = focus
        except BACKEND_ERRORS as error:
            self.run_panel.suspend_requests()
            self._close_run_transcript()
            self._close_command_output()
            self._show_error(str(error))
            return False

        self.notifications.observe(self._snapshot)
        self._conversations = {item["id"]: item for item in self._snapshot.get("conversations", [])}
        self._providers = {item["id"]: item for item in self._snapshot.get("providers", [])}
        selected = False
        run_to_focus = ""
        if selected_chat is not None:
            if selected_chat not in self._conversations:
                self._show_error("The requested conversation was deleted.")
            elif self._select(selected_chat):
                selected = True
                self._pending_focus = None
        elif not modal_open:
            run_to_focus = self._select_pending_focus()

        if self.conversation_id not in self._conversations:
            self._select(self._latest_thread())

        if recovery_ready:
            self._finish_fork_recovery()
        self._render_chat(run_to_focus)
        if not self.conversation_id:
            self.composer.setEnabled(True)
        return selected_chat is None or selected

    def _render_chat(self, run_to_focus=""):
        workspace = self._snapshot.get("workspace", "")
        self.workspace.setText("Workspace settings · " + (Path(workspace).name or workspace))
        self.workspace_options.setToolTip(f"Workspace settings\n{workspace}")

        conversation = self._conversation()
        provider = self._providers.get(conversation.get("lead"), {})
        self.sidebar.set_threads(self._conversations.values(), self._providers, self.conversation_id)
        self._refresh_setup(conversation, provider)
        self._refresh_welcome(conversation)
        self._refresh_route(conversation, provider)
        self._refresh_catalog(conversation, provider)
        if not self._draft_pending:
            self._load_draft(conversation.get("draft") or "")

        update_transcript = self._messages_conversation != self.conversation_id or not conversation
        if update_transcript:
            self._messages = []
            self._clear_error("transcript")
        self._last_prompt = ""
        can_delegate = False
        summary = None
        worker_options = []
        budget_message = ""
        self._transcript_available = False
        if conversation:
            try:
                self._messages = self.backend.messages(self.conversation_id)
            except BACKEND_ERRORS as error:
                self._show_lookup_error(str(error), source="transcript")
            else:
                update_transcript = True
                self._transcript_available = True
                self._clear_error("transcript")

            try:
                self._last_prompt = self.backend.last_prompt(self.conversation_id)
                can_delegate = self.backend.can_delegate(self.conversation_id)
                summary = self.backend.summary_availability(self.conversation_id)
                worker_options = self.backend.worker_options(self.conversation_id)
                if not can_delegate:
                    budget_message = self.backend.worker_budget_message(self.conversation_id)
            except BACKEND_ERRORS as error:
                self._show_error(str(error))

        self._runs = [run for run in self._snapshot.get("runs", [])
                      if run["conversation"] == self.conversation_id]
        link_resolved = self._include_linked_run(run_to_focus)
        workers = {run["id"] for run in self._runs if run.get("parent")}
        if update_transcript:
            self._messages_conversation = self.conversation_id
            proposals = {
                run["id"]: PendingRequest.from_run(self.conversation_id, run)
                for run in self._runs if run.get("approval_kind") == "delegation"
            }
            if self.transcript.update_messages(
                self.conversation_id, self._messages, self._providers, workers, proposals=proposals,
            ):
                self._activity_previews = activity_previews(self._messages, self._providers)
                self.transcript_search.refresh_matches()

        new_request = self.run_panel.update_runs(
            conversation, self._runs, self._providers,
            can_delegate and not self._uncertain_action() and not conversation.get("native_fork_blocked"),
            worker_options, budget_message,
        )
        linked_run = bool(run_to_focus) and link_resolved and self.run_panel.select_run(run_to_focus)
        if linked_run:
            self._linked_run = run_to_focus
            self._pending_focus = None
        if new_request or linked_run:
            self._return_to_chat()
            self.show_activity.setChecked(True)
            self._request_scroll.start(0)
        self._refresh_actions(conversation, summary)
        self._size_chat_inputs()
        self.view_run.setEnabled(bool(self._runs))
        self._refresh_run_transcript()

    def _view_selected_run(self):
        run_id = self.run_panel.selected_run_id()
        if run_id:
            self._open_run_transcript(run_id)

    def _open_run_transcript(self, run_id):
        self._close_run_transcript()
        dialog = RunTranscript(self, self.backend, self.conversation_id, run_id)
        self._run_transcript = dialog
        dialog.preview_requested.connect(lambda index: self._open_linked_preview(index, dialog))
        dialog.command_output.clicked.connect(lambda: self._open_terminal(run_dialog=dialog))
        dialog.request_selected.connect(self.run_panel.open_request)
        dialog.steer.execute.connect(self._run_action)
        dialog.stop_worker.clicked.connect(lambda: self._stop_transcript_worker(dialog))
        dialog.show_activity.clicked.connect(lambda: self._show_transcript_activity(dialog))
        dialog.finished.connect(self._run_transcript_finished)
        self._refresh_run_transcript()
        if self._run_transcript is dialog:
            dialog.show()

    def _stop_transcript_worker(self, dialog):
        if self._run_transcript is not dialog or dialog.conversation != self.conversation_id:
            return
        if not dialog.stop_worker.isHidden():
            self._perform(self.backend.cancel, dialog.run_id)

    def _show_transcript_activity(self, dialog):
        if self._run_transcript is not dialog or dialog.conversation != self.conversation_id:
            return
        self._pending_focus = (dialog.conversation, dialog.run_id)
        self._close_run_transcript()
        self.refresh()

    def _run_transcript_finished(self):
        dialog = self.sender()
        if self._run_transcript is dialog:
            self._run_transcript = None
        dialog.deleteLater()

    def _close_run_transcript(self):
        dialog = self._run_transcript
        if dialog is not None:
            self._run_transcript = None
            dialog.reject()

    def _refresh_run_transcript(self):
        dialog = self._run_transcript
        if dialog is None:
            return
        if dialog.conversation != self.conversation_id:
            self._close_run_transcript()
            return
        try:
            dialog.refresh(self._providers)
        except BACKEND_ERRORS as error:
            self._close_run_transcript()
            self._show_error(str(error))

    def _select_pending_focus(self):
        if self._pending_focus is None:
            return ""

        requested, run_id = self._pending_focus
        if requested not in self._conversations:
            self._pending_focus = None
            self._show_error("The requested conversation was deleted.")
            return ""
        if not self._select(requested):
            return ""

        if not run_id:
            self._pending_focus = None
        return run_id

    def _include_linked_run(self, requested_run):
        run_id = requested_run or self._linked_run
        if run_id is None:
            return False
        error_source = ("linked_run", self.conversation_id, run_id)

        index = next((index for index, run in enumerate(self._runs) if run["id"] == run_id), None)
        if index is not None and not requested_run:
            self._clear_error(error_source)
            return True

        try:
            run = self.backend.selected_run(self.conversation_id, run_id)
        except ValueError:
            if requested_run:
                self._pending_focus = None
            if self._linked_run == run_id:
                self._linked_run = None
            if index is not None:
                del self._runs[index]
            self._show_error("The requested run was deleted.")
            return False
        except BACKEND_ERRORS as error:
            self._show_lookup_error(f"The requested run could not be loaded · {error}", source=error_source)
            return False

        if index is None:
            self._runs.append(run)
        else:
            self._runs[index] = run
        self._clear_error(error_source)
        return True

    def _open_provider_setup(self):
        dialog = ProviderSetupDialog(self, self._providers.values(), self.backend.check_provider_setup)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _refresh_setup(self, conversation, provider):
        ready = self._ready_providers()
        message = ""
        if not self._providers:
            message = "Connect Codex, Claude or both to send messages."
        elif not ready:
            message = "No provider is ready."
            for item in self._providers.values():
                if item.get("error"):
                    message += f"\n{item.get('name', item['id'])} · {item['error']}"
        elif conversation.get("archived"):
            message = "This conversation is archived. Restore it from Chat options to continue."
        elif conversation.get("lead") and not provider:
            message = "The saved lead is unavailable. Choose a new lead to continue."
        elif provider.get("error"):
            message = f"{provider.get('name', provider['id'])} · {provider['error']}"
        elif conversation and self._model_bound(conversation) and not self._unsupported_provider_settings(conversation, provider):
            message = self._bound_model_guidance(conversation)

        if conversation and not conversation.get("archived"):
            for destination in self._settings_destinations(conversation):
                issue = self._provider_settings_issue(conversation, destination)
                if issue:
                    message = f"{message}\n{issue}" if message else issue

        notice = ""
        if self._snapshot.get("uncertain_writer"):
            notice = "Workspace writes are paused. Use Workspace settings after verifying the previous writer stopped."
        elif self._snapshot.get("active_writer") and not self._conversation_has_live_runs(conversation):
            notice = "Workspace writes are in use by another turn."
        if notice:
            message = f"{message}\n{notice}" if message else notice
        if self._uncertain_action():
            action_notice = self._interrupted_action_notice()
            message = f"{message}\n{action_notice}" if message else action_notice
        fork_notice = ""
        if self._fork_recovery is not None and self._fork_recovery[0] == self.conversation_id:
            fork_notice = "Looking up the saved provider fork receipt…"
        elif conversation.get("native_fork_blocked"):
            if self._conversation_has_live_runs(conversation):
                fork_notice = UNCONFIRMED_FORK_NOTICE
            elif self._can_recover_fork(conversation):
                fork_notice = "Use Chat options → Recover provider fork… to look up the saved receipt."
            else:
                fork_notice = "The provider did not confirm this fork. Start a new chat to send another message."
        elif self._is_read_only_fork(conversation):
            fork_notice = "Use Send read-only to continue the provider fork. Regular Send uses a separate history."
        if self._recovered_fork is not None and self._recovered_fork == self.conversation_id:
            recovered = "Provider fork recovered. The local transcript may be incomplete."
            fork_notice = f"{recovered}\n{fork_notice}" if fork_notice else recovered
        if fork_notice:
            message = f"{message}\n{fork_notice}" if message else fork_notice
        recovery = self._snapshot.get("recovery_warning")
        if recovery:
            message = f"{message}\n{recovery}" if message else recovery
        self.setup.setText(message)
        self.setup.setVisible(bool(message))
        self.setup_button.setVisible(not ready)

    def _refresh_effort_choices(self, provider):
        efforts = provider.get("reasoning_efforts") if provider else None
        choices = ("", *efforts) if efforts else tuple(EFFORT_LABELS)
        if tuple(self.reasoning_actions) == choices:
            return
        self.reasoning_menu.clear()
        self.reasoning_actions.clear()
        for value in choices:
            action = self.reasoning_menu.addAction(CATALOG_EFFORT_LABELS[value])
            action.setCheckable(True)
            action.setData(value)
            self.reasoning_group.addAction(action)
            self.reasoning_actions[value] = action

    def _refresh_route(self, conversation, provider):
        lead = conversation.get("lead")
        options = [("Choose lead", "")]
        for item in self._providers.values():
            name = provider_name(self._providers, item["id"])
            if item.get("error"):
                name += " (unavailable)"
            options.append((f"Lead · {name}", item["id"]))
        if lead and lead not in self._providers:
            options.append((f"Lead · {lead} (unavailable)", lead))

        with QSignalBlocker(self.lead):
            if options != [(self.lead.itemText(i), self.lead.itemData(i)) for i in range(self.lead.count())]:
                self.lead.clear()
                for name, provider_id in options:
                    self.lead.addItem(name, provider_id)
            index = self.lead.findData(lead or "")
            self.lead.setCurrentIndex(index)

        self.lead.setToolTip(provider_name(self._providers, lead))
        live = self._conversation_has_live_runs(conversation)
        self.lead.setEnabled(
            bool(conversation and not conversation.get("archived") and self._ready_providers()) and not live
        )
        show_model = bool(provider and "model" in provider.get("capabilities", []))
        self.model.setVisible(show_model)
        model_bound = self._model_bound(conversation)
        settings_editable = self._model_settings_editable(conversation)
        can_reset = bool(self._reset_destinations(conversation))
        self.reset_unsupported.setVisible(can_reset)
        self.reset_unsupported.setEnabled(can_reset and not live and not conversation.get("archived"))
        self.model.setEnabled(settings_editable)
        model_tooltip = self._model_settings_tooltip(conversation)
        self.model.setToolTip(model_tooltip)
        reasoning_available = bool(
            provider and not provider.get("error") and "reasoning" in provider.get("capabilities", [])
        )
        self._refresh_effort_choices(provider)
        self.reasoning_menu.menuAction().setVisible(reasoning_available)
        self.reasoning_menu.setEnabled(settings_editable)
        selected_effort = conversation.get("reasoning", {}).get(lead, "")
        for value, action in self.reasoning_actions.items():
            action.setChecked(value == selected_effort)
        effort_label = CATALOG_EFFORT_LABELS.get(selected_effort, EFFORT_LABELS[""])
        self.reasoning_menu.setTitle(f"Reasoning effort · {effort_label}")
        if lead != self._lead_shown or not self._model_dirty or model_bound or live:
            model = conversation.get("models", {}).get(lead) or ""
            if self.model.text() != model:
                self.model.setText(model)
            self._model_dirty = False
        self._lead_shown = lead

    @staticmethod
    def _model_bound(conversation):
        return conversation.get("lead") in conversation.get("bound_models", ())

    @staticmethod
    def _unsupported_provider_settings(conversation, provider):
        if not provider or provider.get("error"):
            return {}
        return unsupported_saved_settings(
            conversation, provider["id"], provider.get("capabilities", ()), provider.get("reasoning_efforts", ()),
        )

    def _settings_destinations(self, conversation):
        return [
            provider for provider in self._ready_providers()
            if provider["id"] == conversation.get("lead")
            or (conversation.get("both") and "read_only" in provider.get("capabilities", ()))
        ]

    def _reset_destinations(self, conversation):
        if conversation.get("native_fork_blocked"):
            return []
        return [
            provider for provider in self._settings_destinations(conversation)
            if provider["id"] not in conversation.get("bound_models", ())
            and self._unsupported_provider_settings(conversation, provider)
        ]

    def _provider_settings_issue(self, conversation, provider):
        unsupported = self._unsupported_provider_settings(conversation, provider)
        if not unsupported:
            return ""

        labels = {"models": "model", "reasoning": "reasoning effort"}
        fields = " and ".join(labels[field] for field in unsupported)
        name = provider_name(self._providers, provider["id"])
        guidance = "Use Chat options → Reset unsupported settings."
        if provider["id"] in conversation.get("bound_models", ()):
            guidance = "Start a new chat to change the bound settings."
        if conversation.get("native_fork_blocked"):
            guidance = self._model_settings_tooltip(conversation)
        return f"{name} no longer supports its saved {fields}. {guidance}"

    def _conversation_has_live_runs(self, conversation, snapshot=None):
        source = self._snapshot if snapshot is None else snapshot
        identity = conversation.get("id")
        return bool(identity) and any(
            run["conversation"] == identity and run["status"] in LIVE_STATUSES for run in source.get("runs", ())
        )

    def _model_settings_editable(self, conversation, snapshot=None):
        return (
            bool(conversation) and not conversation.get("archived") and not self._model_bound(conversation)
            and not conversation.get("native_fork_blocked")
            and not self._conversation_has_live_runs(conversation, snapshot)
        )

    def _model_settings_tooltip(self, conversation):
        if conversation.get("native_fork_blocked"):
            return "Model and reasoning settings stay locked until the provider fork is confirmed."
        if self._model_bound(conversation):
            return self._bound_model_guidance(conversation)
        if self._conversation_has_live_runs(conversation):
            return "Model and reasoning changes become available after this conversation's tasks finish."
        return "Each provider keeps its own model choice for this conversation."

    def _bound_model_guidance(self, conversation):
        lead = provider_name(self._providers, conversation.get("lead"))
        return f"This {lead} thread keeps its model and reasoning effort. Start a new chat to change them."

    def _refresh_catalog(self, conversation, provider):
        advertised = self._catalog_sections(conversation, provider)
        self.catalog_menu.menuAction().setVisible(bool(advertised))
        for section, action in self.catalog_actions.items():
            action.setVisible(section in advertised)
        self.browse_models.setVisible("models" in advertised)
        settings_editable = self._model_settings_editable(conversation)
        self.browse_models.setEnabled(settings_editable)
        self.catalog_actions["models"].setEnabled(settings_editable)
        self.browse_models.setToolTip(self._model_settings_tooltip(conversation) if not settings_editable else "")
        if self._catalog_target is not None:
            identity, lead, section = self._catalog_target
            if (
                identity != conversation.get("id") or lead != conversation.get("lead")
                or section not in advertised or (section == "models" and not settings_editable)
                or (section == "threads" and (
                    self._catalog.sections != frozenset(provider.get("inspect", ()))
                    or self._catalog.goal_preview != ProviderThreadsDialog.supports_goal_preview(provider)
                    or self._catalog.goal_changes != ("goal_changes" in provider.get("capabilities", ()))
                    or self._catalog.paging != ("thread_pages" in provider.get("capabilities", ()))
                    or self._catalog.message_search != ProviderThreadsDialog.supports_message_search(provider)
                    or self._catalog.thread_actions != (
                        callable(getattr(self.backend, "thread_action", None))
                        and ProviderThreadsDialog.supports_thread_actions(provider)
                    )
                    or self._catalog.archive_descendants != (
                        self._catalog.thread_actions and ProviderThreadsDialog.supports_archive_descendants(provider)
                    )
                ))
            ):
                self._close_catalog()
            elif section in ("threads", "skill_settings"):
                self._catalog.set_actions_blocked(self._provider_change_notice())

    def _interrupted_action_notice(self):
        if self._uncertain_action().get("action") == "skill_setting":
            return "Check Skill settings, then verify shutdown in Workspace settings. Changes are paused."
        return INTERRUPTED_ACTION_NOTICE

    def _provider_change_notice(self):
        if self._uncertain_action():
            return self._interrupted_action_notice()
        if self._snapshot.get("provider_change_active"):
            return "Wait for the current provider change and cleanup to finish."
        return ""

    @staticmethod
    def _catalog_sections(conversation, provider):
        if not conversation or not provider or provider.get("error"):
            return set()

        advertised = set(provider.get("inspect", ())).intersection(CATALOG_SECTIONS)
        for section in (
            "account_tokens", "model_provider_capabilities", "config_requirements",
            "permission_profiles", "feature_flags", "hooks", "mcp_status", "mcp_resources", "skill_settings",
        ):
            if section in provider.get("capabilities", ()):
                advertised.add(section)
            else:
                advertised.discard(section)
        if platform == "win32" and "windows_readiness" in provider.get("capabilities", ()):
            advertised.add("windows_readiness")
        else:
            advertised.discard("windows_readiness")
        if "archived_threads" in provider.get("inspect", ()):
            advertised.add("threads")
        if conversation.get("archived") or "model" not in provider.get("capabilities", ()):
            advertised.discard("models")
        return advertised

    def _check_mcp_status(self, identity, lead, section):
        if section == "mcp_resources":
            target = self.backend.mcp_resources_target(lead)
            provider, _ = target
            title = "List MCP resources"
            button = "List resources"
            details = (
                "The provider also requests resource and template metadata, including URIs. "
                "Agents shows only server, resource and template names. It will not read resource contents."
            )
        else:
            target = self.backend.mcp_status_target(lead)
            provider = target
            title = "Check MCP server status"
            button = "Check status"
            details = "Agents shows only server names, tool counts and authentication status."
        workspace = self._snapshot.get("workspace", "")
        description = (
            "The provider may start configured local server processes, contact remote servers "
            "and use existing sign-in information. Only continue if you trust these servers."
        )
        scope = (
            f"Provider: {provider.name} ({lead})\nWorkspace: {workspace}\n\n"
            "Check all MCP servers available to the provider. This can include servers "
            "configured outside the workspace. The provider lists tools and authentication status. "
            f"{details} "
            "It will not invoke tools or start a sign-in flow."
        )
        if not confirm_text(
            self, title, description, scope, button,
            opt_in="Allow the provider to start and contact configured servers for this check.",
        ):
            return None
        if (
            not self.refresh() or self.conversation_id != identity or self._conversation().get("lead") != lead
            or self._snapshot.get("workspace", "") != workspace
        ):
            raise ValueError("The selected workspace or provider changed.")
        return self.backend.inspect(lead, section, reviewed_provider=target)

    def _open_catalog(self, section):
        conversation = self._conversation()
        lead = conversation.get("lead")
        provider = self._providers.get(lead, {})
        if section not in self._catalog_sections(conversation, provider):
            return
        if section == "models" and not self._model_settings_editable(conversation):
            return

        self._close_catalog()
        if section == "threads":
            action = getattr(self.backend, "thread_action", None)

            def change_thread(*args, **kwargs):
                if not self.refresh() or self._catalog is not dialog:
                    raise ValueError("The active provider thread browser changed.")
                if self._provider_change_notice():
                    raise ValueError(self._provider_change_notice())
                return action(*args, **kwargs)

            local_link = getattr(self.backend, "local_thread_link", None)

            def open_link(thread, expected):
                if not self.refresh() or self._catalog is not dialog:
                    return "The active thread browser changed. Reopen provider threads."
                if local_link(lead, thread) != expected:
                    return "The local chat link changed. Search again."
                if not self._open_thread(expected.conversation):
                    return "Could not switch chats. Check your current draft and settings."
                if self._catalog is dialog:
                    self._close_catalog()
                if expected.worker_run:
                    self._open_run_transcript(expected.worker_run)
                return ""

            goal_target = None
            if "goal_changes" in provider.get("capabilities", ()):
                try:
                    goal_target = self.backend.goal_target(lead)
                except BACKEND_ERRORS:
                    goal_target = None

            def change_goal(thread, expected, operation, **options):
                if not self.refresh() or self._catalog is not dialog or self._provider_change_notice():
                    raise ValueError("The active chat changed or a previous change needs verification.")
                return self.backend.change_goal(
                    lead, thread, expected, operation, reviewed_provider=goal_target, confirm_goal=True, **options,
                )

            dialog = ProviderThreadsDialog(
                provider, self.backend.inspect, self, thread_action=change_thread if callable(action) else None,
                local_link=local_link, open_link=open_link, goal_target=goal_target,
                change_goal=change_goal, workspace=str(self.backend.workspace) if goal_target else "",
            )
            dialog.set_actions_blocked(self._provider_change_notice())
            self._show_catalog(dialog, conversation["id"], lead, section)
            return
        try:
            if section == "skill_settings":
                target = self.backend.skill_settings_target(lead)

                def change_setting(identifier, expected, enabled):
                    if not self.refresh() or self._catalog is not dialog or self._provider_change_notice():
                        raise ValueError("The active chat changed or a previous change needs verification.")
                    return self.backend.change_skill_setting(
                        lead, identifier, expected, enabled=enabled, reviewed_provider=target, confirm_profile=True,
                    )

                dialog = SkillSettingsDialog(
                    self, target.name, self._snapshot.get("workspace", ""),
                    lambda: self.backend.inspect(lead, section, reviewed_provider=target),
                    change_setting, self._confirm,
                )
                dialog.set_actions_blocked(self._provider_change_notice())
                self._show_catalog(dialog, conversation["id"], lead, section)
                return
            if section in ("mcp_status", "mcp_resources"):
                future = self._check_mcp_status(conversation["id"], lead, section)
                if future is None:
                    return
            else:
                future = self.backend.inspect(lead, section)
        except BACKEND_ERRORS:
            self._show_error("Could not load provider information. Check the provider setup and sign-in.")
            return

        dialog = ProviderCatalogDialog(
            provider_name(self._providers, lead),
            section,
            future,
            conversation.get("models", {}).get(lead, ""),
            conversation.get("reasoning", {}).get(lead, ""),
            "reasoning" in provider.get("capabilities", ()),
            provider.get("default_effort") or "",
            self,
        )
        dialog.apply_model.connect(lambda model, effort: self._apply_catalog_model(dialog, model, effort))
        self._show_catalog(dialog, conversation["id"], lead, section)

    def _show_catalog(self, dialog, identity, lead, section):
        self._catalog = dialog
        self._catalog_target = (identity, lead, section)
        dialog.finished.connect(lambda _: self._catalog_finished(dialog))
        dialog.show()

    def _apply_catalog_model(self, dialog, model, effort):
        if dialog is not self._catalog:
            return
        if self._model_dirty:
            dialog.show_error("Save or correct the model edit in the chat before applying catalog settings.")
            return

        try:
            snapshot = self.backend.snapshot()
        except BACKEND_ERRORS:
            dialog.show_error("The conversation settings could not be checked.")
            return

        conversation = next(
            (item for item in snapshot.get("conversations", []) if item["id"] == self.conversation_id),
            {},
        )
        lead = conversation.get("lead")
        provider = next((item for item in snapshot.get("providers", []) if item["id"] == lead), {})
        if (
            self._catalog_target != (self.conversation_id, lead, "models")
            or "models" not in self._catalog_sections(conversation, provider)
            or not self._model_settings_editable(conversation, snapshot)
            or (effort is not None and "reasoning" not in provider.get("capabilities", []))
        ):
            self._close_catalog()
            return

        models = conversation.get("models", {}).copy()
        current_model = models.get(lead, "")
        if current_model not in (dialog.current_model, model):
            dialog.show_error("Model changed while browsing. Reopen the picker to review the saved model.")
            return
        reasoning = conversation.get("reasoning", {}).copy()
        if model:
            models[lead] = model
        else:
            models.pop(lead, None)
        if effort is not None:
            current_effort = reasoning.get(lead, "")
            if current_effort != dialog.current_effort and current_effort != effort:
                dialog.show_error("Reasoning changed while browsing. Reopen the model picker to review the current effort.")
                return
            if effort:
                reasoning[lead] = effort
            else:
                reasoning.pop(lead, None)

        try:
            changes = {"models": models}
            if effort is not None:
                changes["reasoning"] = reasoning
            self.backend.edit(self.conversation_id, **changes)
        except BACKEND_ERRORS:
            dialog.show_error("The provider settings could not be saved.")
            return

        self._model_dirty = False
        dialog.accept()
        self.flash.hide()
        self.refresh()

    def _catalog_finished(self, dialog):
        if dialog is self._catalog:
            self._catalog = None
            self._catalog_target = None
        dialog.deleteLater()

    def _close_catalog(self):
        if self._catalog is not None:
            self._catalog.reject()

    def _refresh_actions(self, conversation, summary):
        pending_count = sum(run["status"] in REQUEST_STATUSES for run in self._runs)
        live = any(run["status"] in LIVE_STATUSES for run in self._runs)
        self.show_activity.setText(f"Activity ({pending_count})" if pending_count else "Activity")
        self.show_activity.setEnabled(bool(conversation))
        if not conversation:
            self.show_activity.setChecked(False)
        self.stop.setVisible(any(self._can_cancel(run) for run in self._runs))
        if self.width() < 600 and self.show_threads.isChecked():
            self.composer_actions.setVisible(not self.stop.isHidden())
        self.thread_options.setEnabled(bool(conversation))
        self.find_transcript.setEnabled(bool(conversation))
        self.find_chat.setEnabled(bool(conversation))
        self.jump_latest.setEnabled(bool(conversation))
        self.review_updates.setEnabled(bool(self._activity_previews))
        if not conversation:
            self.transcript_search.hide()
        self._refresh_fork_action()
        default = provider_name(self._providers, self._snapshot.get("default_lead"))
        self.default_action.setText(f"Set default lead… · {default}")
        self.default_action.setEnabled(bool(self._ready_providers()))
        self.confirm_writer.setEnabled(bool(self._snapshot.get("uncertain_writer")))
        self.confirm_action.setEnabled(
            bool(self._uncertain_action().get("id")) and callable(getattr(self.backend, "confirm_action_stopped", None))
        )
        self.rename.setEnabled(bool(conversation))
        self.archive.setText("Restore" if conversation.get("archived") else "Archive")
        self.archive.setEnabled(bool(conversation and not live))
        self.delete.setEnabled(bool(conversation and not live))
        self.dual.setText("Disable multiple providers" if conversation.get("both") else "Enable multiple providers…")
        editable = bool(conversation and not conversation.get("archived"))
        self.dual.setEnabled(
            editable and not live and (conversation.get("both") or len(self._ready_providers()) >= 2)
        )
        self.retry.setEnabled(
            editable and not live and self._transcript_available
            and bool(self._last_prompt) and not conversation.get("native_fork_blocked")
        )
        self.copy_prompt.setEnabled(self.retry.isEnabled())
        summary_blocked = summary.blocked_reason if summary else ""
        self.summarize.setText(
            "Summarize worker results… (workspace writes blocked)" if summary_blocked else "Summarize worker results…"
        )
        self.summarize.setToolTip(summary_blocked)
        provider = self._providers.get(conversation.get("lead"), {})
        self.fork_native_thread.setVisible(self._provider_supports_native_fork(provider))
        self.fork_native_thread.setEnabled(self._native_fork_target() is not None)
        can_recover = self._can_recover_fork(conversation)
        self.recover_native_fork.setVisible(can_recover)
        self.recover_native_fork.setEnabled(can_recover and self._fork_recovery is None)
        supports_review = self._provider_supports_review(provider)
        self.start_review.setVisible(supports_review)
        self.start_review.setEnabled(self._code_review_context() is not None)
        self.compact_context.setVisible(self._provider_supports_compaction(provider))
        self.compact_context.setEnabled(self._compaction_target() is not None)
        self.summarize.setEnabled(
            editable and not live and summary is not None and not summary_blocked and not self._uncertain_action()
            and not conversation.get("native_fork_blocked")
            and not self._unsupported_provider_settings(conversation, provider)
        )
        capture_target = None
        if editable and not provider.get("error") and "terminal_output" in provider.get("capabilities", ()):
            capture_target = (self.conversation_id, conversation["lead"], conversation.get("routing_revision", 0))
        if capture_target != self._capture_target:
            self.capture_output.setChecked(False)
            self._capture_target = capture_target
        self.capture_action.setVisible(capture_target is not None and not live)
        self.view_terminal.setVisible(capture_target is not None or bool(conversation.get("has_command_output")))
        if self._command_output is not None:
            self._command_output.set_capture_available(self.capture_action.isVisible())
        self.capture_output.setVisible(self.capture_action.isVisible() and self.capture_output.isChecked())
        if conversation:
            self.composer.setEnabled(editable)
        self.context.setEnabled(editable)
        file_target = self._workspace_file_target()
        self.find_workspace_file.setVisible(file_target is not None)
        self.find_workspace_file.setEnabled(file_target is not None)
        if self._file_search_target is not None and self._file_search_target != file_target:
            self._close_file_search()
        # During a turn, reserve space for approval and question controls.
        self.route_controls.setVisible(bool(conversation) and not live)
        self.broadcast.setVisible(editable and not live and bool(conversation.get("both")))
        self._update_send()

    def _conversation(self):
        return self._conversations.get(self.conversation_id, {})

    def _ready_providers(self):
        return [item for item in self._providers.values() if not item.get("error")]

    def _latest_thread(self):
        open_threads = (item for item in self._conversations.values() if not item.get("archived"))
        latest = max(open_threads, key=lambda item: item.get("updated", 0), default=None)
        return latest["id"] if latest else None

    def _select(self, identity):
        if self.conversation_id == identity:
            return True
        if not self._save_draft() or not self._save_model():
            return False

        self._close_run_transcript()
        self._close_command_output()
        self._close_catalog()
        self._close_file_search()
        self._close_skill_picker()
        self.composer.cancel_attachment()
        source = self._flash_source
        if isinstance(source, tuple) and source[:2] == ("linked_run", self.conversation_id):
            self._clear_error(source)
        self._clear_error(("fork_recovery", self.conversation_id))
        self._recovered_fork = None
        self.conversation_id = identity
        self._linked_run = None
        self._model_dirty = False
        return True

    def _open_thread(self, identity):
        selected = self.refresh(selected_chat=identity)
        if not selected:
            self.sidebar.set_threads(self._conversations.values(), self._providers, self.conversation_id)
        elif self._wide_sidebar_visible is not None:
            self.show_threads.setChecked(False)
        return selected

    def _create_thread(self):
        self._create_draft("")

    def _open_terminal(self, *, run_dialog=None):
        conversation = self._conversation()
        if not conversation:
            return
        run_id = None
        if run_dialog is not None:
            if run_dialog is not self._run_transcript or run_dialog.conversation != self.conversation_id:
                return
            run_id = run_dialog.run_id

        self._close_command_output()
        dialog = TerminalDialog(self, self.backend, conversation, self._providers, run_id=run_id)
        self._command_output = dialog
        dialog.finished.connect(self._command_output_finished)
        dialog.set_capture_available(self.capture_action.isVisible())
        dialog.open_output()

    def _command_output_finished(self):
        dialog = self.sender()
        if self._command_output is dialog:
            self._command_output = None
        dialog.deleteLater()

    def _close_command_output(self):
        if self._command_output is not None:
            self._command_output.reject()

    def _current_previews(self, run_dialog):
        if run_dialog is None:
            return self._activity_previews
        if self._run_transcript is not run_dialog or run_dialog.conversation != self.conversation_id:
            return []
        return run_dialog.previews

    def _open_linked_preview(self, message_index, run_dialog=None):
        for index, preview in enumerate(self._current_previews(run_dialog)):
            if preview.message_index == message_index:
                self._open_activity_previews(selected=index, run_dialog=run_dialog)
                return

    def _open_activity_previews(self, *, selected=0, run_dialog=None):
        previews = self._current_previews(run_dialog)
        if not previews:
            return
        target = self._quote_target()
        draft = self.composer.draft_text()

        def check_target(preview):
            if not self.refresh() or target != self._quote_target() or preview not in self._current_previews(run_dialog):
                raise ValueError("The conversation or update changed. Reopen the preview.")
            if self.composer.draft_text() != draft:
                raise ValueError("The draft changed. Reopen the preview.")

        def add_quote(preview, quoted):
            check_target(preview)
            self.composer.append_context(preview.title, quoted + "\n\n")

        def add_revision(preview, proposal):
            check_target(preview)
            latest = next((item for item in self._activity_previews if item.kind == "plan"), None)
            if latest != preview:
                raise ValueError("A newer plan arrived. Reopen the preview to revise it.")
            self.composer.append_context(f"Proposed revision to {preview.title}", proposal + "\n\n")

        # Codex workers can supply diffs even when another provider leads.
        file_target = self._workspace_file_target(provider_id="codex")

        def check_file(preview):
            check_target(preview)
            if file_target != self._workspace_file_target(provider_id="codex"):
                raise ValueError("The workspace file provider changed. Reopen the preview.")

        def read_file(path, index, version):
            reader = partial(self.backend.workspace_file_page, index=index, version=version)
            return begin_file_read(reader, path)

        def edit_file(preview, number, reverse, hunk):
            check_target(preview)
            args = (target[1], preview.writable_run, preview.body)
            section = selected_section(preview.body, number)
            candidate = workspace_candidate(Path(target[0]), section)
            workspace_path = None
            if candidate and hunk is None:
                choice = dialog.choose_file_path(section.path, candidate)
                if choice is None:
                    return None
                check_target(preview)
                if choice == candidate:
                    workspace_path = candidate

            def prepare(_):
                return self.backend.review_diff(*args, number, reverse, hunk=hunk, workspace_path=workspace_path)

            def save():
                check_target(preview)
                return partial(self.backend.save_diff, *args)

            return prepare, save

        dialog = ActivityPreviewDialog(
            previews,
            self,
            add_quote=add_quote if target else None,
            # Revisions require the most recent plan across the entire conversation.
            add_revision=add_revision if target and run_dialog is None else None,
            read_file=read_file if target and file_target else None,
            check_file=check_file,
            edit_file=edit_file if target else None,
        )
        dialog.selector.setCurrentIndex(selected)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.composer.setFocus()

    def _quote_target(self):
        conversation = self._conversation()
        if not conversation or conversation.get("archived") or not self._transcript_available:
            return None
        return self._snapshot.get("workspace"), self.conversation_id, conversation.get("lead"), conversation.get("both")

    def _provider_supports_review(self, provider):
        return (
            not provider.get("error") and {"review", "read_only"}.issubset(provider.get("capabilities", ()))
            and callable(getattr(self.backend, "review", None))
            and callable(getattr(self.backend, "review_history", None))
        )

    def _code_review_context(self):
        conversation = self._conversation()
        lead = conversation.get("lead")
        provider = self._providers.get(lead, {})
        workspace = self._snapshot.get("workspace", "")
        if (
            not workspace or not conversation or conversation.get("archived") or self._conversation_has_live_runs(conversation)
            or self._uncertain_action() or conversation.get("native_fork_blocked")
            or not self._provider_supports_review(provider) or self._unsupported_provider_settings(conversation, provider)
        ):
            return None
        model = conversation.get("models", {}).get(lead, "")
        reasoning = conversation.get("reasoning", {}).get(lead, "")
        return self.conversation_id, lead, workspace, model, reasoning

    def _check_review_context(self, context):
        if not self.refresh():
            return False
        if context != self._code_review_context() or self._model_dirty:
            self._show_error("The chat or lead settings changed. Choose the code review scope again.")
            return False
        return True

    def _start_code_review(self):
        context = self._code_review_context()
        if context is None or not self.refresh() or context != self._code_review_context():
            return
        if not self._save_model() or self._model_dirty:
            return
        context = self._code_review_context()
        if context is None:
            return
        conversation, lead, workspace, model, reasoning = context
        try:
            history = self.backend.review_history(conversation, lead)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        capabilities = self._providers[lead].get("capabilities", ())
        allow_detached = bool(history.thread) and DETACHED_REVIEW_CAPABILITIES.issubset(capabilities)
        dialog = CodeReviewDialog(self, allow_detached=allow_detached)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.target is None:
                return
            target = dialog.target
            detached = dialog.detached.isChecked()
        finally:
            dialog.deleteLater()

        if not self._check_review_context(context):
            return
        route = "New read-only thread"
        if detached:
            route = f"New chat · Copy read-only thread · {history.thread}"
        elif history.thread:
            route = f"Resume read-only thread · {history.thread}"
        name = provider_name(self._providers, lead)
        scope = (
            f"Workspace · {workspace}\n"
            f"Model · {model or 'Provider default'}\n"
            f"Reasoning · {reasoning or 'Provider default'}\n\n"
            f"{route}\n\n"
            f"{review_scope_text(target)}"
        )
        description = (
            f"{name} will use its saved settings to review this scope in read-only mode. "
            "This starts a billable provider call."
        )
        action = "Start read-only review"
        if detached:
            action = "Review in new chat"
            description += (
                " The provider will copy this thread’s history and may keep the copy even if the review fails."
                " Use Send read-only to continue the review in the new chat."
            )
        if not confirm_text(self, "Confirm code review", description, scope, action):
            return
        if not self._check_review_context(context):
            return
        if not detached:
            self._perform(
                self.backend.review, conversation, lead, target,
                expected_settings=(model, reasoning), expected_history=history,
            )
            return

        if not self._save_draft():
            return
        try:
            child = self.backend.review(
                conversation, lead, target, expected_settings=(model, reasoning),
                expected_history=history, detached=True,
            )
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        self.flash.hide()
        if self._open_thread(child):
            self.composer.setFocus()
        else:
            self._show_error("The review chat was created. Select it from Chats when local history is available.")

    def _focus_transcript_search(self):
        if self.conversation_id:
            self._return_to_chat()
            self.transcript_search.open_search()

    def _refresh_fork_action(self):
        self.fork.setEnabled(bool(self._messages and self.transcript.textCursor().hasSelection()))

    def _provider_supports_compaction(self, provider):
        return (
            "compact" in provider.get("capabilities", ())
            and callable(getattr(self.backend, "compaction_target", None))
            and callable(getattr(self.backend, "compact", None))
        )

    def _compaction_target(self):
        conversation = self._conversation()
        lead = conversation.get("lead")
        provider = self._providers.get(lead, {})
        if (
            not self._provider_supports_compaction(provider) or provider.get("error")
            or conversation.get("archived") or conversation.get("both")
            or self._conversation_has_live_runs(conversation) or self._uncertain_action()
            or conversation.get("native_fork_blocked") or self._model_dirty
            or self._pending_focus and self._pending_focus[0] != self.conversation_id
        ):
            return None
        try:
            target = self.backend.compaction_target(self.conversation_id)
        except BACKEND_ERRORS as error:
            self._show_lookup_error(str(error), source="compaction")
            return None
        self._clear_error("compaction")
        if not target or target.route.conversation != self.conversation_id or target.route.provider != lead:
            return None
        if not target.route.read_only and (self._snapshot.get("active_writer") or self._snapshot.get("uncertain_writer")):
            return None
        return target

    def _compact_context(self):
        target = self._compaction_target()
        if target is None or not self.refresh() or target != self._compaction_target():
            return
        route = target.route
        access = "Read-only" if route.read_only else "Workspace write"
        scope = (
            f"Chat · {target.title}\nWorkspace · {route.workspace}\n"
            f"Thread · {route.thread}\nAccess · {access}\n"
            f"Model · {route.model or 'Provider default'}\n"
            f"Reasoning · {route.reasoning or 'Provider default'}"
        )
        description = (
            f"{target.provider.name} may make a billable request to shorten the context for future replies. "
            "Details may be lost or earlier input retained. Your local transcript and draft stay in place. "
            "A provider error may prevent this thread from resuming."
        )
        if not confirm_text(self, "Compact context?", description, scope, "Compact context"):
            return
        if not self.refresh() or target != self._compaction_target():
            self._show_error("The chat or provider changed. Review compaction again.")
            return
        self._perform(self.backend.compact, target, confirm_provider=True)

    def _provider_supports_native_fork(self, provider):
        return (
            "thread_fork" in provider.get("capabilities", ())
            and callable(getattr(self.backend, "native_fork_target", None))
            and callable(getattr(self.backend, "fork_thread", None))
        )

    def _native_fork_target(self):
        conversation = self._conversation()
        provider = self._providers.get(conversation.get("lead"), {})
        switching_chat = self._pending_focus and self._pending_focus[0] != self.conversation_id
        if (
            not self._provider_supports_native_fork(provider) or provider.get("error")
            or conversation.get("archived") or conversation.get("both")
            or self._conversation_has_live_runs(conversation) or self._uncertain_action()
            or conversation.get("native_fork_blocked")
            or self._model_dirty or switching_chat
        ):
            return None

        try:
            target = self.backend.native_fork_target(self.conversation_id)
        except BACKEND_ERRORS as error:
            self._show_lookup_error(str(error), source="native_fork")
            return None
        self._clear_error("native_fork")
        if target is not None and not target.read_only and (
            self._snapshot.get("active_writer") or self._snapshot.get("uncertain_writer")
        ):
            return None
        return target

    def _check_native_fork_target(self, target):
        if not self.refresh():
            return False
        if target != self._native_fork_target():
            self._show_error("The source chat, provider settings, or native thread changed. Open the fork dialog again.")
            return False
        return True

    def _fork_provider_thread(self):
        target = self._native_fork_target()
        if target is None or not self._check_native_fork_target(target):
            return

        name = provider_name(self._providers, target.provider)
        lookup = None
        if "fork_points" in self._providers[target.provider].get("capabilities", ()):
            def lookup(cursor):
                return self.backend.inspect(target.provider, "fork_points", thread=target.thread, cursor=cursor)

        dialog = NativeForkDialog(self, name, lookup)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted or dialog.prompt is None:
                return
            prompt = dialog.prompt
            point = dialog.point
            point_label = dialog.point_label
        finally:
            dialog.deleteLater()
        if not self._check_native_fork_target(target):
            return

        if target.read_only:
            mode = "Read-only"
            guidance = "Continue using Send read-only in the new chat. A regular Send starts a separate history."
        else:
            mode = "Workspace writes allowed"
            guidance = "Continue using regular Send in the new chat. Read-only messages use a separate history."
        endpoint = "Latest history"
        if point is not None:
            endpoint = f"Through {point_label} (inclusive)"
        content = (
            f"Provider · {name}\n"
            f"Workspace · {target.workspace}\n"
            f"Source provider thread · {target.thread}\n"
            f"Fork point · {endpoint}\n"
            f"Model · {target.model or 'Provider default'}\n"
            f"Reasoning · {target.reasoning or 'Provider default'}\n"
            f"Mode · {mode}\n\n"
            f"First follow-up prompt\n{prompt}"
        )
        description = (
            "The provider will copy the source thread’s history to a separate thread and receive this "
            "follow-up in a new chat. The provider may keep a separate copy even if setup fails "
            "before the prompt is sent. Check provider history before retrying. "
            f"This can use billable provider resources. {guidance}"
        )
        if not confirm_text(self, "Confirm provider thread fork", description, content, "Fork and send"):
            return
        if not self._check_native_fork_target(target) or not self._save_draft():
            return

        try:
            if point is None:
                child = self.backend.fork_thread(target, prompt)
            else:
                child = self.backend.fork_thread(target, prompt, point=point)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        self.flash.hide()
        if self._open_thread(child):
            self.composer.setFocus()
        else:
            self._show_error("The fork chat was created. Select it from Chats when local history is available.")

    def _can_recover_fork(self, conversation):
        return (
            bool(conversation.get("native_fork_blocked") and conversation.get("native_fork_recoverable"))
            and not self._conversation_has_live_runs(conversation)
            and callable(getattr(self.backend, "recover_fork", None))
        )

    def _recover_provider_fork(self):
        identity = self.conversation_id
        if self._fork_recovery is not None or not self._can_recover_fork(self._conversation()):
            return
        if not self.refresh() or identity != self.conversation_id or not self._can_recover_fork(self._conversation()):
            return

        conversation = self._conversation()
        fork_provider = conversation.get("native_fork_provider")
        provider = provider_name(self._providers, fork_provider)
        title = conversation.get("title") or "New conversation"
        description = (
            f"Look up the saved {provider} fork receipt locally and link it to “{title}”. "
            "This checks the local link only. It cannot tell whether another app archived the thread. "
            "Recovery sends no prompt and replays no commands. The local transcript may be incomplete.\n\n"
            "If workspace writes are paused, confirm the previous writer stopped separately in Workspace settings."
        )
        if not self._confirm("Recover provider fork", description, "Look up receipt"):
            return
        if not self.refresh():
            return
        switching_chat = self._pending_focus and self._pending_focus[0] != identity
        if (
            identity != self.conversation_id or switching_chat or self._fork_recovery is not None
            or not self._can_recover_fork(self._conversation())
            or fork_provider != self._conversation().get("native_fork_provider")
        ):
            self._show_error("The selected fork changed. Review the recovery again.")
            return

        source = ("fork_recovery", identity)
        try:
            lookup = self.backend.recover_fork(identity)
        except BACKEND_ERRORS as error:
            self._show_error(str(error), source=source)
            return
        self._clear_error(source)
        self._fork_recovery = (identity, lookup)
        self.refresh()

    def _finish_fork_recovery(self):
        identity, lookup = self._fork_recovery
        self._fork_recovery = None
        if identity != self.conversation_id or identity not in self._conversations:
            return
        source = ("fork_recovery", identity)
        try:
            recovered = lookup.result()
        except CancelledError:
            self._show_error("Provider fork recovery was cancelled.", source=source)
        except BACKEND_ERRORS as error:
            self._show_error(str(error), source=source)
        else:
            if recovered:
                self._recovered_fork = identity
            else:
                self._show_error("The provider fork could not be recovered.", source=source)

    def _focus_search(self):
        self.show_threads.setChecked(True)
        self.sidebar.search.setFocus()
        self.sidebar.search.selectAll()

    def _open_search_match(self):
        identity = self.sidebar.search_match()
        if identity and self._open_thread(identity) and self.conversation_id == identity:
            self.composer.setFocus()

    def _leave_search(self):
        self.sidebar.search.clear()
        self._return_to_chat()
        self.composer.setFocus()

    def _open_chat_search(self):
        conversation = self.conversation_id
        if not conversation:
            return

        def open_hit(hit):
            if self.conversation_id != conversation or hit.conversation != conversation:
                return "The selected chat changed. Reopen search in the current chat."
            return self._open_message_match(hit)

        dialog = WorkspaceSearch(self, self.backend.search_messages, open_hit, conversation=conversation)
        try:
            if self.transcript_search.isVisible():
                dialog.query.setText(self.transcript_search.query.text())
                dialog.query.selectAll()
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _open_workspace_search(self):
        dialog = WorkspaceSearch(self, self.backend.search_messages, self._open_message_match)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _workspace_file_target(self, *, provider_id=None):
        conversation = self._conversation()
        if not conversation or conversation.get("archived"):
            return None
        if provider_id is None:
            provider_id = conversation.get("lead")
        provider = self._providers.get(provider_id, {})
        if provider.get("error") or "workspace_files" not in provider.get("capabilities", ()):
            return None
        return conversation["id"], provider_id

    def _open_file_search(self):
        target = self._workspace_file_target()
        if target is None:
            return
        if self._file_search is not None:
            self._file_search.raise_()
            self._file_search.activateWindow()
            return
        draft = self.composer.draft_text()

        def check_target():
            if not self.refresh() or self._file_search is not dialog or self._workspace_file_target() != target:
                raise ValueError("Could not verify the selected chat and lead. Reopen file search.")

        def lookup(query):
            check_target()
            return self.backend.inspect(target[1], "workspace_files", search=query)

        def read_text(path):
            check_target()
            return self.backend.workspace_file_text(path)

        def add_context(path, text):
            check_target()
            if self.composer.draft_text() != draft:
                raise ValueError("The draft changed while file search was open. Reopen file search to add context.")
            self.composer.append_context(path, text)

        def review_reference(path):
            check_target()
            if self.composer.draft_text() != draft or not self._save_draft() or not self._save_model():
                raise ValueError("Check the draft and settings, then reopen file search.")
            if not self._check_new_turn_allowed() or self._model_dirty:
                raise ValueError("Resolve the pending action or settings before sending.")
            read_only = bool(
                self._snapshot.get("active_writer") or self._snapshot.get("uncertain_writer")
                or self._is_read_only_fork(self._conversation())
            )
            reviewed = self.backend.file_reference_target(target[0], path, read_only=read_only)
            if reviewed.draft != draft or reviewed.provider.id != target[1]:
                raise ValueError("The draft or lead changed. Reopen file search.")
            if not self._confirm_file_reference(dialog, reviewed):
                return False
            check_target()
            if (
                self._model_dirty or self.composer.draft_text() != draft or not self._check_new_turn_allowed()
                or not dialog.has_selected_path(path)
            ):
                raise ValueError("The message or selection changed. Review the file reference again.")
            self.backend.send(target[0], reviewed.prompt, read_only=read_only, expected_file=reviewed)
            self._clear_dispatched_draft()
            self.flash.hide()
            self.refresh()
            return True

        capabilities = self._providers[target[1]].get("capabilities", ())
        offer_reference = draft.strip() and "file_reference" in capabilities
        dialog = WorkspaceFileSearchDialog(
            self, lookup, read_text, add_context, review_reference if offer_reference else None,
            multiple=bool(offer_reference and "file_references" in capabilities),
        )
        self._file_search = dialog
        self._file_search_target = target
        dialog.finished.connect(lambda _: self._file_search_finished(dialog))
        dialog.show()

    @staticmethod
    def _confirm_file_reference(dialog, target):
        mode = "read-only" if target.read_only else "workspace write"
        history = f"Resume thread {target.history.thread}" if target.history.thread else "New thread"
        description = (
            f"{target.provider.name} · {mode} · {history}\n"
            f"Model · {target.model or 'Provider default'} · Reasoning · {target.reasoning or 'Provider default'}\n"
            "This billable send includes the visible paths, without attaching file contents. "
            "The provider may read the referenced files using its tools. Command output collection stays off for this send."
        )
        return confirm_text(dialog, "Review file reference and message", description, target.prompt, "Send with @path")

    def _file_search_finished(self, dialog):
        if dialog is self._file_search:
            self._file_search = None
            self._file_search_target = None
        dialog.deleteLater()

    def _close_file_search(self):
        if self._file_search is not None:
            self._file_search.reject()

    def _open_message_match(self, hit):
        if not self._open_thread(hit.conversation):
            if self.flash.text() == "The requested conversation was deleted.":
                return "This conversation was deleted."
            return "The chat could not be opened. Your current draft and settings are still available."

        dialog = EarlierMessages(
            self, self.backend.messages, hit.conversation, hit.sequence + 1, self._providers,
            match=hit, link_headings=True,
        )
        try:
            if dialog.open_error:
                return dialog.open_error
            dialog.exec()
            if dialog.selected_run and self.conversation_id == dialog.conversation:
                self._open_run_transcript(dialog.selected_run)
        finally:
            dialog.deleteLater()
        return ""

    def _load_draft(self, draft):
        if draft == self.composer.draft_text():
            return

        with QSignalBlocker(self.composer):
            self.composer.setPlainText(draft)

    def _draft_changed(self):
        if self.conversation_id:
            self._draft_pending = True
            self._draft_timer.start()
        self._update_send()

    def _save_draft(self):
        if not self._draft_pending or not self.conversation_id:
            return True

        self._draft_timer.stop()
        draft = self.composer.draft_text()
        try:
            self.backend.edit(self.conversation_id, draft=draft)
        except BACKEND_ERRORS as error:
            self._show_error(f"Draft could not be saved · {error}")
            return False

        conversation = self._conversation()
        if conversation:
            conversation["draft"] = draft
        self._draft_pending = False
        if self.flash.text().startswith("Draft could not be saved"):
            self.flash.hide()
        return True

    def _mark_model_dirty(self, _):
        self._model_dirty = True

    def _save_model(self):
        conversation = self._conversation()
        lead = conversation.get("lead")
        provider = self._providers.get(lead, {})
        if not self._model_dirty or "model" not in provider.get("capabilities", []):
            return True
        if not self._model_settings_editable(conversation):
            return True

        choices = conversation.get("models", {}).copy()
        model = self.model.text().strip()
        if model:
            choices[lead] = model
        else:
            choices.pop(lead, None)

        try:
            self.backend.edit(self.conversation_id, models=choices)
        except BACKEND_ERRORS as error:
            self._show_error(f"Model could not be saved · {error}")
            return False

        conversation["models"] = choices
        self._model_dirty = False
        if self.flash.text().startswith("Model could not be saved"):
            self.flash.hide()
        return True

    def _update_send(self):
        conversation = self._conversation()
        lead = self._providers.get(conversation.get("lead"), {})
        live = any(run["status"] in LIVE_STATUSES for run in self._runs)
        ready = (
            self.composer.isEnabled()
            and bool(self.composer.draft_text().strip())
            and bool(lead)
            and not lead.get("error")
            and not live
            and not self._uncertain_action()
            and not conversation.get("native_fork_blocked")
            and not self._unsupported_provider_settings(conversation, lead)
        )
        writes_paused = bool(self._snapshot.get("uncertain_writer") or self._snapshot.get("active_writer"))
        read_only_fork = self._is_read_only_fork(conversation)
        self.send.setText("Send (separate history)…" if read_only_fork else "Send")
        self.send.setToolTip(
            "Review a message for the lead’s writable history (Ctrl+Enter)" if read_only_fork
            else "Send to the lead agent (Ctrl+Enter)"
        )
        self.send.setEnabled(ready and not writes_paused)
        supports_read_only = (
            self.composer.isEnabled() and not lead.get("error")
            and not conversation.get("native_fork_blocked") and "read_only" in lead.get("capabilities", ())
        )
        self.read_only_action.setVisible(supports_read_only)
        self.read_only_action.setEnabled(ready and supports_read_only)
        read_only_available = supports_read_only and (writes_paused or read_only_fork)
        self.send_read_only.setVisible(read_only_available and not live)
        self.send_read_only.setEnabled(ready and read_only_available)
        capabilities = lead.get("capabilities", ())
        supports_image = "image" in capabilities
        supports_images = supports_image and "images" in capabilities
        lead_send_available = ready and (read_only_available or not (writes_paused or read_only_fork))
        self.send_image.setText("Send images…" if supports_images else "Send image…")
        self.send_image.setVisible(supports_image)
        self.send_image.setEnabled(lead_send_available and supports_image)
        self.clipboard_image.setVisible(supports_image)
        self.clipboard_image.setEnabled(lead_send_available and supports_image)
        supports_skill = "skill_input" in capabilities
        self.send_skill.setVisible(supports_skill)
        self.send_skill.setEnabled(lead_send_available and supports_skill)
        target = self._skill_target
        if target is not None and (self._model_dirty or self._skill_send_target(read_only=target.read_only) != target):
            self._close_skill_picker()
        both = self._broadcast_providers()
        issues = self._broadcast_issues(both)
        self.broadcast.setEnabled(ready and bool(both) and not issues)
        help_text = "Review a message for both providers" if both else "Requires two ready providers with read-only support"
        self.broadcast.setToolTip(issues or help_text)

    def _outbound(self):
        model = "" if self.model.isHidden() else self.model.text().strip()
        prompt = self.composer.draft_text()
        return self.conversation_id, self._conversation().get("lead"), prompt, model

    def _send(self):
        if not self.send.isEnabled():
            return
        outbound = self._outbound()
        # Bind the displayed recipient before a fork confirmation can refresh the view.
        lead_route = (outbound[1], self._conversation().get("routing_revision", 0))
        if self._is_read_only_fork(self._conversation()):
            description = (
                "Regular Send uses a separate provider history with workspace write access. "
                "Use Send read-only to continue the fork."
            )
            if not confirm_text(self, "Send to separate history", description, outbound[2], "Send to separate history"):
                return
            if not self.refresh() or not self._check_new_turn_allowed():
                return
            if (
                outbound != self._outbound() or not self.send.isEnabled()
                or not self._is_read_only_fork(self._conversation())
            ):
                self._show_error("The draft or provider selection changed. Review the message again.")
                return
        self._submit(outbound, False, expected_lead_route=lead_route)

    @staticmethod
    def _is_read_only_fork(conversation):
        return (
            conversation.get("native_fork_mode") == "read_only"
            and conversation.get("native_fork_provider") == conversation.get("lead")
        )

    def _send_read_only(self):
        if not self.read_only_action.isEnabled() or not self._save_draft() or not self._save_model():
            return

        outbound = self._outbound()
        capture = self.capture_output.isChecked()
        try:
            target = self.backend.read_only_target(outbound[0])
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        if target.provider.id != outbound[1]:
            self._show_error("The lead changed. Review the message again.")
            return
        route = "New read-only thread"
        if target.history.thread:
            route = f"Resume read-only thread · {target.history.thread}"
        tools = {
            "workspace_read": "The provider can inspect workspace files.",
            "disabled": "Provider tools are disabled.",
        }.get(target.provider.read_only_tools, "Tool access depends on the provider.")
        description = (
            f"Send only to {target.provider.name} ({target.provider.id}). This starts a provider call.\n"
            f"{route}\nModel · {target.model or 'Provider default'}\n"
            f"Reasoning · {target.reasoning or 'Provider default'}\n"
            f"Command output · {'Collect for this send' if capture else 'Off'}\n"
            f"{tools} Regular Send uses a separate writable history."
        )
        if not confirm_text(self, "Send to lead in read-only mode", description, outbound[2], "Send read-only"):
            return
        if not self.refresh() or not self._check_new_turn_allowed():
            return

        lead = self._providers.get(outbound[1], {})
        if (
            outbound != self._outbound()
            or capture != self.capture_output.isChecked()
            or not self.read_only_action.isEnabled()
            or lead.get("error")
            or "read_only" not in lead.get("capabilities", ())
            or any(run["status"] in LIVE_STATUSES for run in self._runs)
        ):
            self._show_error("The draft or provider selection changed. Review the message again.")
            return

        self._submit(outbound, False, read_only=True, expected_read_only=target)

    def _image_target(self, snapshot, read_only=None, *, require_multiple=False):
        conversation = next(
            (chat for chat in snapshot.get("conversations", ()) if chat["id"] == self.conversation_id),
            {},
        )
        lead_id = conversation.get("lead")
        provider = next((item for item in snapshot.get("providers", ()) if item["id"] == lead_id), {})
        capabilities = provider.get("capabilities", ())
        draft = self.composer.draft_text()
        writes_paused = bool(snapshot.get("active_writer") or snapshot.get("uncertain_writer"))
        if read_only is None:
            read_only = writes_paused or self._is_read_only_fork(conversation)
        if (
            not conversation
            or snapshot.get("uncertain_action")
            or conversation.get("archived")
            or conversation.get("native_fork_blocked")
            or draft != conversation.get("draft", "")
            or not draft.strip()
            or not provider
            or provider.get("error")
            or self._unsupported_provider_settings(conversation, provider)
            or "image" not in capabilities
            or (require_multiple and "images" not in capabilities)
            or (read_only and "read_only" not in capabilities)
            or (writes_paused and not read_only)
            or self._conversation_has_live_runs(conversation, snapshot)
        ):
            return None, provider
        return ImageSendTarget(
            conversation["id"], lead_id, draft, conversation.get("models", {}).get(lead_id, ""),
            conversation.get("reasoning", {}).get(lead_id, ""), read_only,
            self.backend.review_history(conversation["id"], lead_id, read_only=read_only),
            self.capture_output.isChecked(),
        ), provider

    def _send_image(self):
        if self.send_image.isEnabled():
            provider = self._providers.get(self._conversation().get("lead"), {})
            self._send_image_selection(multiple="images" in provider.get("capabilities", ()))

    def _review_clipboard_image(self):
        if self.clipboard_image.isEnabled():
            self._send_image_selection(multiple=False, clipboard=True)

    def _send_image_selection(self, *, multiple, clipboard=False):
        if not self._save_model() or self._model_dirty or not self._save_draft():
            return
        try:
            target, provider = self._image_target(self.backend.snapshot(), require_multiple=multiple)
            if target is None:
                raise ValueError("The current lead cannot send the requested images in this chat.")

            file_filter = "PNG and JPEG images (*.png *.jpg *.jpeg)"
            if clipboard:
                attachments = (load_clipboard_image(),)
            elif multiple:
                paths, _ = QFileDialog.getOpenFileNames(self, "Choose one to four images", "", file_filter)
                if not paths:
                    return
                attachments = load_images(paths)
            else:
                path, _ = QFileDialog.getOpenFileName(self, "Choose one image", "", file_filter)
                if not path:
                    return
                attachments = (load_image(path),)

            name = provider.get("name") or target.lead
            if len(attachments) == 1:
                approved = confirm_image(self, attachments[0], target, name)
            else:
                approved = confirm_images(self, attachments, target, name)
            if not approved:
                return

            current, _ = self._image_target(
                self.backend.snapshot(), read_only=target.read_only, require_multiple=multiple,
            )
            if current != target or self._model_dirty:
                raise ValueError("The draft, thread or provider settings changed. Review the image and message again.")
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        outbound = target.conversation, target.lead, target.draft, target.model
        if len(attachments) == 1:
            media = {"image": attachments[0].data_url}
        else:
            media = {"images": [attachment.data_url for attachment in attachments]}
        self._submit(
            outbound, False, read_only=target.read_only, expected_image_route=target, **media,
        )

    def _skill_send_target(self, *, read_only=None):
        chat = self._conversation()
        lead = chat.get("lead")
        provider = self._providers.get(lead, {})
        capabilities = provider.get("capabilities", ())
        draft = self.composer.draft_text()
        writes_paused = bool(self._snapshot.get("active_writer") or self._snapshot.get("uncertain_writer"))
        if read_only is None:
            read_only = writes_paused or self._is_read_only_fork(chat)
        if (
            not chat or chat.get("archived") or self._conversation_has_live_runs(chat)
            or chat.get("native_fork_blocked")
            or self._uncertain_action() or not draft.strip() or provider.get("error")
            or self._unsupported_provider_settings(chat, provider) or "skill_input" not in capabilities
            or (read_only and "read_only" not in capabilities) or (writes_paused and not read_only)
        ):
            return None
        return SkillSendTarget(
            self.conversation_id, lead, provider_name(self._providers, lead), self._snapshot.get("workspace", ""),
            draft, chat.get("models", {}).get(lead, ""), chat.get("reasoning", {}).get(lead, ""), read_only,
        )

    def _open_skill_picker(self):
        if not self.send_skill.isEnabled():
            return
        if self._skill_picker is not None:
            self._skill_picker.raise_()
            self._skill_picker.activateWindow()
            return
        identity = self.conversation_id
        if not self.refresh() or identity != self.conversation_id:
            return
        target = self._skill_send_target()
        if target is None or not self._save_model() or self._model_dirty or not self._save_draft():
            return
        target = self._skill_send_target(read_only=target.read_only)
        if target is None:
            return

        try:
            history = self.backend.review_history(target.conversation, target.lead, read_only=target.read_only)
            future = self.backend.inspect(target.lead, "skill_choices")
        except BACKEND_ERRORS:
            self._show_error("Could not load enabled skills. Check the provider setup and try again.")
            return
        capabilities = self._providers[target.lead].get("capabilities", ())
        dialog = SkillPicker(self, target.provider_name, future, multiple="multi_skill_input" in capabilities)
        self._skill_picker = dialog
        self._skill_target = target
        dialog.finished.connect(lambda result: self._skill_picker_finished(dialog, result, history))
        dialog.show()

    def _close_skill_picker(self):
        if self._skill_picker is not None:
            self._skill_picker.reject()

    def _skill_picker_finished(self, dialog, result, history):
        target = None
        if dialog is self._skill_picker:
            target = self._skill_target
            self._skill_picker = None
            self._skill_target = None
        selected = dialog.selected if result == QDialog.DialogCode.Accepted else None
        dialog.selected = None
        dialog.deleteLater()
        if target is not None and selected is not None:
            self._review_skill_send(target, selected, history)

    def _check_skill_target(self, target, history):
        if not self.refresh() or not self._check_new_turn_allowed():
            return False
        if self._model_dirty or self._skill_send_target(read_only=target.read_only) != target:
            self._show_error("The draft or provider settings changed. Choose the skill and review the message again.")
            return False
        try:
            current = self.backend.review_history(target.conversation, target.lead, read_only=target.read_only)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return False
        if current != history:
            self._show_error("Chat history changed. Choose the skill and review the message again.")
            return False
        return True

    def _review_skill_send(self, target, selected, history):
        if not self._check_skill_target(target, history):
            return
        skill_id, skill_name = selected[0]
        review = SkillReview(
            history, target.read_only, target.model, target.reasoning, target.draft, skill_id, skill_name, selected[1:],
        )
        thread = f"Resume thread {history.thread}" if history.thread else "New thread"
        mode = "in read-only mode" if target.read_only else "with workspace write access"
        noun = "skill" if len(selected) == 1 else "skills"
        description = (
            f"{target.provider_name} will receive this message with the selected {noun} {mode}. "
            "This starts a billable provider call."
        )
        if self.capture_output.isChecked():
            description += " Your command-output selection stays ready for a later regular send."
        skill_lines = "\n".join(f"Skill · {name}" for _, name in selected)
        details = (
            f"{skill_lines}\nWorkspace · {target.workspace}\n"
            f"History · {thread}\n"
            f"Model · {target.model or 'Provider default'}\n"
            f"Reasoning · {target.reasoning or 'Provider default'}\n\n{target.draft}"
        )
        action = f"Send read-only with {noun}" if target.read_only else f"Send with {noun}"
        if not confirm_text(self, f"Review {noun} and message", description, details, action):
            return
        if not self._check_skill_target(target, history):
            return
        try:
            self.backend.send(
                target.conversation, target.draft, skill_id=skill_id, skill_name=skill_name,
                expected_skill_route=review, read_only=target.read_only,
            )
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        self._clear_dispatched_draft()
        self.flash.hide()
        self.refresh()

    def _broadcast_providers(self):
        conversation = self._conversation()
        providers = self._ready_providers()
        if (
            not conversation.get("both") or len(providers) != 2
            or any("read_only" not in item.get("capabilities", ()) for item in providers)
        ):
            return ()
        models = conversation.get("models", {})
        reasoning = conversation.get("reasoning", {})
        return tuple(
            (item["id"], provider_name(self._providers, item["id"]),
             models.get(item["id"], ""), reasoning.get(item["id"], ""))
            for item in providers
        )

    def _broadcast_issues(self, targets):
        conversation = self._conversation()
        issues = [
            self._provider_settings_issue(conversation, self._providers[identifier])
            for identifier, *_ in targets
        ]
        return "\n".join(issue for issue in issues if issue)

    @staticmethod
    def _comparison_scope(role, target, capture):
        provider = target.provider
        route = "New read-only thread"
        if target.history.thread:
            route = f"Resume read-only thread · {target.history.thread}"
        tools = {
            "workspace_read": "Workspace read access",
            "disabled": "Tools disabled",
        }.get(provider.read_only_tools, "Provider-defined read-only tools")
        output = "Collect for this send" if capture else "Off"
        return (
            f"{role} · {provider.id} · {provider.name} · Model {target.model or 'provider default'}"
            f" · Reasoning {target.reasoning or 'provider default'}\n"
            f"{route}\n{tools} · Command output · {output}"
        )

    def _broadcast(self):
        if not self.broadcast.isEnabled():
            return
        identity = self.conversation_id
        if not self.refresh() or identity != self.conversation_id:
            return
        if not self.broadcast.isEnabled():
            issue = self._broadcast_issues(self._broadcast_providers())
            if issue:
                self._show_error(issue)
            return
        if not self._save_model() or self._model_dirty:
            return

        if not self._save_draft():
            return
        targets = self._broadcast_providers()
        outbound = self._outbound()
        try:
            reviewed = self.backend.broadcast_target(identity, capture=self.capture_output.isChecked())
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        if reviewed.lead.provider.id != outbound[1]:
            self._show_error("The lead changed. Review both providers again.")
            return
        description = (
            "Both providers receive the text below and use their own read-only history. "
            "This starts two billable calls.\n\n"
            f"{self._comparison_scope('Lead', reviewed.lead, reviewed.capture)}\n\n"
            f"{self._comparison_scope('Peer', reviewed.peer, False)}"
        )
        if not confirm_text(self, "Send to both providers", description, outbound[2], "Send to both"):
            return

        if not self.refresh():
            return
        current_targets = self._broadcast_providers()
        if (
            outbound != self._outbound() or targets != current_targets or not self.broadcast.isEnabled()
            or reviewed.capture != self.capture_output.isChecked()
        ):
            issue = self._broadcast_issues(current_targets)
            self._show_error(issue or "The draft or provider selection changed. Review the message again.")
            return

        self._submit(outbound, True, expected_broadcast=reviewed)

    def _submit(
        self, outbound, broadcast, read_only=False, *, image=None, images=None,
        expected_image_route=None, expected_read_only=None, expected_broadcast=None, expected_lead_route=None,
    ):
        conversation_id, lead, prompt, model = outbound
        if not self._check_new_turn_allowed() or not self._save_model():
            return

        try:
            send_options = {}
            if expected_lead_route is not None:
                send_options["expected_lead_route"] = expected_lead_route
            if expected_broadcast is not None:
                send_options["expected_broadcast"] = expected_broadcast
            if expected_read_only is not None:
                send_options["expected_read_only"] = expected_read_only
            if self.capture_output.isChecked():
                revision = self._conversation().get("routing_revision", 0)
                if self._capture_target != (conversation_id, lead, revision):
                    self.capture_output.setChecked(False)
                    raise ValueError("The lead changed. Review command output collection again.")
                send_options["capture_output_from"] = lead
            if image is not None:
                send_options.update(image=image, expected_image_route=expected_image_route)
            if images is not None:
                send_options.update(images=images, expected_image_route=expected_image_route)
            self.backend.send(conversation_id, prompt, model=model, broadcast=broadcast, read_only=read_only,
                              **send_options)
        except PartialStartError as error:
            if "capture_output_from" in send_options:
                self.capture_output.setChecked(False)
            self._clear_dispatched_draft()
            self._show_error(str(error))
            self.show_activity.setChecked(True)
            self.refresh()
            return
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        if "capture_output_from" in send_options:
            self.capture_output.setChecked(False)
        self._clear_dispatched_draft()
        self.flash.hide()
        self.refresh()

    def _clear_dispatched_draft(self):
        self._draft_timer.stop()
        self._draft_pending = False
        self._load_draft("")

    def _show_error(self, message, *, source=None):
        self._flash_source = source
        self.flash.setText(message)
        self.flash.show()

    def _show_lookup_error(self, message, *, source):
        if self.flash.isHidden() or self._flash_source == source:
            self._show_error(message, source=source)

    def _clear_error(self, source):
        if self._flash_source == source:
            self.flash.hide()
            self._flash_source = None

    def _edit_thread(self, **values):
        self._perform(self.backend.edit, self.conversation_id, **values)

    def _perform(self, action, *args, **values):
        try:
            action(*args, **values)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return False

        self.flash.hide()
        self.refresh()
        return True

    def _fork_selection(self):
        if not self.fork.isEnabled():
            return

        fragment = self.transcript.textCursor().selection()
        selection = normalize_editor_text(fragment.toRawText())
        if not selection.strip():
            return

        description = "Create a separate chat with only this selected transcript text in its unsent draft."
        if not confirm_text(self, "Review context for new draft", description, selection, "Create draft"):
            return

        self._create_draft(selection)

    def _copy_last_prompt(self):
        if not self.copy_prompt.isEnabled():
            return
        source = self._quote_target()
        prompt = self._last_prompt
        description = (
            "Check whether the original request ran before sending again. "
            "Only this text will be copied. Images, thread history and routing settings stay behind. "
            "The new draft uses the workspace default lead. Check the recipient and access before sending."
        )
        if not confirm_text(self, "Review last prompt", description, prompt, "Create draft"):
            return

        if self._prompt_still_current(source, prompt):
            self._create_draft(prompt)

    def _prompt_still_current(self, source, prompt):
        if not self.refresh():
            return False
        if not source or source != self._quote_target() or prompt != self._last_prompt or not self.retry.isEnabled():
            self._show_error("The original chat or prompt changed. Review it again.")
            return False
        return True

    def _create_draft(self, text):
        if not self._save_draft() or not self._save_model():
            return
        try:
            identity = self.backend.create(draft=text)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        self.flash.hide()
        if not self._open_thread(identity) or self.conversation_id != identity:
            self._show_error("The chat was created but could not be opened. Check Chats before creating another.")
            return
        self.composer.setFocus()

    def _review_retention(self):
        days, accepted = QInputDialog.getInt(
            self,
            "Review archived chat cleanup",
            "Include archived chats last updated more than this many days ago",
            value=30,
            minValue=1,
            maxValue=36500,
        )
        if not accepted:
            return

        try:
            candidates = self.backend.preview_retention(days)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        if not candidates:
            QMessageBox.information(self, "Archived chat cleanup", "No archived chats match this age filter.")
            return

        listing = "\n".join(f"{item['title']} · {item['id']}" for item in candidates)
        description = (
            f"Remove the listed archived chats older than {days} days? "
            "This deletes local transcripts, drafts, and session references. "
            "Provider records are managed separately."
        )
        if confirm_text(self, "Remove local archived chats", description, listing, "Remove locally"):
            self._perform(self.backend.purge_archived, days, expected=candidates)

    def _reset_unsupported_settings(self):
        conversation = self._conversation()
        identity = self.conversation_id
        lead = conversation.get("lead")
        destinations = self._reset_destinations(conversation)
        if not destinations or conversation.get("archived") or self._conversation_has_live_runs(conversation):
            return
        provider_id = destinations[0]["id"]
        if len(destinations) > 1:
            provider_id = self._pick_provider("Reset settings for provider", destinations)
        if not provider_id:
            return
        settings = self._unsupported_provider_settings(conversation, self._providers.get(provider_id, {}))
        if not settings:
            return

        labels = {"models": "Model", "reasoning": "Reasoning effort"}
        options = "\n".join(f"{labels[field]} · {value}" for field, value in settings.items())
        name = provider_name(self._providers, provider_id)
        if not self._confirm(
            "Reset unsupported settings",
            f"{name} no longer supports the saved options below. Reset them to the provider defaults?\n\n{options}",
            "Reset settings",
        ):
            return
        if identity != self.conversation_id:
            self._show_error("The selected chat changed. Review the reset again.")
            return
        try:
            self.backend.reset_unsupported_settings(identity, provider_id, settings, expected_lead=lead)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        if provider_id == lead and "models" in settings:
            self._model_dirty = False
        self.flash.hide()
        self.refresh()

    def _select_reasoning(self, action):
        conversation = self._conversation()
        if not self._model_settings_editable(conversation):
            return

        lead = conversation.get("lead")
        values = conversation.get("reasoning", {}).copy()
        effort = action.data()
        if effort:
            values[lead] = effort
        else:
            values.pop(lead, None)
        if not self._perform(self.backend.edit, self.conversation_id, reasoning=values):
            self.refresh()

    def _confirm_writer_stopped(self):
        run_id = self._snapshot.get("uncertain_writer")
        if not run_id:
            return

        details = self._snapshot.get("writer_details") or {}
        provider = details.get("provider") or "Unavailable"
        conversation = details.get("conversation") or "Unavailable"
        started = details.get("started") or "Unavailable"
        description = (
            f"Verify that the provider process and any commands it started for run {run_id} have stopped "
            "before allowing new workspace writes.\n\n"
            f"Provider ID: {provider}\nConversation ID: {conversation}\nStarted (UTC): {started}"
        )
        if self._confirm("Confirm previous writer stopped", description, "Release workspace writes"):
            self._perform(self.backend.confirm_writer_stopped, run_id)

    def _uncertain_action(self):
        return self._snapshot.get("uncertain_action") or {}

    def _check_new_turn_allowed(self):
        if self._uncertain_action():
            self._show_error(self._interrupted_action_notice())
            return False
        if self._conversation().get("native_fork_blocked"):
            self._show_error("The provider has not confirmed this fork. Use another chat to send a message.")
            return False
        return True

    def _confirm_action_stopped(self):
        details = self._uncertain_action()
        action_id = details.get("id")
        confirm_action = getattr(self.backend, "confirm_action_stopped", None)
        if not action_id or not callable(confirm_action):
            return

        provider = details.get("provider") or "Unavailable"
        action = details.get("action") or "Unavailable"
        thread = details.get("thread") or "Unavailable"
        started = details.get("started") or "Unavailable"
        description = (
            "Verify that the provider action and the process handling it have stopped. "
            "Refresh the provider thread list and check what changed before resuming workspace work.\n\n"
            f"Action ID · {action_id}\nProvider ID · {provider}\nAction · {action}\n"
            f"Native thread · {thread}\nStarted (UTC) · {started}"
        )
        if action == "skill_setting":
            description = (
                "Verify that the provider process has stopped. Reopen Skill settings and check the profile "
                "before resuming work. This change may affect other workspaces.\n\n"
                f"Action ID · {action_id}\nProvider ID · {provider}\nStarted (UTC) · {started}"
            )
        if details.get("include_descendants"):
            description += "\n\nThe archive may have affected descendants in other workspaces. Check them as well."
        if not self._confirm("Confirm interrupted provider action stopped", description, "Confirm stopped and refreshed"):
            return
        if not self.refresh():
            return
        if self._uncertain_action().get("id") != action_id:
            self._show_error("The interrupted provider action changed. Check its status again.")
            return
        self._perform(confirm_action, action_id)

    def _set_default_lead(self):
        provider = self._pick_provider("Workspace default lead", self._ready_providers())
        if provider:
            self._perform(self.backend.set_default_lead, provider)

    def _set_worker_token_threshold(self):
        try:
            current = self.backend.worker_token_threshold()
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        prompt = (
            "Reported worker input + output tokens per lead turn in this workspace (0 = off).\n"
            "When enabled, workers run one at a time per lead turn. Missing usage or reaching\n"
            "the threshold blocks the next worker. A single call can exceed the threshold."
        )
        if current is None:
            prompt = "The saved threshold is invalid. Choose a replacement.\n" + prompt
        threshold, accepted = QInputDialog.getInt(
            self, "Worker token threshold", prompt, current or 0, 0, MAX_TOKEN_THRESHOLD,
        )
        if accepted:
            self._perform(self.backend.set_worker_token_threshold, threshold)

    def _change_lead(self, index):
        candidate = self.lead.itemData(index)
        conversation = self._conversation()
        previous = conversation.get("lead")
        if candidate == previous:
            return

        provider = self._providers.get(candidate, {})
        self._refresh_route(conversation, self._providers.get(previous, {}))
        if not provider or provider.get("error"):
            return

        if previous:
            name = provider_name(self._providers, candidate)
            if not self._confirm(
                "Hand off conversation",
                f"Make {name} the lead? Review any context you want to include in your next message.",
                "Change lead",
            ):
                return

        if self._conversation().get("lead") != previous:
            self._show_error("The lead changed. Choose the new lead again.")
            return
        if self._save_model():
            self._edit_thread(lead=candidate)

    def _rename_thread(self):
        title, accepted = QInputDialog.getText(
            self,
            "Rename conversation",
            "Conversation title",
            text=self._conversation().get("title", ""),
        )
        if accepted and title.strip():
            self._edit_thread(title=title.strip())

    def _toggle_archive(self):
        archived = bool(self._conversation().get("archived"))
        if archived or (self._save_draft() and self._save_model()):
            self._edit_thread(archived=not archived)

    def _delete_thread(self):
        identity = self.conversation_id
        if identity is None:
            return
        confirmed = self._confirm(
            "Delete local conversation",
            "Delete the local transcript, draft, and session references? Provider records are managed separately.",
            "Delete locally",
        )
        if not confirmed:
            return
        if self.conversation_id != identity:
            self._show_error("The selected conversation changed. Review the deletion again.")
            return

        try:
            self.backend.delete(identity)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        self._draft_timer.stop()
        self._draft_pending = False
        self._model_dirty = False
        self._close_catalog()
        self._close_command_output()
        self.composer.cancel_attachment()
        self.conversation_id = None
        self._linked_run = None
        if self._pending_focus is not None and self._pending_focus[0] == identity:
            self._pending_focus = None
        self._conversations.pop(identity, None)
        self.composer.setEnabled(False)
        self.flash.hide()
        self._render_chat()
        self.refresh()

    def _toggle_dual(self):
        if self._conversation().get("both"):
            self._edit_thread(both=False)
            return

        description = (
            "The lead remains the default recipient. Eligible providers can accept worker tasks. "
            "Send to both requires exactly two available providers, both with read-only support."
        )
        if self._confirm("Enable multiple providers", description, "Enable"):
            self._edit_thread(both=True)

    def _restore_prompt(self):
        if not self.retry.isEnabled():
            return
        source = self._quote_target()
        last_prompt = self._last_prompt
        draft = self.composer.draft_text()
        if draft and not self._confirm(
            "Replace draft",
            "Replace the current draft with the last prompt? Check what ran before sending again.",
            "Replace draft",
        ):
            return

        if not self._prompt_still_current(source, last_prompt):
            return
        if draft != self.composer.draft_text():
            self._show_error("The draft changed. Review it before replacing it.")
            return
        self.composer.setPlainText(last_prompt)
        self.composer.setFocus()

    @staticmethod
    def _can_cancel(run):
        return run["status"] in STOPPABLE_STATUSES

    def _stop_all(self):
        runs = [run for run in self._runs if self._can_cancel(run)]
        if not runs:
            return
        roots = {run["id"] for run in runs if not run.get("parent")}
        errors = []
        for run in runs:
            if run.get("parent") in roots:
                continue
            try:
                self.backend.cancel(run["id"])
            except BACKEND_ERRORS as error:
                errors.append(f"Run {run['id']} · {error}")
        self.flash.hide()
        self.refresh()
        if errors:
            self._show_error("\n".join(errors))

    def _steer_images(self, run_id, text):
        target = self.backend.image_steer_target(run_id, text)
        if target.conversation != self.conversation_id:
            raise ValueError("The active conversation changed. Select the run again.")
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Choose one to four images", "", "PNG and JPEG images (*.png *.jpg *.jpeg)"
        )
        if not paths:
            return
        attachments = load_images(paths)
        if not confirm_images(self, attachments, target, target.provider_name):
            return
        if target.conversation != self.conversation_id:
            raise ValueError("The active conversation changed. Select the run again.")
        self.backend.steer_images(target, [attachment.data_url for attachment in attachments])

    def _run_action(self, operation, args):
        actions = {
            "cancel": self.backend.cancel,
            "decide": self.backend.decide,
            "steer": self.backend.steer,
            "steer_images": self._steer_images,
        }
        self._perform(actions[operation], *args)

    def _answer_question(self, run_id, question_id, choice, text):
        self._submit_answer(run_id, question_id, choice=choice, text=text)

    def _answer_questions(self, run_id, question_id, answers):
        self._submit_answer(run_id, question_id, answers=answers)

    def _verify_pending_answer(self, run_id, question_id):
        try:
            current = self.backend.selected_run(self.conversation_id, run_id)
        except ValueError:
            self.run_panel.finish_answer(run_id, question_id)
            self.refresh()
            return False
        except BACKEND_ERRORS as error:
            self.run_panel.suspend_requests()
            self._show_error(str(error))
            return False
        return self.run_panel.verify_question(current)

    def _submit_answer(self, run_id, question_id, **response):
        if not self._verify_pending_answer(run_id, question_id):
            return

        try:
            self.backend.answer(run_id, question_id, **response)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            if self._verify_pending_answer(run_id, question_id):
                self.run_panel.finish_answer(run_id, question_id, pending=True)
            return

        self.run_panel.finish_answer(run_id, question_id, submitted=True)
        self.flash.hide()
        self.refresh()

    def _delegate(self):
        if not self._check_new_turn_allowed() or not self._save_model():
            return
        conversation_id = self.conversation_id
        try:
            eligible = self.backend.worker_options(conversation_id)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        providers = [self._providers[provider] for provider in eligible if provider in self._providers]
        provider = self._pick_provider("Delegate a task", providers)
        if not provider:
            return

        objective, writable, settings = self._worker_objective(provider)
        if not objective:
            return

        if not self.refresh() or not self._check_new_turn_allowed():
            return
        if self.conversation_id != conversation_id:
            self._show_error("The active conversation changed. Review the worker request again.")
            return
        issue = self._provider_settings_issue(self._conversation(), self._providers.get(provider, {}))
        if issue:
            self._show_error(issue)
            return
        try:
            options = {"write_objective" if writable else "read_objective": objective}
            if settings is not None:
                options["settings"] = settings
            route = self.backend.worker_route(conversation_id, provider, **options)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        description = worker_scope(route)
        if route.get("workspace_write"):
            if not confirm_text(
                self, "Review writable worker", description, objective, "Start writable worker",
                opt_in="Allow this worker to edit the shared workspace for this task.",
            ):
                return
        elif not confirm_text(self, "Review worker task", description, objective, "Start worker"):
            return

        if not self.refresh() or not self._check_new_turn_allowed():
            return
        if self.conversation_id != conversation_id or self._model_dirty:
            self._show_error("The conversation settings changed. Review the worker request again.")
            return
        issue = self._provider_settings_issue(self._conversation(), self._providers.get(provider, {}))
        if issue:
            self._show_error(issue)
            return

        self._perform(self.backend.delegate, conversation_id, provider, objective, reviewed_route=route)

    def _worker_objective(self, provider):
        selection = self.transcript.textCursor().selection()
        conversation = self._conversation()
        saved = WorkerSettings(
            conversation.get("models", {}).get(provider, ""),
            conversation.get("reasoning", {}).get(provider, ""),
        )
        return worker_objective(self, normalize_editor_text(selection.toRawText()), self._providers[provider], saved)

    def _summarize(self):
        if not self._check_new_turn_allowed() or not self._save_model() or self._model_dirty:
            return

        conversation_id = self.conversation_id
        lead_id = self._conversation().get("lead")
        try:
            summary = self.backend.summary_availability(conversation_id)
            if summary is None:
                raise ValueError("No worker reports are available to summarize.")
            if summary.blocked_reason:
                raise ValueError(summary.blocked_reason)
            review = self.backend.preview_summary(conversation_id)
            if review.lead.id != lead_id or review.read_only != summary.read_only:
                raise ValueError("The lead or access mode changed. Review the worker reports again.")
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        mode = "in read-only mode" if review.read_only else "with workspace write access"
        context = "Resume the lead thread" if review.thread else "Start a new lead thread"
        description = (
            f"{review.lead.name} ({review.lead.id}) will receive the message in Exact prompt {mode}.\n"
            f"Model: {review.model or 'Provider default'} · Reasoning: {review.reasoning or 'Provider default'}\n"
            f"Workspace: {review.workspace}\n"
            f"{context}. This starts another provider call and may be billed."
        )
        review = confirm_summary(self, description, review)
        if review is None:
            return
        if not self.refresh() or not self._check_new_turn_allowed():
            return

        if self.conversation_id != conversation_id or self._conversation().get("lead") != lead_id or self._model_dirty:
            self._show_error("The conversation settings changed. Review the worker reports again.")
            return

        self._perform(self.backend.summarize, conversation_id, review)

    def _pick_provider(self, title, providers):
        if not providers:
            self._show_error("No eligible provider is available.")
            return ""

        labels = [f"{item.get('name', item['id'])} ({item['id']})" for item in providers]
        selected, accepted = QInputDialog.getItem(self, title, "Provider", labels, editable=False)
        return providers[labels.index(selected)]["id"] if accepted else ""

    def _confirm(self, title, description, action):
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(description)
        confirm = dialog.addButton(action, QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(cancel)
        try:
            dialog.exec()
            return dialog.clickedButton() == confirm
        finally:
            dialog.deleteLater()


def create_window(backend, view, conversation_id=None):
    """Create a Qt widget for Agents or one of its dashboard surfaces."""
    if view == "chat":
        return ConversationWindow(backend, conversation_id)
    if view in DASHBOARD_TITLES:
        return DashboardWidget(backend, view)
    raise ValueError(f"Unknown Agents view {view!r}")
