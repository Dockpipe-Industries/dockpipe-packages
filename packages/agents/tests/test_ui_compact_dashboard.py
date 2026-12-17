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

    def test_saved_filters_restore_without_titles_selection_or_a_provider_call(self):
        backend = FakeBackend()
        cid = backend.create(lead="peer")
        backend.edit(cid, title="Private title")
        backend.add_run(cid, provider="peer", parent="parent", status="approval")
        backend.add_run(cid, provider="fake", status="question")
        for view, activity in (("active", "workers"), ("attention", "waiting"), ("recent", "idle")):
            with self.subTest(view=view):
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.resize(275, 165)
                widget.show()
                self.app.processEvents()
                self.assertFalse(widget.save_filters.isEnabled())
                self.assertFalse(widget.filter_menu.geometry().intersects(widget.provider_filter.geometry()))
                widget.show_titles.click()
                widget.provider_filter.setCurrentIndex(widget.provider_filter.findData("peer"))
                widget.activity_filter.setCurrentIndex(widget.activity_filter.findData(activity))
                self.assertNotIn(view, backend.saved_filters)
                widget.save_filters.trigger()
                self.assertEqual(backend.saved_filters[view], ("peer", activity))
                widget.activity_filter.setCurrentIndex(0)
                self.assertTrue(widget.restore_filters.isEnabled())
                widget.close()

                restored = DashboardWidget(backend, view)
                self.addCleanup(restored.close)
                restored.show()
                self.app.processEvents()
                self.assertFalse(restored.show_titles.isChecked())
                self.assertEqual(restored.provider_filter.currentData(), "peer")
                self.assertEqual(restored.activity_filter.currentData(), activity)
                self.assertEqual(restored.activity.topLevelItemCount(), 1)
                self.assertNotIn("Private title", restored.activity.topLevelItem(0).text(0))
                self.assertFalse(restored.open_button.isEnabled())
                restored.provider_filter.setCurrentIndex(0)
                restored.restore_filters.trigger()
                self.assertEqual(restored.provider_filter.currentData(), "peer")
                self.assertFalse(restored.open_button.isEnabled())
                restored.forget_filters.trigger()
                self.assertEqual(restored.provider_filter.currentData(), "peer")
                self.assertEqual(backend.saved_filters[view], (None, None))
                restored.close()
        self.assertFalse(backend.calls)

    def test_waiting_across_providers_is_temporary_and_cancels_held_open(self):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                for provider, status in (("fake", "approval"), ("peer", "question")):
                    cid = backend.create(lead=provider)
                    backend.edit(cid, title="Private title", active_count=1, waiting_count=1)
                    backend.add_run(cid, provider=provider, status=status)
                backend.create(lead="peer")
                backend.saved_filters[view] = ("fake", None)
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.resize(275, 165)
                widget.show()
                self.app.processEvents()
                self.assertEqual(widget.activity.topLevelItemCount(), 1)
                self.assertIn("1 waiting", widget.hidden_rows.text())
                widget.activity.topLevelItem(0).setSelected(True)
                widget.open_button.pressed.emit()
                menu = widget.filter_menu.menu()
                menu.popup(widget.mapToGlobal(widget.rect().topLeft()))
                menu.setActiveAction(widget.show_waiting)
                with patch.object(backend, "dashboard_snapshot", wraps=backend.dashboard_snapshot) as read:
                    QTest.keyClick(menu, Qt.Key.Key_Return)
                    read.assert_called_once()
                widget.open_button.clicked.emit()
                self.assertIsNone(backend.focused)
                self.assertFalse(widget.open_button.isEnabled())
                self.assertFalse(widget.show_waiting.isEnabled())
                self.assertIsNone(widget.provider_filter.currentData())
                self.assertEqual(widget.activity_filter.currentData(), "waiting")
                self.assertEqual(widget.activity.topLevelItemCount(), 2)
                self.assertFalse(widget.show_titles.isChecked())
                self.assertEqual(backend.saved_filters[view], ("fake", None))
                widget.clear_filters.trigger()
                self.assertIsNone(widget.activity_filter.currentData())
                self.assertFalse(widget.clear_filters.isEnabled())
                self.assertTrue(widget.show_waiting.isEnabled())
                widget.restore_filters.trigger()
                self.assertEqual(widget.provider_filter.currentData(), "fake")
                self.assertFalse(widget.open_button.isEnabled())
                self.assertFalse(backend.calls)
                widget.close()

    def test_delayed_saved_filters_do_not_replace_a_new_waiting_view(self):
        backend = FakeBackend()
        cid = backend.create()
        backend.add_run(cid, provider="fake", status="approval")
        backend.saved_filters["attention"] = ("removed", "failure")
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        with patch.object(backend, "dashboard_filters", side_effect=ValueError("busy")):
            widget.show()
            self.app.processEvents()
            self.assertIn("unavailable", widget.status.text())
            widget.show_waiting.trigger()
        widget.refresh()
        self.assertEqual(widget.activity_filter.currentData(), "waiting")
        self.assertIsNone(widget.provider_filter.currentData())
        self.assertEqual(widget.activity.topLevelItemCount(), 1)
        self.assertFalse(widget.open_button.isEnabled())
        self.assertTrue(widget.restore_filters.isEnabled())
        widget.restore_filters.trigger()
        self.assertEqual(widget.provider_filter.currentData(), "removed")
        self.assertEqual(widget.activity_filter.currentData(), "failure")
        self.assertEqual(widget.activity.topLevelItemCount(), 0)
        self.assertFalse(backend.calls)

    def test_saved_missing_provider_never_widens_to_other_waiting_tasks(self):
        backend = FakeBackend()
        cid = backend.create()
        backend.add_run(cid, provider="fake", status="approval")
        backend.saved_filters["attention"] = ("removed", "waiting")
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        self.assertEqual(widget.provider_filter.currentData(), "removed")
        self.assertEqual(widget.activity.topLevelItemCount(), 0)
        self.assertIn("1 waiting", widget.hidden_rows.text())
        with patch.object(backend, "save_dashboard_filters", side_effect=ValueError("busy")):
            widget.forget_filters.trigger()
        self.assertIn("Could not update", widget.status.text())
        self.assertTrue(widget.forget_filters.isEnabled())
        widget.forget_filters.trigger()
        self.assertFalse(widget.forget_filters.isEnabled())
        widget.provider_filter.setCurrentIndex(0)
        self.assertEqual(widget.activity.topLevelItemCount(), 1)
        self.assertFalse(widget.open_button.isEnabled())

    def test_activity_filters_combine_with_provider_and_preserve_hidden_alerts(self):
        backend = FakeBackend()
        cid = backend.create()
        backend.add_run(cid, provider="fake", status="unknown", writes_paused=True)
        backend.add_run(cid, provider="fake", status="approval")
        worker = backend.add_run(cid, provider="peer", parent="lead", status="question")
        backend.add_run(cid, provider="peer", status="running")
        attention = DashboardWidget(backend, "attention")
        active = DashboardWidget(backend, "active")
        for widget in (active, attention):
            self.addCleanup(widget.close)
            widget.resize(275, 165)
            widget.show()
        self.app.processEvents()

        attention.open_button.pressed.emit()
        picker = attention.activity_filter
        QTest.keyClick(picker, Qt.Key.Key_Down)
        self.assertEqual(picker.currentText(), "Waiting")
        attention.open_button.clicked.emit()
        self.assertIsNone(backend.focused)
        self.assertFalse(attention.open_button.isEnabled())
        self.assertEqual(attention.activity.topLevelItemCount(), 2)
        self.assertEqual(active.activity.topLevelItemCount(), 3)

        attention.provider_filter.setCurrentIndex(attention.provider_filter.findData("peer"))
        self.app.processEvents()
        item = attention.activity.topLevelItem(0)
        self.assertEqual(item.data(0, ITEM_DATA), (cid, worker["id"]))
        self.assertEqual(attention.hidden_rows.text(), "2 hidden · 1 waiting · Writes paused")
        self.assertGreaterEqual(attention.activity.viewport().height(), attention.activity.visualItemRect(item).height())
        self.assertTrue(attention.rect().contains(picker.geometry()))
        self.assertFalse(picker.geometry().intersects(attention.provider_filter.geometry()))
        picker.setCurrentText("Paused")
        self.assertEqual(attention.activity.topLevelItemCount(), 0)
        self.assertIn("filter", attention.status.text())
        attention.provider_filter.setCurrentIndex(0)
        self.assertEqual(attention.activity.topLevelItemCount(), 1)
        self.assertIn("2 waiting", attention.hidden_rows.text())

        active.activity_filter.setCurrentText("Workers")
        self.assertEqual(active.activity.topLevelItemCount(), 1)
        self.assertEqual(active.activity.topLevelItem(0).data(0, ITEM_DATA), (cid, worker["id"]))
        self.assertEqual(picker.currentText(), "Paused")
        active.activity_filter.setCurrentText("Running")
        self.assertEqual(active.activity.topLevelItemCount(), 1)
        self.assertIn("2 waiting", active.hidden_rows.text())
        self.assertFalse(backend.calls)

    def test_request_filters_distinguish_approvals_from_questions_in_each_widget(self):
        backend = FakeBackend()
        first = backend.create()
        second = backend.create()
        approval = backend.add_run(first, status="approval")
        question = backend.add_run(second, status="question")
        backend.edit(first, active_count=1, waiting_count=1, approval_count=1)
        backend.edit(second, active_count=1, waiting_count=1, question_count=1)
        for view in ("active", "attention", "recent"):
            widget = DashboardWidget(backend, view)
            self.addCleanup(widget.close)
            for label, cid, run in (("Approvals", first, approval), ("Questions", second, question)):
                with self.subTest(view=view, label=label):
                    widget.activity_filter.setCurrentText(label)
                    self.assertEqual(widget.activity.topLevelItemCount(), 1)
                    item = widget.activity.topLevelItem(0)
                    self.assertEqual(item.data(0, ITEM_DATA), (cid, "" if view == "recent" else run["id"]))
                    self.assertFalse(widget.open_button.isEnabled())
                    self.assertIn("1 waiting", widget.hidden_rows.text())
            widget.activity_filter.setCurrentText("Waiting")
            self.assertEqual(widget.activity.topLevelItemCount(), 2)
        self.assertIsNone(backend.focused)
        self.assertFalse(backend.calls)

    def test_filtered_recent_tracks_pending_chats_without_reselecting_them(self):
        backend = FakeBackend()
        cid = backend.create()
        backend.create()
        backend.edit(cid, active_count=2, waiting_count=1, latest_run={"provider": "peer", "status": "success"})
        recent = DashboardWidget(backend, "recent")
        self.addCleanup(recent.close)
        recent.show()
        recent.activity_filter.setCurrentText("Waiting")
        item = recent.activity.topLevelItem(0)
        self.assertEqual(recent.activity.topLevelItemCount(), 1)
        self.assertEqual(item.data(0, ITEM_DATA), (cid, ""))
        item.setSelected(True)
        recent.open_button.pressed.emit()
        backend.edit(cid, waiting_count=0)
        recent.refresh()
        self.assertIn("filter", recent.status.text())
        self.assertEqual(recent.activity.topLevelItemCount(), 0)
        backend.edit(cid, waiting_count=1)
        recent.refresh()
        recent.open_button.clicked.emit()
        self.assertIsNone(backend.focused)
        self.assertFalse(recent.open_button.isEnabled())
        recent.activity_filter.setCurrentText("Idle")
        self.assertEqual(recent.activity.topLevelItemCount(), 1)
        self.assertIn("1 waiting", recent.hidden_rows.text())
        self.assertFalse(backend.calls)

    def test_provider_filter_is_independent_and_recent_uses_the_lead_not_the_last_worker(self):
        backend = FakeBackend()
        first = backend.create(lead="fake")
        second = backend.create(lead="peer")
        backend.edit(first, title="Private title", latest_run={"provider": "peer", "status": "running"})
        worker = backend.add_run(first, provider="peer", parent="parent", status="approval")
        backend.add_run(second, provider="fake", status="question")
        active = DashboardWidget(backend, "active")
        attention = DashboardWidget(backend, "attention")
        recent = DashboardWidget(backend, "recent")
        for widget in (active, attention, recent):
            self.addCleanup(widget.close)
            widget.resize(310, 230)
            widget.show()
        self.app.processEvents()

        active.provider_filter.setCurrentIndex(active.provider_filter.findData("peer"))
        self.assertEqual(active.activity.topLevelItemCount(), 1)
        self.assertIn("1 waiting", active.hidden_rows.text())
        self.assertEqual(attention.activity.topLevelItemCount(), 2)
        self.assertEqual(recent.activity.topLevelItemCount(), 2)
        for widget, expected in ((attention, (first, worker["id"])), (recent, (second, ""))):
            widget.provider_filter.setCurrentIndex(widget.provider_filter.findData("peer"))
            self.assertEqual(widget.activity.topLevelItemCount(), 1)
            item = widget.activity.topLevelItem(0)
            self.assertEqual(item.data(0, ITEM_DATA), expected)
            self.assertNotIn("Private title", item.text(0))
            self.assertFalse(widget.open_button.isEnabled())
            widget.activity.setCurrentItem(item)
            item.setSelected(True)
            with patch("ui_activity.request_host_focus"):
                widget.open_button.click()
            self.assertEqual(backend.take_focus(), expected)
        self.assertFalse(backend.calls)

    def test_reserved_edit_shows_only_its_source_and_rejects_a_replaced_link(self):
        backend = FakeBackend()
        cid = backend.create()
        backend.add_run(cid, status="success")
        worker = backend.add_run(
            cid, parent="lead", status="success", writes_paused=True, status_revision=1,
        )
        attention = DashboardWidget(backend, "attention")
        active = DashboardWidget(backend, "active")
        for widget in (attention, active):
            self.addCleanup(widget.close)
            widget.show()
        self.app.processEvents()

        self.assertEqual(active.activity.topLevelItemCount(), 0)
        self.assertEqual(attention.activity.topLevelItemCount(), 1)
        item = attention.activity.topLevelItem(0)
        self.assertEqual(item.data(0, ITEM_DATA), (cid, worker["id"]))
        self.assertIn("File edit reserved", item.text(0) + item.text(2))
        self.assertTrue(attention.open_button.isEnabled())
        attention.open_button.pressed.emit()
        worker["status_revision"] += 1
        attention.refresh()
        attention.open_button.clicked.emit()
        self.assertIsNone(backend.focused)
        self.assertFalse(attention.open_button.isEnabled())

        attention.activity_filter.setCurrentText("Paused")
        self.assertEqual(attention.activity.topLevelItemCount(), 1)
        worker["writes_paused"] = False
        attention.refresh()
        self.assertEqual(attention.activity.topLevelItemCount(), 0)

    def test_filtered_widget_does_not_switch_provider_or_reuse_a_held_click(self):
        backend = FakeBackend()
        cid = backend.create()
        selected = backend.add_run(cid, provider="peer", status="approval")
        backend.add_run(cid, provider="fake", status="failure", writes_paused=True)
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        picker = widget.provider_filter
        widget.open_button.pressed.emit()
        picker.setCurrentIndex(picker.findData("peer"))
        widget.open_button.clicked.emit()
        self.assertIsNone(backend.focused)
        self.assertIn("Writes paused", widget.hidden_rows.text())
        widget.resize(275, 165)
        self.app.processEvents()
        activity = widget.activity
        first_row = activity.visualItemRect(activity.topLevelItem(0))
        self.assertGreaterEqual(activity.viewport().height(), first_row.height())
        backend.state["providers"].pop()
        selected["status"] = "success"
        widget.refresh()
        self.assertEqual(picker.currentData(), "peer")
        self.assertEqual(widget.activity.topLevelItemCount(), 0)
        self.assertIn("filter", widget.status.text())
        self.assertFalse(widget.open_button.isEnabled())
        selected.update(status="approval", status_revision=2)
        widget.refresh()
        self.assertEqual(widget.activity.topLevelItemCount(), 1)
        self.assertFalse(widget.open_button.isEnabled())
        picker.setCurrentIndex(0)
        self.assertTrue(widget.hidden_rows.isHidden())
        self.assertEqual(widget.activity.topLevelItemCount(), 2)
        self.assertFalse(backend.calls)

    def test_recent_tracks_older_activity_separately_from_the_latest_usage(self):
        backend = FakeBackend()
        cid = backend.create()
        conversation = backend.state["conversations"][0]
        conversation.update(
            latest_run={"provider": "peer", "status": "success", "input": 0},
            active_count=2,
            waiting_count=1,
            question_count=1,
        )
        widget = DashboardWidget(backend, "recent")
        self.addCleanup(widget.close)
        widget.resize(310, 230)
        widget.show()
        self.app.processEvents()
        row = widget.activity.currentItem()
        self.assertIn("2 active · 1 waiting", widget.status.text())
        self.assertIn("This chat · 2 active · 1 waiting", row.toolTip(0))
        self.assertIn("Approvals · 0 · Questions · 1", row.toolTip(0))
        self.assertIn("Last run · Peer provider · Chat · Completed", row.toolTip(0))
        self.assertIn("0 in · — out", row.toolTip(0))
        self.assertEqual(row.data(0, Qt.ItemDataRole.AccessibleDescriptionRole), row.toolTip(0))

        conversation.update(active_count=1, waiting_count=0, question_count=0)
        widget.refresh()
        self.assertIn("1 active", widget.status.accessibleName())
        self.assertNotIn("waiting", row.toolTip(0))
        self.assertNotIn("Questions", row.toolTip(0))
        conversation.update(active_count=0)
        widget.refresh()
        self.assertIn("Completed", widget.status.text())
        self.assertNotIn("This chat", row.toolTip(0))
        self.assertIs(widget.activity.currentItem(), row)
        self.assertEqual(row.data(0, ITEM_DATA), (cid, ""))
        self.assertEqual(backend.calls, [])

    def test_recent_usage_refreshes_without_replacing_the_chat_or_retaining_old_counts(self):
        backend = FakeBackend()
        cid = backend.create()
        latest = {"provider": "helper", "worker_number": 1, "status": "running", "input": 0}
        conversation = backend.state["conversations"][0]
        conversation["latest_run"] = latest
        widget = DashboardWidget(backend, "recent")
        self.addCleanup(widget.close)
        widget.resize(310, 230)
        widget.show()
        self.app.processEvents()
        row = widget.activity.currentItem()
        self.assertEqual(row.data(0, ITEM_DATA), (cid, ""))
        self.assertIn("helper · Worker 1 · Running", row.toolTip(0))
        self.assertIn("0 in · — out", row.toolTip(0))
        self.assertEqual(row.data(0, Qt.ItemDataRole.AccessibleDescriptionRole), row.toolTip(0))
        latest.update(status="success", run_tokens=0)
        widget.refresh()
        self.assertIn("Run total · 0", row.toolTip(0))
        self.assertIn("Completed", widget.status.text())
        widget.resize(620, 270)
        self.app.processEvents()
        self.assertEqual(row.data(2, Qt.ItemDataRole.AccessibleDescriptionRole), row.toolTip(2))
        self.assertIn("Run total · 0", row.toolTip(2))
        conversation.pop("latest_run")
        widget.refresh()
        self.assertEqual(row.data(2, Qt.ItemDataRole.AccessibleDescriptionRole), "")
        self.assertNotIn("Run total", row.toolTip(2))
        self.assertNotIn("Completed", widget.status.text())
        self.assertEqual(backend.calls, [])

    def test_not_sent_filters_worker_alerts_and_only_the_latest_run_in_recent(self):
        backend = FakeBackend()
        cid = backend.create(lead="fake")
        worker = backend.add_run(cid, provider="peer", parent="lead", status="failure", unsent=True)
        backend.edit(cid, latest_run=worker)
        other = backend.create(lead="peer")
        failed = backend.add_run(other, provider="peer", status="failure")
        backend.edit(other, latest_run=failed)
        backend.add_run(other, status="approval")
        backend.create()

        for view, provider, run_id in (("attention", "peer", worker["id"]), ("recent", "fake", "")):
            with self.subTest(view=view):
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.resize(275, 165)
                widget.show()
                self.app.processEvents()
                widget.activity_filter.setCurrentText("Not sent")
                self.assertEqual(widget.activity.topLevelItemCount(), 1)
                widget.provider_filter.setCurrentIndex(widget.provider_filter.findData(provider))
                item = widget.activity.topLevelItem(0)
                self.assertEqual(item.data(0, ITEM_DATA), (cid, run_id))
                if view == "attention":
                    self.assertIn("1 waiting", widget.hidden_rows.text())
                item.setSelected(True)
                widget.open_button.pressed.emit()
                if view == "recent":
                    backend.edit(cid, latest_run={"provider": "fake", "status": "success"})
                else:
                    worker["unsent"] = False
                widget.refresh()
                self.assertEqual(widget.activity.topLevelItemCount(), 0)
                widget.open_button.clicked.emit()
                self.assertIsNone(backend.focused)
                worker["unsent"] = True
        self.assertFalse(backend.calls)

    def test_recent_unsent_worker_label_clears_without_changing_the_chat_target(self):
        backend = FakeBackend()
        cid = backend.create()
        latest = {"provider": "helper", "worker_number": 1, "status": "failure", "unsent": True}
        backend.state["conversations"][0]["latest_run"] = latest
        widget = DashboardWidget(backend, "recent")
        self.addCleanup(widget.close)
        widget.resize(310, 230)
        widget.show()
        self.app.processEvents()
        row = widget.activity.currentItem()
        self.assertIn("Failed · Not sent", row.toolTip(0))
        self.assertIn("Not sent", widget.status.accessibleName())
        latest["unsent"] = False
        widget.refresh()
        self.assertEqual(row.data(0, ITEM_DATA), (cid, ""))
        self.assertNotIn("Not sent", row.toolTip(0))
        self.assertNotIn("Not sent", widget.status.accessibleName())
        self.assertIn("Failed", row.toolTip(0))
        self.assertFalse(backend.calls)

    def test_only_visible_widgets_poll_history(self):
        backend = FakeBackend()
        identity = backend.create()
        backend.add_run(identity, status="approval")
        with patch.object(backend, "dashboard_snapshot", wraps=backend.dashboard_snapshot) as read:
            widget = DashboardWidget(backend, "recent")
            self.addCleanup(widget.close)
            read.assert_not_called()
            self.assertFalse(widget.open_button.isEnabled())
            widget.show()
            self.assertEqual(read.call_count, 1)
            self.assertTrue(widget._timer.isActive())
            self.assertEqual(widget.activity.topLevelItemCount(), 1)

            widget.hide()
            self.assertFalse(widget._timer.isActive())
            backend.edit(identity, archived=True)
            QTest.qWait(widget._timer.interval() + 80)
            self.assertEqual(read.call_count, 1)
            widget.show()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(widget.activity.topLevelItemCount(), 0)
            self.assertFalse(widget.open_button.isEnabled())
            self.assertEqual(backend.calls, [])

    @patch("ui_activity.request_host_focus")
    def test_open_press_cannot_follow_a_new_selection(self, request_focus):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                backend.add_run(backend.create(), status="approval")
                backend.add_run(backend.create(), status="approval")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.show()
                self.app.processEvents()
                other = widget.activity.topLevelItem(1)
                self.assertFalse(other.isSelected())
                QTest.mousePress(widget.open_button, Qt.MouseButton.LeftButton)
                widget.activity.setCurrentItem(other)
                QTest.mouseRelease(widget.open_button, Qt.MouseButton.LeftButton)
                self.assertIsNone(backend.focused)
                request_focus.assert_not_called()
                widget.open_button.click()
                self.assertEqual(backend.focused, other.data(0, ITEM_DATA))
                request_focus.assert_called_once()
                request_focus.reset_mock()

    @patch("ui_activity.request_host_focus")
    def test_open_press_expires_when_the_same_row_is_selected_again(self, request_focus):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                backend.add_run(backend.create(), status="approval")
                backend.add_run(backend.create(), status="question")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.show()
                self.app.processEvents()
                first = widget.activity.currentItem()
                identity = first.data(0, ITEM_DATA)
                QTest.mousePress(widget.open_button, Qt.MouseButton.LeftButton)
                widget.activity.setCurrentItem(widget.activity.topLevelItem(1))
                widget.activity.setCurrentItem(first)
                QTest.mouseRelease(widget.open_button, Qt.MouseButton.LeftButton)
                self.assertIsNone(backend.focused)
                request_focus.assert_not_called()
                widget.open_button.click()
                self.assertEqual(backend.focused, identity)
                request_focus.assert_called_once_with()
                request_focus.reset_mock()
                widget.close()

    @patch("ui_activity.request_host_focus")
    def test_interrupted_open_needs_a_fresh_press_after_recovery(self, request_focus):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                cid = backend.create()
                run = backend.add_run(cid, status="question")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                with patch.object(backend, "dashboard_snapshot", side_effect=ValueError("Busy")):
                    widget.show()
                    self.app.processEvents()
                widget.refresh()
                widget.activity.setFocus()
                self.app.processEvents()
                self.assertFalse(widget.open_button.isEnabled())
                QTest.keyClick(widget.activity, Qt.Key.Key_Return)
                self.assertIsNone(backend.focused)
                QTest.keyClick(widget.activity, Qt.Key.Key_Space)
                self.assertTrue(widget.open_button.isEnabled())
                widget.open_button.pressed.emit()
                with patch.object(backend, "dashboard_snapshot", side_effect=ValueError("Busy")):
                    widget.refresh()
                widget.refresh()
                self.assertFalse(widget.open_button.isEnabled())
                QTest.keyClick(widget.activity, Qt.Key.Key_Space)
                self.assertTrue(widget.open_button.isEnabled())
                widget.open_button.clicked.emit()
                self.assertIsNone(backend.focused)
                request_focus.assert_not_called()

                # Refreshing usage or titles without changing the target is harmless.
                widget.open_button.pressed.emit()
                run["input"] = 17
                widget.show_titles.setChecked(True)
                widget.refresh()
                widget.open_button.clicked.emit()
                self.assertEqual(backend.focused, (cid, "" if view == "recent" else run["id"]))
                request_focus.assert_called_once_with()
                request_focus.reset_mock()
                widget.close()

    def test_removed_worker_keeps_keyboard_cursor_in_the_visible_page(self):
        backend = FakeBackend()
        runs = [backend.add_run(backend.create(), parent="lead", status="approval") for _ in range(35)]
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        activity = widget.activity
        activity.setCurrentItem(activity.topLevelItem(21))
        self.app.processEvents()
        offset = activity.verticalScrollBar().value()
        self.assertGreater(offset, 0)
        runs[21]["status"] = "success"
        widget.refresh()
        self.app.processEvents()
        self.assertEqual(activity.verticalScrollBar().value(), offset)
        self.assertIs(activity.currentItem(), activity.itemAt(0, 0))
        self.assertFalse(widget.open_button.isEnabled())
        QTest.keyClick(activity, Qt.Key.Key_Return)
        self.assertIsNone(backend.focused)
        QTest.keyClick(activity, Qt.Key.Key_Space)
        self.assertTrue(widget.open_button.isEnabled())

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

    def test_replaced_alert_requires_reselection_even_when_labels_match(self):
        backend = FakeBackend()
        identity = backend.create()
        worker = backend.add_run(identity, parent="lead", status="question", status_revision=1)
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        worker["input"] = 17
        widget.refresh()
        self.assertTrue(widget.open_button.isEnabled())

        worker["status_revision"] = 3
        widget.open_button.click()
        self.assertIsNone(backend.focused)
        self.assertFalse(widget.open_button.isEnabled())
        self.assertIn("Select", widget.status.text())
        worker.update(status="unknown", status_revision=4)
        widget.refresh()
        self.assertIsNotNone(widget.activity.currentItem())
        self.assertIn("Outcome unknown", widget.activity.currentItem().text(0) + widget.activity.currentItem().text(2))
        self.assertFalse(widget.activity.currentItem().isSelected())
        self.assertFalse(widget.open_button.isEnabled())
        QTest.keyClick(widget.activity, Qt.Key.Key_Space)
        QTest.keyClick(widget.activity, Qt.Key.Key_Return)
        self.assertEqual(backend.focused, (identity, worker["id"]))
        self.assertFalse(backend.calls)

    @patch("ui_activity.request_host_focus")
    def test_active_approval_cannot_follow_a_replacement_or_resumed_task(self, request_focus):
        backend = FakeBackend()
        identity = backend.create()
        worker = backend.add_run(identity, parent="lead", status="approval", status_revision=0)
        widget = DashboardWidget(backend, "active")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()

        worker["status_revision"] = 2
        widget.open_button.click()
        self.assertFalse(widget.open_button.isEnabled())
        QTest.keyClick(widget.activity, Qt.Key.Key_Space)
        self.assertTrue(widget.open_button.isEnabled())
        worker.update(status="running", status_revision=3)
        widget.refresh()
        self.assertFalse(widget.open_button.isEnabled())
        request_focus.assert_not_called()

        QTest.keyClick(widget.activity, Qt.Key.Key_Space)
        QTest.keyClick(widget.activity, Qt.Key.Key_Return)
        self.assertEqual(backend.focused, (identity, worker["id"]))
        request_focus.assert_called_once_with()

    def test_open_rechecks_destination_between_timer_ticks(self):
        for view in ("active", "attention", "recent"):
            with self.subTest(view=view):
                backend = FakeBackend()
                identity = backend.create()
                run = backend.add_run(identity, status="approval")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.show()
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
        widget.show()
        with patch.object(backend, "dashboard_snapshot", side_effect=ValueError("Busy")):
            widget.open_button.click()
        self.assertIsNone(backend.focused)
        self.assertIn("unavailable", widget.status.text())
        backend.edit(first, archived=True)
        widget.refresh()
        widget.open_button.click()
        self.assertIsNone(backend.focused)
        self.assertFalse(widget.open_button.isEnabled())

    def test_task_widgets_keep_run_totals_distinct_from_latest_counters(self):
        for view in ("active", "attention"):
            with self.subTest(view=view):
                backend = FakeBackend()
                conversation = backend.create()
                worker = backend.add_run(
                    conversation, parent="lead", status="question", input=2, output=0,
                    run_tokens=1234, question_text="Private question",
                )
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.show()
                self.app.processEvents()
                item = widget.activity.topLevelItem(0)
                self.assertEqual(item.text(3), "2 in · 0 out")
                self.assertIn("Run total · 1,234", item.toolTip(3))
                self.assertNotIn("Private question", item.toolTip(3))
                widget.resize(440, 240)
                worker.update(input=132451, output=2061, run_tokens=167320)
                widget.refresh()
                self.app.processEvents()
                self.assertTrue(widget.activity.isHeaderHidden())
                self.assertFalse(widget.activity.horizontalScrollBar().isVisible())
                self.assertIn("132,451 in · 2,061 out", widget.activity.currentItem().text(0))
                worker.update(input=2, output=0, run_tokens=1234)
                widget.refresh()
                item = widget.activity.currentItem()
                for width in (310, 620, 310):
                    widget.resize(width, 240)
                    self.app.processEvents()
                    column = 0 if width == 310 else 3
                    if column == 0:
                        self.assertTrue(item.toolTip(0).startswith(item.text(0) + "\n"))
                    self.assertIn("Run total · 1,234", item.toolTip(column))
                    self.assertEqual(item.data(column, Qt.ItemDataRole.AccessibleDescriptionRole), item.toolTip(column))
                worker.pop("run_tokens")
                widget.refresh()
                self.assertIn("Run total · —", item.toolTip(0))
                self.assertNotIn("1,234", item.toolTip(0))
                worker.update(input=0, run_tokens=0)
                widget.refresh()
                selected = widget.activity.currentItem()
                self.assertIn("Run total · 0", selected.toolTip(0))
                self.assertIn("0 in · 0 out", selected.text(0))
                self.assertEqual(selected.data(0, ITEM_DATA), (conversation, worker["id"]))
                self.assertEqual(backend.calls, [])
                widget.close()

    def test_long_workspace_keeps_worker_progress_and_tokens_visible_at_minimum_size(self):
        backend = FakeBackend()
        name = "large company multi agent engineering project"
        backend.state["workspace"] = "/workspaces/" + name
        cid = backend.create()
        backend.add_run(cid, parent="lead", status="question", worker_counts={"active": 1, "success": 2})
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        widget.resize(widget.minimumSize())
        widget.show()
        self.app.processEvents()
        self.assertIn("2/3 succeeded", widget.status.text())
        self.assertIn(name, widget.status.toolTip())
        self.assertEqual(widget.status.accessibleName(), widget.status.toolTip())
        activity = widget.activity
        self.assertGreaterEqual(activity.viewport().height(), activity.visualItemRect(activity.currentItem()).height())
        widget.resize(900, 300)
        self.app.processEvents()
        self.assertIn(name, widget.status.text())
        self.assertFalse(backend.calls)

    @patch("ui_activity.request_host_focus")
    def test_matching_worker_id_prefixes_expand_only_within_the_same_chat(self, request_focus):
        backend = FakeBackend()
        cid = backend.create()
        other = backend.create()
        for conversation, identity in (
            (other, "abcd1234other"),
            (cid, "abcd1234first"),
            (cid, "abcd1234second"),
        ):
            backend.add_run(
                conversation, id=identity, parent=f"lead-{identity}", status="failure", worker_number=1,
            )
        widget = DashboardWidget(backend, "attention")
        self.addCleanup(widget.close)
        widget.resize(300, 300)
        widget.show()
        self.app.processEvents()
        activity = widget.activity
        self.assertTrue(activity.topLevelItem(0).text(0).startswith("Worker 1 · Chat "))
        self.assertTrue(activity.topLevelItem(1).text(0).startswith("Worker 1 · abcd1234first · "))
        self.assertTrue(activity.topLevelItem(2).text(0).startswith("Worker 1 · abcd1234second · "))

        activity.setCurrentItem(activity.topLevelItem(2))
        backend.state["runs"][1]["status"] = "success"
        widget.refresh()
        self.assertTrue(activity.currentItem().text(0).startswith("Worker 1 · Chat "))
        widget.open_button.click()
        request_focus.assert_called_once_with()
        self.assertEqual(backend.focused, (cid, "abcd1234second"))

    @patch("ui_activity.request_host_focus")
    def test_long_chat_title_keeps_same_provider_workers_distinct(self, request_focus):
        for view in ("active", "attention"):
            with self.subTest(view=view):
                backend = FakeBackend()
                cid = backend.create()
                backend.edit(cid, title="Very long conversation title " * 5)
                workers = [
                    backend.add_run(cid, parent="lead", status="approval", worker_number=number)
                    for number in (1, 2)
                ]
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.resize(widget.minimumSize())
                widget.show()
                widget.show_titles.setChecked(True)
                activity = widget.activity
                for width in (widget.minimumWidth(), 740):
                    widget.resize(width, 280)
                    self.app.processEvents()
                    for index in range(2):
                        item = activity.topLevelItem(index)
                        destination = item.data(0, ITEM_DATA)
                        worker = next(run for run in workers if run["id"] == destination[1])
                        prefix = f"Worker {worker['worker_number']} · "
                        self.assertTrue(item.text(0).startswith(prefix))
                        self.assertLess(activity.fontMetrics().horizontalAdvance(prefix), activity.columnWidth(0))

                destination = activity.topLevelItem(1).data(0, ITEM_DATA)
                QTest.keyClick(activity, Qt.Key.Key_Down)
                self.assertEqual(activity.currentItem(), activity.topLevelItem(1))
                QTest.keyClick(activity, Qt.Key.Key_Return)
                self.assertEqual(backend.focused, destination)
                self.assertEqual(backend.calls, [])
                widget.close()

    def test_worker_progress_tracks_selection_and_keeps_the_request_bound(self):
        for view in ("active", "attention"):
            with self.subTest(view=view):
                backend = FakeBackend()
                cid = backend.create()
                worker = backend.add_run(
                    cid, parent="lead", status="question", status_revision=1,
                    worker_counts={"success": 1, "active": 2, "unknown": 1, "cancelled": 1},
                    active_worker_counts={"question": 1, "cancelling": 1},
                )
                backend.add_run(cid, parent="other", status="approval")
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.resize(310, 230)
                widget.show()
                self.app.processEvents()
                item = widget.activity.currentItem()
                self.assertIn("sample · Workers · 1/5 succeeded", widget.status.text())
                self.assertIn("2 active · 1 succeeded · 1 cancelled · 1 unknown", item.toolTip(0))
                self.assertIn("Active workers · 1 awaiting an answer · 1 stopping", item.toolTip(0))
                self.assertEqual(item.data(0, Qt.ItemDataRole.AccessibleDescriptionRole), item.toolTip(0))
                QTest.keyClick(widget.activity, Qt.Key.Key_Down)
                self.assertEqual(widget.status.text(), "sample")
                QTest.keyClick(widget.activity, Qt.Key.Key_Up)
                self.assertIn("1/5 succeeded", widget.status.text())

                worker["worker_counts"] = {"success": 2, "active": 1, "unknown": 1, "cancelled": 1}
                worker["active_worker_counts"] = {"question": 1}
                widget.refresh()
                self.assertIs(item, widget.activity.currentItem())
                self.assertIn("2/5 succeeded", widget.status.text())
                self.assertTrue(widget.open_button.isEnabled())
                widget.resize(800, 270)
                self.app.processEvents()
                self.assertIn("1 active · 2 succeeded", item.toolTip(3))
                self.assertIn("Active workers · 1 awaiting an answer", item.toolTip(3))
                self.assertNotIn("stopping", item.toolTip(3))
                worker["status_revision"] = 2
                widget.refresh()
                self.assertFalse(widget.open_button.isEnabled())
                self.assertNotIn("succeeded", widget.status.text())
                self.assertFalse(backend.calls)
                widget.close()

    def test_usage_details_change_without_replacing_the_selected_worker(self):
        for view in ("active", "attention"):
            with self.subTest(view=view):
                backend = FakeBackend()
                conversation = backend.create()
                worker = backend.add_run(
                    conversation, parent="lead", status="approval", input=40, output=8,
                    approval_text="Private command", cached_input=0, reasoning_output=3,
                    context_window=200, cost_usd_micros=0,
                )
                widget = DashboardWidget(backend, view)
                self.addCleanup(widget.close)
                widget.resize(670, 240)
                widget.show()
                self.app.processEvents()
                item = widget.activity.currentItem()
                details = item.toolTip(3)
                self.assertIn("Estimated cost · $0.000000", details)
                self.assertIn("0 cached included in input", details)
                self.assertIn("3 reasoning included in output", details)
                self.assertIn("20% of 200-token context window", details)
                self.assertNotIn("Private command", details)

                worker.update(cost_usd_micros=12345, context_window=None, cached_input=None)
                widget.refresh()
                self.assertIs(widget.activity.currentItem(), item)
                self.assertIn("Estimated cost · $0.012345", item.toolTip(3))
                self.assertNotIn("context window", item.toolTip(3))
                self.assertNotIn("cached included", item.toolTip(3))
                widget.resize(310, 240)
                self.app.processEvents()
                worker.update(cost_usd_micros=None, reasoning_output=None)
                widget.refresh()
                self.assertIn("Estimated cost · —", item.toolTip(0))
                self.assertNotIn("reasoning included", item.toolTip(0))
                self.assertEqual(item.data(0, Qt.ItemDataRole.AccessibleDescriptionRole), item.toolTip(0))
                self.assertTrue(widget.open_button.isEnabled())
                self.assertFalse(backend.calls)
                widget.close()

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
                widget.resize(620, 270)
                self.app.processEvents()
                self.assertFalse(activity.isHeaderHidden())
                original = item.text(0)
                widget.resize(widget.minimumSize())
                self.app.processEvents()

                self.assertTrue(activity.isHeaderHidden())
                self.assertFalse(activity.horizontalScrollBar().isVisible())
                self.assertGreaterEqual(widget.open_button.width(), widget.open_button.sizeHint().width())
                self.assertEqual(widget.open_button.accessibleName(), "Open conversation")
                self.assertNotIn("Private conversation", item.text(0))
                self.assertIn("\n", item.text(0))
                if view != "recent":
                    self.assertIn("\n— in · 0 out", item.text(0))
                if view == "attention":
                    self.assertIn("Decision needed", item.text(0))

                widget.show_titles.setChecked(True)
                self.app.processEvents()
                self.assertIn("Private conversation", activity.currentItem().text(0))
                QTest.keyClick(activity, Qt.Key.Key_Return)
                self.assertEqual(backend.focused, destination)
                self.assertEqual(backend.calls, [])

                widget.show_titles.setChecked(False)
                widget.resize(620, 270)
                self.app.processEvents()
                self.assertFalse(activity.isHeaderHidden())
                self.assertEqual(activity.currentItem().text(0), original)
                self.assertEqual(activity.currentItem().data(0, ITEM_DATA), destination)
                self.assertEqual(widget.open_button.text(), "Open conversation")
                widget.close()
