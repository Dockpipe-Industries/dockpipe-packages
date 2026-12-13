"""Archived chats age from the most recent saved change."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider


DAY = 86400


class RetentionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        provider = Provider("fixture", "Fixture", (), root / "adapter.py")
        workspace = root / "workspace"
        workspace.mkdir()
        self.backend = Backend(workspace, root / "state", {"fixture": provider})
        self.addCleanup(self.backend.close)
        self.clock = patch("backend.time.time", return_value=DAY)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.cid = self.backend.create()

    def test_archiving_an_old_chat_starts_a_new_retention_period(self):
        self.now.return_value = 61 * DAY
        self.backend.edit(self.cid, title="Keep for review", archived=True)
        self.now.return_value += 30 * DAY
        self.assertEqual(self.backend.preview_retention(30), [])
        self.now.return_value += 1
        self.assertEqual(self.backend.preview_retention(30), [{"id": self.cid, "title": "Keep for review"}])

    def test_saved_draft_invalidates_a_cleanup_preview_even_with_same_title(self):
        self.backend.edit(self.cid, archived=True)
        self.now.return_value += 60 * DAY
        preview = self.backend.preview_retention(30)
        self.assertEqual(len(preview), 1)
        self.backend.edit(self.cid, draft="Recently edited")
        with self.assertRaisesRegex(ValueError, "archive changed"):
            self.backend.purge_archived(30, preview)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Recently edited")

    def test_unchanged_and_rolled_back_edits_do_not_postpone_cleanup(self):
        self.backend.edit(self.cid, archived=True)
        self.now.return_value += 60 * DAY
        self.backend.edit(self.cid, archived=True)
        with self.assertRaises(ValueError):
            self.backend.edit(self.cid, title="Rejected edit", both="invalid")
        self.assertEqual(self.backend.conversation(self.cid)["updated"], DAY)
        self.assertEqual(len(self.backend.preview_retention(30)), 1)
