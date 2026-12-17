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

    def test_review_remembers_age_without_purging_and_rejects_a_stale_filter(self):
        self.backend.edit(self.cid, archived=True)
        self.now.return_value += 60 * DAY
        self.assertEqual(self.backend.retention_days(), 30)
        preview = self.backend.review_retention(21, expected_days=30)
        self.assertEqual(len(preview), 1)
        self.assertEqual(self.backend.retention_days(), 21)
        with self.assertRaisesRegex(ValueError, "filter changed"):
            self.backend.review_retention(7, expected_days=30)
        self.assertEqual(self.backend.retention_days(), 21)
        self.assertEqual(self.backend.preview_delete(self.cid), preview[0])

    def test_invalid_age_cannot_replace_the_workspace_setting(self):
        self.backend.review_retention(45, expected_days=30)
        for value in (True, 0, 36501, "30", 2.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.backend.review_retention(value, expected_days=45)
        self.assertEqual(self.backend.retention_days(), 45)

    def test_archiving_an_old_chat_starts_a_new_retention_period(self):
        self.now.return_value = 61 * DAY
        self.backend.edit(self.cid, title="Keep for review", archived=True)
        self.now.return_value += 30 * DAY
        self.assertEqual(self.backend.preview_retention(30), [])
        self.now.return_value += 1
        entry, = self.backend.preview_retention(30)
        self.assertEqual((entry["id"], entry["title"]), (self.cid, "Keep for review"))
        self.assertEqual(entry, self.backend.preview_delete(self.cid))

    def test_delete_rechecks_last_message_and_accepts_a_fresh_review(self):
        with self.backend.db:
            run = self.backend.add_run(self.cid, "fixture", "Review notes")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
        preview = self.backend.preview_delete(self.cid)
        with self.backend.db:
            self.backend.append(run, "system", "Late completion notice")
        with self.assertRaisesRegex(ValueError, "conversation changed"):
            self.backend.delete(self.cid, expected=preview)
        self.assertEqual(self.backend.messages(self.cid)[-1]["text"], "Late completion notice")
        self.backend.delete(self.cid, expected=self.backend.preview_delete(self.cid))
        self.assertFalse(self.backend.snapshot()["conversations"])

    def test_saved_draft_invalidates_a_cleanup_preview_even_with_same_title(self):
        self.backend.edit(self.cid, archived=True)
        self.now.return_value += 60 * DAY
        preview = self.backend.preview_retention(30)
        self.assertEqual(len(preview), 1)
        self.backend.edit(self.cid, draft="Recently edited")
        with self.assertRaisesRegex(ValueError, "archive changed"):
            self.backend.purge_archived(30, preview)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Recently edited")

    def test_late_transcript_entry_invalidates_the_entire_cleanup(self):
        with self.backend.db:
            run = self.backend.add_run(self.cid, "fixture", "Review notes")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
        other = self.backend.create()
        for cid in (self.cid, other):
            self.backend.edit(cid, archived=True)
        self.now.return_value += 60 * DAY
        preview = self.backend.preview_retention(30)
        self.assertEqual(len(preview), 2)
        with self.backend.db:
            self.backend.append(run, "system", "Late completion notice")
        with self.assertRaisesRegex(ValueError, "archive changed"):
            self.backend.purge_archived(30, preview)
        self.assertEqual(len(self.backend.preview_retention(30)), 2)
        self.assertEqual(self.backend.messages(self.cid)[-1]["text"], "Late completion notice")

    def test_unchanged_and_rolled_back_edits_do_not_postpone_cleanup(self):
        self.backend.edit(self.cid, archived=True)
        self.now.return_value += 60 * DAY
        self.backend.edit(self.cid, archived=True)
        with self.assertRaises(ValueError):
            self.backend.edit(self.cid, title="Rejected edit", both="invalid")
        self.assertEqual(self.backend.conversation(self.cid)["updated"], DAY)
        self.assertEqual(len(self.backend.preview_retention(30)), 1)
