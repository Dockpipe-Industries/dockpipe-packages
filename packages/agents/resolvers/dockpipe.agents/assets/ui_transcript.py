"""Read-only conversation transcript with incremental streaming updates."""

from bisect import bisect_left, bisect_right

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QKeySequence, QPainter, QPalette, QShortcut, QTextBlockFormat, QTextCharFormat, QTextCursor,
)
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QPushButton, QTextBrowser, QVBoxLayout

from backend import parse_worker_proposal
from ui_activity_preview import activity_heading, activity_previews, diff_preview, plan_preview
from ui_reply_highlight import ReplyHighlighter
from ui_request import PendingRequest, question_label
from ui_steering import SteerButton
from ui_common import (
    BACKEND_ERRORS, DIFF_UNAVAILABLE, LIVE_STATUSES, STOPPABLE_STATUSES, plain_label, provider_name, requested_settings_label,
    REVIEW_ESCAPE_NOTICE, review_escapes, status_label, text_color, worker_label,
)


def unavailable_diff(message):
    return (
        message.get("provider") == "codex" and message.get("role") == "tool"
        and message.get("text") == "Diff update\n"
    )


class Transcript(QTextBrowser):
    """Render attributed messages while keeping the reader's scroll position."""

    request_selected = Signal(object)

    def __init__(self, *, open_run=None, open_heading=None, open_preview=None, fold_diffs=True):
        super().__init__()
        self._open_run = open_run
        self._open_heading = open_heading or open_run
        self._proposals = {}
        self._run_links = {}
        self._open_preview = open_preview
        self._fold_diffs = fold_diffs
        self._preview_links = {}
        self._body_starts = []
        self._folded_messages = set()
        self._searching = False
        self._prompt_ranges = []
        self._next_link = 0
        self.anchorClicked.connect(self._open_link)
        self.setAccessibleName("Conversation transcript")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.document().setDocumentMargin(14)
        self._replies = ReplyHighlighter(self)
        self.greeting = plain_label("What are we working on?", "chatGreeting")
        self.greeting.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.greeting.setWordWrap(True)
        self.greeting.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        greeting_layout = QVBoxLayout(self.viewport())
        greeting_layout.setContentsMargins(10, 0, 10, 16)
        greeting_layout.addWidget(self.greeting, 0, Qt.AlignmentFlag.AlignBottom)
        self.greeting.hide()
        self._conversation = None
        self._messages = []
        self._names = ()
        self._workers = set()
        self._last_text_start = 0
        self.selection_generation = 0
        self.updating_messages = False
        self._loader = None
        self.earlier_button = QPushButton("Transcript starts partway through history · View earlier text…", self)
        self.earlier_button.hide()
        self.earlier_button.clicked.connect(self._earlier)

    def contextMenuEvent(self, event):
        if event.reason() == event.Reason.Keyboard:
            cursor = self.textCursor()
        else:
            cursor = self.cursorForPosition(event.pos())
        sample = self._replies.code_at(cursor.block())
        if not sample:
            super().contextMenuEvent(event)
            return

        menu = self.createStandardContextMenu()
        try:
            copy_code = menu.addAction("Copy code")
            menu.insertAction(menu.actions()[0], copy_code)
            if menu.exec(event.globalPos()) == copy_code:
                QApplication.clipboard().setText(sample)
        finally:
            menu.deleteLater()

    def _open_link(self, url):
        index = self._preview_links.get(url.toString())
        if index is not None and self._open_preview:
            self._open_preview(index)
            return

        target = self._run_links.get(url.toString())
        if target:
            callback, identity = target
            callback(identity)

    def _has_request_link(self, message):
        return (
            self._open_run is not None
            and message.get("role") == "user"
            and message.get("source") in ("summary", "unsent_summary")
            and bool(message.get("run"))
        )

    def _proposal_text(self, message, providers):
        if not self._open_run or not message.get("worker_proposal") or not message.get("run"):
            return None
        if message.get("role") != "assistant" or message.get("has_earlier"):
            return None

        text = message["text"].rstrip()
        start = max(text.rfind("\n"), text.rfind("\r")) + 1
        try:
            proposal = parse_worker_proposal(text[start:])
        except (ValueError, RecursionError):
            return None
        if not isinstance(proposal, dict):
            return None
        provider = proposal.get("delegate")
        objective = proposal.get("objective")
        if not isinstance(provider, str) or not isinstance(objective, str):
            return None

        name = provider_name(providers, provider)
        access = "Workspace write" if proposal.get("access") == "workspace_write" else "Read-only"
        escapes = review_escapes(objective)
        if escapes:
            objective = f"{REVIEW_ESCAPE_NOTICE}\n{objective.translate(escapes)}"
        return f"{text[:start]}Proposed worker · {name} · {access}\n{objective}"

    def _run_link(self, identity, callback, style):
        self._next_link += 1
        link = f"request:{self._next_link}"
        self._run_links[link] = callback, identity
        anchor = QTextCharFormat(style)
        anchor.setAnchor(True)
        anchor.setAnchorHref(link)
        return anchor

    def _insert_run_link(self, cursor, target, label, callback=None):
        anchor = self._run_link(target, callback or self._open_run, self._body_format())
        anchor.setFontUnderline(True)
        anchor.setForeground(self.palette().color(QPalette.ColorRole.Link))
        cursor.insertText(label, anchor)

    def _insert_worker_heading(self, cursor, message, sender, title):
        anchor = self._run_link(message["run"], self._open_heading, title)
        anchor.setToolTip("Open this worker’s transcript")
        # Keep the whole heading clickable. Only underline the worker name,
        # which precedes the provider for objectives and follows it for replies.
        label = worker_label(message)
        start = sender.find(label) if message.get("role") == "user" else sender.rfind(label)
        if start < 0:
            cursor.insertText(sender, anchor)
            return
        cursor.insertText(sender[:start], anchor)
        emphasis = QTextCharFormat(anchor)
        emphasis.setFontUnderline(True)
        cursor.insertText(label, emphasis)
        cursor.insertText(sender[start + len(label):], anchor)

    def paintEvent(self, event):
        self._replies.paint_samples(self)
        if self._prompt_ranges:
            self._paint_prompts()
        super().paintEvent(event)

    def _paint_prompts(self):
        # Paint behind the text so selection, links and search keep native offsets.
        viewport = self.viewport()
        top = self.cursorForPosition(viewport.rect().topLeft()).block().position()
        first = max(0, bisect_left(self._prompt_ranges, (top,)) - 1)
        cursor = QTextCursor(self.document())
        fill = text_color(self.palette(), QPalette.ColorRole.Text, QPalette.ColorRole.Base, 0.065)
        with QPainter(viewport) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(fill))
            for index in range(first, len(self._prompt_ranges)):
                end, start = self._prompt_ranges[index]
                cursor.setPosition(start)
                head = self.cursorRect(cursor)
                if head.top() > viewport.height() + 8:
                    break
                block = cursor.block()
                cursor.setPosition(end)
                tail = self.cursorRect(cursor)
                margin = self.document().documentMargin()
                left = margin + block.blockFormat().leftMargin()
                right = viewport.width() - margin
                if head.top() == tail.top() and block.blockFormat().alignment() == Qt.AlignmentFlag.AlignRight:
                    left = right - block.blockFormat().rightMargin() - block.layout().lineAt(0).naturalTextWidth()
                # Keep coordinates bounded for very long pasted prompts.
                y = max(-16, head.top() - 8)
                bottom = min(viewport.height() + 16, tail.bottom() + 9)
                if bottom <= 0:
                    continue
                rect = QRectF(left - 12, y, right - left + 12, bottom - y)
                painter.drawRoundedRect(rect, 14, 14)

    def resizeEvent(self, event):
        # Composer controls can shrink the viewport between streaming updates.
        scroll = self.verticalScrollBar()
        following = scroll.value() == scroll.maximum() and not self.textCursor().hasSelection()
        super().resizeEvent(event)
        if following:
            scroll.setValue(scroll.maximum())

    def following_replies(self):
        scroll = self.verticalScrollBar()
        return scroll.value() >= scroll.maximum() - 12 and not self.textCursor().hasSelection()

    def set_history_loader(self, loader):
        self._loader = loader

    def _earlier(self):
        if not self._loader or not self._messages or not self._messages[0].get("has_earlier"):
            return
        dialog = EarlierMessages(
            self, self._loader, self._conversation, self._messages[0]["first_sequence"],
            self._provider_details, link_headings=self._open_heading is not None,
        )
        try:
            dialog.exec()
            if dialog.selected_run and self._conversation == dialog.conversation:
                self._open_heading(dialog.selected_run)
        finally:
            dialog.deleteLater()

    def update_messages(self, conversation, messages, providers, workers, *, proposals=None):
        """Apply streaming updates and report whether the content changed."""
        names = tuple(sorted((provider_id, provider.get("name", ""))
                             for provider_id, provider in providers.items()))
        previous_workers = self._workers
        self._workers = workers
        same_view = conversation == self._conversation and self._names == names and workers == previous_workers
        proposals = proposals or {}
        requests_changed = self._proposals != proposals
        self._proposals = proposals
        if same_view and not requests_changed and self._messages == messages:
            return False

        self._conversation = conversation
        self.greeting.setVisible(bool(conversation) and not messages)
        self._provider_details = providers
        self.earlier_button.setVisible(bool(self._loader and messages and messages[0].get("has_earlier")))
        scroll = self.verticalScrollBar()
        position = scroll.value()
        follow = self.following_replies()
        self.updating_messages = True
        try:
            self._render_messages(messages, providers, same_view and not requests_changed)
        finally:
            self.updating_messages = False
        self._messages = [message.copy() for message in messages]
        self._names = names
        scroll.setValue(scroll.maximum() if follow or not same_view else position)
        return True

    def set_searching(self, searching):
        """Expose recorded patch and proposal text to Find and return to compact chat on close."""
        if self._searching == searching:
            return
        self._searching = searching
        if not self._folded_messages:
            return

        # Anchor the viewport to the same message while earlier messages change height.
        follow = self.following_replies()
        top = self.cursorForPosition(self.viewport().rect().topLeft())
        index = max(0, bisect_right(self._body_starts, top.position()) - 1)
        offset = top.position() - self._body_starts[index]
        if index in self._folded_messages:
            offset = 0

        # Preserve manual selections only when their entire text remains unchanged.
        selection = self.textCursor()
        start = selection.selectionStart()
        end = selection.selectionEnd()
        selected_index = bisect_right(self._body_starts, start) - 1
        keep_selection = (
            selection.hasSelection()
            and selected_index >= 0
            and selected_index not in self._folded_messages
            and selected_index == bisect_right(self._body_starts, end - 1) - 1
        )
        selected_rect = self.cursorRect(selection)
        pin_selection = keep_selection and self.viewport().rect().intersects(selected_rect)
        if keep_selection:
            anchor_offset = selection.anchor() - self._body_starts[selected_index]
            cursor_offset = selection.position() - self._body_starts[selected_index]

        self.updating_messages = True
        try:
            self._rebuild(self._messages, self._provider_details)
            if keep_selection:
                base = self._body_starts[selected_index]
                restored = QTextCursor(self.document())
                restored.setPosition(base + anchor_offset)
                restored.setPosition(base + cursor_offset, QTextCursor.MoveMode.KeepAnchor)
                self.setTextCursor(restored)
        finally:
            self.updating_messages = False

        scroll = self.verticalScrollBar()
        if pin_selection:
            scroll.setValue(scroll.value() + self.cursorRect().top() - selected_rect.top())
        elif follow:
            scroll.setValue(scroll.maximum())
        else:
            cursor = QTextCursor(self.document())
            cursor.setPosition(self._body_starts[index] + offset)
            scroll.setValue(scroll.value() + self.cursorRect(cursor).top())

    def _render_messages(self, messages, providers, same_view):
        count = len(self._messages)
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        selected = self.textCursor()
        selection_start, selection_end = selected.anchor(), selected.position()
        appended = False

        if same_view and count and len(messages) >= count and messages[:count - 1] == self._messages[:-1]:
            last_message = messages[count - 1]
            previous = self._messages[-1]
            if last_message == previous:
                self._append_messages(cursor, messages[count:], providers)
                appended = True
            elif unavailable_diff(previous) or unavailable_diff(last_message):
                self._rebuild(messages, providers)
            elif previous.get("worker_proposal") or last_message.get("worker_proposal"):
                self._rebuild(messages, providers)
            elif self._open_preview and (activity_heading(previous) or activity_heading(last_message)):
                # A replaced update must expire its old anchor, even at the same position.
                self._rebuild(messages, providers)
            elif self._same_message(last_message, previous) and last_message.get("role") != "user":
                appended = self._update_last_message(cursor, last_message, previous)
                self._append_messages(cursor, messages[count:], providers)
            else:
                self._rebuild(messages, providers)
        else:
            self._rebuild(messages, providers)

        if appended and selection_start != selection_end:
            # Qt can grow a selection at the end of the document when new text arrives.
            current = self.textCursor()
            if current.anchor() != selection_start or current.position() != selection_end:
                current.setPosition(selection_start)
                current.setPosition(selection_end, QTextCursor.MoveMode.KeepAnchor)
                self.setTextCursor(current)

    def _rebuild(self, messages, providers):
        self.selection_generation += 1
        self._run_links.clear()
        self._preview_links.clear()
        self._body_starts.clear()
        self._folded_messages.clear()
        self._prompt_ranges.clear()
        self.clear()
        cursor = QTextCursor(self.document())
        if messages:
            self._append_messages(cursor, messages, providers)
            return

        if not self._conversation:
            cursor.insertText("Select a conversation or start a new chat.", self._body_format())

    @staticmethod
    def _continues_tool_activity(previous, message):
        if not previous or message.get("role") != "tool" or previous.get("role") != "tool":
            return False
        if not message.get("run") or activity_heading(previous) or activity_heading(message):
            return False
        identity = ("run", "provider", "parent", "worker_number")
        return all(previous.get(key) == message.get(key) for key in identity)

    def _insert_heading(self, cursor, message, providers, role, prompt, title):
        sender = self._sender(message, providers)
        if message.get("has_earlier") and role == "assistant":
            sender += " · Earlier text may be on the preceding page"
        title_block = QTextBlockFormat()
        title_block.setTopMargin(22 if cursor.position() else 3)
        if role == "tool":
            title_block.setTopMargin(14 if cursor.position() else 3)
        if role == "user":
            title_block.setAlignment(Qt.AlignmentFlag.AlignRight)
            if prompt:
                title_block.setRightMargin(12)
                title_block.setBottomMargin(13)
        if cursor.position():
            cursor.insertBlock(title_block, title)
        else:
            cursor.setBlockFormat(title_block)
        run_id = message.get("run")
        if self._open_heading and run_id and self._is_worker(message):
            self._insert_worker_heading(cursor, message, sender, title)
        elif self._open_heading and run_id and role == "tool":
            anchor = self._run_link(run_id, self._open_heading, title)
            anchor.setToolTip("Open this run’s transcript")
            anchor.setFontUnderline(True)
            cursor.insertText(sender, anchor)
        else:
            cursor.insertText(sender, title)

    def _append_messages(self, cursor, messages, providers):
        # Streaming appends can continue the group at the end of the prior batch.
        previous = self._messages[-1] if self._body_starts else None
        cursor.beginEditBlock()
        for index, message in enumerate(messages, start=len(self._body_starts)):
            role = message.get("role", "system")
            prompt = role == "user" and self._open_run is not None and not self._has_request_link(message)
            title = QTextCharFormat()
            title.setFontWeight(QFont.Weight.DemiBold)
            title.setForeground(self.palette().color(QPalette.ColorRole.Text))
            if role == "tool":
                title.setForeground(QColor(text_color(
                    self.palette(), QPalette.ColorRole.Text, QPalette.ColorRole.Base, 0.74
                )))
            continued = self._continues_tool_activity(previous, message)
            if not continued:
                self._insert_heading(cursor, message, providers, role, prompt, title)
            previous = message

            body_block = QTextBlockFormat()
            body_block.setTopMargin(3 if continued else 6)
            if role == "assistant" and not message.get("has_earlier"):
                body_block.setProperty(ReplyHighlighter.REPLY, True)
            if prompt:
                body_block.setTopMargin(0)
                body_block.setLeftMargin(44)
                body_block.setRightMargin(12)
                text = message.get("text", "")
                # Keep short replies compact without right-aligning lists or pasted code.
                single_line = len(text) <= 60 and text.splitlines() == [text]
                if single_line and self.fontMetrics().horizontalAdvance(text) <= 240:
                    body_block.setAlignment(Qt.AlignmentFlag.AlignRight)
            elif role == "user":
                body_block.setAlignment(Qt.AlignmentFlag.AlignRight)
                body_block.setLeftMargin(28)
            body = self._body_format()
            if role == "tool":
                body.setFontFamilies(["monospace"])
                body.setForeground(title.foreground())
            cursor.insertBlock(body_block, body)
            self._last_text_start = cursor.position()
            self._body_starts.append(self._last_text_start)
            heading = activity_heading(message) if self._open_preview else ""
            proposal = self._proposal_text(message, providers)
            if proposal is not None:
                self._folded_messages.add(index)
                if not self._searching:
                    cursor.insertText(proposal + "\n", body)
                    request = self._proposals.get(message["run"])
                    if request and request.kind == "approval":
                        self._insert_run_link(cursor, request, "Review worker…", self.request_selected.emit)
                        cursor.insertText("  ·  ", body)
                    self._insert_run_link(cursor, message["run"], "View original proposal")
                    continue
            if heading:
                self._next_link += 1
                link = f"preview:{self._next_link}"
                self._preview_links[link] = index
                anchor = QTextCharFormat(body)
                anchor.setAnchor(True)
                anchor.setAnchorHref(link)
                anchor.setToolTip("Review this update")
                anchor.setFontUnderline(True)
                anchor.setForeground(self.palette().color(QPalette.ColorRole.Link))
                content = message["text"][len(heading):]
                if self._fold_diffs and heading == "Diff update":
                    patch = content[1:]
                    lines = len(patch.splitlines())
                    if lines > 8 or len(patch) > 480:
                        self._folded_messages.add(index)
                        if not self._searching:
                            unit = "line" if lines == 1 else "lines"
                            cursor.insertText(f"Diff update · Review patch ({lines} {unit})", anchor)
                            continue
                cursor.insertText(heading, anchor)
                cursor.insertText(content, body)
            elif unavailable_diff(message):
                cursor.insertText(DIFF_UNAVAILABLE, body)
            elif self._has_request_link(message):
                self._insert_run_link(cursor, message["run"], "View synthesis request")
            else:
                cursor.insertText(message.get("text", ""), body)
                if prompt:
                    self._prompt_ranges.append((cursor.position(), self._last_text_start))
        cursor.endEditBlock()

    def _update_last_message(self, cursor, message, previous):
        old_text = previous.get("text", "")
        new_text = message.get("text", "")
        body = cursor.charFormat()
        suffix = new_text[len(old_text):]
        if new_text.startswith(old_text):
            # The existing trailing CR already rendered the paragraph break.
            if old_text.endswith("\r") and suffix.startswith("\n"):
                suffix = suffix[1:]
            cursor.insertText(suffix, body)
            return True

        self.selection_generation += 1
        cursor.setPosition(self._last_text_start, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(new_text, body)
        return False

    @staticmethod
    def _same_message(first, second):
        fields = ("role", "provider", "run", "parent", "worker_number", "source", "read_only", "first_sequence", "has_earlier")
        return all(first.get(field) == second.get(field) for field in fields)

    def _is_worker(self, message):
        return bool(message.get("parent")) or message.get("run") in self._workers

    def _sender(self, message, providers):
        role = message.get("role")
        provider_id = message.get("provider")
        name = provider_name(providers, provider_id)
        is_worker = self._is_worker(message)
        if message.get("source") in ("compact", "unsent_compact") and role == "user":
            return f"Context action · {name}"
        if message.get("source") == "review" and role in ("user", "assistant"):
            sender = "You" if role == "user" else name
            return f"{sender} · Read-only review"
        if message.get("source") in ("summary", "unsent_summary"):
            if role == "user":
                if message["source"] == "unsent_summary":
                    return f"Unsent synthesis request · {name}"
                return f"Synthesis request · To {name}"
            if role == "assistant":
                return f"{name} · Worker synthesis"
        if role == "user" and message.get("source") == "unsent_prompt":
            access = " · Read-only" if message.get("read_only") else ""
            return f"Not sent · {name}{access}"
        if not is_worker and message.get("read_only") and message.get("source") in ("prompt", "fork"):
            if role == "user":
                return f"You · To {name} · Read-only"
            if role == "assistant":
                return f"{name} · Read-only"
        if role == "user":
            if is_worker:
                if message.get("source") == "unsent_worker":
                    return f"{worker_label(message)} objective not sent · {name}"
                if message.get("worker_steering"):
                    return f"{worker_label(message)} steering request · {name}"
                return f"{worker_label(message)} objective · {name}"
            return f"You · To {name}" if provider_id else "You"
        if is_worker:
            name = f"{name} · {worker_label(message)}"
        if role == "system":
            return f"{name} · Status" if provider_id else "Agents"
        if role == "tool":
            return f"{name} · Tool"
        return name

    def _body_format(self):
        body = QTextCharFormat()
        body.setForeground(self.palette().color(QPalette.ColorRole.Text))
        return body

    def select_last_message_match(self, hit):
        """Select a verified search hit in the last message on this page."""
        if not self._messages:
            return False
        message = self._messages[-1]
        if message.get("last_sequence") != hit.sequence or message.get("run") != hit.run:
            return False

        text = message["text"]
        end = len(text) - hit.trailing_characters
        start = end - len(hit.match)
        if start < 0 or text[start:end] != hit.match:
            return False

        # QTextCursor offsets count UTF-16 units and Qt normalizes CRLF to one block break.
        # A match can start on the LF half of a single rendered CRLF break.
        if start and text[start - 1:start + 1] == "\r\n":
            start -= 1
        start_position = self._last_text_start + self._document_length(text[:start])
        end_position = self._last_text_start + self._document_length(text[:end])
        cursor = QTextCursor(self.document())
        cursor.setPosition(start_position)
        cursor.setPosition(end_position, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()
        self.setFocus()
        return True

    @staticmethod
    def _document_length(text):
        return len(text.replace("\r\n", "\n").encode("utf-16-le")) // 2


class RunTranscript(QDialog):
    """Keep one local run in view even when another worker requests attention."""

    preview_requested = Signal(int)
    request_selected = Signal(object)
    return_to_chat = Signal()

    def __init__(self, parent, backend, conversation, run_id):
        super().__init__(parent)
        self.setWindowTitle("Run transcript")
        self.resize(640, 480)
        self.backend = backend
        self.conversation = conversation
        self.run_id = run_id
        layout = QVBoxLayout(self)
        self.heading = plain_label("", "threadTitle")
        self.heading.setWordWrap(True)
        header = QHBoxLayout()
        header.addWidget(self.heading, 1)
        self._request = None
        self._pressed_request = None
        self.request_button = QPushButton()
        self.request_button.setAutoDefault(False)
        self.request_button.hide()
        self.request_button.pressed.connect(self._remember_request)
        self.request_button.clicked.connect(self._open_request)
        header.addWidget(self.request_button)
        layout.addLayout(header)
        reviews = QHBoxLayout()
        self._latest_plan = None
        self._pressed_plan = None
        self.review_plan = QPushButton("Review plan…")
        self.review_plan.setAutoDefault(False)
        self.review_plan.setToolTip("Review the latest recorded plan from this run.")
        self.review_plan.hide()
        self.review_plan.pressed.connect(self._remember_plan)
        self.review_plan.clicked.connect(self._open_plan)
        reviews.addWidget(self.review_plan)
        self._latest_diff = None
        self._earlier_diff_unavailable = False
        self._preview_status = None
        self._pressed_diff = None
        self.review_diff = QPushButton("Review diff…")
        self.review_diff.setAutoDefault(False)
        self.review_diff.setToolTip("Review the latest recorded diff from this run.")
        self.review_diff.hide()
        self.review_diff.pressed.connect(self._remember_diff)
        self.review_diff.clicked.connect(self._open_diff)
        reviews.addWidget(self.review_diff)
        self.worker_reports = QPushButton("Worker reports…")
        self.worker_reports.setAutoDefault(False)
        self.worker_reports.hide()
        reviews.addWidget(self.worker_reports)
        reviews.addStretch()
        layout.addLayout(reviews)
        self.scope = plain_label("", "muted")
        self.scope.setWordWrap(True)
        layout.addWidget(self.scope)
        self.previews = []
        self.transcript = Transcript(open_preview=self.preview_requested.emit, fold_diffs=False)
        self.transcript.setAccessibleName("Selected run transcript")
        self.transcript.set_history_loader(self._load)
        layout.addWidget(self.transcript.earlier_button)
        layout.addWidget(self.transcript, 1)
        actions = QHBoxLayout()
        self.steer = SteerButton(parent)
        self.finished.connect(self.steer.suspend)
        actions.addWidget(self.steer)
        self.stop_worker = QPushButton("Stop worker")
        self.stop_worker.setAutoDefault(False)
        self.stop_worker.setToolTip("Stop only this worker. Changes already made will remain.")
        self.stop_worker.hide()
        actions.addWidget(self.stop_worker)
        actions.addStretch()
        layout.addLayout(actions)
        navigation = QHBoxLayout()
        self.command_output = QPushButton("Command output…")
        self.command_output.setAutoDefault(False)
        self.command_output.setToolTip("View captured output for this run. May contain sensitive text.")
        self.command_output.hide()
        navigation.addWidget(self.command_output)
        navigation.addStretch()
        self.show_activity = QPushButton("Show in Activity")
        self.show_activity.setAutoDefault(False)
        navigation.addWidget(self.show_activity)
        self.back_to_chat = QPushButton("Back to chat")
        self.back_to_chat.setAutoDefault(False)
        self.back_to_chat.setToolTip("Return to chat (F6). Esc closes only this transcript.")
        self.back_to_chat.clicked.connect(self.return_to_chat.emit)
        navigation.addWidget(self.back_to_chat)
        layout.addLayout(navigation)
        leave_transcript = QShortcut(QKeySequence("F6"), self)
        leave_transcript.setAutoRepeat(False)
        leave_transcript.activated.connect(self.return_to_chat.emit)

    def _load(self, conversation, before=None):
        return self.backend.messages(conversation, before=before, run_id=self.run_id)

    def _remember_plan(self):
        self._pressed_plan = self._latest_plan

    def _open_plan(self):
        pressed = self._pressed_plan
        self._pressed_plan = None
        if pressed and pressed == self._latest_plan and self.isVisible():
            self.preview_requested.emit(pressed.message_index)

    def _remember_diff(self):
        self._pressed_diff = self._latest_diff

    def _open_diff(self):
        pressed = self._pressed_diff
        self._pressed_diff = None
        if pressed and pressed == self._latest_diff and self.isVisible():
            self.preview_requested.emit(pressed.message_index)

    def _earlier_diff(self, run, providers, first):
        if run["provider"] != "codex" or not first.get("has_earlier"):
            return None
        previous = self.backend.latest_run_diff(self.conversation, self.run_id)
        if not previous:
            return None
        sequence, body = previous
        # A newer event can arrive between the page read and this lookup.
        if sequence >= first["first_sequence"]:
            return None
        if not body:
            self._earlier_diff_unavailable = True
            return None

        title = f"Earlier diff · {provider_name(providers, run['provider'])}"
        if run.get("parent"):
            title += f" · {worker_label(run)}"
        return diff_preview(title, body, self.run_id, run.get("read_only"), run["status"], sequence=sequence)

    def _update_previews(self, messages, providers, run):
        self.previews = activity_previews(messages, providers)
        earlier = []
        self._latest_plan = next((item for item in self.previews if item.kind == "plan"), None)
        if not self._latest_plan and messages and messages[0].get("has_earlier") and run["provider"] == "codex":
            row = self.backend.latest_run_plan(self.conversation, self.run_id)
            if row and row["first_sequence"] < messages[0]["first_sequence"]:
                # Page links use nonnegative positions. The earlier diff already uses -1.
                self._latest_plan = plan_preview(row, providers, index=-2)
                earlier.append(self._latest_plan)
        self.review_plan.setVisible(self._latest_plan is not None)
        self._earlier_diff_unavailable = False
        self._latest_diff = next((item for item in self.previews if item.kind == "diff"), None)
        if self._latest_diff is not None:
            if messages[self._latest_diff.message_index].get("diff_status") == "superseded":
                self._latest_diff = None
        elif messages and not any(unavailable_diff(message) for message in messages):
            self._latest_diff = self._earlier_diff(run, providers, messages[0])
            if self._latest_diff:
                earlier.append(self._latest_diff)
        self.previews.extend(sorted(earlier, key=lambda item: item.sequence, reverse=True))
        self.review_diff.setVisible(self._latest_diff is not None)

    def _remember_request(self):
        self._pressed_request = self._request

    def _open_request(self):
        pressed = self._pressed_request
        self._pressed_request = None
        if pressed and pressed == self._request and self.isVisible():
            self.request_selected.emit(pressed)

    def refresh(self, providers):
        run = self.backend.selected_run(self.conversation, self.run_id)
        messages = self._load(self.conversation)
        name = provider_name(providers, run["provider"])
        role = worker_label(run) if run.get("parent") else "Turn"
        self.heading.setText(f"{name} · {role} · {status_label(run['status'])}")
        scope = f"Run {self.run_id}"
        if run.get("read_only"):
            scope = "Read-only · " + scope
        elif run.get("parent") and run.get("read_only") == 0:
            scope = "Workspace write · " + scope
        self._request = PendingRequest.from_run(self.conversation, run)
        self.request_button.setVisible(self._request is not None)
        if self._request:
            label = "Review decision…" if self._request.kind == "approval" else question_label(run)
            self.request_button.setText(label)
        self.steer.update_target(self.conversation, run, providers)
        self.stop_worker.setVisible(bool(run.get("parent")) and run["status"] in STOPPABLE_STATUSES)
        synthesis = run.get("source") in ("summary", "unsent_summary")
        finished_worker = bool(run.get("parent")) and run["status"] not in LIVE_STATUSES
        self.worker_reports.setVisible(synthesis or finished_worker)
        if synthesis:
            self.worker_reports.setToolTip("Inspect the local worker reports behind this synthesis request.")
        else:
            self.worker_reports.setToolTip("Inspect local reports from the same lead turn, starting with this worker.")
        self.command_output.setVisible(bool(run.get("has_command_output")))
        if run.get("parent"):
            scope += f"\nParent run {run['parent']}"
        settings = requested_settings_label(run.get("requested_model"), run.get("requested_reasoning"))
        changed = self.transcript.update_messages(self.conversation, messages, providers, set())
        if changed or self._preview_status != run["status"]:
            self._update_previews(messages, providers, run)
            self._preview_status = run["status"]
        if self._earlier_diff_unavailable:
            settings += "\n" + DIFF_UNAVAILABLE
        self.scope.setText(f"{scope}\n{settings}")


class EarlierMessages(QDialog):
    """Browse earlier local history without growing the live transcript."""

    def __init__(
        self, parent, loader, conversation, before, providers, match=None, *, link_headings=False,
        run_title=None, return_label="Return to chat",
    ):
        super().__init__(parent)
        title = run_title or "Earlier messages"
        if match:
            title = "Message match"
            if match.role == "tool":
                title += f" #{match.sequence}"
        self.setWindowTitle(title)
        self.resize(720, 540)
        self.loader = loader
        self.conversation = conversation
        self.providers = providers
        self.cursors = []
        self.next_cursor = None
        layout = QVBoxLayout(self)
        self.status = plain_label("", "muted")
        layout.addWidget(self.status)
        self.selected_run = None
        self.selected_diff = None
        self._match = match
        self._matched_diff = None
        self.review_diff = None
        self.page = Transcript(open_heading=self._choose_run if link_headings else None, fold_diffs=not run_title)
        layout.addWidget(self.page, 1)
        controls = QHBoxLayout()
        self.older = QPushButton("Earlier")
        self.newer = QPushButton("Newer")
        close = QPushButton(return_label)
        self.older.clicked.connect(self._older)
        self.newer.clicked.connect(self._newer)
        close.clicked.connect(self.accept)
        controls.addWidget(self.older)
        controls.addWidget(self.newer)
        if match:
            self.review_diff = QPushButton("Review diff")
            self.review_diff.setAutoDefault(False)
            self.review_diff.clicked.connect(self._choose_diff)
            self.review_diff.hide()
            controls.addWidget(self.review_diff)
        controls.addStretch()
        controls.addWidget(close)
        layout.addLayout(controls)
        self.older.setEnabled(False)
        self.newer.setEnabled(False)
        self.open_error = self._show_page([before])

    def _choose_diff(self):
        if self._matched_diff is not None:
            self.selected_diff = self._matched_diff
            self.accept()

    def _choose_run(self, run_id):
        self.selected_run = run_id
        self.accept()

    def _older(self):
        if self.next_cursor is not None:
            self._show_page([*self.cursors, self.next_cursor])

    def _newer(self):
        if len(self.cursors) > 1:
            self._show_page(self.cursors[:-1])

    def _show_page(self, cursors):
        try:
            messages = self.loader(self.conversation, before=cursors[-1])
        except BACKEND_ERRORS as error:
            problem = f"Could not load earlier messages · {error}"
            self.status.setText(problem)
            return problem
        if not messages:
            problem = "Earlier messages are no longer available."
            self.status.setText(problem)
            return problem
        self.cursors = cursors
        self.next_cursor = None
        if messages[0].get("has_earlier"):
            self.next_cursor = messages[0]["first_sequence"]
        self.page.update_messages(self.conversation, messages, self.providers, set())
        self.older.setEnabled(self.next_cursor is not None)
        self.newer.setEnabled(len(self.cursors) > 1)
        self.status.setText("Replies can continue across page boundaries.")
        if self.review_diff is not None:
            self._matched_diff = None
            self.review_diff.setDown(False)
            self.review_diff.hide()
            if len(cursors) == 1:
                if not self.page.select_last_message_match(self._match):
                    problem = "The matched message is no longer available."
                    self.status.setText(problem)
                    return problem
                if activity_heading(messages[-1]) == "Diff update":
                    self._matched_diff = messages[-1]
                    self.review_diff.show()
        return ""
