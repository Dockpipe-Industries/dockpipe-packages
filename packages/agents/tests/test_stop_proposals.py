"""Respect host Stop intent when cancellation history cannot commit."""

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


class StopProposalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        adapter = Path(__file__).resolve().with_name("worker.py")
        providers = {
            name: Provider(name, name.title(), ("resume", "read_only"), adapter)
            for name in ("first", "second")
        }
        self.backend = Backend(self.workspace, self.state, providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.backend.edit(self.cid, both=True)
        self.terminal_ready = threading.Event()
        self.release_terminal = threading.Event()
        self.addCleanup(self.release_terminal.set)
        self.terminal = None
        original_record = self.backend._record

        def hold_classified_terminal(rid, event):
            if event["type"] == "done":
                self.terminal = event
                self.terminal_ready.set()
                if not self.release_terminal.wait(timeout=4):
                    raise AssertionError("fixture terminal recording gate expired")
            original_record(rid, event)

        record_patch = patch.object(self.backend, "_record", side_effect=hold_classified_terminal)
        record_patch.start()
        self.addCleanup(record_patch.stop)

    def start_classified_success(self):
        self.backend.send(self.cid, "split")
        self.assertTrue(self.terminal_ready.wait(timeout=3), "provider did not classify completion")
        self.assertEqual(self.terminal["status"], "success")
        run = self.backend.snapshot()["runs"][0]
        return run, self.backend.turns[run["id"]]

    def finish_recording(self, turn):
        self.release_terminal.set()
        turn.worker.join(timeout=3)
        self.assertFalse(turn.worker.is_alive(), "terminal recording did not finish")

    def test_failed_stop_commit_suppresses_proposal_and_preserves_success(self):
        run, turn = self.start_classified_success()
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as observer:
            observer.execute("BEGIN")
            observer.execute("SELECT * FROM runs").fetchall()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.backend.cancel(run["id"])
            self.assertEqual(self.backend.run(run["id"])["status"], "running")
            with turn.lock:
                self.assertTrue(turn.stopping)
        self.finish_recording(turn)
        saved = self.backend.run(run["id"])
        self.assertEqual(saved["status"], "success")
        self.assertEqual(saved["approval_id"], "")
        self.assertNotIn(run["id"], self.backend.proposals)
        self.assertFalse(self.backend.turns)

    def test_failed_stop_write_also_suppresses_followup_work(self):
        run, turn = self.start_classified_success()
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
        self.finish_recording(turn)
        self.assertEqual(self.backend.run(run["id"])["status"], "success")
        self.assertNotIn(run["id"], self.backend.proposals)

    def test_unstopped_success_still_offers_the_worker_proposal(self):
        run, turn = self.start_classified_success()
        self.finish_recording(turn)
        self.assertEqual(self.backend.run(run["id"])["status"], "approval")
        self.assertIn(run["id"], self.backend.proposals)

    def test_busy_history_reports_uncommitted_proposal_stop_and_allows_retry(self):
        run, turn = self.start_classified_success()
        self.finish_recording(turn)
        rid = run["id"]
        acquired = threading.Event()
        release = threading.Event()

        def hold_history():
            with self.backend.lock:
                acquired.set()
                release.wait(timeout=3)

        holder = threading.Thread(target=hold_history)
        holder.start()
        try:
            self.assertTrue(acquired.wait(timeout=1))
            with self.assertRaisesRegex(ValueError, "Retry Stop"):
                self.backend.cancel(rid)
        finally:
            release.set()
            holder.join(timeout=4)

        self.assertIn(rid, self.backend.proposals)
        self.assertEqual(self.backend.run(rid)["status"], "approval")
        self.backend.cancel(rid)
        self.assertEqual(self.backend.run(rid)["status"], "cancelled")
        self.assertNotIn(rid, self.backend.proposals)
