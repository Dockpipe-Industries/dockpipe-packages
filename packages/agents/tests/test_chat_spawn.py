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
import time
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
        started = time.monotonic()
        self.reap_entered.set()
        if not self.allow_reap.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self.child.args, timeout)
        remaining = max(0, timeout - (time.monotonic() - started))
        return self.child.wait(timeout=remaining)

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
        self.assertEqual(run["status"], "cancelled" if writer_stopped else "unknown")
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

    def test_turn_deadline_reports_stalled_spawn_and_retains_the_writer(self):
        with patch("turn.MAX_SECONDS", 0.5), patch("turn.CANCEL_CONFIRM_SECONDS", 0.15):
            with self.blocked_turn() as (rid, turn, pending):
                self.assertTrue(turn.terminal_delivered.wait(timeout=3))
                self.assertFalse(pending.allow_spawn_return.is_set())
                self.assertEqual(self.backend.run(rid)["status"], "unknown")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], self.prompt)
                self.assertEqual(self.writer_reservation(), rid)
                self.assertIs(self.backend._reaping_turns[rid], turn)
                self.assertFalse(turn.dispatch_started)
        self.assert_undispatched_outcome(self.backend, rid, turn, writer_stopped=False)

    def test_expired_spawn_never_sends_even_before_timer_callback(self):
        with self.blocked_turn() as (rid, turn, pending):
            with turn.lock:
                turn.deadline_at = time.monotonic() - 1
            pending.release()
        self.assert_undispatched_outcome(
            self.backend, rid, turn, writer_stopped=self.linux_session_observation,
        )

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

    def test_late_child_reports_unknown_within_budget_and_keeps_reaping_owner(self):
        recorded = threading.Event()
        original_record = self.backend._record

        def record(rid, event):
            original_record(rid, event)
            if event["type"] == "done":
                recorded.set()

        with patch.object(self.backend, "_record", side_effect=record), patch("turn.CANCEL_CONFIRM_SECONDS", 0.25):
            with self.blocked_turn() as (rid, turn, pending):
                self.backend.cancel(rid)
                pending.allow_spawn_return.set()
                self.assertTrue(pending.reap_entered.wait(timeout=2), "late child never reached bounded reap")
                self.assertTrue(recorded.wait(timeout=1), "late adapter confirmation exceeded Stop budget")
                self.assertEqual(self.backend.run(rid)["status"], "unknown")
                self.assertEqual(self.backend.run(rid)["source"], "unsent_prompt")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], self.prompt)
                self.assertEqual(self.writer_reservation(), rid)
                self.assertTrue(turn.worker.is_alive(), "pending child lost its cleanup owner")
                self.assertFalse(self.marker.exists())
        self.assert_undispatched_outcome(self.backend, rid, turn, writer_stopped=False)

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

    def test_stop_reports_unknown_before_popen_returns_and_completes_only_once(self):
        recorded = threading.Event()
        completions = []
        original_record = self.backend._record

        def record(rid, event):
            original_record(rid, event)
            if event["type"] == "done":
                completions.append(dict(event))
                recorded.set()

        with patch.object(self.backend, "_record", side_effect=record), patch("turn.CANCEL_CONFIRM_SECONDS", 0.15):
            with self.blocked_turn() as (rid, turn, pending):
                started = time.monotonic()
                self.backend.cancel(rid)
                self.assertTrue(recorded.wait(timeout=1), "Stop waited for Popen before reporting uncertainty")
                self.assertLess(time.monotonic() - started, 0.7)
                self.assertFalse(pending.allow_spawn_return.is_set())
                self.assertIsNone(turn.process)
                self.assertEqual(self.backend.run(rid)["status"], "unknown")
                self.assertEqual(self.backend.run(rid)["source"], "unsent_prompt")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], self.prompt)
                self.assertEqual(self.writer_reservation(), rid)
                self.assertNotIn(rid, self.backend.turns)
                self.assertIs(self.backend._reaping_turns[rid], turn)
                self.assertTrue(turn.worker.is_alive())
                self.assertFalse(self.marker.exists())
                self.assertIsNone(turn.writer.ident)
            self.assertEqual(len(completions), 1)
            self.assertEqual(self.backend.run(rid)["status"], "unknown")
            self.assertEqual(self.writer_reservation(), rid)
            self.assertFalse(self.marker.exists())
            self.assertIsNotNone(turn.process.returncode)
            self.backend.snapshot()
            self.assertNotIn(rid, self.backend._reaping_turns)

    def test_close_retains_history_until_stalled_launch_callback_returns(self):
        callback_entered = threading.Event()
        release_callback = threading.Event()
        original_record = self.backend._record
        completions = []

        def record(rid, event):
            if event["type"] == "done":
                callback_entered.set()
                if not release_callback.wait(timeout=4):
                    raise AssertionError("fixture did not release terminal callback")
                completions.append(dict(event))
            original_record(rid, event)

        with patch.object(self.backend, "_record", side_effect=record), patch("turn.CANCEL_CONFIRM_SECONDS", 0.1):
            with self.blocked_turn() as (rid, turn, pending):
                try:
                    self.backend.cancel(rid)
                    self.assertTrue(callback_entered.wait(timeout=1))
                    pending.release()
                    self.assertTrue(pending.reap_entered.wait(timeout=2))
                    turn.worker.join(timeout=0.1)
                    self.assertTrue(turn.worker.is_alive(), "worker exited while its terminal callback still owned history")
                    self.assertFalse(turn.terminal_delivered.is_set())
                    with patch("backend.CHAT_CLOSE_SECONDS", 0.02):
                        self.close_backend()
                    closed = run_in_thread(self.backend.wait_closed)
                    with self.assertRaises(FutureTimeout):
                        closed.result(timeout=0.05)
                finally:
                    release_callback.set()
                closed.result(timeout=3)
            self.assertEqual(len(completions), 1)
            self.assertTrue(turn.terminal_delivered.is_set())
        reopened = Backend(self.workspace, self.state, self.providers)
        try:
            self.assertEqual(reopened.run(rid)["status"], "unknown")
            self.assertEqual(reopened.run(rid)["source"], "unsent_prompt")
        finally:
            reopened.close()
