"""Qt entry point for the Agents conversation and dashboard surfaces."""

from concurrent.futures import CancelledError
from functools import partial
from pathlib import Path
from sys import platform

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from backend import (
    DETACHED_REVIEW_CAPABILITIES,
    DraftConflict,
    DuplicateWorkerError,
    ImageSendTarget,
    PartialStartError,
    SkillReview,
    SummaryReview,
    WorkerSettings,
    unsupported_saved_settings,
)
from diff_edit import selected_section, workspace_candidate
from history import ActiveFocus, AlertFocus, RecentFocus
from ui_activity import DASHBOARD_TITLES, DashboardWidget
from ui_summary import SummaryDialog, confirm_summary
from ui_steering import steering_scope
from ui_activity_preview import ActivityPreviewDialog, activity_previews, diff_preview, message_diff_preview, plan_preview
from ui_provider_setup import ProviderSetupDialog, comparison_requirement
from ui_provider_threads import ProviderThreadsDialog
from ui_catalog import CATALOG_EFFORT_LABELS, CATALOG_SECTIONS, EFFORT_LABELS, ProviderCatalogDialog
from ui_common import (
    BACKEND_ERRORS,
    LIVE_STATUSES,
    REQUEST_STATUSES,
    STOPPABLE_STATUSES,
    AgentsSurface,
    chat_usage_text,
    host_launch_id,
    plain_label,
    provider_name,
    request_host_focus,
    requested_settings_label,
    worker_options_label,
    worker_scope,
    workspace_review_label,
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
from ui_transcript import EarlierMessages, RunTranscript, Transcript, unavailable_diff
from worker_budget import MAX_TOKEN_THRESHOLD, WorkerBudget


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
        self._retry_preview_lookup = False
        self._pending_diff_run = None
        self._activity_dialog = None
        self._transcript_available = False
        self._runs = []
        self._linked_run = None
        self._pending_focus = None
        self._run_transcript = None
        self._command_output = None
        self._last_prompt = ""
        self._draft_pending = False
        self._draft_conversation = None
        self._draft_lead = None
        self._saved_draft = ""
        self._model_dirty = False
        self._model_edit_base = None
        self._lead_shown = None
        self._catalog = None
        self._catalog_target = None
        self._usage_target = None
        self._file_search = None
        self._file_search_read_only = False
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
        self._workspace_requests = []
        self._pressed_workspace_request = None
        self.sidebar.workspace_request.pressed.connect(self._remember_workspace_request)
        self.sidebar.workspace_request.clicked.connect(self._open_pressed_workspace_request)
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
        self.keep_draft = QPushButton("Keep my draft in a new chat")
        self.keep_draft.clicked.connect(self._keep_conflicting_draft)
        self.keep_draft.hide()
        root.addWidget(self.keep_draft)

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
        if watched is self.title or watched is self.workspace_path:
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
        label = self.workspace_path
        workspace = label.toolTip()
        if workspace:
            folder = Path(workspace)
            short_path = str(Path(*folder.parts[-2:])) if folder.parts else workspace
            label.setText(label.fontMetrics().elidedText(short_path, Qt.TextElideMode.ElideLeft, label.width()))

    def _fit_composer(self, width):
        # Keep the model field usable when the host divider leaves only a
        # narrow strip beside a tool. Reuse the editors and their selections.
        stacked_width = 510
        narrow = width < stacked_width
        direction = QBoxLayout.Direction.TopToBottom if narrow else QBoxLayout.Direction.LeftToRight
        if self.routing.direction() != direction:
            self.routing.setDirection(direction)
            self.lead.setMaximumWidth(stacked_width if narrow else 225)

        margins = self.composer_actions.layout().contentsMargins()
        available = width - margins.left() - margins.right()
        if self._separate_history:
            self._fit_history_label(available)

        buttons = (self.context, self.stop, self.enable_both, self.broadcast, self.send_read_only, self.send)
        needed = sum(button.sizeHint().width() + 6 for button in buttons if not button.isHidden())
        inline = width >= 460 + needed
        horizontal = QBoxLayout.Direction.LeftToRight
        vertical = QBoxLayout.Direction.TopToBottom
        self.message_controls.setDirection(horizontal if inline else vertical)
        self.message_controls.setStretch(0, 1 if inline else 0)
        self.send_controls.setDirection(vertical if available < needed else horizontal)
        lead_width = self.send.sizeHint().width() + self.send_read_only.sizeHint().width() + self.lead_actions.spacing()
        stack_lead = not self.send_read_only.isHidden() and lead_width > available
        self.lead_actions.setDirection(vertical if stack_lead else horizontal)

        metrics = self.capture_output.fontMetrics()
        action = "Capture command output once"
        warning = "(may contain sensitive text)"
        # Reserve space for the checkbox indicator and the gap before its text.
        text_width = available - 30
        label = f"{action} {warning}"
        if metrics.horizontalAdvance(label) > text_width:
            if metrics.horizontalAdvance(action) > text_width:
                action = "Capture command\noutput once"
            if metrics.horizontalAdvance(warning) > text_width:
                warning = "(may contain\nsensitive text)"
            label = f"{action}\n{warning}"
        if self.capture_output.text() != label:
            self.capture_output.setText(label)

    def _fit_history_label(self, available):
        label = "Send (separate history)…"
        # The primary action has extra horizontal padding on both sides.
        if self.send.fontMetrics().horizontalAdvance(label) + 36 > available:
            label = "Send\n(separate history)…"
        if self.send.text() != label:
            self.send.setText(label)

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
        self.inspect_writer = settings.addAction("View previous writer’s run…", self._inspect_writer)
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
            baseline = self._chat_snapshot()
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
        heading = QVBoxLayout()
        heading.setSpacing(0)
        self.title = plain_label("", "threadTitle")
        self.workspace_path = plain_label("", "muted")
        for label in (self.title, self.workspace_path):
            label.installEventFilter(self)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            heading.addWidget(label)
        toolbar.addLayout(heading, 1)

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
        self.view_terminal.setToolTip(
            "Read captured provider output. For a shell, use Show beside → Terminal in Dockpipe."
        )
        self.return_to_host = QAction("Return to Dockpipe", self)
        self.return_to_host.setShortcut(QKeySequence("F6"))
        self.return_to_host.setAutoRepeat(False)
        self.return_to_host.triggered.connect(self._focus_host)
        self.addAction(self.return_to_host)
        if QApplication.platformName() == "xcb" and host_launch_id():
            self.return_to_host.setToolTip(
                "Choose Show beside → Terminal in Dockpipe. If a shell is already beside chat, "
                "press Ctrl+Shift+F6 in Dockpipe to focus it."
            )
            menu.addAction(self.return_to_host)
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
        self.chat_usage = menu.addAction("Chat usage…", self._show_chat_usage)
        self.catalog_menu = menu.addMenu("Provider catalog")
        self.catalog_actions = {}
        for section, label in CATALOG_SECTIONS.items():
            action = self.catalog_menu.addAction(label)
            action.triggered.connect(lambda checked=False, selected=section: self._open_catalog(selected))
            self.catalog_actions[section] = action
        self.retry = menu.addAction("Restore last prompt (text only)", self._restore_prompt)
        self.copy_prompt = menu.addAction("Copy last prompt to new draft…", self._copy_last_prompt)
        self.summarize = menu.addAction("Summarize worker results…", self._summarize)
        self.inspect_reports = menu.addAction("View worker reports locally…", self._inspect_reports)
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
        self.writer_run = QPushButton("View run")
        self.writer_run.setAutoDefault(False)
        self.writer_run.setAccessibleName("View the run that paused workspace writes")
        self.writer_run.setToolTip("Inspect the original transcript. Workspace writes stay paused.")
        self._pressed_writer = None
        self.writer_run.pressed.connect(self._remember_writer)
        self.writer_run.clicked.connect(self._open_pressed_writer)
        setup_actions = QVBoxLayout()
        setup_actions.addWidget(self.writer_run)
        self.setup_button = QPushButton("Provider setup…")
        self.setup_button.clicked.connect(self._open_provider_setup)
        setup_actions.addWidget(self.setup_button, 0, Qt.AlignmentFlag.AlignRight)
        setup_row.addLayout(setup_actions)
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

        self.run_panel = RunPanel(worker_model_picker=self._worker_model_picker)
        self.transcript.request_selected.connect(self.run_panel.open_request)
        self.run_panel.transcript_requested.connect(self._open_run_transcript)
        self.run_panel.budget_worker_requested.connect(self._inspect_budget_worker)
        self.run_panel.retry_requested.connect(self._review_retry)
        self.run_panel.output_requested.connect(lambda run_id: self._open_terminal(run_id=run_id))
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

        self.worker_choices = plain_label("", "muted")
        self.worker_choices.setWordWrap(True)
        self.worker_choices.setMinimumWidth(1)
        self.worker_choices.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.worker_choices.setToolTip("Review a separate worker task in Activity after starting a lead turn.")
        self.worker_choices.hide()
        layout.addWidget(self.worker_choices)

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
        self.read_only_context = context_menu.addMenu("Send read-only")
        self.read_only_reference = self.read_only_context.addAction(
            "Find workspace file…", lambda: self._open_file_search(force_read_only=True),
        )
        self.read_only_image = self.read_only_context.addAction(
            "Choose image…", lambda: self._send_image(read_only=True),
        )
        self.read_only_clipboard = self.read_only_context.addAction(
            "Review clipboard image…", lambda: self._review_clipboard_image(read_only=True),
        )
        self.send_read_only_skill = self.read_only_context.addAction(
            "Choose skill…", lambda: self._open_skill_picker(read_only=True),
        )
        self.context.setMenu(context_menu)
        context_actions = QHBoxLayout()
        context_actions.addWidget(self.context)
        context_actions.addStretch(1)
        self.send_controls.addLayout(context_actions)

        self.stop = QPushButton("Stop all")
        self._pressed_stop_all = None
        self.stop.pressed.connect(self._remember_stop_all)
        self.stop.clicked.connect(self._stop_all)
        context_actions.addWidget(self.stop)

        self.enable_both = QPushButton("Enable both…")
        self.enable_both.setToolTip("Enable comparisons and worker delegation in this chat without sending.")
        context_actions.addWidget(self.enable_both)
        self.broadcast = QPushButton("Send to both…")
        self.read_only_selection = context_menu.addAction("Send selection read-only…")
        self.read_only_selection.triggered.connect(lambda: self._send_read_only(selection_only=True))
        self.compare_selection = context_menu.addAction("Send selection to both…")
        self.compare_selection.triggered.connect(lambda: self._broadcast(selection_only=True))
        self.composer.selectionChanged.connect(self._refresh_selection_actions)
        context_actions.addWidget(self.broadcast)

        self.lead_actions = QHBoxLayout()
        self.send_controls.addLayout(self.lead_actions)

        self.send_read_only = QPushButton("Send read-only…")
        self.lead_actions.addWidget(self.send_read_only)

        self._separate_history = False
        self.send = QPushButton("Send")
        self.send.setObjectName("primary")
        self.send.setToolTip("Send to the lead agent (Ctrl+Enter)")
        self._pressed_send = None
        for button, action in (
            (self.send, self._send),
            (self.send_read_only, self._send_read_only),
            (self.enable_both, self._enable_both),
            (self.broadcast, self._broadcast),
        ):
            button.pressed.connect(partial(self._remember_send, button))
            button.clicked.connect(partial(self._finish_send, button, action))
        self.lead_actions.addWidget(self.send)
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
        ready = self._ready_providers()
        self.lead.setVisible(bool(conversation.get("lead") or ready))
        alignment = Qt.AlignmentFlag(0) if conversation else Qt.AlignmentFlag.AlignLeft
        self.message_controls.setAlignment(self.route_controls, alignment)
        self.context.setVisible(bool(conversation))
        self.send.setVisible(bool(conversation))
        self.show_activity.setVisible(bool(conversation))
        self.thread_options.setVisible(bool(conversation))
        title = conversation.get("title") or "New conversation"
        self.title.setVisible(bool(conversation))
        self.title.setToolTip(title if conversation else "")
        self._fit_title()
        if conversation:
            return

        self.browse_archived.setVisible(any(item.get("archived") for item in self._conversations.values()))
        if ready:
            self.welcome_title.setText("What are we working on?")
            names = [provider_name(self._providers, item["id"]) for item in ready]
            default = self._snapshot.get("default_lead")
            if default and not any(item["id"] == default for item in ready):
                self.welcome_hint.setText(
                    "Your default lead is unavailable. Check provider setup or choose a lead for this chat."
                )
            elif len(names) == 1:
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
        self.composer.set_compact(compact)
        # Width determines how controls wrap. Keep the first draft in place
        # when a tall split pane can still fit the greeting above those controls.
        first_prompt = not self._messages and not self._runs and not self.show_activity.isChecked()
        history_ready = not self.conversation_id or self._transcript_available
        local_draft = not self._providers and "\n" not in self.setup.text() and not self._conversation().get("archived")
        setup_fits = self.setup.isHidden() or (local_draft and self.height() >= 540)
        centered = first_prompt and history_ready and self.height() >= 440 and setup_fits
        show_greeting = centered and bool(self.conversation_id) and (not compact or self.height() >= 540)
        self.transcript.greeting.setVisible(show_greeting)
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
        next_request = QShortcut(QKeySequence("Ctrl+Shift+J"), self)
        next_request.setAutoRepeat(False)
        next_request.activated.connect(self._jump_to_workspace_request)
        key = next_request.key().toString(QKeySequence.SequenceFormat.NativeText)
        hint = f"Show the next question or approval across unarchived chats ({key}). No response is sent."
        self.sidebar.workspace_request.setToolTip(hint)
        self.sidebar.workspace_request.setAccessibleDescription(hint)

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
            (self.model, "Escape", self._discard_model_edit),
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

    def _chat_snapshot(self, requested=None):
        return self.backend.snapshot(draft_targets=(self.conversation_id, requested))

    def refresh(self, *, selected_chat=None, selected_request=None):
        """Refresh local state before applying a chat selection or dashboard deep link."""
        if selected_request is not None:
            selected_chat = selected_request.conversation
        modal_open = QApplication.activeModalWidget() is not None
        recovery_ready = self._fork_recovery is not None and self._fork_recovery[1].done()
        try:
            if selected_chat is not None:
                # Hold the observed dashboard link until the manual selection succeeds.
                focus = self.backend.take_focus(strict=True)
                if focus:
                    self._pending_focus = focus
            requested = selected_chat
            if requested is None and not modal_open and self._pending_focus:
                requested = self._pending_focus[0]
            snapshot = self._chat_snapshot(requested)
            if selected_chat is None and not modal_open:
                focus = self.backend.take_focus()
                if focus:
                    self._pending_focus = focus
                    # A click during the read can refer to a newer chat or draft.
                    # Preserve the claimed link for retry if this second read fails.
                    snapshot = self._chat_snapshot(focus[0])
            self._snapshot = snapshot
        except BACKEND_ERRORS as error:
            self.run_panel.suspend_requests()
            self._set_workspace_requests([])
            if self._activity_dialog is not None:
                self._activity_dialog.set_write_notice("Preview only. Could not check workspace activity.")
            self._close_run_transcript()
            self._close_command_output()
            self._show_error(str(error))
            return False

        self.notifications.observe(self._snapshot)
        if self._activity_dialog is not None:
            self._activity_dialog.set_write_notice(self._diff_write_notice())
        self._conversations = {item["id"]: item for item in self._snapshot.get("conversations", [])}
        self._providers = {item["id"]: item for item in self._snapshot.get("providers", [])}
        selected = False
        run_to_focus = ""
        if selected_chat is not None:
            if selected_chat not in self._conversations:
                self._show_error("The requested conversation was deleted.")
            elif self._select(selected_chat, focus=selected_request):
                selected = True
                self._pending_focus = None
                if selected_request is not None:
                    run_to_focus = selected_request.run_id
                    self._pending_focus = AlertFocus(selected_chat, run_to_focus, selected_request.revision)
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
        # A detached chat can stay open after the launcher switches projects.
        # Keep unusual names on one line without including Python's outer quotes.
        path = "".join(char if char.isprintable() else repr(char)[1:-1] for char in workspace)
        self.workspace_path.setVisible(bool(workspace))
        self.workspace_path.setToolTip(path)
        self.workspace_path.setAccessibleName(f"Workspace: {path}")

        conversation = self._conversation()
        provider = self._providers.get(conversation.get("lead"), {})
        self.sidebar.set_threads(self._conversations.values(), self._providers, self.conversation_id)
        self._refresh_workspace_requests()
        self._refresh_setup(conversation, provider)
        self._refresh_welcome(conversation)
        self._refresh_route(conversation, provider)
        self._refresh_catalog(conversation, provider)
        self._refresh_draft(conversation)

        update_transcript = self._messages_conversation != self.conversation_id or not conversation
        if update_transcript:
            self._messages = []
            self._clear_error("transcript")
        self._last_prompt = ""
        can_delegate = False
        summary = None
        worker_options = []
        budget = WorkerBudget()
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
                    budget = self.backend.delegation_budget(self.conversation_id)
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
            changed = self.transcript.update_messages(
                self.conversation_id, self._messages, self._providers, workers, proposals=proposals,
            )
            diff_finished = self._pending_diff_run and not any(
                run["id"] == self._pending_diff_run and run["status"] in LIVE_STATUSES for run in self._runs
            )
            if changed or self._retry_preview_lookup or diff_finished:
                self._refresh_previews()
            if changed:
                self.transcript_search.refresh_matches()

        new_request = self.run_panel.update_runs(
            conversation, self._runs, self._providers,
            can_delegate and not self._uncertain_action() and not conversation.get("native_fork_blocked"),
            worker_options, budget.blocked_reason, budget.unconfirmed_run,
        )
        linked_run = bool(run_to_focus) and link_resolved and self.run_panel.select_run(run_to_focus)
        if linked_run:
            self._linked_run = run_to_focus
            self._pending_focus = None
        if new_request or linked_run:
            self._return_to_chat()
            self.show_activity.setChecked(True)
            self._request_scroll.start(0)
        self._refresh_actions(conversation, summary, worker_options)
        self._size_chat_inputs()
        self.view_run.setEnabled(bool(self._runs))
        self._refresh_run_transcript()

    def _inspect_budget_worker(self, conversation, run_id):
        if conversation != self.conversation_id or not run_id:
            return
        try:
            current = self.backend.delegation_budget(conversation)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        if current.unconfirmed_run != run_id:
            self.refresh()
            return
        self._open_run_transcript(run_id)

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
        dialog.worker_reports.clicked.connect(lambda: self._inspect_run_reports(dialog))
        dialog.request_selected.connect(self.run_panel.open_request)
        dialog.steer.execute.connect(self._run_action)
        dialog.stop_worker.clicked.connect(lambda: self._stop_transcript_worker(dialog))
        dialog.show_activity.clicked.connect(lambda: self._show_transcript_activity(dialog))
        dialog.return_to_chat.connect(self._return_from_transcript)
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

    def _return_from_transcript(self):
        dialog = self.sender()
        if dialog is None or dialog is not self._run_transcript or dialog.conversation != self.conversation_id:
            return
        returning = QApplication.activeWindow() is dialog
        self._close_command_output()
        self._close_run_transcript()
        self._return_to_chat()
        if returning:
            self._restore_chat_keyboard()

    def _restore_chat_keyboard(self):
        # Closing a second preview can leave Qt without an active window.
        # Keep the next shortcut in chat without moving focus to Send.
        if self.isVisible() and not self.isMinimized():
            self.activateWindow()
            self.transcript.setFocus()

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

    def _refresh_workspace_requests(self):
        requests = []
        # Snapshot rows are newest first. Run creation order stays stable
        # when saving drafts changes the order of chats in the sidebar.
        for run in reversed(self._snapshot.get("runs", [])):
            if run["status"] not in REQUEST_STATUSES:
                continue
            conversation = self._conversations.get(run["conversation"])
            if not conversation or conversation.get("archived"):
                continue
            request = PendingRequest.from_run(run["conversation"], run)
            if request:
                requests.append(request)
        self._set_workspace_requests(requests)

    def _set_workspace_requests(self, requests):
        if requests == self._workspace_requests:
            return
        self._pressed_workspace_request = None
        self._workspace_requests = requests
        count = len(requests)
        self.sidebar.set_request_count(count)
        self.show_threads.setText("Chats •" if count else "Chats")
        hint = self.sidebar.workspace_request.toolTip()
        description = f"{count} pending across chats. {hint}" if count else ""
        self.show_threads.setAccessibleDescription(description)
        self.show_threads.setToolTip(description)

    def _next_workspace_request(self):
        requests = self._workspace_requests
        if not requests:
            return None
        current = self.run_panel.selected_run_id()
        for index, request in enumerate(requests):
            if request.conversation == self.conversation_id and request.run_id == current:
                return requests[(index + 1) % len(requests)]
        return requests[0]

    def _remember_workspace_request(self):
        self._pressed_workspace_request = self._next_workspace_request()

    def _open_pressed_workspace_request(self):
        pressed = self._pressed_workspace_request
        self._pressed_workspace_request = None
        if pressed and pressed == self._next_workspace_request():
            self.refresh(selected_request=pressed)

    def _jump_to_workspace_request(self):
        request = self._next_workspace_request()
        if request and QApplication.activeModalWidget() is None:
            self.refresh(selected_request=request)

    def _focus_current(self, focus):
        try:
            if isinstance(focus, PendingRequest):
                run = self.backend.selected_run(focus.conversation, focus.run_id)
                current = (
                    PendingRequest.from_run(focus.conversation, run) == focus
                    and self.backend.matches_alert(focus.conversation, focus.run_id, focus.revision)
                )
            elif isinstance(focus, ActiveFocus):
                current = self.backend.matches_active_link(*focus)
            elif isinstance(focus, AlertFocus):
                current = self.backend.matches_alert(*focus)
            elif isinstance(focus, RecentFocus):
                current = self.backend.matches_recent_link(focus.conversation, focus.routing_revision)
            else:
                return True
        except BACKEND_ERRORS as error:
            label = "dashboard alert"
            if isinstance(focus, PendingRequest):
                label = "the pending request"
            elif isinstance(focus, RecentFocus):
                label = "Recent conversations"
            self._show_lookup_error(f"Could not check {label} · {error}", source="dashboard_alert")
            return False
        self._clear_error("dashboard_alert")
        if not current:
            self._pending_focus = None
        return current

    def _select_pending_focus(self):
        if self._pending_focus is None:
            return ""

        requested, run_id = self._pending_focus[:2]
        if requested not in self._conversations:
            self._pending_focus = None
            self._show_error("The requested conversation was deleted.")
            return ""
        if not self._select(requested, focus=self._pending_focus):
            return ""

        if not run_id:
            self._return_to_chat()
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
        # Display the latest run state, but never use a superseded alert to select it.
        if requested_run and isinstance(self._pending_focus, ActiveFocus) and run["status"] in REQUEST_STATUSES:
            self._pending_focus = None
            return False
        if requested_run and isinstance(self._pending_focus, AlertFocus):
            if run["status_revision"] != self._pending_focus.revision:
                self._pending_focus = None
                return False
            # A file reservation can disappear during lookup without changing
            # the successful source run. Check alert membership before pinning it.
            return self._focus_current(self._pending_focus)
        return True

    def _open_provider_setup(self):
        conversation = self._conversation()
        lead = conversation.get("lead") if conversation else self._snapshot.get("default_lead")
        dialog = ProviderSetupDialog(
            self, self._providers.values(), self.backend.check_provider_setup,
            lead=lead, is_default=not conversation,
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _refresh_setup(self, conversation, provider):
        ready = self._ready_providers()
        lead = conversation.get("lead") if conversation else self._snapshot.get("default_lead")
        missing_lead = bool(lead) and not any(item["id"] == lead for item in ready)
        comparison_issue = comparison_requirement(ready) if conversation.get("both") else ""
        show_setup = not ready or (not conversation.get("archived") and (missing_lead or bool(comparison_issue)))
        message = ""
        if not self._providers:
            message = "Connect Codex, Claude or both to send messages."
        elif not ready:
            message = "No provider is ready."
            for item in self._providers.values():
                if item.get("error"):
                    name = provider_name(self._providers, item["id"])
                    message += f"\n{name} · {item['error']}"
        elif conversation.get("archived"):
            message = "This conversation is archived. Restore it from Chat options to continue."
        elif conversation and not conversation.get("lead"):
            message = "This draft is local. Choose a lead before sending."
        elif conversation.get("lead") and not provider:
            message = "The saved lead is unavailable. Check provider setup or choose another lead."
        elif provider.get("error"):
            message = f"{provider_name(self._providers, lead)} · {provider['error']}"
        elif conversation and self._model_bound(conversation) and not self._unsupported_provider_settings(conversation, provider):
            message = self._bound_model_guidance(conversation)

        if conversation and not conversation.get("archived"):
            if comparison_issue and provider and not provider.get("error"):
                name = provider_name(self._providers, lead)
                comparison = f"{comparison_issue} Send still goes only to {name}."
                message = f"{message}\n{comparison}" if message else comparison
            for destination in self._settings_destinations(conversation):
                issue = self._provider_settings_issue(conversation, destination)
                if issue:
                    message = f"{message}\n{issue}" if message else issue

        notice = ""
        if self._snapshot.get("uncertain_writer"):
            notice = "Workspace writes are paused. Use Workspace settings after verifying the previous writer stopped."
            if (self._snapshot.get("writer_details") or {}).get("kind") == "file_edit":
                notice = "Workspace writes are paused. Check the interrupted file edit in Workspace settings."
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
        self.setup_button.setVisible(show_setup)
        self.composer.setPlaceholderText("Message the lead agent" if ready else "Write a local draft")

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
        lead = conversation.get("lead") if conversation else self._snapshot.get("default_lead")
        ready_ids = {item["id"] for item in self._ready_providers()}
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
            # Keep the saved lead visible while arrow keys skip unavailable choices.
            model = self.lead.model()
            for index, (_, provider_id) in enumerate(options):
                row = model.item(index)
                enabled = provider_id in ready_ids
                if row.isEnabled() != enabled:
                    row.setEnabled(enabled)
            index = self.lead.findData(lead or "")
            self.lead.setCurrentIndex(index)

        unavailable = lead and (lead not in self._providers or self._providers[lead].get("error"))
        minimum_length = 21 if unavailable else 13
        if self.lead.minimumContentsLength() != minimum_length:
            self.lead.setMinimumContentsLength(minimum_length)
        self.lead.setToolTip(self.lead.currentText() if unavailable else provider_name(self._providers, lead))
        live = self._conversation_has_live_runs(conversation)
        self.lead.setEnabled(
            bool(ready_ids) and not conversation.get("archived") and not live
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
                or (section == "usage" and self._usage_target != (self._snapshot.get("workspace"), provider))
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
            "account_tokens", "workspace_messages", "model_provider_capabilities", "config_requirements",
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
            self._show_error("The selected workspace or provider changed.")
            return None
        return self.backend.inspect(lead, section, reviewed_provider=target)

    def _show_chat_usage(self):
        if not self.conversation_id:
            return
        try:
            totals = self.backend.chat_usage(self.conversation_id)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Chat usage")
        layout = QVBoxLayout(dialog)
        report = QPlainTextEdit(dialog)
        report.setAccessibleName("Reported usage by provider for this chat")
        report.setReadOnly(True)
        report.setPlainText(chat_usage_text(totals))
        layout.addWidget(report)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(440, 360)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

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
                page_links=getattr(self.backend, "local_thread_links", None),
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
        if section == "usage":
            self._usage_target = (self._snapshot.get("workspace"), provider)

            def refresh_usage():
                if self._catalog is not dialog or not self.refresh():
                    return
                if self._catalog is dialog:
                    dialog.reload_usage(lambda: self.backend.inspect(lead, "usage"))

            dialog.usage_requested.connect(refresh_usage)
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
            snapshot = self._chat_snapshot()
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
            self.backend.edit(self.conversation_id, **self._settings_review(conversation), **changes)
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
            self._usage_target = None
        dialog.deleteLater()

    def _close_catalog(self):
        if self._catalog is not None:
            self._catalog.reject()

    def _refresh_actions(self, conversation, summary, worker_options):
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
        writer = self._snapshot.get("writer_details") or {}
        paused = bool(self._snapshot.get("uncertain_writer"))
        can_inspect = paused and writer.get("conversation") in self._conversations
        self.inspect_writer.setVisible(can_inspect)
        self.writer_run.setVisible(can_inspect)
        self.confirm_writer.setEnabled(paused)
        if writer.get("kind") == "file_edit":
            self.inspect_writer.setText("View original diff run…")
            self.confirm_writer.setText("Confirm interrupted file edit stopped…")
        else:
            self.inspect_writer.setText("View previous writer’s run…")
            self.confirm_writer.setText("Confirm previous writer stopped…")
        self.confirm_action.setEnabled(
            bool(self._uncertain_action().get("id")) and callable(getattr(self.backend, "confirm_action_stopped", None))
        )
        self.rename.setEnabled(bool(conversation))
        self.chat_usage.setEnabled(bool(conversation) and callable(getattr(self.backend, "chat_usage", None)))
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
        self.summarize.setVisible(not summary_blocked)
        self.inspect_reports.setVisible(bool(summary_blocked))
        self.inspect_reports.setToolTip(summary_blocked)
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
        can_view_output = conversation.get("has_command_output") or conversation.get("has_pending_capture")
        self.view_terminal.setVisible(capture_target is not None or bool(can_view_output))
        if self._command_output is not None:
            self._command_output.set_capture_available(self.capture_action.isVisible())
            self._command_output.set_run_statuses(self._runs)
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
        self.route_controls.setVisible(not self.lead.isHidden() and not live)
        self.enable_both.setVisible(
            (editable or not conversation) and not live and not conversation.get("both")
            and not conversation.get("native_fork_blocked") and bool(self._comparison_pair())
        )
        self.broadcast.setVisible(editable and not live and bool(conversation.get("both")))
        choices = ""
        if editable and not live and conversation.get("both") and not conversation.get("native_fork_blocked"):
            choices = worker_options_label(self._providers, worker_options)
        self.worker_choices.setText(choices)
        self.worker_choices.setVisible(bool(choices))
        self._update_send()

    def _conversation(self):
        return self._conversations.get(self.conversation_id, {})

    def _ready_providers(self):
        return [item for item in self._providers.values() if not item.get("error")]

    def _latest_thread(self):
        open_threads = (item for item in self._conversations.values() if not item.get("archived"))
        latest = max(open_threads, key=lambda item: item.get("updated", 0), default=None)
        return latest["id"] if latest else None

    def _select(self, identity, *, focus=None):
        switching = self.conversation_id != identity
        if switching and (not self._save_draft() or not self._save_model()):
            return False

        # A draft save or deferred lookup can outlast the request or dashboard row.
        if not self._focus_current(focus):
            return False
        if not switching:
            return True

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
        displayed_default = None
        if not self.conversation_id:
            displayed_default = self._snapshot.get("default_lead", "")
        self._create_draft("", displayed_default=displayed_default)

    def _open_terminal(self, *, run_dialog=None, run_id=None):
        conversation = self._conversation()
        if not conversation:
            return
        if run_dialog is not None:
            if run_dialog is not self._run_transcript or run_dialog.conversation != self.conversation_id:
                return
            run_id = run_dialog.run_id

        self._close_command_output()
        dialog = TerminalDialog(self, self.backend, conversation, self._providers, run_id=run_id)
        self._command_output = dialog
        dialog.transcript_requested.connect(self._show_output_transcript)
        dialog.return_to_chat.connect(self._return_from_output)
        dialog.activity_requested.connect(self._show_output_activity)
        dialog.alert_requested.connect(self._show_output_alert)
        dialog.stop_requested.connect(self._stop_output_run)
        dialog.set_run_statuses(self._runs)
        dialog.finished.connect(self._command_output_finished)
        dialog.set_capture_available(self.capture_action.isVisible())
        dialog.open_output()

    def _stop_output_run(self, run_id):
        dialog = self.sender()
        if dialog is None or dialog is not self._command_output or dialog.cid != self.conversation_id:
            return
        if dialog.runs.currentData() != run_id:
            return
        if any(run["id"] == run_id and self._can_cancel(run) for run in self._runs):
            self._perform(self.backend.cancel, run_id, include_workers=False)

    def _return_from_output(self):
        dialog = self.sender()
        if dialog is not None and dialog is self._command_output and dialog.cid == self.conversation_id:
            returning = QApplication.activeWindow() is dialog
            self._close_run_transcript()
            self._return_to_chat()
            if returning:
                self._restore_chat_keyboard()

    def _show_output_transcript(self, run_id):
        dialog = self.sender()
        if dialog is None or dialog is not self._command_output or dialog.cid != self.conversation_id:
            return
        if dialog.runs.currentData() != run_id:
            return
        returning = QApplication.activeWindow() is dialog
        self._close_command_output()
        if self._run_transcript is None or self._run_transcript.run_id != run_id:
            self._open_run_transcript(run_id)
        elif returning and self._run_transcript.isVisible() and not self._run_transcript.isMinimized():
            self._run_transcript.activateWindow()
            self._run_transcript.transcript.setFocus()

    def _show_output_activity(self, run_id):
        dialog = self.sender()
        if dialog is None or dialog is not self._command_output or dialog.cid != self.conversation_id:
            return
        self._focus_from_output((dialog.cid, run_id))

    def _show_output_alert(self, alert):
        dialog = self.sender()
        if dialog is None or dialog is not self._command_output or alert.conversation != self.conversation_id:
            return
        try:
            if isinstance(alert, ActiveFocus):
                current = self.backend.matches_active_link(*alert)
            else:
                current = self.backend.matches_alert(*alert)
        except BACKEND_ERRORS as error:
            self._show_error(f"Could not check the waiting request · {error}")
            return
        if not current:
            self.refresh()
            return
        self._focus_from_output(alert)

    def _focus_from_output(self, focus):
        self._pending_focus = focus
        self._close_command_output()
        self._close_run_transcript()
        self.refresh()

    def _command_output_finished(self):
        dialog = self.sender()
        if self._command_output is dialog:
            self._command_output = None
        dialog.deleteLater()

    def _close_command_output(self):
        if self._command_output is not None:
            self._command_output.reject()

    def _refresh_previews(self):
        self._retry_preview_lookup = False
        self._pending_diff_run = None
        self._clear_error("earlier_update")
        self._activity_previews = activity_previews(self._messages, self._providers)
        if not self._messages or not self._messages[0].get("has_earlier"):
            return
        visible = {item.kind for item in self._activity_previews}
        earlier = []
        for kind, lookup, preview in (
            ("plan", self.backend.latest_plan, plan_preview),
            ("diff", self.backend.latest_chat_diff, message_diff_preview),
        ):
            if kind in visible or (kind == "diff" and any(unavailable_diff(row) for row in self._messages)):
                continue
            try:
                row = lookup(self.conversation_id)
                # A new update can arrive between the page read and the lookup.
                if not row or row["first_sequence"] >= self._messages[0]["first_sequence"]:
                    continue
                earlier.append(preview(row, self._providers))
                if kind == "diff" and row["status"] in LIVE_STATUSES:
                    self._pending_diff_run = row["run"]
            except BACKEND_ERRORS as error:
                self._retry_preview_lookup = True
                self._show_lookup_error(str(error), source="earlier_update")
        earlier.sort(key=lambda item: item.sequence, reverse=True)
        self._activity_previews.extend(earlier)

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

    def _diff_write_notice(self):
        if self._snapshot.get("uncertain_writer"):
            return "Preview only. Writes are paused. Check the previous writer in Workspace settings."
        if self._snapshot.get("active_writer"):
            return "Preview only. Workspace writes are in use."
        if self._uncertain_action():
            return "Preview only. Check the interrupted provider action in Workspace settings."
        if self._snapshot.get("provider_change_active"):
            return "Preview only. Wait for the current provider change to finish."
        return ""

    def _worker_transcript_action(self, review):
        backend = self.backend
        conversation = self.conversation_id

        def open_transcript(parent, index):
            run_id = review.workers[index]
            report = review.reports[index]

            def load(cid, before=None):
                if self.backend is not backend or self.conversation_id != conversation or cid != conversation:
                    raise ValueError("The chat changed. Reopen the worker reports.")
                run = backend.selected_run(cid, run_id)
                if (
                    run["parent"] != review.parent or run["worker_number"] != report.worker
                    or run["provider"] != report.provider
                ):
                    raise ValueError("The worker changed. Reopen the reports.")
                return backend.messages(cid, before=before, run_id=run_id)

            dialog = EarlierMessages(
                parent, load, conversation, None, self._providers,
                run_title=f"Worker {report.worker} · {report.provider} · Local transcript",
                return_label="Return to reports",
            )
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()

        return open_transcript

    def _worker_patch_action(self, review):
        target = self._quote_target()
        if not target:
            return None
        backend = self.backend

        def open_patch(index, file_number=None, *, on_review_failure=None):
            run_id = review.workers[index]
            item = review.evidence[index]
            number = review.reports[index].worker

            def current_patch():
                if self.backend is not backend or self._quote_target() != target:
                    return []
                try:
                    run = backend.selected_run(target[1], run_id)
                    latest = backend.latest_run_diff(target[1], run_id)
                except BACKEND_ERRORS as error:
                    raise ValueError("Could not check the worker’s patch. Reopen the reports.") from error
                if (
                    run["parent"] != review.parent or run["worker_number"] != number
                    or run["provider"] != "codex" or run["status"] != "success" or run["read_only"]
                    or latest != (item.diff_sequence, item.diff_body)
                ):
                    return []
                title = f"Worker {number} · Codex · Reported diff"
                return [diff_preview(
                    title, item.diff_body, run_id, run["read_only"], run["status"], sequence=item.diff_sequence,
                )]

            try:
                if not self.refresh():
                    return None
                self._open_activity_previews(
                    worker_patch=current_patch, reported_file=file_number, on_review_failure=on_review_failure,
                )
                if not isinstance(review, SummaryReview) or not self.refresh() or not current_patch():
                    return None
                return backend.preview_summary(target[1])
            except BACKEND_ERRORS as error:
                self._show_error(str(error))
                return None

        return open_patch

    def _open_activity_previews(
        self, *, selected=0, run_dialog=None, worker_patch=None, reported_file=None, on_review_failure=None,
    ):
        current = worker_patch or partial(self._current_previews, run_dialog)
        previews = current()
        if not previews:
            if worker_patch:
                self._show_error("The worker or reported patch changed. Reopen the worker reports.")
            return
        target = self._quote_target()
        draft = self.composer.draft_text()

        def check_target(preview):
            if not self.refresh() or target != self._quote_target() or preview not in current():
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

        scope = None
        if target and run_dialog is not None and any(item.kind == "plan" for item in previews):
            try:
                run = self.backend.selected_run(target[1], run_dialog.run_id)
                scope = steering_scope(target[1], run, self._providers)
            except BACKEND_ERRORS as error:
                self._show_error(str(error))
                return

        def steer_revision(preview, instruction):
            if (
                not self.refresh() or target != self._quote_target() or preview not in current()
                or preview.source_run != scope.run_id or preview.sequence is None
            ):
                raise ValueError("The conversation or plan changed. Reopen the transcript.")
            run = self.backend.selected_run(scope.conversation, scope.run_id)
            if steering_scope(scope.conversation, run, self._providers) != scope:
                raise ValueError("The selected turn changed. Reopen the transcript.")
            self.backend.steer(
                scope.run_id, instruction, scope.status_revision, expected_plan_sequence=preview.sequence,
            )

        # Codex workers can supply diffs even when another provider leads.
        file_target = self._workspace_file_target(provider_id="codex")

        def check_file(preview):
            check_target(preview)
            if file_target != self._workspace_file_target(provider_id="codex"):
                raise ValueError("The workspace file provider changed. Reopen the preview.")

        def read_file(path, index, version, *, line=None, find=None, after=-1):
            reader = partial(
                self.backend.workspace_file_page, index=index, version=version, line=line, find=find, after=after,
            )
            return begin_file_read(reader, path)

        def edit_file(preview, number, reverse, hunk):
            check_target(preview)
            notice = self._diff_write_notice()
            if notice:
                raise ValueError(notice)
            args = (target[1], preview.writable_run, preview.body)
            section = selected_section(preview.body, number)
            candidate = workspace_candidate(Path(target[0]), section)
            workspace_path = None
            if section.action == "move_edit" and section.blobs and hunk is None:
                source, destination = section.paths(reverse)
                choice = dialog.choose_move_path(source, destination)
                if choice is None:
                    return None
                check_target(preview)
                if choice == destination:
                    workspace_path = destination
            elif candidate:
                choice = dialog.choose_file_path(section.path, candidate)
                if choice is None:
                    return None
                check_target(preview)
                if choice == candidate:
                    workspace_path = candidate

            def prepare(_):
                return self.backend.review_diff(
                    *args, number, reverse, hunk=hunk, workspace_path=workspace_path,
                    expected_sequence=preview.sequence,
                )

            def save():
                check_target(preview)
                notice = self._diff_write_notice()
                if notice:
                    raise ValueError(notice)
                return partial(self.backend.save_diff, *args)

            return prepare, save

        # Draft revisions follow the conversation. Steering stays with one live transcript.
        revision_action = None
        if scope:
            revision_action = steer_revision
        elif target and run_dialog is None and not worker_patch:
            revision_action = add_revision
        dialog = ActivityPreviewDialog(
            previews,
            self,
            add_quote=add_quote if target and not worker_patch else None,
            steering=scope,
            add_revision=revision_action,
            read_file=read_file if target and file_target else None,
            check_file=check_file,
            edit_file=edit_file if target else None,
            workspace=Path(target[0]) if target and file_target else None,
        )
        dialog.selector.setCurrentIndex(selected)
        if reported_file is not None:
            dialog.select_reported_file(reported_file)
            if dialog.files.currentIndex() != reported_file:
                dialog.deleteLater()
                raise ValueError("Could not match the reported file. Reopen the worker’s full patch.")
        dialog.edit_finished.connect(self.refresh)
        if on_review_failure is not None:
            dialog.edit_failed.connect(on_review_failure)
        dialog.set_write_notice(self._diff_write_notice())
        self._activity_dialog = dialog
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.composer.setFocus()
        finally:
            self._activity_dialog = None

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
        return conversation["id"], provider_id, self._snapshot["workspace"]

    def _open_file_search(self, *, force_read_only=False):
        if force_read_only and not self.read_only_reference.isEnabled():
            return
        target = self._workspace_file_target()
        if target is None:
            return
        if self._file_search is not None:
            if force_read_only != self._file_search_read_only:
                self._show_error("Close the current file search before switching access modes.")
                return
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
                force_read_only or self._snapshot.get("active_writer") or self._snapshot.get("uncertain_writer")
                or self._is_read_only_fork(self._conversation())
            )
            reviewed = self.backend.file_reference_target(target[0], path, read_only=read_only)
            if reviewed.draft != draft or reviewed.provider.id != target[1] or reviewed.workspace != Path(target[2]):
                raise ValueError("The workspace, draft or lead changed. Reopen file search.")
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
        self._file_search_read_only = force_read_only
        if force_read_only:
            dialog.setWindowTitle(f"{dialog.windowTitle()} · Read-only")
        self._file_search_target = target
        dialog.finished.connect(lambda _: self._file_search_finished(dialog))
        dialog.show()

    @staticmethod
    def _confirm_file_reference(dialog, target):
        mode = "read-only" if target.read_only else "workspace write"
        history = f"Resume thread {target.history.thread}" if target.history.thread else "New thread"
        description = (
            f"{target.provider.name} · {mode} · {history}\n"
            f"{workspace_review_label(target.workspace)}\n"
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
        backend = self.backend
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
            if dialog.selected_diff is not None:
                try:
                    self._open_matched_diff(backend, hit, dialog.selected_diff)
                except BACKEND_ERRORS as error:
                    return str(error)
            elif dialog.selected_run and self.conversation_id == dialog.conversation:
                self._open_run_transcript(dialog.selected_run)
        finally:
            dialog.deleteLater()
        return ""

    def _open_matched_diff(self, backend, hit, matched):
        def current_patch():
            if self.backend is not backend or self.conversation_id != hit.conversation:
                raise ValueError("The chat changed. Reopen the search result.")
            page = backend.messages(hit.conversation, before=hit.sequence + 1, run_id=hit.run)
            if not page:
                raise ValueError("The matched diff is no longer available.")
            message = page[-1]
            if (
                message["first_sequence"] != hit.sequence or message["run"] != hit.run
                or message["text"] != matched["text"] or message["read_only"] != matched["read_only"]
                or message.get("worker_number") != hit.worker_number
            ):
                raise ValueError("The matched diff changed. Search again.")
            return [message_diff_preview(message, self._providers, label=f"Matched diff #{hit.sequence}")]

        if not self.refresh():
            raise ValueError("Could not refresh the chat. Reopen the search result.")
        self._open_activity_previews(worker_patch=current_patch)

    def _refresh_draft(self, conversation):
        lead = conversation.get("lead")
        if self._draft_conversation == self.conversation_id and self._draft_lead and lead != self._draft_lead:
            # Handoff can finish before autosave. Keep the current editor text.
            self.composer.document().clearUndoRedoStacks()
            cursor = self.composer.textCursor()
            cursor.clearSelection()
            self.composer.setTextCursor(cursor)
        self._draft_lead = lead
        if not self._draft_pending:
            self._load_draft(conversation.get("draft") or "")

    def _load_draft(self, draft):
        self._saved_draft = draft
        self.keep_draft.hide()
        # Identical text can still carry another chat's selection and undo history.
        if self._draft_conversation == self.conversation_id and draft == self.composer.draft_text():
            return

        with QSignalBlocker(self.composer):
            self.composer.setPlainText(draft)
        self._draft_conversation = self.conversation_id

    def _draft_changed(self):
        if self.conversation_id:
            self._draft_pending = True
            self._draft_timer.start()
        self._update_send()

    def _keep_conflicting_draft(self):
        if not self._draft_pending or not self._save_model():
            return
        try:
            identity = self.backend.create(
                draft=self.composer.draft_text(),
                displayed_default=self._conversation().get("lead", ""),
            )
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        self._draft_timer.stop()
        self._draft_pending = False
        self.keep_draft.hide()
        self.flash.hide()
        if not self._open_thread(identity):
            self._show_error("Your draft was saved in a new chat. Open it from Chats.")

    def _save_draft(self):
        if not self._draft_pending or not self.conversation_id:
            return True

        self._draft_timer.stop()
        draft = self.composer.draft_text()
        try:
            self.backend.edit(self.conversation_id, draft=draft, expected_draft=self._saved_draft)
        except DraftConflict as error:
            self.keep_draft.show()
            self._show_error(str(error))
            return False
        except BACKEND_ERRORS as error:
            self._show_error(f"Draft could not be saved · {error}")
            return False

        conversation = self._conversation()
        if conversation:
            conversation["draft"] = draft
        self._saved_draft = draft
        self.keep_draft.hide()
        self._draft_pending = False
        if self.flash.text().startswith("Draft could not be saved"):
            self.flash.hide()
        return True

    @staticmethod
    def _settings_review(conversation):
        return {
            "expected_route": (conversation["id"], conversation["lead"], conversation.get("routing_revision", 0)),
            "expected_settings": (conversation.get("models", {}).copy(), conversation.get("reasoning", {}).copy()),
        }

    def _mark_model_dirty(self, _):
        if not self._model_dirty:
            conversation = self._conversation()
            self._model_edit_base = conversation.get("models", {}).get(conversation.get("lead"), "")
        self._model_dirty = True

    def _discard_model_edit(self):
        if not self._model_dirty:
            return
        self._model_dirty = False
        if self.flash.text().startswith("Model could not be saved"):
            self.flash.hide()
        if not self.refresh():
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
        if choices.get(lead, "") != self._model_edit_base:
            self._show_error("Model could not be saved · The saved model changed. Press Escape in Model to reload it.")
            return False
        model = self.model.text().strip()
        if model:
            choices[lead] = model
        else:
            choices.pop(lead, None)

        try:
            self.backend.edit(self.conversation_id, models=choices, **self._settings_review(conversation))
        except BACKEND_ERRORS as error:
            self._show_error(f"Model could not be saved · {error}")
            return False

        conversation["models"] = choices
        self._model_dirty = False
        if self.flash.text().startswith("Model could not be saved"):
            self.flash.hide()
        return True

    def _label_lead_send(self, conversation, lead, read_only_fork):
        def ambiguous_recipient(text):
            normalized = text.strip().rstrip(".… ").casefold()
            return not normalized or normalized == "both" or not text.isprintable()

        identifier = conversation.get("lead")
        name = provider_name(self._providers, identifier)
        recipient_name = name
        if identifier and ambiguous_recipient(lead.get("name") or name):
            recipient_name = f"the lead ({identifier})"
        label = "Send"
        if read_only_fork:
            description = f"Review a message for {recipient_name} in separate writable history"
        elif identifier:
            description = f"Send only to {recipient_name}"
            if conversation.get("both") and lead and not lead.get("error"):
                # Keep the primary action compact beside Send to both. A
                # duplicated display name is only useful together with its ID.
                metrics = self.send.fontMetrics()
                recipient = recipient_name.strip()
                if (
                    recipient_name != lead.get("name")
                    or metrics.horizontalAdvance(recipient) > 110
                ):
                    recipient = identifier
                if ambiguous_recipient(recipient) or metrics.horizontalAdvance(recipient) > 110:
                    recipient = "lead"
                label = f"Send to {recipient}"
        else:
            description = "Choose a lead before sending"
        self._separate_history = read_only_fork
        if read_only_fork:
            self._fit_history_label(self.composer_actions.layout().contentsRect().width())
        else:
            self.send.setText(label.replace("&", "&&"))
        self.send.setAccessibleName(description)
        self.send.setToolTip(f"{description} (Ctrl+Enter)")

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
        self._label_lead_send(conversation, lead, read_only_fork)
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
        self.read_only_image.setText("Choose images…" if supports_images else "Choose image…")
        offer_context = supports_read_only and not read_only_available
        references = {"workspace_files", "file_reference"}.issubset(capabilities)
        for action, supported in (
            (self.read_only_reference, references),
            (self.read_only_image, supports_image),
            (self.read_only_clipboard, supports_image),
            (self.send_read_only_skill, supports_skill),
        ):
            action.setVisible(offer_context and supported)
            action.setEnabled(offer_context and supported and ready)
        menu = self.read_only_context.menuAction()
        menu.setVisible(offer_context and (references or supports_image or supports_skill))
        menu.setEnabled(ready)
        target = self._skill_target
        if target is not None and (self._model_dirty or self._skill_send_target(read_only=target.read_only) != target):
            self._close_skill_picker()
        both = self._broadcast_providers()
        issues = self._broadcast_issues(both)
        self.broadcast.setEnabled(ready and bool(both) and not issues)
        help_text = "Review a message for both providers" if both else "Choose an available lead for this chat."
        self.broadcast.setToolTip(issues or comparison_requirement(self._ready_providers()) or help_text)
        self._refresh_selection_actions()

    def _refresh_selection_actions(self):
        selected = self.composer.textCursor().hasSelection()
        self.read_only_selection.setVisible(self.read_only_action.isVisible())
        self.read_only_selection.setEnabled(self.read_only_action.isEnabled() and selected)
        self.compare_selection.setVisible(not self.broadcast.isHidden())
        self.compare_selection.setEnabled(self.broadcast.isEnabled() and selected)

    def _draft_selection(self):
        return normalize_editor_text(self.composer.textCursor().selection().toRawText())

    def _outbound(self):
        model = "" if self.model.isHidden() else self.model.text().strip()
        prompt = self.composer.draft_text()
        return self.conversation_id, self._conversation().get("lead"), prompt, model

    def _send_target(self, button):
        # A dashboard link or poll can replace the editor contents between
        # press and release. Compare the revision without retaining draft text.
        conversation = self._conversation()
        lead = conversation.get("lead")
        return (
            button, self._routing_target(), self.composer.document().revision(), self.model.text(),
            conversation.get("reasoning", {}).get(lead, ""), self.capture_output.isChecked(),
        )

    def _writable_history(self):
        try:
            return self.backend.review_history(self.conversation_id, self._conversation()["lead"], read_only=False)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return None

    def _remember_send(self, button):
        self._pressed_send = None
        target = self._send_target(button)
        history = None
        if button is self.send:
            history = self._writable_history()
            if history is None:
                return
        self._pressed_send = target, history

    def _finish_send(self, button, action, checked=False):
        pressed = self._pressed_send
        self._pressed_send = None
        if pressed is None:
            return
        target, history = pressed
        if target != self._send_target(button):
            self._show_error("The chat, message or settings changed. Review the message before sending.")
            return
        if button is self.send:
            action(history)
        else:
            action()

    def _send(self, history=None):
        if not self.send.isEnabled():
            return
        outbound = self._outbound()
        # Buttons bind on press. A keyboard shortcut dispatches in one step.
        if history is None:
            history = self._writable_history()
            if history is None:
                return
        lead_route = (outbound[1], self._conversation().get("routing_revision", 0))
        settings = (outbound[3], self._conversation().get("reasoning", {}).get(outbound[1], ""))
        if self._is_read_only_fork(self._conversation()):
            if not self._save_draft():
                return
            capture = self.capture_output.isChecked()
            route = "New writable thread"
            if history.thread:
                route = f"Resume writable thread · {history.thread}"
            name = provider_name(self._providers, outbound[1], include_id=True)
            description = (
                f"Send only to {name}. This starts a provider call.\n"
                f"Workspace · {self._snapshot['workspace']}\n"
                f"{route}\nModel · {settings[0] or 'Provider default'}\n"
                f"Reasoning · {settings[1] or 'Provider default'}\n"
                f"Command output · {'Collect for this send' if capture else 'Off'}\n"
                "Regular Send uses a separate provider history with workspace write access. "
                "Use Send read-only to continue the fork."
            )
            if not confirm_text(self, "Send to separate history", description, outbound[2], "Send to separate history"):
                return
            if not self.refresh() or not self._check_new_turn_allowed():
                return
            if (
                outbound != self._outbound() or not self.send.isEnabled()
                or capture != self.capture_output.isChecked()
                or not self._is_read_only_fork(self._conversation())
            ):
                self._show_error("The draft, provider or output choice changed. Review the message again.")
                return
        self._submit(
            outbound, False, expected_lead_route=lead_route, expected_lead_settings=settings,
            expected_writable_history=history,
        )

    @staticmethod
    def _is_read_only_fork(conversation):
        return (
            conversation.get("native_fork_mode") == "read_only"
            and conversation.get("native_fork_provider") == conversation.get("lead")
        )

    def _review_retry(self, run_id):
        if not self.refresh() or not self._check_new_turn_allowed():
            return
        if self._can_retry_read_only(run_id):
            self._send_read_only(retry_run=run_id)
        else:
            self._show_error("Check the current lead, settings and failed run before retrying.")

    def _can_retry_read_only(self, run_id):
        chat = self._conversation()
        lead = self._providers.get(chat.get("lead"), {})
        return (
            self.composer.isEnabled() and self.run_panel.selected_run_id() == run_id
            and self.run_panel.retry_text.isVisible() and self.run_panel.retry_text.isEnabled()
            and not self._unsupported_provider_settings(chat, lead)
        )

    def _send_read_only(self, *, selection_only=False, retry_run=""):
        selection = self._draft_selection()
        if selection_only and not selection.strip():
            self._show_error("Select text in the message box to send read-only.")
            return
        if not retry_run and not self.read_only_action.isEnabled():
            return
        if not self._save_draft() or not self._save_model():
            return

        outbound = self._outbound()
        capture = self.capture_output.isChecked()
        if selection != self._draft_selection():
            self._show_error("The selection changed. Review the message again.")
            return
        try:
            if retry_run:
                target = self.backend.read_only_target(outbound[0], capture=capture, retry_run=retry_run)
                if target.source_draft != outbound[2]:
                    raise ValueError("The saved draft changed. Review the retry again.")
            elif selection_only:
                target = self.backend.read_only_target(outbound[0], capture=capture, selection=selection)
                if target.source_draft != outbound[2]:
                    raise ValueError("The saved draft changed. Review the selection again.")
            else:
                target = self.backend.read_only_target(outbound[0], capture=capture)
                if target.draft != outbound[2]:
                    raise ValueError("The saved draft changed. Review the message again.")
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
        recipient = f"Send only to {target.provider.name} ({target.provider.id})."
        details = (
            f"{workspace_review_label(target.workspace)}\n"
            f"{route}\nModel · {target.model or 'Provider default'}\n"
            f"Reasoning · {target.reasoning or 'Provider default'}\n"
            f"Command output · {'Collect for this send' if capture else 'Off'}\n"
            f"{tools} Regular Send uses a separate writable history."
        )
        description = f"{recipient} This starts a provider call.\n{details}"
        title = "Send to lead in read-only mode"
        action = "Send read-only"
        options = {}
        if retry_run:
            title = "Retry failed prompt · Text only"
            reminder = (
                "Check what already ran before starting another billable call. "
                "All text below is sent again, including paths and pasted file contents. "
                "Images, skills and file annotations are excluded from the new message. "
            )
            if target.history.thread:
                reminder += "The resumed thread may still contain earlier attachments and instructions. "
            description = f"{recipient} {reminder}Your current draft stays in the message box.\n\n{details}"
            action = "Retry text read-only"
        elif selection_only:
            description += "\nOnly the selected text below will be sent. The full draft stays in the message box."
            action = "Send selection read-only"
        elif selection.strip() and selection != outbound[2]:
            description += "\nThe full draft will be sent, including text outside your selection."
            action = "Send full draft read-only"
            options["edit_label"] = "Review selection only…"
        approved = confirm_text(self, title, description, target.draft, action, **options)
        if approved is False:
            return
        if not self.refresh() or not self._check_new_turn_allowed():
            return

        lead = self._providers.get(outbound[1], {})
        if (
            outbound != self._outbound()
            or selection != self._draft_selection()
            or capture != self.capture_output.isChecked()
            or (not retry_run and not self.read_only_action.isEnabled())
            or (retry_run and not self._can_retry_read_only(retry_run))
            or lead.get("error")
            or "read_only" not in lead.get("capabilities", ())
            or any(run["status"] in LIVE_STATUSES for run in self._runs)
        ):
            self._show_error("The draft or provider selection changed. Review the message again.")
            return

        if approved is None:
            if "edit_label" in options:
                self._send_read_only(selection_only=True)
            return
        if selection_only or retry_run:
            outbound = (outbound[0], outbound[1], target.draft, outbound[3])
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
            workspace=Path(snapshot["workspace"]), state_dir=self.backend.provider_state_dir(lead_id),
        ), provider

    def _send_image(self, *, read_only=None):
        action = self.read_only_image if read_only else self.send_image
        if action.isEnabled():
            provider = self._providers.get(self._conversation().get("lead"), {})
            self._send_image_selection(multiple="images" in provider.get("capabilities", ()), read_only=read_only)

    def _review_clipboard_image(self, *, read_only=None):
        action = self.read_only_clipboard if read_only else self.clipboard_image
        if action.isEnabled():
            self._send_image_selection(multiple=False, clipboard=True, read_only=read_only)

    def _send_image_selection(self, *, multiple, clipboard=False, read_only=None):
        if not self._save_model() or self._model_dirty or not self._save_draft():
            return
        try:
            target, provider = self._image_target(
                self._chat_snapshot(), read_only=read_only, require_multiple=multiple,
            )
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
                if not confirm_image(self, attachments[0], target, name):
                    return
            else:
                attachments = confirm_images(self, attachments, target, name)
                if not attachments:
                    return

            current, _ = self._image_target(
                self._chat_snapshot(), read_only=target.read_only, require_multiple=multiple,
            )
            if current != target or self._model_dirty:
                raise ValueError("The workspace, draft, thread or provider settings changed. Review the image and message again.")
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
            state_dir=self.backend.provider_state_dir(lead),
        )

    def _open_skill_picker(self, *, read_only=None):
        action = self.send_read_only_skill if read_only else self.send_skill
        if not action.isEnabled():
            return
        if self._skill_picker is not None:
            if self._skill_target != self._skill_send_target(read_only=read_only):
                self._close_skill_picker()
            else:
                self._skill_picker.raise_()
                self._skill_picker.activateWindow()
                return
        identity = self.conversation_id
        if not self.refresh() or identity != self.conversation_id:
            return
        target = self._skill_send_target(read_only=read_only)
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
        if target.read_only:
            dialog.setWindowTitle(f"{dialog.windowTitle()} · Read-only")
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
            self._show_error(
                "The workspace, provider history, draft or provider settings changed. "
                "Choose the skill and review the message again."
            )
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
            workspace=Path(target.workspace), state_dir=target.state_dir,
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
            f"{skill_lines}\n{workspace_review_label(target.workspace)}\n"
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

    def _comparison_pair(self):
        conversation = self._conversation()
        lead = conversation.get("lead") if conversation else self._snapshot.get("default_lead")
        providers = self._ready_providers()
        if comparison_requirement(providers):
            return ()
        identifiers = [item["id"] for item in providers]
        if lead not in identifiers:
            return ()
        identifiers.remove(lead)
        return lead, identifiers[0]

    def _broadcast_providers(self):
        conversation = self._conversation()
        if not conversation.get("both") or not self._comparison_pair():
            return ()
        providers = self._ready_providers()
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

    def _comparison_history(self, backend, role, history, parent):
        self._review_turn_history(backend, role, history, parent, read_only=True, comparison=True)

    def _review_turn_history(self, backend, role, history, parent, *, read_only, comparison=False):
        access = "read-only" if read_only else "writable"
        changed = "The lead history changed. Reopen the worker reports."
        if comparison:
            changed = "The comparison changed. Review both providers again."

        def load(cid, before=None):
            if (
                self.backend is not backend or self.conversation_id != cid or cid != history.conversation
                or backend.review_history(cid, history.provider, read_only=read_only) != history
            ):
                raise ValueError(changed)
            run = backend.selected_run(cid, history.latest_run)
            if run["provider"] != history.provider or run["parent"] or bool(run["read_only"]) != read_only:
                raise ValueError(f"The {access} turn changed. {changed}")
            return backend.messages(cid, before=before, run_id=history.latest_run)

        dialog = EarlierMessages(
            parent, load, history.conversation, None, self._providers,
            run_title=f"{role} · {history.provider} · Last local {access} turn",
            return_label="Return to comparison" if comparison else "Return to reports",
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _broadcast(self, *, selection_only=False):
        if not self.broadcast.isEnabled():
            return
        selection = self._draft_selection()
        if selection_only and not selection.strip():
            self._show_error("Select text in the message box to compare.")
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
        if selection != self._draft_selection():
            self._show_error("The selection changed. Review the message again.")
            return
        try:
            if selection_only:
                reviewed = self.backend.broadcast_target(
                    identity, capture=self.capture_output.isChecked(), selection=selection,
                )
                if reviewed.source_draft != outbound[2]:
                    raise ValueError("The saved draft changed. Review the selection again.")
            else:
                reviewed = self.backend.broadcast_target(identity, capture=self.capture_output.isChecked())
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        if reviewed.lead.provider.id != outbound[1]:
            self._show_error("The lead changed. Review both providers again.")
            return
        scope = "Both receive all text below, including any file contents added to the draft."
        prompt = outbound[2]
        title = "Send to both providers"
        action = "Send to both"
        review_options = {}
        if selection_only:
            scope = "Both receive only the selected text below. The full draft stays in the message box."
            prompt = selection
            title = "Send selection to both providers"
        elif selection.strip() and selection != prompt:
            scope = "Both receive the full draft, including file contents and text outside your selection."
            title = "Send full draft to both providers"
            action = "Send full draft to both"
            review_options["edit_label"] = "Review selection only…"
        description = (
            "This starts two billable calls. Each provider uses its own read-only history. "
            f"{scope}\n"
            f"Workspace · {reviewed.lead.workspace}\n\n"
            f"{self._comparison_scope('Lead', reviewed.lead, reviewed.capture)}\n\n"
            f"{self._comparison_scope('Peer', reviewed.peer, False)}"
        )
        histories = []
        for role, target in (("Lead", reviewed.lead), ("Peer", reviewed.peer)):
            if target.history.latest_run:
                inspect = partial(self._comparison_history, self.backend, role, target.history)
                histories.append((role, inspect))
        if histories:
            description += (
                "\n\nLast turns show local read-only attempts, including failed or unsent ones. "
                "The provider’s retained history may differ. Viewing a turn adds nothing to the message."
            )
            review_options["histories"] = histories
        approved = confirm_text(self, title, description, prompt, action, **review_options)
        if approved is False:
            return

        if not self.refresh():
            return
        current_targets = self._broadcast_providers()
        if (
            outbound != self._outbound() or targets != current_targets or not self.broadcast.isEnabled()
            or reviewed.capture != self.capture_output.isChecked()
            or selection != self._draft_selection()
        ):
            issue = self._broadcast_issues(current_targets)
            self._show_error(issue or "The draft or provider selection changed. Review the message again.")
            return

        if approved is None:
            if "edit_label" in review_options:
                self._broadcast(selection_only=True)
            return
        if selection_only:
            outbound = (identity, outbound[1], prompt, outbound[3])
        self._submit(outbound, True, expected_broadcast=reviewed)

    def _submit(
        self, outbound, broadcast, read_only=False, *, image=None, images=None,
        expected_image_route=None, expected_read_only=None, expected_broadcast=None, expected_lead_route=None,
        expected_lead_settings=None, expected_writable_history=None,
    ):
        conversation_id, lead, prompt, model = outbound
        keep_source_draft = getattr(expected_broadcast or expected_read_only, "source_draft", None) is not None
        if not self._check_new_turn_allowed() or not self._save_model():
            return

        # The writable history check also compares the exact persisted draft.
        if expected_writable_history is not None and not self._save_draft():
            return

        try:
            send_options = {}
            if expected_lead_route is not None:
                send_options["expected_lead_route"] = expected_lead_route
                send_options["expected_lead_settings"] = expected_lead_settings
                send_options["expected_draft"] = self._saved_draft
            if expected_writable_history is not None:
                send_options["expected_writable_history"] = expected_writable_history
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
        except DraftConflict as error:
            self.keep_draft.setVisible(self._draft_pending)
            self._show_error(str(error))
            return
        except PartialStartError as error:
            if "capture_output_from" in send_options:
                self.capture_output.setChecked(False)
            if not keep_source_draft:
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
        if not keep_source_draft:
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

    def _edit_thread(self, reviewed, **values):
        if self.conversation_id != reviewed["id"]:
            self._show_error("The selected conversation changed. Review it again.")
            return
        expected = (reviewed["id"], reviewed["title"], reviewed.get("routing_revision", 0))
        self._perform(self.backend.edit, reviewed["id"], expected_thread=expected, **values)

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

    def _create_draft(self, text, *, lead=None, displayed_default=None, comparison_pair=None):
        if not self._save_draft() or not self._save_model():
            return
        try:
            identity = self.backend.create(
                draft=text, lead=lead, displayed_default=displayed_default, comparison_pair=comparison_pair,
            )
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        self.flash.hide()
        if not self._open_thread(identity) or self.conversation_id != identity:
            self._show_error("The chat was created but could not be opened. Check Chats before creating another.")
            return
        self.composer.setFocus()

    def _review_retention(self):
        try:
            saved_days = self.backend.retention_days()
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        days, accepted = QInputDialog.getInt(
            self,
            "Review archived chat cleanup",
            "Days since the last update to an archived chat\n"
            "This workspace remembers the filter.\n"
            "Deletion requires separate confirmation.",
            value=saved_days,
            minValue=1,
            maxValue=36500,
        )
        if not accepted:
            return

        try:
            candidates = self.backend.review_retention(days, expected_days=saved_days)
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
        reviewed = self._settings_review(conversation)
        if not self._perform(self.backend.edit, self.conversation_id, reasoning=values, **reviewed):
            self.refresh()

    def _remember_writer(self):
        self._pressed_writer = self._snapshot.get("uncertain_writer")

    def _open_pressed_writer(self):
        reservation = self._pressed_writer
        self._pressed_writer = None
        if not reservation or not self.refresh():
            return
        if reservation != self._snapshot.get("uncertain_writer"):
            self._show_error("The previous writer changed. Check Workspace settings again.")
            return
        self._inspect_writer()

    def _inspect_writer(self):
        reservation = self._snapshot.get("uncertain_writer")
        details = self._snapshot.get("writer_details") or {}
        conversation = details.get("conversation")
        source = details.get("source_run") or reservation
        if not reservation or conversation not in self._conversations:
            return

        try:
            self.backend.selected_run(conversation, source)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        if not self._open_thread(conversation):
            return
        if self._snapshot.get("uncertain_writer") != reservation or self.conversation_id != conversation:
            self._show_error("The previous writer changed. Check Workspace settings again.")
            return
        self._open_run_transcript(source)

    def _confirm_writer_stopped(self):
        run_id = self._snapshot.get("uncertain_writer")
        if not run_id:
            return

        details = self._snapshot.get("writer_details") or {}
        provider = details.get("provider") or "Unavailable"
        conversation = details.get("conversation") or "Unavailable"
        started = details.get("started") or "Unavailable"
        if details.get("kind") == "file_edit":
            title = "Confirm interrupted file edit stopped"
            description = (
                "Verify that Dockpipe Files has stopped and inspect the affected files before allowing "
                "new workspace writes. A move may have finished without the content update. "
                "Releasing the pause will not retry or undo the edit.\n\n"
                f"Source run: {details.get('source_run') or 'Unavailable'}\nFile operation: {run_id}"
            )
        else:
            title = "Confirm previous writer stopped"
            role = "worker run" if details.get("kind") == "worker" else "run"
            description = (
                f"Verify that the provider process and any commands it started for {role} {run_id} have stopped "
                "before allowing new workspace writes. Check the workspace for partial changes.\n\n"
                "Releasing the pause does not resend the prompt or confirm the outcome. "
                "The original provider thread may still be unable to resume.\n\n"
                f"Provider ID: {provider}"
            )
        description += f"\nConversation ID: {conversation}\nStarted (UTC): {started}"
        if self._confirm(title, description, "Release workspace writes"):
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

    def _routing_target(self):
        chat = self._conversation()
        return self.conversation_id, chat.get("lead"), chat.get("routing_revision", 0)

    def _handoff_details(self, candidate):
        chat = self._conversation()
        provider = self._providers.get(candidate)
        if not provider or provider.get("error"):
            raise ValueError("The available providers changed. Review the handoff again.")
        current = provider_name(self._providers, chat["lead"])
        name = provider_name(self._providers, candidate)
        settings = requested_settings_label(
            chat.get("models", {}).get(candidate, ""), chat.get("reasoning", {}).get(candidate, ""),
        )
        writable = self.backend.review_history(chat["id"], candidate, read_only=False)
        read_only = self.backend.review_history(chat["id"], candidate, read_only=True)
        writable_label = "Saved thread" if writable.thread else "No saved thread"
        read_only_label = "Saved thread" if read_only.thread else "No saved thread"
        description = (
            f"Change the lead for this chat from {current} to {name}?\n\n"
            f"{settings}\nWritable · {writable_label}\nRead-only · {read_only_label}\n\n"
            "The current draft stays here. Changing leads clears the text selection and undo history. "
            "Each provider keeps its own thread. "
            "Review the draft and any context before sending to the new lead."
        )
        return description, (writable, read_only)

    def _apply_routing(self, target, *, expected_pair=None, handoff=None, **changes):
        if not self.refresh():
            return
        if target != self._routing_target() or self._conversation().get("archived"):
            self._show_error("The chat or routing settings changed. Review the change again.")
            return
        if expected_pair is not None and expected_pair != self._comparison_pair():
            self._show_error("The available providers changed. Review the choice again.")
            return
        if handoff is not None:
            try:
                if self._handoff_details(changes["lead"]) != handoff:
                    raise ValueError("The incoming lead or settings changed. Review the handoff again.")
            except BACKEND_ERRORS as error:
                self._show_error(str(error))
                return
        if "lead" in changes and not self._save_model():
            return
        if handoff is not None:
            changes["expected_lead_histories"] = handoff[1]
            changes["expected_settings"] = self._settings_review(self._conversation())["expected_settings"]
        return self._perform(self.backend.edit, target[0], expected_route=target, **changes)

    def _change_lead(self, index):
        candidate = self.lead.itemData(index)
        conversation = self._conversation()
        target = self._routing_target()
        previous = target[1]
        if candidate == previous:
            return

        provider = self._providers.get(candidate, {})
        self._refresh_route(conversation, self._providers.get(previous, {}))
        if not provider or provider.get("error"):
            return
        if not conversation:
            self._create_draft("", lead=candidate)
            return

        handoff = None
        if previous:
            try:
                handoff = self._handoff_details(candidate)
            except BACKEND_ERRORS as error:
                self._show_error(str(error))
                return
            if not self._confirm("Hand off conversation", handoff[0], "Change lead"):
                return

        self._apply_routing(target, lead=candidate, handoff=handoff)

    def _rename_thread(self):
        reviewed = self._conversation().copy()
        if not reviewed:
            return
        title, accepted = QInputDialog.getText(
            self,
            "Rename conversation",
            "Conversation title",
            text=reviewed["title"],
        )
        if accepted and title.strip():
            self._edit_thread(reviewed, title=title.strip())

    def _toggle_archive(self):
        reviewed = self._conversation().copy()
        if not reviewed:
            return
        archived = bool(reviewed.get("archived"))
        if archived or (self._save_draft() and self._save_model()):
            self._edit_thread(reviewed, archived=not archived)

    def _delete_thread(self):
        identity = self.conversation_id
        if identity is None:
            return
        draft = self.composer.draft_text()
        # Keep the pending autosave from invalidating its own confirmation.
        self._draft_timer.stop()
        try:
            reviewed = self.backend.preview_delete(identity)
            if not self._confirm(
                "Delete local conversation",
                f"Delete “{reviewed['title']}” from this workspace?\n\n"
                "This removes the local transcript, draft and session references. "
                "Provider records are managed separately.",
                "Delete locally",
            ):
                return
            if self.conversation_id != identity or self.composer.draft_text() != draft:
                self._show_error("The selected conversation or draft changed. Review the deletion again.")
                return
            self.backend.delete(identity, expected=reviewed)
            self._draft_pending = False
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        finally:
            if self.conversation_id == identity and self._draft_pending:
                self._draft_timer.start()

        self._draft_timer.stop()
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

    def _enable_both(self):
        if self.enable_both.isHidden() or not self._comparison_pair():
            return
        self._toggle_dual()

    def _toggle_dual(self):
        target = self._routing_target()
        if self._conversation().get("both"):
            self._apply_routing(target, both=False)
            return

        pair = self._comparison_pair()
        if pair:
            lead, peer = (provider_name(self._providers, identifier) for identifier in pair)
            description = (
                f"{lead} stays the lead. Regular Send goes only to {lead}. "
                f"Send to both lets you review two billable read-only calls to {lead} and {peer}. "
                "You can also review worker tasks for either provider. Enabling sends nothing."
            )
        else:
            description = (
                "The lead remains the default recipient. Eligible providers can accept worker tasks. "
                "Send to both requires exactly two available providers, both with read-only support."
            )
        if not self._confirm("Enable multiple providers", description, "Enable"):
            return
        if not target[0]:
            if not pair or not self.refresh():
                return
            if self.conversation_id or pair != self._comparison_pair():
                self._show_error("The chat or providers changed. Review the choice again.")
                return
            self._create_draft("", displayed_default=pair[0], comparison_pair=pair)
        elif self._apply_routing(target, expected_pair=pair, both=True) and target[0] == self.conversation_id:
            self.composer.setFocus()

    def _restore_prompt(self):
        if not self.retry.isEnabled():
            return
        source = self._quote_target()
        last_prompt = self._last_prompt
        draft = self.composer.draft_text()
        if draft and not self._confirm(
            "Replace draft",
            "Replace the current draft with the last prompt text? "
            "Choose images and skills again if needed. Check what ran before sending again.",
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

    def _remember_stop_all(self):
        active = {run["id"] for run in self._runs if self._can_cancel(run)}
        self._pressed_stop_all = self.conversation_id, active

    def _stop_all(self):
        pressed = self._pressed_stop_all
        self._pressed_stop_all = None
        if not pressed or pressed[0] != self.conversation_id:
            return

        # A refresh can replace a finished turn while the button is down.
        runs = [run for run in self._runs if run["id"] in pressed[1] and self._can_cancel(run)]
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

    def _steer_images(self, run_id, text, expected_revision, *, clipboard=False):
        target = self.backend.image_steer_target(run_id, text)
        if target.status_revision != expected_revision:
            raise ValueError("The selected run changed. Review your instructions again.")
        if target.conversation != self.conversation_id:
            raise ValueError("The active conversation changed. Select the run again.")
        if clipboard:
            attachments = (load_clipboard_image(),)
        else:
            paths, _ = QFileDialog.getOpenFileNames(
                self, "Choose one to four images", "", "PNG and JPEG images (*.png *.jpg *.jpeg)"
            )
            if not paths:
                return
            attachments = load_images(paths)
        attachments = confirm_images(self, attachments, target, target.provider_name)
        if not attachments:
            return
        if target.conversation != self.conversation_id:
            raise ValueError("The active conversation changed. Select the run again.")
        self.backend.steer_images(target, [attachment.data_url for attachment in attachments])

    def _run_action(self, operation, args):
        actions = {
            "cancel_run": partial(self.backend.cancel, include_workers=False),
            "cancel_tree": self.backend.cancel,
            "decide": self.backend.decide,
            "steer": self.backend.steer,
            "steer_images": self._steer_images,
            "steer_clipboard": partial(self._steer_images, clipboard=True),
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
            return None
        except BACKEND_ERRORS as error:
            self.run_panel.suspend_requests()
            self._show_error(str(error))
            return None
        if not self.run_panel.verify_question(current):
            return None
        return current

    def _submit_answer(self, run_id, question_id, **response):
        current = self._verify_pending_answer(run_id, question_id)
        if not current:
            return

        try:
            self.backend.answer(run_id, question_id, expected_revision=current.get("status_revision", 0), **response)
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
        target = self._routing_target()
        conversation_id = target[0]
        try:
            eligible = self.backend.worker_options(conversation_id)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        providers = [self._providers[provider] for provider in eligible if provider in self._providers]
        provider = self._pick_provider("Delegate a task", providers)
        if not provider:
            return
        if target != self._routing_target() or provider not in self._providers:
            self._show_error("The chat or provider changed. Choose the worker again.")
            return

        with self._worker_objective(provider) as compose:
            duplicate_notice = ""
            while True:
                if duplicate_notice:
                    objective, writable, settings = compose(duplicate_notice)
                    duplicate_notice = ""
                else:
                    objective, writable, settings = compose()
                if not objective:
                    return
                route = self._prepare_worker_route(target, provider, objective, writable, settings)
                if not route:
                    return
                confirmed = self._confirm_worker(route, objective)
                if confirmed is False:
                    return
                if not self._worker_target_current(target, provider):
                    return
                if confirmed is not True:
                    continue
                try:
                    self.backend.delegate(conversation_id, provider, objective, reviewed_route=route)
                except DuplicateWorkerError as error:
                    duplicate_notice = str(error)
                    continue
                except BACKEND_ERRORS as error:
                    self._show_error(str(error))
                    return
                break

        self.flash.hide()
        self.refresh()

    def _worker_target_current(self, target, provider):
        if not self.refresh() or not self._check_new_turn_allowed():
            return False
        if target != self._routing_target() or provider not in self._providers or self._model_dirty:
            self._show_error("The conversation settings changed. Review the worker request again.")
            return False
        issue = self._provider_settings_issue(self._conversation(), self._providers.get(provider, {}))
        if issue:
            self._show_error(issue)
            return False
        return True

    def _prepare_worker_route(self, target, provider, objective, writable, settings):
        if not self._worker_target_current(target, provider):
            return
        try:
            options = {"write_objective" if writable else "read_objective": objective}
            if settings is not None:
                options["settings"] = settings
            return self.backend.worker_route(target[0], provider, **options)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))

    def _confirm_worker(self, route, objective):
        description = worker_scope(route)
        if route.get("workspace_write"):
            return confirm_text(
                self, "Review writable worker", description, objective, "Start writable worker",
                opt_in="Allow this worker to edit the shared workspace for this task.",
                edit_label="Edit objective",
            )
        return confirm_text(
            self, "Review worker task", description, objective, "Start worker", edit_label="Edit objective",
        )

    def _worker_objective(self, provider):
        selection = self.transcript.textCursor().selection()
        conversation = self._conversation()
        saved = WorkerSettings(
            conversation.get("models", {}).get(provider, ""),
            conversation.get("reasoning", {}).get(provider, ""),
        )
        return worker_objective(
            self, normalize_editor_text(selection.toRawText()), self._providers[provider], saved,
            draft_selection=self._draft_selection(),
            choose_model=self._worker_model_picker(provider),
        )

    def _worker_model_picker(self, provider):
        descriptor = self._providers.get(provider, {})
        if "models" not in self._catalog_sections(self._conversation(), descriptor):
            return None
        return partial(self._choose_worker_model, self._routing_target(), descriptor)

    def _choose_worker_model(self, target, provider, parent, current, *, request=None):
        identifier = provider["id"]

        def check_worker():
            if (
                not self.refresh() or target != self._routing_target()
                or (request is not None and not request.allow.isEnabled())
                or provider != self._providers.get(identifier)
                or identifier not in self.backend.worker_options(target[0])
            ):
                raise ValueError("The chat or worker changed. Reopen Delegate to choose a model.")

        try:
            check_worker()
            future = self.backend.inspect(identifier, "models")
        except BACKEND_ERRORS as error:
            raise ValueError("Cannot load worker models. Check the chat and provider setup.") from error
        picker = ProviderCatalogDialog(
            provider_name(self._providers, identifier), "models", future, current.model, current.reasoning,
            "reasoning" in provider.get("capabilities", ()), provider.get("default_effort") or "", parent,
            worker_only=True,
        )
        selected = None

        def apply_model(model, effort):
            nonlocal selected
            try:
                check_worker()
            except BACKEND_ERRORS:
                picker.apply.setEnabled(False)
                picker.show_error("The chat or worker changed. Reopen Delegate to choose a model.")
                return
            selected = WorkerSettings(model, current.reasoning if effort is None else effort)
            picker.accept()

        picker.apply_model.connect(apply_model)
        if request is not None:
            request.expired.connect(picker.reject)
        try:
            picker.exec()
            return selected
        finally:
            if request is not None:
                request.expired.disconnect(picker.reject)
            picker.deleteLater()

    def _inspect_run_reports(self, dialog):
        if self._run_transcript is not dialog or dialog.conversation != self.conversation_id:
            return
        try:
            batch = self.backend.worker_reports_for_run(dialog.conversation, dialog.run_id)
            index = 0 if batch.request_fields else batch.workers.index(dialog.run_id)
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return
        description = f"Local reports from lead {batch.lead_id} · Run {batch.parent}\n"
        if batch.request_fields:
            description += (
                "The worker list shows which fields were in this request. "
                "Local reports include withheld text. This view does not confirm delivery."
            )
        else:
            description += "This snapshot includes only workers from that turn. Reopen it to see later updates."
        self._show_local_reports(description, batch, index)

    def _inspect_reports(self):
        # A write can finish while the menu is open. This action must never
        # become a send confirmation, even when a fresh review could be sent.
        try:
            summary = self.backend.summary_availability(self.conversation_id)
            if not summary or not summary.blocked_reason:
                raise ValueError("Worker report availability changed. Check Chat options again.")
            review = self.backend.local_worker_reports(self.conversation_id)
            if review.lead_id != self._conversation().get("lead") or review.read_only != summary.read_only:
                raise ValueError("The lead or access mode changed. Review the worker reports again.")
        except BACKEND_ERRORS as error:
            self._show_error(str(error))
            return

        description = (
            f"Local preview only. {summary.blocked_reason}\n"
            "When available, open Summarize worker results for a fresh review before sending."
        )
        self._show_local_reports(description, review)

    def _show_local_reports(self, description, review, index=0):
        dialog = SummaryDialog(
            self, description, review, local_only=True, workspace_review=self._worker_patch_action(review),
            transcript_review=self._worker_transcript_action(review),
        )
        try:
            dialog.selector.setCurrentIndex(index)
            dialog.exec()
        finally:
            dialog.deleteLater()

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
        lead_review = None
        if review.history.latest_run:
            lead_review = partial(
                self._review_turn_history, self.backend, "Lead", review.history, read_only=review.read_only,
            )
        review = confirm_summary(
            self, description, review, workspace_review=self._worker_patch_action(review),
            transcript_review=self._worker_transcript_action(review), lead_review=lead_review,
        )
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
