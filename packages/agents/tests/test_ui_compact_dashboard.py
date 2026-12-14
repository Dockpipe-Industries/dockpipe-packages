"""Exercise narrow activity views without changing the selected destination."""

import unittest
from unittest.mock import patch

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui_activity import DashboardWidget, ITEM_DATA


class CompactDashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_removed_selection_never_opens_a_replacement_after_polling(self):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                first = backend.create()
                backend.add_run(first, status="approval")
                other = backend.create()
                worker = backend.add_run(other, parent="lead", status="approval")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.show()
                self.app.processEvents()
                self.assertTrue(widget.open_button.isEnabled())
                backend.edit(first, archived=True)
                widget.refresh()
                widget.show_titles.setChecked(True)
                widget.refresh()
                self.assertFalse(widget.open_button.isEnabled())
                widget.open_button.click()
                self.assertIsNone(backend.focused)
                self.assertIn("Select", widget.status.text())
                widget.show_titles.setFocus()
                widget.activity.setFocus()
                self.app.processEvents()
                self.assertFalse(widget.open_button.isEnabled())
                QTest.keyClick(widget.activity, Qt.Key.Key_Return)
                self.assertIsNone(backend.focused)
                QTest.keyClick(widget.activity, Qt.Key.Key_Space)
                self.assertTrue(widget.open_button.isEnabled())
                QTest.keyClick(widget.activity, Qt.Key.Key_Return)
                self.assertEqual(backend.focused, (other, "" if view == "recent" else worker["id"]))
                self.assertEqual(backend.calls, [])

    def test_open_rechecks_destination_between_timer_ticks(self):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                identity = backend.create()
                run = backend.add_run(identity, status="approval")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                if view == "recent":
                    backend.edit(identity, archived=True)
                else:
                    run["status"] = "success"
                widget.open_button.click()
                self.assertIsNone(backend.focused)
                self.assertFalse(widget.open_button.isEnabled())
                self.assertEqual(widget.activity.topLevelItemCount(), 0)
                self.assertEqual(backend.calls, [])

    def test_busy_dashboard_does_not_redirect_when_data_returns(self):
        backend = FakeBackend()
        first = backend.create()
        backend.create()
        widget = DashboardWidget(backend, "recent")
        self.addCleanup(widget.close)
        with patch.object(backend, "dashboard_snapshot", side_effect=ValueError("Busy")):
            widget.open_button.click()
        self.assertIsNone(backend.focused)
        self.assertIn("unavailable", widget.status.text())
        backend.edit(first, archived=True)
        widget.refresh()
        widget.open_button.click()
        self.assertIsNone(backend.focused)
        self.assertFalse(widget.open_button.isEnabled())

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
