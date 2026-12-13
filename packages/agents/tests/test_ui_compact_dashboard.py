"""Exercise narrow activity views without changing the selected destination."""

import unittest

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui_activity import DashboardWidget, ITEM_DATA


class CompactDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_compact_rows_keep_selection_and_restore_table_on_resize(self):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                conversation = backend.create()
                backend.edit(conversation, title="Private conversation")
                worker = backend.add_run(conversation, parent="parent", status="approval")
                other = backend.create()
                backend.add_run(other, status="approval")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.show()
                self.app.processEvents()

                activity = widget.activity
                destination = (conversation, "" if view == "recent" else worker["id"])
                item = next(
                    activity.topLevelItem(index)
                    for index in range(activity.topLevelItemCount())
                    if activity.topLevelItem(index).data(0, ITEM_DATA) == destination
                )
                activity.setCurrentItem(item)
                original = item.text(0)
                widget.resize(widget.minimumSize())
                self.app.processEvents()

                self.assertTrue(activity.isHeaderHidden())
                self.assertFalse(activity.horizontalScrollBar().isVisible())
                self.assertGreaterEqual(widget.open_button.width(), widget.open_button.sizeHint().width())
                self.assertEqual(widget.open_button.accessibleName(), "Open conversation")
                self.assertNotIn("Private conversation", item.text(0))
                self.assertIn("\n", item.text(0))
                if view == "active":
                    self.assertIn("— in · 0 out", item.text(0))
                if view == "attention":
                    self.assertIn("Decision needed", item.text(0))

                widget.show_titles.setChecked(True)
                self.app.processEvents()
                self.assertIn("Private conversation", activity.currentItem().text(0))
                QTest.keyClick(activity, Qt.Key.Key_Return)
                self.assertEqual(backend.focused, destination)
                self.assertEqual(backend.calls, [])

                widget.show_titles.setChecked(False)
                widget.resize(490, 270)
                self.app.processEvents()
                self.assertFalse(activity.isHeaderHidden())
                self.assertEqual(activity.currentItem().text(0), original)
                self.assertEqual(activity.currentItem().data(0, ITEM_DATA), destination)
                self.assertEqual(widget.open_button.text(), "Open conversation")
                widget.close()
