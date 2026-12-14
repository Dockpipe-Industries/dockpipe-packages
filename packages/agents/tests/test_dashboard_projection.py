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
                INSERT INTO runs (id, conversation, provider, status, parent, objective, approval_text, input, run_tokens)
                VALUES ('r', ?, 'fake', 'approval', '', 'private', 'private', 17, 101)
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
        self.assertEqual(snapshot["runs"][0]["run_tokens"], 101)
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

    def test_attention_caps_only_visible_failures_and_unknowns(self):
        archived = self.backend.create()
        self.backend.edit(archived, archived=True)
        with self.backend.db as db:
            insert = """
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'fake', ?, '', '')
            """
            db.execute(insert, ("old", self.cid, "failure"))
            db.execute(insert, ("still-visible", self.cid, "unknown"))
            db.executemany(insert, [
                (f"failure-{index}", self.cid, "failure") for index in range(99)
            ])
            db.executemany(insert, [
                (f"archived-{index}", archived, "failure") for index in range(100)
            ])
            db.executemany(insert, [
                (f"success-{index}", self.cid, "success") for index in range(100)
            ])
            db.executemany(insert, [
                (f"question-{index}", self.cid, "question") for index in range(101)
            ])

        dashboard = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        alerts = [run["id"] for run in dashboard["runs"]]
        self.assertEqual(len(alerts), 202)
        self.assertEqual(alerts[:101], [f"question-{index}" for index in reversed(range(101))])
        self.assertEqual(alerts[101], "r")
        self.assertEqual(alerts[102], "failure-98")
        self.assertEqual(alerts[-1], "still-visible")
        self.assertNotIn("old", alerts)

        chat = self.backend.snapshot()
        terminal = [run["id"] for run in chat["runs"] if run["status"] == "success"]
        self.assertEqual(terminal, [f"success-{index}" for index in reversed(range(100))])
        self.assertEqual(len(chat["runs"]), 202)
