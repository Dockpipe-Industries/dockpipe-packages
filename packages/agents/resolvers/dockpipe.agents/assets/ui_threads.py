"""Searchable navigation for current and archived workspace conversations."""

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import QCheckBox, QLineEdit, QListWidget, QListWidgetItem
from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget

from ui_activity import ITEM_DATA
from ui_common import plain_label, provider_name


class ThreadSidebar(QWidget):
    """Select and filter conversation references without touching their history."""

    create = Signal()
    opened = Signal(str)

    def __init__(self):
        super().__init__()
        self.setObjectName("navigation")
        self.setMinimumWidth(175)
        self._conversations = []
        self._providers = {}
        self._active = None
        self._rows = None
        self._search_target = None

        layout = QVBoxLayout(self)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        new = QPushButton("+   New chat")
        new.setAccessibleName("New conversation")
        new.clicked.connect(self.create.emit)
        layout.addWidget(new)

        self._request_count = 0
        self.workspace_request = QPushButton()
        self.workspace_request.hide()
        layout.addWidget(self.workspace_request)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search chats")
        self.search.setAccessibleName("Search conversations")
        self.search.setClearButtonEnabled(True)
        hint = (
            "Search titles or providers. Start with is:draft to find saved drafts. "
            "Use Up or Down to choose a match, then Enter to open it."
        )
        self.search.setToolTip(hint)
        self.search.setAccessibleDescription(hint)
        self.search.installEventFilter(self)
        self.workspace_request.installEventFilter(self)
        self.search.textChanged.connect(self._clear_target)
        self.search.textChanged.connect(self._refresh)
        layout.addWidget(self.search)

        self.archived = QCheckBox("Show archived")
        self.archived.toggled.connect(self._refresh)
        self.list = QListWidget()
        self.list.setAccessibleName("Workspace conversations")
        self.list.itemActivated.connect(self._open)
        self.list.currentItemChanged.connect(self._open)
        layout.addWidget(self.list, 1)
        layout.addWidget(self.archived)

        self.empty = plain_label("", "muted")
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty)

    def set_request_count(self, count):
        self._request_count = count
        self.workspace_request.setVisible(bool(count))
        self._fit_request_label()

    def _fit_request_label(self):
        count = self._request_count
        button = self.workspace_request
        if not count:
            return
        label = f"Next request ({count})" if count > 1 else "Find request"
        button.setAccessibleName(label)
        button.setText(label)
        # Keep the action readable when the splitter returns to minimum width.
        margins = self.layout().contentsMargins()
        available = self.minimumWidth() - margins.left() - margins.right()
        if button.minimumSizeHint().width() > available:
            button.setText(f"{count} waiting")

    def set_threads(self, conversations, providers, active):
        """Refresh session navigation from the current workspace."""
        switched = active is not None and active != self._active
        self._conversations = conversations
        self._providers = providers
        if active != self._active:
            self._clear_target()
        self._active = active
        self._refresh()
        if switched:
            if self.list.currentItem() is None:
                self.search.clear()
            selected = self.list.currentItem()
            if selected is not None:
                self.list.scrollToItem(selected)

    def eventFilter(self, watched, event):
        if watched is self.workspace_request and event.type() == QEvent.Type.FontChange:
            # QPushButton updates its cached size after this event filter.
            QTimer.singleShot(0, self, self._fit_request_label)
        if watched is self.search and event.type() == QEvent.Type.FocusOut:
            self._clear_target()
        return super().eventFilter(watched, event)

    def _clear_target(self):
        if self._search_target is not None:
            self._search_target = None
            self._show_target()

    def _show_target(self):
        # Leave the current item on the open chat until the user presses Enter.
        found = False
        for index, (identity, title, name) in enumerate(self._rows or ()):
            item = self.list.item(index)
            chosen = identity == self._search_target
            prefix = "→ " if chosen else ""
            item.setText(f"{prefix}{title}\n{name}")
            if chosen:
                found = True
                self.list.scrollToItem(item)
        if self._rows:
            self.empty.setText("Match no longer visible. Choose again.")
            self.empty.setVisible(self._search_target is not None and not found)

    def move_match(self, step):
        if not self._rows:
            return
        identities = [row[0] for row in self._rows]
        anchor = self._search_target
        if anchor is None and not self.search.text().strip():
            anchor = self._active
        if anchor in identities:
            index = (identities.index(anchor) + step) % len(identities)
        else:
            index = 0 if step > 0 else -1
        self._search_target = identities[index]
        self._show_target()

    def search_match(self):
        if not self._rows:
            return None
        if self._search_target is None:
            return self._rows[0][0] if self.search.text().strip() else None
        # A refresh may have removed the chosen chat. Never substitute another.
        return next((row[0] for row in self._rows if row[0] == self._search_target), None)

    def _refresh(self, *_):
        query = self.search.text().strip().casefold()
        terms = query.split(maxsplit=1)
        drafts_only = bool(terms) and terms[0] == "is:draft"
        if drafts_only:
            query = terms[1] if len(terms) > 1 else ""
        rows = []
        for item in sorted(self._conversations, key=lambda entry: entry.get("updated", 0), reverse=True):
            if item.get("archived") and not self.archived.isChecked() and item["id"] != self._active:
                continue

            has_draft = item.get("has_draft", bool(item.get("draft")))
            if drafts_only and not has_draft:
                continue
            name = provider_name(self._providers, item.get("lead"))
            title = item.get("title") or "New conversation"
            if query not in f"{title} {name}".casefold():
                continue

            suffix = " · Archived" if item.get("archived") else ""
            if has_draft:
                name = f"Draft · {name}"
            row = (item["id"], f"{title}{suffix}", name)
            rows.append(row)

        if not rows:
            if drafts_only:
                self.empty.setText("No matching drafts.")
            elif query:
                self.empty.setText("No matching chats.")
            elif self._conversations:
                self.empty.setText("All chats are archived.")
            else:
                self.empty.setText("No chats in this workspace.")
        if rows != self._rows:
            self._replace_rows(rows)
            self.empty.setVisible(not rows)
            if self._search_target is not None:
                self._show_target()
        self._select_active()

    def _replace_rows(self, rows):
        offset = self.list.verticalScrollBar().value()
        with QSignalBlocker(self.list):
            self.list.clear()
            for conversation_id, title, name in rows:
                item = QListWidgetItem(f"{title}\n{name}")
                item.setData(ITEM_DATA, conversation_id)
                item.setToolTip(f"{title} · {name}")
                self.list.addItem(item)
        self.list.verticalScrollBar().setValue(offset)
        self._rows = rows

    def _select_active(self):
        index = next(
            (index for index, row in enumerate(self._rows) if row[0] == self._active),
            -1,
        )
        if index != self.list.currentRow():
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(index)

    def _open(self, item, *_):
        if item:
            self.opened.emit(item.data(ITEM_DATA))
