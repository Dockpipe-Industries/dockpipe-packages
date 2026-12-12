"""Reach owned processes without waiting for history I/O or releasing a launch."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from test_chat_spawn import PendingSpawn
from turn import Turn


class StopHistoryLockTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text("import sys\nsys.stdin.readline()\n", encoding="utf-8")
        provider = Provider("fixture", "Fixture", (), self.adapter)
        self.backend = Backend(self.workspace, self.state, {"fixture": provider})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()

    def test_stop_reaches_adapter_while_delta_waits_for_sqlite_with_history_lock(self):
        self.adapter.write_text('''import json
from pathlib import Path
import sys
import time

root = Path(__file__).parent
json.loads(sys.stdin.readline())
print(json.dumps({"type": "delta", "text": "ready"}), flush=True)
while not (root / "emit-blocked").exists():
    time.sleep(0.005)
print(json.dumps({"type": "delta", "text": "blocked write"}), flush=True)
control = json.loads(sys.stdin.readline())
if control == {"op": "cancel"}:
    (root / "cancel-received").touch()
    print(json.dumps({"type": "done", "status": "cancelled"}), flush=True)
''', encoding="utf-8")
        ready = threading.Event()
        blocked_write = threading.Event()
        append = self.backend.append

        def observe_append(run_id, role, text):
            if text == "blocked write":
                blocked_write.set()
            append(run_id, role, text)
            if text == "ready":
                ready.set()

        self.backend.db.execute("PRAGMA busy_timeout=1500")
        with patch.object(self.backend, "append", side_effect=observe_append):
            self.backend.send(self.cid, "fixture")
            self.assertTrue(ready.wait(timeout=2))
            rid, turn = next(iter(self.backend.turns.items()))
            try:
                with closing(sqlite3.connect(self.state / "history.sqlite3")) as locker:
                    locker.execute("BEGIN IMMEDIATE")
                    (self.root / "emit-blocked").touch()
                    self.assertTrue(blocked_write.wait(timeout=2), "delta never held the history lock")
                    started = time.monotonic()
                    self.backend.cancel(rid)
                    self.assertLess(time.monotonic() - started, 0.2, "Stop waited for the history lock")
                    self.assertTrue(turn.stopping)
                    deadline = time.monotonic() + 0.7
                    while not (self.root / "cancel-received").exists() and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertTrue((self.root / "cancel-received").exists(), "adapter did not receive cancellation during blocked history I/O")
            finally:
                turn.worker.join(timeout=3)
            self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(rid)["status"], "cancelled")
        self.backend.snapshot()
        self.assertNotIn(rid, self.backend._owned_processes)

    def test_pending_launch_reservation_cannot_be_reconciled_before_cleanup(self):
        pending = PendingSpawn()
        recorded = threading.Event()
        record = self.backend._record

        def observe_record(rid, event):
            record(rid, event)
            if event["type"] == "done":
                recorded.set()

        with (
            patch.object(Turn, "_spawn", autospec=True, side_effect=pending.launch),
            patch.object(self.backend, "_record", side_effect=observe_record),
            patch("turn.CANCEL_CONFIRM_SECONDS", 0.1),
        ):
            self.backend.send(self.cid, "unsent prompt")
            rid, turn = next(iter(self.backend.turns.items()))
            try:
                self.assertTrue(pending.spawn_entered.wait(timeout=2))
                self.backend.cancel(rid)
                self.assertTrue(recorded.wait(timeout=1))
                self.assertIsNone(turn.process)
                self.assertIs(self.backend._reaping_turns[rid], turn)
                with self.assertRaisesRegex(ValueError, "launch and cleanup"):
                    self.backend.confirm_writer_stopped(rid)
                self.assertEqual(self.backend.preference("workspace_writer"), rid)
            finally:
                pending.release()
                turn.worker.join(timeout=3)
            self.assertFalse(turn.worker.is_alive())
            self.assertEqual(self.backend.run(rid)["status"], "unknown")
            self.backend.confirm_writer_stopped(rid)
            self.assertFalse(self.backend.preference("workspace_writer"))


if __name__ == "__main__":
    unittest.main()
