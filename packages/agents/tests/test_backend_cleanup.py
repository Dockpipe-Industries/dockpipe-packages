"""Retain reaping owners and keep Stop/close SQLite writes nonblocking."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, MAX_WORKERS, WorkerProposal
from providers import Provider
from turn import Turn
from test_chat_spawn import PendingSpawn


class BackendCleanupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text("import sys\nsys.stdin.readline()\n", encoding="utf-8")
        self.provider = Provider("fixture", "Fixture", (), self.adapter)
        self.providers = {"fixture": self.provider}
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()

    def held_terminal_worker(self, *, fail_storage=False):
        with self.backend.lock, self.backend.db:
            rid, turn = self.backend._schedule(
                self.cid, self.provider, "fixture", {"op": "start", "read_only": True}
            )
            self.backend.turns[rid] = turn
        recorded = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        if fail_storage:
            self.backend.db.execute("""
                CREATE TRIGGER reject_outcome BEFORE UPDATE OF status ON runs
                WHEN NEW.status='unknown'
                BEGIN SELECT RAISE(ABORT, 'cannot save outcome'); END
            """)

        def record_then_reap():
            self.backend._record(rid, {"type": "done", "status": "unknown"})
            recorded.set()
            if not release.wait(timeout=4):
                raise AssertionError("fixture did not release cleanup worker")

        turn.worker = threading.Thread(target=record_then_reap, daemon=True)
        turn.worker.start()
        self.assertTrue(recorded.wait(timeout=2), "terminal callback did not finish")
        return rid, turn, release

    def test_pending_reapers_are_separate_bounded_and_pruned_after_exit(self):
        workers = [self.held_terminal_worker() for _ in range(MAX_WORKERS)]
        self.assertFalse(self.backend.turns)
        self.assertEqual(len(self.backend._reaping_turns), MAX_WORKERS)
        with self.backend.lock, self.assertRaisesRegex(ValueError, "slots"):
            self.backend._reserve(1)
        for _, turn, release in workers:
            release.set()
            turn.worker.join(timeout=2)
            self.assertFalse(turn.worker.is_alive())
        self.backend.snapshot()
        self.assertFalse(self.backend._reaping_turns)
        with self.backend.lock:
            self.backend._reserve(1)

    def test_terminal_storage_failure_still_retains_cleanup_owner(self):
        rid, turn, release = self.held_terminal_worker(fail_storage=True)
        self.assertNotIn(rid, self.backend.turns)
        self.assertIs(self.backend._reaping_turns[rid], turn)
        self.assertTrue(self.backend.storage_failure)
        self.assertEqual(self.backend.run(rid)["status"], "running")
        release.set()
        turn.worker.join(timeout=2)
        self.assertFalse(turn.worker.is_alive())

    def test_close_waits_for_reaper_after_unknown_was_already_reported(self):
        pending = PendingSpawn()
        recorded = threading.Event()
        original_record = self.backend._record
        released_owner = threading.Event()

        def record(rid, event):
            original_record(rid, event)
            if event["type"] == "done":
                recorded.set()

        with (
            patch.object(Turn, "_spawn", autospec=True, side_effect=pending.launch),
            patch.object(self.backend, "_record", side_effect=record),
            patch("turn.CANCEL_CONFIRM_SECONDS", 0.2),
        ):
            self.backend.send(self.cid, "unsent prompt")
            rid = self.backend.snapshot()["runs"][0]["id"]
            turn = self.backend.turns[rid]
            def wait_owner():
                self.backend.wait_closed()
                released_owner.set()

            waiter = threading.Thread(target=wait_owner, daemon=True)
            try:
                self.assertTrue(pending.spawn_entered.wait(timeout=2))
                self.backend.cancel(rid)
                pending.allow_spawn_return.set()
                self.assertTrue(recorded.wait(timeout=2), "unknown outcome did not meet Stop budget")
                self.assertEqual(self.backend.run(rid)["status"], "unknown")
                self.assertNotIn(rid, self.backend.turns)
                self.assertIs(self.backend._reaping_turns[rid], turn)
                with patch("backend.CHAT_CLOSE_SECONDS", 0.05):
                    self.backend.close()
                waiter.start()
                waiter.join(timeout=0.05)
                self.assertFalse(released_owner.is_set(), "close released ownership before adapter reap")
            finally:
                pending.release()
                if waiter.ident is not None:
                    waiter.join(timeout=3)
                turn.worker.join(timeout=3)
            self.assertFalse(turn.worker.is_alive())
            self.assertTrue(released_owner.is_set())
            self.assertFalse(self.backend._reaping_turns)

    def test_stop_write_fails_promptly_after_native_cancellation_is_requested(self):
        self.adapter.write_text('''from pathlib import Path
import json
import sys
import time

root = Path(__file__).parent
json.loads(sys.stdin.readline())
print(json.dumps({"type": "delta", "text": "ready"}), flush=True)
command = json.loads(sys.stdin.readline())
if command["op"] == "cancel":
    (root / "cancelled").touch()
while not (root / "release-done").exists():
    time.sleep(0.005)
print(json.dumps({"type": "done", "status": "cancelled"}), flush=True)
''', encoding="utf-8")
        ready = threading.Event()
        original_record = self.backend._record

        def record(rid, event):
            original_record(rid, event)
            if event["type"] == "delta":
                ready.set()

        with patch.object(self.backend, "_record", side_effect=record):
            self.backend.send(self.cid, "fixture")
            self.assertTrue(ready.wait(timeout=2))
            rid = self.backend.snapshot()["runs"][0]["id"]
            turn = self.backend.turns[rid]
            self.backend.db.execute("PRAGMA busy_timeout=1500")
            try:
                with closing(sqlite3.connect(self.state / "history.sqlite3")) as locker:
                    locker.execute("BEGIN EXCLUSIVE")
                    started = time.monotonic()
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        self.backend.cancel(rid)
                    self.assertLess(time.monotonic() - started, 0.3, "Stop used the connection's busy wait")
                    self.assertTrue(turn.stopping)
                    self.assertEqual(self.backend.db.execute("PRAGMA busy_timeout").fetchone()[0], 1500)
            finally:
                (self.root / "release-done").touch()
                turn.worker.join(timeout=3)
            self.assertFalse(turn.worker.is_alive())
            self.assertTrue((self.root / "cancelled").exists())
            self.assertEqual(self.backend.run(rid)["status"], "cancelled")

    def test_stop_finds_children_from_ownership_before_any_history_read(self):
        with self.backend.lock, self.backend.db:
            root_id, root = self.backend._schedule(
                self.cid, self.provider, "parent", {"op": "start", "read_only": True}
            )
            child_id, child = self.backend._schedule(
                self.cid, self.provider, "child", {"op": "start", "read_only": True}, parent=root_id
            )
            other_id, other = self.backend._schedule(
                self.cid, self.provider, "other", {"op": "start", "read_only": True}
            )
            self.backend.turns.update({root_id: root, child_id: child, other_id: other})
        for turn in (root, child, other):
            turn.cancel = Mock()
        self.backend.db.execute("PRAGMA busy_timeout=1500")
        try:
            with closing(sqlite3.connect(self.state / "history.sqlite3")) as locker:
                locker.execute("BEGIN EXCLUSIVE")
                with patch.object(self.backend, "run", side_effect=AssertionError("Stop read history")):
                    started = time.monotonic()
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        self.backend.cancel(root_id)
                    self.assertLess(time.monotonic() - started, 0.3)
                root.cancel.assert_called_once_with()
                child.cancel.assert_called_once_with()
                other.cancel.assert_not_called()
        finally:
            # These ownership fixtures deliberately never start their workers.
            self.backend.turns.clear()

    def add_proposal(self):
        with self.backend.lock, self.backend.db:
            rid = self.backend.add_run(self.cid, "fixture", "lead")
            self.backend.db.execute("UPDATE runs SET status='approval',approval_id='proposal' WHERE id=?", (rid,))
            route = self.backend.worker_route(self.cid, "fixture")
            self.backend.proposals[rid] = WorkerProposal(route, "worker objective")
        return rid

    def test_stop_retains_proposal_until_nonblocking_commit_succeeds(self):
        rid = self.add_proposal()
        self.backend.db.execute("PRAGMA busy_timeout=1500")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as locker:
            locker.execute("BEGIN")
            locker.execute("SELECT * FROM runs").fetchall()
            started = time.monotonic()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.backend.cancel(rid)
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertIn(rid, self.backend.proposals)
            self.assertEqual(self.backend.run(rid)["status"], "approval")
        self.backend.cancel(rid)
        self.assertNotIn(rid, self.backend.proposals)
        self.assertEqual(self.backend.run(rid)["status"], "cancelled")

    def test_close_proposal_write_uses_same_nonblocking_transaction_policy(self):
        rid = self.add_proposal()
        self.backend.db.execute("PRAGMA busy_timeout=1500")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as locker:
            locker.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            self.backend.close()
            self.backend.wait_closed()
            self.assertLess(time.monotonic() - started, 0.3, "Close used the connection's busy wait")
        reopened = Backend(self.workspace, self.state, self.providers)
        try:
            self.assertEqual(reopened.run(rid)["status"], "unknown")
        finally:
            reopened.close()
