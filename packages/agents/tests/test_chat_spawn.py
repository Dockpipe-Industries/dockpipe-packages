"""Stop and close a writable turn whose adapter launch has not returned."""

from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from turn import Turn


class PendingSpawn:
    def __init__(self):
        self.spawn = Turn._spawn
        self.child = None
        self.spawn_entered = threading.Event()
        self.allow_spawn_return = threading.Event()
        self.reap_entered = threading.Event()
        self.allow_reap = threading.Event()
        self.first_wait = True

    def launch(self, turn):
        self.child = self.spawn(turn)
        self.spawn_entered.set()
        if not self.allow_spawn_return.wait(timeout=6):
            self.child.kill()
            self.child.communicate(timeout=2)
            raise RuntimeError("test did not release the spawn gate")
        return self

    def __getattr__(self, name):
        return getattr(self.child, name)

    def wait(self, timeout):
        if self.first_wait:
            self.first_wait = False
            raise subprocess.TimeoutExpired(self.child.args, timeout)
        self.reap_entered.set()
        if not self.allow_reap.wait(timeout=6):
            self.child.kill()
            self.child.communicate(timeout=2)
            raise RuntimeError("test did not release the reap gate")
        return self.child.wait(timeout=timeout)

    def release(self):
        self.allow_spawn_return.set()
        self.allow_reap.set()


def run_in_thread(operation):
    outcome = Future()

    def run():
        try:
            outcome.set_result(operation())
        except BaseException as error:
            outcome.set_exception(error)

    threading.Thread(target=run, daemon=True).start()
    return outcome


class ChatSpawnTests(unittest.TestCase):
    prompt = "Keep this unsent draft"
    linux_session_observation = sys.platform == "linux" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT")

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.state = root / "history"
        adapter = root / "adapter.py"
        adapter.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "if sys.stdin.readline():\n"
            "    Path('provider-input-received').touch()\n",
            encoding="utf-8",
        )
        self.marker = self.workspace / "provider-input-received"
        provider = Provider("fixture", "Fixture", (), adapter)
        self.providers = {"fixture": provider}
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.close_backend)
        self.closed = False
        self.cid = self.backend.create()

    def close_backend(self):
        if not self.closed:
            self.backend.close()
            self.closed = True

    @contextmanager
    def blocked_turn(self):
        pending = PendingSpawn()
        with patch.object(Turn, "_spawn", autospec=True, side_effect=pending.launch):
            self.backend.edit(self.cid, draft=self.prompt)
            self.backend.send(self.cid, self.prompt)
            run = self.backend.snapshot()["runs"][0]
            turn = self.backend.turns[run["id"]]
            try:
                self.assertTrue(pending.spawn_entered.wait(timeout=3), "fixture did not start the adapter")
                self.assertIsNone(turn.process)
                self.assertEqual(self.backend.conversation(self.cid)["draft"], "")
                yield run["id"], turn, pending
            finally:
                pending.release()
                turn.worker.join(timeout=4)
                self.assertFalse(turn.worker.is_alive(), "fixture did not finish adapter cleanup")

    def writer_reservation(self):
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as history:
            writer = history.execute(
                "SELECT value FROM preferences WHERE key='workspace_writer'",
            ).fetchone()
        return writer[0] if writer else ""

    def assert_undispatched_outcome(self, backend, rid, turn, *, writer_stopped):
        run = backend.run(rid)
        self.assertEqual(run["status"], "cancelled")
        self.assertEqual(run["source"], "unsent_prompt")
        self.assertEqual(backend.conversation(self.cid)["draft"], self.prompt)
        self.assertIsNotNone(turn.process.returncode)
        self.assertTrue(turn.process.stdin.closed)
        self.assertTrue(turn.process.stdout.closed)
        self.assertIsNone(turn.writer.ident)
        self.assertFalse(self.marker.exists())

        self.assertEqual(turn.writer_stopped, writer_stopped)
        self.assertEqual(self.writer_reservation(), "" if writer_stopped else rid)
        self.assertEqual(backend.snapshot()["uncertain_writer"], "" if writer_stopped else rid)

    def test_stop_returns_during_spawn_and_keeps_writer_reserved_until_reap(self):
        with self.blocked_turn() as (rid, turn, pending):
            stopped = run_in_thread(lambda: self.backend.cancel(rid))
            stopped.result(timeout=2)
            self.assertEqual(self.backend.run(rid)["status"], "cancelling")
            self.assertEqual(self.writer_reservation(), rid)

            pending.allow_spawn_return.set()
            self.assertTrue(pending.reap_entered.wait(timeout=3), "worker gave up reaping a late child")
            self.assertEqual(self.backend.run(rid)["status"], "cancelling")
            self.assertEqual(self.writer_reservation(), rid)
            self.assertFalse(self.marker.exists())

        self.assert_undispatched_outcome(
            self.backend, rid, turn, writer_stopped=self.linux_session_observation,
        )

    def test_stop_retains_an_uncertain_writer_without_session_exit_proof(self):
        with patch("turn.session_drained", return_value=False), self.blocked_turn() as (rid, turn, pending):
            stopped = run_in_thread(lambda: self.backend.cancel(rid))
            stopped.result(timeout=2)
            pending.allow_spawn_return.set()
            self.assertTrue(pending.reap_entered.wait(timeout=3), "worker gave up reaping a late child")

        self.assert_undispatched_outcome(self.backend, rid, turn, writer_stopped=False)

    def test_close_returns_during_spawn_and_persists_late_outcome_before_reopen(self):
        with self.blocked_turn() as (rid, turn, pending):
            with patch("backend.CHAT_CLOSE_SECONDS", 0.05):
                closed = run_in_thread(self.close_backend)
                closed.result(timeout=2)
            self.assertTrue(turn.worker.is_alive())
            self.assertEqual(self.writer_reservation(), rid)

            pending.allow_spawn_return.set()
            self.assertTrue(pending.reap_entered.wait(timeout=3), "close lost the late teardown owner")
            self.assertEqual(self.writer_reservation(), rid)
            self.assertFalse(self.marker.exists())

            finalized = run_in_thread(self.backend.wait_closed)
            with self.assertRaises(FutureTimeout):
                finalized.result(timeout=0.1)
            pending.allow_reap.set()
            finalized.result(timeout=3)

        reopened = Backend(self.workspace, self.state, self.providers)
        try:
            self.assert_undispatched_outcome(
                reopened, rid, turn, writer_stopped=self.linux_session_observation,
            )
        finally:
            reopened.close()

    def test_stop_during_failed_launch_preserves_cancellation_and_draft(self):
        entered = threading.Event()
        release = threading.Event()

        def fail_after_stop():
            entered.set()
            if not release.wait(timeout=5):
                raise RuntimeError("test did not release spawn")
            raise OSError("fixture failed to launch")

        with patch.object(Turn, "_spawn", side_effect=fail_after_stop):
            self.backend.send(self.cid, self.prompt)
            rid = self.backend.snapshot()["runs"][0]["id"]
            turn = self.backend.turns[rid]
            try:
                self.assertTrue(entered.wait(timeout=2))
                run_in_thread(lambda: self.backend.cancel(rid)).result(timeout=2)
            finally:
                release.set()
                turn.worker.join(timeout=3)
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(rid)["status"], "cancelled")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], self.prompt)
        self.assertFalse(self.writer_reservation())
