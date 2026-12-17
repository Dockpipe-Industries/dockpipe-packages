"""Verify dashboard queue claims against interleaved SQLite writes."""

from contextlib import contextmanager
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

from backend import Backend
from history import AlertFocus, RecentFocus

try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    QApplication = None
else:
    from ui_activity import DashboardWidget, ITEM_DATA
    from ui_main import ConversationWindow


class FocusFixture(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        self.root = root
        self.workspace = workspace
        self.chat = Backend(workspace, root / "state", {})
        self.addCleanup(self.chat.close)
        self.dashboard = Backend(workspace, root / "state", {}, owner=False)
        self.addCleanup(self.dashboard.close)
        self.current = self.chat.create()
        self.requested = self.chat.create()
        self.selected = self.chat.create()

    @contextmanager
    def queue_after_observation(self, destination):
        read_focus = self.chat._focus_request
        observations = []

        def interleaved_read():
            observed = read_focus()
            observations.append(observed)
            if len(observations) == 1:
                self.dashboard.focus(destination)
            return observed

        with patch.object(self.chat, "_focus_request", side_effect=interleaved_read):
            yield observations
        self.assertEqual(len(observations), 2)
        self.assertNotEqual(observations[0][1], observations[1][1])

    def _pending_worker(self):
        with self.chat.db:
            self.chat.db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES ('worker', ?, 'fake', 'question', 'lead', 'private')
            """, (self.requested,))
        snapshot = self.dashboard.dashboard_snapshot(recent=False, show_titles=False)
        return snapshot["runs"][0]["status_revision"]


class DashboardFocusTests(FocusFixture):
    def test_queued_active_link_cannot_follow_a_new_request_or_archived_chat(self):
        self._pending_worker()
        for status in ("approval", "question", "success"):
            with self.subTest(status=status):
                with self.chat.db:
                    self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
                self.dashboard.focus(self.requested, "worker", widget="active")
                with self.chat.db:
                    self.chat.db.execute("UPDATE runs SET status=? WHERE id='worker'", (status,))
                if status == "success":
                    self.chat.edit(self.requested, archived=True)
                self.assertEqual(self.chat.take_focus(), "")
                self.assertEqual(self.chat.preference("focus_alert"), "")

    def test_active_click_rechecks_before_queue_and_keeps_existing_alert_on_failure(self):
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        with self.chat.db:
            self.chat.db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES ('done', ?, 'fake', 'success', '', 'private')
            """, (self.selected,))
        with self.assertRaisesRegex(ValueError, "no longer active"):
            self.dashboard.focus(self.selected, "done", widget="active")
        self.assertEqual(self.chat.preference("focus_alert"), str(revision))
        self.assertEqual(self.chat.take_focus(), AlertFocus(self.requested, "worker", revision))
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
        self.dashboard.focus(self.requested, "worker", widget="active")
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='success' WHERE id='worker'")
        self.assertEqual(self.chat.take_focus(), (self.requested, "worker"))

    def test_recent_click_rejects_archived_and_displaced_chats_even_with_timestamp_ties(self):
        self.chat.edit(self.current, archived=True)
        with self.assertRaisesRegex(ValueError, "no longer in Recent"):
            self.dashboard.focus(self.current, widget="recent")
        for _ in range(19):
            self.chat.create()
        with self.chat.db:
            self.chat.db.execute("UPDATE conversations SET updated=100")
        rows = self.dashboard.dashboard_snapshot(recent=True, show_titles=False)["conversations"]
        self.assertEqual(len(rows), 20)
        self.assertEqual(rows[-1]["id"], self.selected)
        with self.assertRaisesRegex(ValueError, "no longer in Recent"):
            self.dashboard.focus(self.requested, widget="recent")
        self.dashboard.focus(self.selected, widget="recent")
        self.assertEqual(self.chat.take_focus(), RecentFocus(self.selected, "", 0))

    def test_recent_link_expires_on_archive_or_displacement_before_chat_opens(self):
        self.dashboard.focus(self.requested, widget="recent")
        self.chat.edit(self.requested, archived=True)
        self.assertEqual(self.chat.take_focus(), "")
        self.assertEqual(self.chat.preference("focus_id"), "")
        self.chat.edit(self.requested, archived=False)
        self.dashboard.focus(self.requested, widget="recent")
        for _ in range(20):
            self.chat.create()
        with self.chat.db:
            self.chat.db.execute("UPDATE conversations SET updated=100")
        self.assertEqual(self.chat.take_focus(strict=True), "")
        self.assertEqual(self.chat.preference("focus"), "")
        # An explicit conversation link does not require a Recent row.
        self.dashboard.focus(self.requested)
        self.assertEqual(self.chat.take_focus(), (self.requested, ""))

    def test_recent_link_expires_even_after_restore_or_return_to_previous_routing(self):
        for field in ("archived", "both"):
            with self.subTest(field=field):
                self.dashboard.focus(self.requested, widget="recent")
                self.chat.edit(self.requested, **{field: True})
                self.chat.edit(self.requested, **{field: False})
                self.assertEqual(self.chat.take_focus(), "")
                self.assertEqual(self.chat.preference("focus_id"), "")

        self.dashboard.focus(self.requested, widget="recent")
        with self.chat.db:
            self.chat.db.execute("UPDATE conversations SET lead='other' WHERE id=?", (self.requested,))
        self.assertEqual(self.chat.take_focus(), "")

    def test_recent_link_survives_restart_without_retargeting_a_legacy_link(self):
        self.dashboard.focus(self.requested, widget="recent")
        self.chat.close()
        self.chat.wait_closed()
        reopened = Backend(self.workspace, self.root / "state", {})
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.take_focus(), RecentFocus(self.requested, "", 0))
        with self.dashboard.db:
            self.dashboard.set_preference("focus", self.requested + ":")
            self.dashboard.set_preference("focus_id", "recent:" + "a" * 32)
        self.assertEqual(reopened.take_focus(), RecentFocus(self.requested, "", 0))
        self.dashboard.focus(self.requested, widget="recent")
        reopened.edit(self.selected, archived=True)
        with self.dashboard.db:
            self.dashboard.set_preference("focus", self.selected + ":")
            self.dashboard.set_preference("focus_id", "b" * 32)
        self.assertEqual(reopened.take_focus(strict=True), (self.selected, ""))

    def test_observer_skips_only_unchanged_projections(self):
        alert_revision = self._pending_worker()
        read = self.dashboard.dashboard_snapshot
        first = read(recent=False, show_titles=False)
        revision = first["revision"]
        self.assertIsNotNone(revision)
        self.assertIsNone(read(recent=False, show_titles=False, unchanged_since=revision))
        visible = read(recent=False, show_titles=True, unchanged_since=revision)
        self.assertIn("title", visible["conversations"][0])
        recent = read(recent=True, show_titles=False, unchanged_since=revision)
        self.assertFalse(recent["runs"])
        self.dashboard.focus(self.requested, "worker", alert_revision=alert_revision)
        local = read(recent=False, show_titles=False, unchanged_since=revision)
        self.assertNotEqual(local["revision"], revision)
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET input=12 WHERE id='worker'")
        changed = read(recent=False, show_titles=False, unchanged_since=local["revision"])
        self.assertEqual(changed["runs"][0]["input"], 12)

    def test_same_worker_new_question_rejects_both_stale_click_and_queued_link(self):
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
            self.chat.db.execute("UPDATE runs SET status='question' WHERE id='worker'")
        with self.assertRaisesRegex(ValueError, "alert changed"):
            self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        self.assertEqual(self.chat.take_focus(), "")
        self.assertEqual(self.chat.preference("focus_alert"), "")

        current = self.chat.run("worker")["status_revision"]
        self.assertNotEqual(revision, current)
        self.dashboard.focus(self.requested, "worker", alert_revision=current)
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET input=7 WHERE id='worker'")
        self.assertEqual(self.chat.take_focus(), AlertFocus(self.requested, "worker", current))

    def test_restart_discards_pending_alert_link_but_preserves_normal_worker_link(self):
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        self.chat.close()
        restarted = Backend(self.workspace, self.root / "state", {})
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.run("worker")["status"], "unknown")
        self.assertEqual(restarted.take_focus(), "")
        self.dashboard.focus(self.requested, "worker")
        self.assertEqual(restarted.take_focus(), (self.requested, "worker"))

    def test_same_destination_requeue_survives_strict_claim(self):
        self.dashboard.focus(self.requested)
        with self.queue_after_observation(self.requested) as observations:
            self.assertEqual(self.chat.take_focus(strict=True), "")

        self.assertEqual(observations[0][0], observations[1][0])
        self.assertEqual(self.chat.take_focus(), (self.requested, ""))
        self.assertEqual(self.chat.take_focus(), "")

    def test_normal_poll_consumes_latest_dashboard_link(self):
        self.dashboard.focus(self.requested)
        with self.queue_after_observation(self.selected):
            self.assertEqual(self.chat.take_focus(), (self.selected, ""))
        self.assertEqual(self.chat.take_focus(), "")

    def test_strict_claim_can_consume_a_legacy_link(self):
        with self.dashboard.db:
            self.dashboard.set_preference("focus", self.requested + ":")

        self.assertEqual(self.chat.take_focus(strict=True), (self.requested, ""))
        self.assertEqual(self.chat.take_focus(), "")

    def test_legacy_requeue_does_not_inherit_an_active_worker_marker(self):
        self._pending_worker()
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
        self.dashboard.focus(self.requested, "worker", widget="active")
        # The older writer replaces only the destination and its queue ID.
        with self.dashboard.db:
            self.dashboard.set_preference("focus", self.selected + ":")
            self.dashboard.set_preference("focus_id", "b" * 32)
        self.assertEqual(self.chat.take_focus(strict=True), (self.selected, ""))
        self.assertEqual(self.chat.preference("focus_alert"), "")


@unittest.skipIf(QApplication is None, "PySide6 is required for Qt surface tests.")
class DashboardFocusSurfaceTests(FocusFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @patch("ui_activity.request_host_focus")
    def test_provider_filter_tracks_observed_workers_and_rechecks_replaced_questions(self, host_focus):
        self._pending_worker()
        with self.chat.db as db:
            db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES ('peer-worker', ?, 'peer', 'approval', 'lead', 'Private task')
            """, (self.requested,))
        widget = DashboardWidget(self.dashboard, "attention")
        self.addCleanup(widget.close)
        widget.show()
        picker = widget.provider_filter
        self.assertTrue(picker.isVisible())
        picker.setCurrentIndex(picker.findData("fake"))
        activity = widget.activity
        self.assertEqual(activity.topLevelItemCount(), 1)
        self.assertIn("1 waiting", widget.hidden_rows.text())
        item = activity.topLevelItem(0)
        self.assertNotIn("Private", item.text(0) + item.toolTip(0))
        item.setSelected(True)
        with self.chat.db as db:
            db.execute("UPDATE runs SET status='running' WHERE id='worker'")
            db.execute("UPDATE runs SET status='question' WHERE id='worker'")
        widget.open_button.click()
        self.assertEqual(self.chat.take_focus(), "")
        host_focus.assert_not_called()
        self.assertFalse(widget.open_button.isEnabled())
        self.assertEqual(picker.currentData(), "fake")
        activity.currentItem().setSelected(True)
        widget.open_button.click()
        host_focus.assert_called_once()
        revision = self.chat.run("worker")["status_revision"]
        self.assertEqual(self.chat.take_focus(), AlertFocus(self.requested, "worker", revision))
        with self.chat.db as db:
            db.execute("UPDATE runs SET status='success' WHERE id='worker'")
        widget._poll()
        self.assertEqual(picker.currentData(), "fake")
        self.assertEqual(activity.topLevelItemCount(), 0)
        self.assertFalse(widget.open_button.isEnabled())

    @patch("ui_activity.request_host_focus")
    def test_repeated_worker_numbers_link_to_distinct_turns_in_the_same_chat(self, host_focus):
        workers = ("12345678abcdef01", "87654321abcdef02")
        self.chat.edit(self.requested, title="Private title", draft="Unsent text")
        with self.chat.db as db:
            for index, worker in enumerate(workers):
                db.execute("""
                    INSERT INTO runs (id, conversation, provider, status, parent, objective)
                    VALUES (?, ?, 'fake', 'approval', ?, 'Private task')
                """, (worker, self.requested, f"lead-{index}"))
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Original draft")
        for view in ("attention", "active"):
            widget = DashboardWidget(self.dashboard, view)
            self.addCleanup(widget.close)
            widget.show()
            activity = widget.activity
            for width in (300, 840):
                widget.resize(width, 300)
                self.app.processEvents()
                self.assertEqual(activity.topLevelItemCount(), 2)
                for index, worker in enumerate(reversed(workers)):
                    row = activity.topLevelItem(index)
                    label = f"Worker 1 · {worker[:8]}"
                    self.assertTrue(row.text(0).startswith(label), row.text(0))
                    self.assertNotIn("Private", row.text(0) + row.toolTip(0))
                    activity.setCurrentItem(row)
                    widget.open_button.click()
                    window.refresh()
                    self.assertEqual(window.run_panel.selected_run_id(), worker)
                    self.assertIn(label, window.run_panel.runs.currentItem().text(0))
                    self.assertEqual(self.chat.run(worker)["status"], "approval")
            widget.close()
        self.assertEqual(host_focus.call_count, 8)
        self.assertEqual(window.composer.draft_text(), "Unsent text")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Original draft")
        self.assertFalse(self.chat.turns)

    def _workspace_requests(self):
        self._pending_worker()
        self.chat.questions["worker"] = {"id": "same", "text": "Private question", "options": []}
        with self.chat.db:
            self.chat.db.execute("""
                INSERT INTO runs (id, conversation, provider, status, approval_id, parent, objective)
                VALUES ('peer', ?, 'fake', 'approval', 'same', 'other-lead', 'private')
            """, (self.selected,))
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.resize(480, 680)
        window.show()
        self.app.processEvents()
        return window

    def test_workspace_requests_wrap_across_filtered_chats_without_answering(self):
        from PySide6.QtGui import QKeySequence
        from PySide6.QtTest import QTest

        self.chat.edit(self.requested, draft="Existing draft")
        window = self._workspace_requests()
        window.composer.setPlainText("Keep this draft")
        window.show_threads.setChecked(True)
        window.sidebar.search.setText("no matching chats")
        button = window.sidebar.workspace_request
        self.assertTrue(button.isVisible())
        self.assertIn("2", button.text())
        button.click()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertTrue(window.show_activity.isChecked())
        self.assertFalse(window.show_threads.isChecked())
        self.assertEqual(window.sidebar.search.text(), "")
        self.assertEqual(window.composer.draft_text(), "Existing draft")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Keep this draft")
        for target, run in ((self.selected, "peer"), (self.requested, "worker")):
            window.composer.setFocus()
            QTest.keySequence(window.composer, QKeySequence("Ctrl+Shift+J"))
            self.assertEqual(window.conversation_id, target)
            self.assertEqual(window.run_panel.selected_run_id(), run)
            self.assertIsNone(QApplication.activeModalWidget())
        self.assertEqual(self.chat.run("peer")["status"], "approval")
        self.assertEqual(self.chat.run("worker")["status"], "question")
        self.assertEqual(window.composer.draft_text(), "Existing draft")

    def test_workspace_request_count_fits_the_sidebar_with_large_text(self):
        window = self._workspace_requests()
        window.resize(600, 680)
        window.show_threads.setChecked(True)
        button = window.sidebar.workspace_request
        font = button.font()
        font.setPointSize(16)
        button.setFont(font)
        self.app.processEvents()
        self.assertTrue(button.isVisible())
        self.assertIn("2", button.text())
        self.assertEqual(button.accessibleName(), "Next request (2)")
        self.assertGreaterEqual(button.width(), button.minimumSizeHint().width())

    def test_held_workspace_request_cannot_redirect_to_another_worker(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        window = self._workspace_requests()
        window.show_threads.setChecked(True)
        button = window.sidebar.workspace_request
        self.app.processEvents()
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='success' WHERE id='worker'")
        window.refresh()
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        self.assertEqual(window.conversation_id, self.current)
        self.assertTrue(button.isVisible())
        button.click()
        self.assertEqual(window.conversation_id, self.selected)
        with self.chat.db:
            self.chat.db.execute("UPDATE conversations SET archived=1 WHERE id=?", (self.selected,))
        window.refresh()
        self.assertTrue(button.isHidden())

    def test_workspace_request_rechecks_identity_after_saving_the_draft(self):
        window = self._workspace_requests()
        window.composer.setPlainText("Not sent")
        save = self.chat.edit

        def replace_during_save(*args, **kwargs):
            self.chat.questions["worker"]["id"] = "replacement"
            return save(*args, **kwargs)

        with patch.object(self.chat, "edit", side_effect=replace_during_save):
            window.sidebar.workspace_request.click()
        window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Not sent")
        self.assertIsNone(window._pending_focus)
        window.sidebar.workspace_request.click()
        self.assertEqual(window.conversation_id, self.requested)

    def test_workspace_request_visits_siblings_and_suspends_on_history_errors(self):
        window = self._workspace_requests()
        with self.chat.db:
            self.chat.db.execute("""
                INSERT INTO runs (id, conversation, provider, status, approval_id, parent, objective)
                VALUES ('sibling', ?, 'fake', 'approval', 'same', 'other-lead', 'private')
            """, (self.selected,))
        window.refresh()
        button = window.sidebar.workspace_request
        self.assertIn("3", button.text())
        for expected in ("worker", "peer", "sibling", "worker"):
            button.click()
            self.assertEqual(window.run_panel.selected_run_id(), expected)
        with patch.object(self.chat, "snapshot", side_effect=ValueError("History unavailable")):
            button.click()
        self.assertTrue(button.isHidden())
        self.assertEqual(window.show_threads.text(), "Chats")
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertIsNone(window._pending_focus)
        self.assertFalse(button.isHidden())

    def test_worker_link_queued_during_snapshot_waits_for_current_conversation_data(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Unsent original")
        take_focus = self.chat.take_focus

        def queue_after_read():
            self.requested = self.chat.create(draft="Worker chat draft")
            revision = self._pending_worker()
            self.dashboard.focus(self.requested, "worker", alert_revision=revision)
            return take_focus()

        with patch.object(self.chat, "take_focus", side_effect=queue_after_read):
            self.assertTrue(window.refresh())
        self.assertNotIn("deleted", window.flash.text())
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertTrue(window.show_activity.isChecked())
        self.assertEqual(window.composer.draft_text(), "Worker chat draft")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Unsent original")
        self.assertEqual(self.chat.run("worker")["status"], "question")

    def test_recent_link_reads_the_latest_draft_without_reloading_on_idle_polls(self):
        self.chat.edit(self.requested, draft="Older version")
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        take_focus = self.chat.take_focus

        def update_before_claim():
            self.chat.edit(self.requested, draft="Current version")
            self.dashboard.focus(self.requested, widget="recent")
            return take_focus()

        with patch.object(self.chat, "take_focus", side_effect=update_before_claim):
            self.assertTrue(window.refresh())
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.composer.draft_text(), "Current version")
        with patch.object(self.chat, "snapshot", wraps=self.chat.snapshot) as read:
            self.assertTrue(window.refresh())
            read.assert_called_once_with(draft_targets=(self.requested, None))

    def test_claimed_alert_retries_after_failed_snapshot_and_rechecks_revision(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Keep my draft")
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        reads = [self.chat.snapshot(), sqlite3.OperationalError("busy")]
        with patch.object(self.chat, "snapshot", side_effect=reads):
            self.assertFalse(window.refresh())
        self.assertEqual(window._pending_focus, AlertFocus(self.requested, "worker", revision))
        self.assertEqual(window.conversation_id, self.current)
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='approval' WHERE id='worker'")
        window.refresh()
        self.assertIsNone(window._pending_focus)
        self.assertEqual(window.conversation_id, self.current)
        self.assertEqual(window.composer.draft_text(), "Keep my draft")
        self.assertEqual(self.chat.run("worker")["status"], "approval")

    @patch("ui_activity.request_host_focus")
    def test_unsent_worker_link_preserves_drafts_and_opens_only_the_recorded_failure(self, host_focus):
        self._pending_worker()
        self.chat.edit(self.requested, draft="Separate unsent lead text", title="Private title")
        with self.chat.db as db:
            db.execute("UPDATE runs SET status='failure', source='unsent_worker' WHERE id='worker'")
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Original draft")
        widget = DashboardWidget(self.dashboard, "attention")
        self.addCleanup(widget.close)
        widget.resize(310, 240)
        widget.show()
        self.app.processEvents()
        row = widget.activity.currentItem()
        self.assertIn("Failed · Not sent", row.text(0))
        self.assertIn("Not sent", row.toolTip(0))
        self.assertNotIn("private", (row.text(0) + row.toolTip(0)).lower())
        self.assertNotIn("lead text", row.toolTip(0))
        widget.open_button.click()
        host_focus.assert_called_once_with()
        window.refresh()
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertEqual(window.composer.draft_text(), "Separate unsent lead text")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Original draft")
        self.assertEqual(self.chat.last_prompt(self.requested), "")
        self.assertEqual(len(self.chat.snapshot()["runs"]), 1)
        self.assertFalse(self.chat.turns)

    @patch("ui_activity.request_host_focus")
    def test_paused_worker_survives_alert_limit_until_released(self, host_focus):
        self._pending_worker()
        self.chat.edit(self.requested, title="Private title")
        with self.chat.db as db:
            db.execute("UPDATE runs SET status='unknown' WHERE id='worker'")
            self.chat.set_preference("workspace_writer", "worker")
            db.executemany("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'fake', 'failure', '', '')
            """, ((f"failed-{index}", self.selected) for index in range(101)))

        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Keep my draft")
        widget = DashboardWidget(self.dashboard, "attention")
        self.addCleanup(widget.close)
        widget.resize(300, 200)
        widget.show()
        self.app.processEvents()
        self.assertEqual(widget.activity.topLevelItemCount(), 101)
        label = widget.activity.topLevelItem(0).text(0)
        self.assertIn("Writes paused · Unknown", label)
        self.assertNotIn("Private title", label)
        self.assertNotIn("private", label)
        widget.open_button.click()
        host_focus.assert_called_once_with()
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Keep my draft")
        self.assertEqual(self.chat.snapshot()["uncertain_writer"], "worker")

        widget.open_button.click()
        self.chat.confirm_writer_stopped("worker")
        self.assertEqual(self.chat.take_focus(), "")
        revision = self.chat.run("worker")["status_revision"]
        with self.assertRaisesRegex(ValueError, "alert changed"):
            self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        widget.refresh()
        self.assertEqual(widget.activity.topLevelItemCount(), 100)
        self.assertFalse(widget.open_button.isEnabled())

    @patch("ui_activity.request_host_focus")
    def test_new_request_after_refresh_cannot_replace_an_existing_link(self, host_focus):
        self._pending_worker()
        queue = self.dashboard.focus
        for status in ("approval", "question"):
            with self.subTest(status=status):
                with self.chat.db:
                    self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
                queue(self.selected)
                widget = DashboardWidget(self.dashboard, "active")
                self.addCleanup(widget.close)
                widget.show()

                def request_before_queue(*args, **kwargs):
                    with self.chat.db:
                        self.chat.db.execute("UPDATE runs SET status=? WHERE id='worker'", (status,))
                    queue(*args, **kwargs)

                with patch.object(self.dashboard, "focus", side_effect=request_before_queue) as attempt:
                    widget.open_button.click()
                attempt.assert_called_once_with(self.requested, "worker", widget="active")
                host_focus.assert_not_called()
                self.assertFalse(widget.open_button.isEnabled())
                self.assertEqual(self.chat.take_focus(), (self.selected, ""))

                widget.activity.currentItem().setSelected(True)
                widget.open_button.click()
                revision = self.chat.run("worker")["status_revision"]
                self.assertEqual(self.chat.take_focus(), AlertFocus(self.requested, "worker", revision))
                host_focus.assert_called_once_with()
                host_focus.reset_mock()
                widget.close()

    @patch("ui_activity.request_host_focus")
    def test_recent_selection_expires_before_refresh_and_before_queue(self, host_focus):
        for during_queue in (False, True):
            with self.subTest(during_queue=during_queue):
                widget = DashboardWidget(self.dashboard, "recent")
                self.addCleanup(widget.close)
                widget.show()
                cid, _ = widget.activity.currentItem().data(0, ITEM_DATA)
                other = self.selected if cid != self.selected else self.current
                queue = self.dashboard.focus
                queue(other)

                def restore():
                    self.chat.edit(cid, archived=True)
                    self.chat.edit(cid, archived=False)

                if during_queue:
                    def restore_before_queue(*args, **kwargs):
                        restore()
                        queue(*args, **kwargs)

                    with patch.object(self.dashboard, "focus", side_effect=restore_before_queue):
                        widget.open_button.click()
                else:
                    restore()
                    widget.open_button.click()

                self.assertEqual(self.chat.take_focus(), (other, ""))
                host_focus.assert_not_called()
                self.assertFalse(widget.open_button.isEnabled())
                widget.activity.currentItem().setSelected(True)
                self.chat.edit(cid, draft="Keep this draft")
                widget.open_button.click()
                self.assertEqual(self.chat.take_focus()[:2], (cid, ""))
                host_focus.assert_called_once_with()
                host_focus.reset_mock()
                widget.close()

    @patch("ui_activity.request_host_focus")
    def test_recent_opens_the_chat_behind_compact_history_even_for_the_current_chat(self, host_focus):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.resize(420, 600)
        window.show()
        widget = DashboardWidget(self.dashboard, "recent")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        self.assertLess(window.width(), 600)
        window.composer.setPlainText("Unsent original draft")
        self.chat.edit(self.requested, draft="Destination draft")

        for destination, draft in (
            (self.current, "Unsent original draft"),
            (self.requested, "Destination draft"),
        ):
            window.show_threads.setChecked(True)
            self.assertFalse(window.chat_scroll.isVisible())
            widget.refresh()
            for index in range(widget.activity.topLevelItemCount()):
                row = widget.activity.topLevelItem(index)
                if row.data(0, ITEM_DATA) == (destination, ""):
                    widget.activity.setCurrentItem(row)
                    break
            widget.open_button.click()
            window.refresh()
            self.assertEqual(window.conversation_id, destination)
            self.assertTrue(window.chat_scroll.isVisible())
            self.assertFalse(window.show_threads.isChecked())
            self.assertEqual(window.composer.toPlainText(), draft)
            self.assertIsNone(window._pending_focus)
        self.assertEqual(host_focus.call_count, 2)
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Unsent original draft")
        self.assertFalse(self.chat.snapshot()["runs"])

        window.resize(960, 600)
        self.app.processEvents()
        self.assertTrue(window.show_threads.isChecked())
        self.dashboard.focus(self.current, widget="recent")
        window.refresh()
        self.assertTrue(window.show_threads.isChecked())
        self.assertTrue(window.chat_scroll.isVisible())
        self.assertEqual(window.composer.toPlainText(), "Unsent original draft")

    def test_recent_link_cannot_open_a_chat_archived_during_a_delayed_draft_save(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.resize(420, 600)
        window.show()
        self.app.processEvents()
        window.show_threads.setChecked(True)
        window.composer.setPlainText("Keep this draft")
        self.dashboard.focus(self.requested, widget="recent")
        with patch.object(self.chat, "edit", side_effect=sqlite3.OperationalError("busy")):
            window.refresh()
        self.assertIsNotNone(window._pending_focus)
        self.assertEqual(window.conversation_id, self.current)
        self.assertFalse(window.chat_scroll.isVisible())
        original = self.chat.edit

        def archive_on_save(*args, **kwargs):
            original(self.requested, archived=True)
            return original(*args, **kwargs)

        with patch.object(self.chat, "edit", side_effect=archive_on_save):
            window.refresh()
        self.assertTrue(self.chat.conversation(self.requested)["archived"])
        self.assertFalse(window.chat_scroll.isVisible())
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNone(window._pending_focus)
        self.assertEqual(window.composer.toPlainText(), "Keep this draft")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Keep this draft")
        self.dashboard.focus(self.selected, widget="recent")
        window.refresh()
        self.assertEqual(window.conversation_id, self.selected)
        self.assertTrue(window.chat_scroll.isVisible())

    def test_restoring_a_chat_does_not_revive_a_recent_link_during_draft_save(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Draft stays here")
        self.dashboard.focus(self.requested, widget="recent")
        original = self.chat.edit

        def restore_on_save(*args, **kwargs):
            original(self.requested, archived=True)
            original(self.requested, archived=False)
            return original(*args, **kwargs)

        with patch.object(self.chat, "edit", side_effect=restore_on_save):
            window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNone(window._pending_focus)
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Draft stays here")
        self.dashboard.focus(self.requested, widget="recent")
        self.chat.edit(self.requested, draft="A newer draft")
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.composer.toPlainText(), "A newer draft")

    def test_recent_link_retries_after_the_final_membership_check_is_busy(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        self.dashboard.focus(self.requested, widget="recent")
        with patch.object(self.chat, "matches_recent_link", side_effect=[True, sqlite3.OperationalError("busy")]):
            window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNotNone(window._pending_focus)
        self.assertIn("Could not check Recent", window.flash.text())
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertIsNone(window._pending_focus)
        self.assertTrue(window.flash.isHidden())

    def test_active_worker_asking_during_draft_save_cannot_switch_the_chat(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Draft for the original chat")
        self._pending_worker()
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
        self.dashboard.focus(self.requested, "worker", widget="active")
        save = self.chat.edit

        def ask_while_saving(*args, **kwargs):
            with self.chat.db:
                self.chat.db.execute("UPDATE runs SET status='approval' WHERE id='worker'")
            return save(*args, **kwargs)

        with patch.object(self.chat, "edit", side_effect=ask_while_saving):
            window.refresh()
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Draft for the original chat")
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNone(window._pending_focus)
        self.assertIsNone(window._linked_run)
        self.assertEqual(self.chat.run("worker")["status"], "approval")

    def test_alert_replaced_during_model_save_needs_a_new_selection(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)

        def replace_question():
            with self.chat.db:
                self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
                self.chat.db.execute("UPDATE runs SET status='question' WHERE id='worker'")
            return True

        with patch.object(window, "_save_model", side_effect=replace_question):
            window.refresh()
        replacement = self.chat.run("worker")["status_revision"]
        self.assertNotEqual(revision, replacement)
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNone(window._pending_focus)
        self.dashboard.focus(self.requested, "worker", alert_revision=replacement)
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertEqual(self.chat.run("worker")["status"], "question")

    def test_deferred_active_link_requires_a_fresh_click_for_a_new_approval(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Keep this draft")
        self._pending_worker()
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
        self.dashboard.focus(self.requested, "worker", widget="active")
        with patch.object(self.chat, "edit", side_effect=sqlite3.OperationalError("busy")):
            window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNotNone(window._pending_focus)
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='approval' WHERE id='worker'")
        window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNone(window._pending_focus)
        self.assertEqual(window.composer.toPlainText(), "Keep this draft")
        revision = self.chat.run("worker")["status_revision"]
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Keep this draft")

    def test_active_worker_asking_during_final_lookup_is_not_pinned(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        self._pending_worker()
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
        self.dashboard.focus(self.requested, "worker", widget="active")
        lookup = self.chat.selected_run

        def ask_before_lookup(conversation, run):
            with self.chat.db:
                self.chat.db.execute("UPDATE runs SET status='question' WHERE id=?", (run,))
            return lookup(conversation, run)

        with patch.object(self.chat, "selected_run", side_effect=ask_before_lookup) as fetch:
            window.refresh()
        fetch.assert_called_once_with(self.requested, "worker")
        self.assertIsNone(window._pending_focus)
        self.assertIsNone(window._linked_run)
        self.assertEqual(window.run_panel._runs["worker"]["status"], "question")

    def test_retry_does_not_follow_a_replacement_question_on_the_same_worker(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Keep this draft")
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        with patch.object(self.chat, "edit", side_effect=sqlite3.OperationalError("busy")):
            window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertEqual(self.chat.preference("focus"), "")
        with self.chat.db:
            self.chat.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
            self.chat.db.execute("UPDATE runs SET status='question' WHERE id='worker'")
        window.refresh()
        self.assertEqual(window.conversation_id, self.current)
        self.assertIsNone(window._pending_focus)
        self.assertEqual(window.composer.toPlainText(), "Keep this draft")
        current = self.chat.run("worker")["status_revision"]
        self.dashboard.focus(self.requested, "worker", alert_revision=current)
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
        self.assertEqual(window.run_panel.selected_run_id(), "worker")
        self.assertEqual(self.chat.conversation(self.current)["draft"], "Keep this draft")

    def test_file_reservation_released_during_lookup_does_not_pin_the_worker(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        self._pending_worker()
        with self.chat.db as db:
            db.execute("UPDATE runs SET status='success' WHERE id='worker'")
            self.chat._reserve_writer("worker", file_token="file-reservation")
        revision = self.chat.run("worker")["status_revision"]
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        lookup = self.chat.selected_run

        def release_after_read(conversation, run):
            worker = lookup(conversation, run)
            self.chat.confirm_writer_stopped("file-reservation")
            return worker

        with patch.object(self.chat, "selected_run", side_effect=release_after_read) as fetch:
            window.refresh()
        fetch.assert_called_once_with(self.requested, "worker")
        self.assertIsNone(window._pending_focus)
        self.assertIsNone(window._linked_run)
        self.assertEqual(window.run_panel._runs["worker"]["status"], "success")
        self.assertEqual(self.chat.run("worker")["status_revision"], revision)

    def test_worker_finishing_during_lookup_replaces_stale_snapshot_without_pinning_run(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        revision = self._pending_worker()
        self.dashboard.focus(self.requested, "worker", alert_revision=revision)
        lookup = self.chat.selected_run

        def finish_before_lookup(conversation, run):
            with self.chat.db:
                self.chat.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
            return lookup(conversation, run)

        with patch.object(self.chat, "selected_run", side_effect=finish_before_lookup) as fetch:
            window.refresh()
        fetch.assert_called_once_with(self.requested, "worker")
        self.assertIsNone(window._pending_focus)
        self.assertIsNone(window._linked_run)
        self.assertEqual(window.run_panel._runs["worker"]["status"], "success")

    def test_widget_skips_idle_row_reads_but_refreshes_on_click_show_and_recovery(self):
        from ui_activity import DashboardWidget

        widget = DashboardWidget(self.dashboard, "recent")
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        self.assertTrue(widget._timer.isActive())
        with patch.object(self.dashboard, "dashboard_rows", wraps=self.dashboard.dashboard_rows) as rows:
            widget._poll()
            widget._poll()
            rows.assert_not_called()
            widget.open_button.click()
            self.assertEqual(rows.call_count, 1)
            widget.hide()
            self.assertFalse(widget._timer.isActive())
            widget.show()
            self.assertEqual(rows.call_count, 2)
            self.dashboard.storage_failure = "Busy"
            widget._poll()
            self.assertEqual(widget.activity.topLevelItemCount(), 0)
            self.dashboard.storage_failure = ""
            widget._poll()
            self.assertEqual(rows.call_count, 3)
            self.assertEqual(widget.activity.topLevelItemCount(), 3)
            self.assertFalse(widget.open_button.isEnabled())
            widget.activity.setCurrentItem(widget.activity.topLevelItem(1))
            widget._poll()
            self.assertTrue(widget.open_button.isEnabled())
            self.assertEqual(widget.status.text(), "workspace")

    def test_same_destination_requeue_is_delivered_after_manual_navigation(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        self.dashboard.focus(self.requested)
        with self.queue_after_observation(self.requested):
            self.assertTrue(window._open_thread(self.selected))

        self.assertEqual(window.conversation_id, self.selected)
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
