"""Searchable navigation for current and archived workspace conversations."""

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem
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

        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(plain_label("Chats", "threadTitle"), 1)
        new = QPushButton("New")
        new.setAccessibleName("New conversation")
        new.clicked.connect(self.create.emit)
        header.addWidget(new)
        layout.addLayout(header)

        self.search = QLineEdit()
        self.search.setPlaceholderText("Search chats")
        self.search.setAccessibleName("Search conversations")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._refresh)
        layout.addWidget(self.search)

        self.archived = QCheckBox("Show archived")
        self.archived.toggled.connect(self._refresh)
        layout.addWidget(self.archived)

        self.list = QListWidget()
        self.list.setAccessibleName("Workspace conversations")
        self.list.itemActivated.connect(self._open)
        self.list.currentItemChanged.connect(self._open)
        layout.addWidget(self.list, 1)

        self.empty = plain_label("", "muted")
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty)

    def set_threads(self, conversations, providers, active):
        """Refresh session navigation from the current workspace."""
        switched = active is not None and active != self._active
        self._conversations = conversations
        self._providers = providers
        self._active = active
        self._refresh()
        if switched:
            if self.list.currentItem() is None:
                self.search.clear()
            selected = self.list.currentItem()
            if selected is not None:
                self.list.scrollToItem(selected)

    def first_match(self):
        if self.search.text().strip() and self.list.count():
            return self.list.item(0).data(ITEM_DATA)
        return None

    def _refresh(self, *_):
        query = self.search.text().strip().casefold()
        rows = []
        for item in sorted(self._conversations, key=lambda entry: entry.get("updated", 0), reverse=True):
            if item.get("archived") and not self.archived.isChecked() and item["id"] != self._active:
                continue

            name = provider_name(self._providers, item.get("lead"))
            title = item.get("title") or "New conversation"
            if query not in f"{title} {name}".casefold():
                continue

            suffix = " · Archived" if item.get("archived") else ""
            row = (item["id"], f"{title}{suffix}", name)
            rows.append(row)

        if rows != self._rows:
            self._replace_rows(rows)
        self._select_active()

        self.empty.setText("No matching chats." if query else "No chats in this workspace.")
        self.empty.setVisible(not rows)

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
