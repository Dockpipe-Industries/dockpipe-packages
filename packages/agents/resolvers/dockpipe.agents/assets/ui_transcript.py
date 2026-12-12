"""Read-only conversation transcript with incremental streaming updates."""

from PySide6.QtGui import QFont, QPalette, QTextBlockFormat, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QTextBrowser

from ui_common import provider_name


class Transcript(QTextBrowser):
    """Render attributed messages while keeping the reader's scroll position."""

    def __init__(self):
        super().__init__()
        self.setAccessibleName("Conversation transcript")
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.document().setDocumentMargin(14)
        self._conversation = None
        self._messages = []
        self._names = ()
        self._workers = set()
        self._last_text_start = 0

    def update_messages(self, conversation, messages, providers, workers):
        """Apply streaming updates and report whether the content changed."""
        names = tuple(sorted((provider_id, provider.get("name", ""))
                             for provider_id, provider in providers.items()))
        previous_workers = self._workers
        self._workers = workers
        same_view = conversation == self._conversation and self._names == names and workers == previous_workers
        if same_view and self._messages == messages:
            return False

        self._conversation = conversation
        scroll = self.verticalScrollBar()
        position = scroll.value()
        follow = position >= scroll.maximum() - 12
        count = len(self._messages)
        cursor = QTextCursor(self.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)

        if same_view and count and len(messages) >= count and messages[:count - 1] == self._messages[:-1]:
            last_message = messages[count - 1]
            previous = self._messages[-1]
            if last_message == previous:
                self._append_messages(cursor, messages[count:], providers)
            elif self._same_message(last_message, previous):
                self._update_last_message(cursor, last_message, previous)
                self._append_messages(cursor, messages[count:], providers)
            else:
                self._rebuild(messages, providers)
        else:
            self._rebuild(messages, providers)

        self._messages = [message.copy() for message in messages]
        self._names = names
        scroll.setValue(scroll.maximum() if follow or not same_view else position)
        return True

    def _rebuild(self, messages, providers):
        self.clear()
        cursor = QTextCursor(self.document())
        if messages:
            self._append_messages(cursor, messages, providers)
            return

        label = (
            "Start the conversation with a message below."
            if self._conversation
            else "Select a conversation or start a new chat."
        )
        cursor.insertText(label, self._body_format())

    def _append_messages(self, cursor, messages, providers):
        cursor.beginEditBlock()
        for message in messages:
            role = message.get("role", "system")
            sender = self._sender(message, providers)
            title = QTextCharFormat()
            title.setFontWeight(QFont.Weight.DemiBold)
            title.setForeground(self.palette().color(QPalette.ColorRole.Text))

            title_block = QTextBlockFormat()
            title_block.setTopMargin(12 if cursor.position() else 3)
            if cursor.position():
                cursor.insertBlock(title_block, title)
            else:
                cursor.setBlockFormat(title_block)
            cursor.insertText(sender, title)

            body_block = QTextBlockFormat()
            body_block.setTopMargin(4)
            body = self._body_format()
            if role == "tool":
                body.setFontFamilies(["monospace"])
            cursor.insertBlock(body_block, body)
            self._last_text_start = cursor.position()
            cursor.insertText(message.get("text", ""), body)
        cursor.endEditBlock()

    def _update_last_message(self, cursor, message, previous):
        old_text = previous.get("text", "")
        new_text = message.get("text", "")
        body = cursor.charFormat()
        suffix = new_text[len(old_text):]
        split_newline = old_text.endswith("\r") and suffix.startswith("\n")
        if new_text.startswith(old_text) and not split_newline:
            cursor.insertText(suffix, body)
            return

        cursor.setPosition(self._last_text_start, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(new_text, body)

    @staticmethod
    def _same_message(first, second):
        fields = ("role", "provider", "run")
        return all(first.get(field) == second.get(field) for field in fields)

    def _sender(self, message, providers):
        role = message.get("role")
        provider_id = message.get("provider")
        name = provider_name(providers, provider_id)
        is_worker = bool(message.get("parent")) or message.get("run") in self._workers
        if role == "user":
            if is_worker:
                return f"Worker objective · {name}"
            return f"You · To {name}" if provider_id else "You"
        if role == "system":
            return f"{name} · Status" if provider_id else "Agents"
        if role == "tool":
            return f"{name} · Tool"
        if is_worker:
            return f"{name} · Worker"
        return name

    def _body_format(self):
        body = QTextCharFormat()
        body.setForeground(self.palette().color(QPalette.ColorRole.Text))
        return body
