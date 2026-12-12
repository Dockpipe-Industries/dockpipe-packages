"""Dashboard polling must not read private chat content from SQLite."""

from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

from backend import Backend


class DashboardProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        self.backend = Backend(workspace, root / "state", {})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.draft = "a" * 65536
        self.backend.edit(self.cid, draft=self.draft)
        with self.backend.db as db:
            db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective, approval_text, input)
                VALUES ('r', ?, 'fake', 'approval', '', 'private', 'private', 17)
            """, (self.cid,))

    def test_activity_uses_only_metadata_and_chat_keeps_draft(self):
        reads = set()

        def observe(action, table, column, database, origin):
            if action == sqlite3.SQLITE_READ:
                reads.add((table, column))
            return sqlite3.SQLITE_OK

        self.backend.db.set_authorizer(observe)
        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        self.assertIn(("conversations", "id"), reads)
        self.assertIn(("runs", "status"), reads)
        self.assertNotIn(("conversations", "draft"), reads)
        self.assertNotIn(("conversations", "title"), reads)
        self.assertNotIn(("runs", "objective"), reads)
        self.assertNotIn(("runs", "approval_text"), reads)
        self.assertEqual(snapshot["runs"][0]["input"], 17)
        self.assertEqual(snapshot["conversations"][0]["id"], self.cid)
        self.assertEqual(self.backend.snapshot()["conversations"][0]["draft"], self.draft)

    def test_recent_only_reads_visible_conversations(self):
        for _ in range(21):
            self.backend.create()
        archived = self.backend.create()
        self.backend.edit(archived, archived=True)
        snapshot = self.backend.dashboard_snapshot(recent=True, show_titles=True)
        self.assertEqual(snapshot["runs"], [])
        rows = snapshot["conversations"]
        self.assertEqual(len(rows), 20)
        self.assertNotIn(archived, {row["id"] for row in rows})
        self.assertNotIn(self.cid, {row["id"] for row in rows})
        self.assertTrue(all("title" in row and "draft" not in row for row in rows))
