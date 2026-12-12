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

    def test_same_destination_requeue_is_delivered_after_manual_navigation(self):
        window = ConversationWindow(self.chat, self.current)
        self.addCleanup(window.close)
        self.dashboard.focus(self.requested)
        with self.queue_after_observation(self.requested):
            self.assertTrue(window._open_thread(self.selected))

        self.assertEqual(window.conversation_id, self.selected)
        window.refresh()
        self.assertEqual(window.conversation_id, self.requested)
