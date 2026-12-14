"""Verify dashboard queue claims against interleaved SQLite writes."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

from backend import Backend

try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    QApplication = None
else:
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


class DashboardFocusTests(FocusFixture):
    def _pending_worker(self):
        with self.chat.db:
            self.chat.db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES ('worker', ?, 'fake', 'question', 'lead', 'private')
            """, (self.requested,))
        snapshot = self.dashboard.dashboard_snapshot(recent=False, show_titles=False)
        return snapshot["runs"][0]["status_revision"]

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
        self.assertEqual(self.chat.take_focus(), (self.requested, "worker"))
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
        self.assertEqual(self.chat.take_focus(), (self.selected, ""))

    def test_observer_skips_only_unchanged_projections(self):
        self._pending_worker()
        read = self.dashboard.dashboard_snapshot
        first = read(recent=False, show_titles=False)
        revision = first["revision"]
        self.assertIsNotNone(revision)
        self.assertIsNone(read(recent=False, show_titles=False, unchanged_since=revision))
        visible = read(recent=False, show_titles=True, unchanged_since=revision)
        self.assertIn("title", visible["conversations"][0])
        recent = read(recent=True, show_titles=False, unchanged_since=revision)
        self.assertFalse(recent["runs"])
        self.dashboard.focus(self.requested, "worker", widget="active")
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
        self.assertEqual(self.chat.take_focus(), (self.requested, "worker"))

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


@unittest.skipIf(QApplication is None, "PySide6 is required for Qt surface tests.")
class DashboardFocusSurfaceTests(FocusFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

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
