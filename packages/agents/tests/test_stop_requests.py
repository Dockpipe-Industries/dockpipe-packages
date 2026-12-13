"""Suppress queued native requests after Stop without losing later output."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider


class StopRequestTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = self.root / "adapter.py"
        provider = Provider("fixture", "Fixture", ("resume", "question"), self.adapter)
        self.backend = Backend(self.workspace, self.state, {"fixture": provider})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.request_ready = threading.Event()
        self.release_request = threading.Event()
        self.request_recorded = threading.Event()
        self.release_followup = threading.Event()
        self.addCleanup(self.release_request.set)
        self.addCleanup(self.release_followup.set)

    def check_stopped_request(self, kind, commit_failure):
        self.adapter.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "native-thread"}), flush=True)
kind = request["prompt"]
event = {"type": kind, "id": "request", "text": "Native request"}
if kind == "question":
    event["options"] = []
print(json.dumps(event), flush=True)
command = json.loads(sys.stdin.readline())
print(json.dumps({"type": "delta", "text": "Output after Stop."}), flush=True)
status = "cancelled" if command["op"] == "cancel" else "failure"
print(json.dumps({"type": "done", "status": status}), flush=True)
''', encoding="utf-8")
        original_record = self.backend._record

        def hold_request(rid, event):
            if event["type"] == kind:
                self.request_ready.set()
                if not self.release_request.wait(timeout=4):
                    raise AssertionError("fixture request recording gate expired")
            original_record(rid, event)
            if event["type"] == kind:
                self.request_recorded.set()
                if not self.release_followup.wait(timeout=4):
                    raise AssertionError("fixture follow-up recording gate expired")

        with patch.object(self.backend, "_record", side_effect=hold_request):
            self.backend.send(self.cid, kind)
            self.assertTrue(self.request_ready.wait(timeout=3), "native request did not arrive")
            run = self.backend.snapshot()["runs"][0]
            turn = self.backend.turns[run["id"]]
            self.backend.db.execute("PRAGMA busy_timeout=0")
            if commit_failure:
                with closing(sqlite3.connect(self.state / "history.sqlite3")) as observer:
                    observer.execute("BEGIN")
                    observer.execute("SELECT * FROM runs").fetchall()
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        self.backend.cancel(run["id"])
            else:
                self.backend.db.execute("""
                    CREATE TRIGGER reject_stop BEFORE UPDATE OF status ON runs
                    WHEN NEW.status='cancelling'
                    BEGIN SELECT RAISE(ABORT, 'cannot save stop'); END
                """)
                try:
                    with self.assertRaises(sqlite3.IntegrityError):
                        self.backend.cancel(run["id"])
                finally:
                    self.backend.db.execute("DROP TRIGGER reject_stop")
            self.assertEqual(self.backend.run(run["id"])["status"], "running")
            with turn.lock:
                self.assertTrue(turn.stopping)
            self.release_request.set()
            self.assertTrue(self.request_recorded.wait(timeout=3), "queued request did not settle")
            # Hold later output/done so they cannot erase evidence that a stale
            # approval or question was briefly made visible to the UI.
            pending = self.backend.run(run["id"])
            self.assertEqual(pending["status"], "running")
            self.assertEqual(pending["approval_id"], "")
            self.assertNotIn(run["id"], self.backend.questions)
            self.assertNotIn(run["id"], self.backend.seen_decisions)
            self.release_followup.set()
            turn.worker.join(timeout=3)
            self.assertFalse(turn.worker.is_alive(), "stopped turn did not record its final result")
        saved = self.backend.run(run["id"])
        self.assertEqual(saved["status"], "cancelled")
        self.assertEqual(saved["approval_id"], "")
        self.assertEqual(saved["approval_text"], "")
        self.assertNotIn(run["id"], self.backend.questions)
        self.assertNotIn(run["id"], self.backend.seen_decisions)
        self.assertIn("Output after Stop.", str(self.backend.messages(self.cid)))

    def test_question_after_failed_stop_commit_is_not_published(self):
        self.check_stopped_request("question", commit_failure=True)

    def test_approval_after_failed_stop_commit_is_not_published(self):
        self.check_stopped_request("approval", commit_failure=True)

    def test_question_after_failed_stop_write_is_not_published(self):
        self.check_stopped_request("question", commit_failure=False)

    def test_approval_after_failed_stop_write_is_not_published(self):
        self.check_stopped_request("approval", commit_failure=False)
