"""Recover host-proven undispatched prompts after I/O thread startup failure."""

from pathlib import Path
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


def unavailable_thread():
    raise RuntimeError("fixture cannot start I/O thread")


class IOStartupFailureTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text('''from pathlib import Path
import sys
import time

line = sys.stdin.readline()
if line:
    Path("received-start").touch()
    while True:
        time.sleep(0.05)
''', encoding="utf-8")
        provider = Provider("fixture", "Fixture", ("read_only",), self.adapter)
        self.backend = Backend(self.workspace, self.state, {"fixture": provider})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.backend.edit(self.cid, draft="plain unsent prompt")
        self.turn = None

    def create_turn(self, fault):
        def create(workspace, provider, request, callback):
            self.turn = Turn(workspace, provider, request, callback)
            if fault == "reader":
                self.turn.reader.start = unavailable_thread
            elif fault == "writer":
                self.turn.writer.start = unavailable_thread
            return self.turn
        return create

    def wait_outcome(self):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            runs = self.backend.snapshot()["runs"]
            if runs and runs[0]["status"] not in ("running", "cancelling"):
                return runs[0]
            time.sleep(0.01)
        self.fail("startup failure did not record its outcome")

    def assert_undispatched_recovery(self, run):
        self.assertTrue(self.turn.startup_failed_before_dispatch)
        self.assertFalse(self.turn.dispatch_started)
        self.assertEqual(run["source"], "unsent_prompt")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "plain unsent prompt")
        self.assertFalse((self.workspace / "received-start").exists())
        if self.turn.writer_stopped:
            self.assertEqual(run["status"], "failure")
            self.assertFalse(self.backend.preference("workspace_writer"))
        else:
            self.assertEqual(run["status"], "unknown")
            self.assertEqual(self.backend.preference("workspace_writer"), run["id"])
        self.turn.worker.join(timeout=2)
        self.assertFalse(self.turn.worker.is_alive())

    def test_reader_thread_start_failure_recovers_prompt_after_reap(self):
        with patch("backend.Turn", side_effect=self.create_turn("reader")):
            self.backend.send(self.cid, "plain unsent prompt")
            self.assert_undispatched_recovery(self.wait_outcome())

    def test_writer_thread_start_failure_before_admission_recovers_prompt(self):
        with patch("backend.Turn", side_effect=self.create_turn("writer")):
            self.backend.send(self.cid, "plain unsent prompt")
            self.assert_undispatched_recovery(self.wait_outcome())

    def test_deadline_timer_start_failure_recovers_prompt_after_process_launch(self):
        real_timer = threading.Timer

        def timer(*args, **kwargs):
            result = real_timer(*args, **kwargs)
            result.start = unavailable_thread
            return result

        with patch("backend.Turn", side_effect=self.create_turn("timer")), patch("turn.threading.Timer", side_effect=timer):
            self.backend.send(self.cid, "plain unsent prompt")
            self.assert_undispatched_recovery(self.wait_outcome())
        self.assertIsNotNone(self.turn.process)

    def test_started_writer_that_has_not_claimed_start_is_stopped_atomically(self):
        claim_waiting = threading.Event()
        release_claim = threading.Event()
        admission_closed = threading.Event()
        self.addCleanup(release_claim.set)

        def create(workspace, provider, request, callback):
            turn = self.create_turn("none")(workspace, provider, request, callback)
            original_claim = turn._claim_write
            original_stop = turn._stop_writer_locked
            original_start = turn.writer.start

            def claim(message):
                claim_waiting.set()
                if not release_claim.wait(timeout=3):
                    raise AssertionError("fixture claim gate expired")
                return original_claim(message)

            def stop():
                original_stop()
                admission_closed.set()

            def start_then_fail():
                original_start()
                if not claim_waiting.wait(timeout=2):
                    raise AssertionError("writer did not reach claim gate")
                raise RuntimeError("writer.start failed after creating its thread")

            turn._claim_write = claim
            turn._stop_writer_locked = stop
            turn.writer.start = start_then_fail
            return turn

        with patch("backend.Turn", side_effect=create):
            self.backend.send(self.cid, "plain unsent prompt")
            self.assertTrue(admission_closed.wait(timeout=2), "startup failure did not close admission")
            release_claim.set()
            self.assert_undispatched_recovery(self.wait_outcome())
        self.assertIsNotNone(self.turn.writer.ident)

    def test_started_writer_with_claimed_start_keeps_unknown_and_reservation(self):
        claimed = threading.Event()

        def create(workspace, provider, request, callback):
            turn = self.create_turn("none")(workspace, provider, request, callback)
            original_claim = turn._claim_write
            original_start = turn.writer.start

            def claim(message):
                accepted = original_claim(message)
                if accepted:
                    claimed.set()
                return accepted

            def start_then_fail():
                original_start()
                if not claimed.wait(timeout=2):
                    raise AssertionError("writer did not claim the initial frame")
                raise RuntimeError("writer.start failed after possible dispatch")

            turn._claim_write = claim
            turn.writer.start = start_then_fail
            return turn

        with patch("backend.Turn", side_effect=create):
            self.backend.send(self.cid, "plain unsent prompt")
            run = self.wait_outcome()
        self.assertTrue(self.turn.dispatch_started)
        self.assertFalse(self.turn.startup_failed_before_dispatch)
        self.assertEqual((run["status"], run["source"]), ("unknown", "prompt"))
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "")
        self.assertEqual(self.backend.preference("workspace_writer"), run["id"])
        self.turn.worker.join(timeout=2)
        self.assertFalse(self.turn.worker.is_alive())

    def test_unconfirmed_teardown_restores_draft_but_keeps_unknown_reservation(self):
        with patch("backend.Turn", side_effect=self.create_turn("reader")), patch.object(Turn, "_startup_session_drained", return_value=False):
            self.backend.send(self.cid, "plain unsent prompt")
            run = self.wait_outcome()
        self.assertEqual((run["status"], run["source"]), ("unknown", "unsent_prompt"))
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "plain unsent prompt")
        self.assertEqual(self.backend.preference("workspace_writer"), run["id"])
        self.assertFalse(self.turn.writer_stopped)
        self.turn.worker.join(timeout=2)
        self.assertFalse(self.turn.worker.is_alive())

    def test_stop_before_writer_runs_recovers_prompt_when_attached_adapter_exits(self):
        self.adapter.write_text(
            'import json\nprint(json.dumps({"type": "done", "status": "cancelled"}), flush=True)\n',
            encoding="utf-8",
        )
        for shutdown_confirmed in (False, True):
            with self.subTest(shutdown_confirmed=shutdown_confirmed):
                writer_start_entered = threading.Event()
                release_writer_start = threading.Event()

                def create(workspace, provider, request, callback):
                    turn = self.create_turn("none")(workspace, provider, request, callback)

                    def never_run_writer():
                        writer_start_entered.set()
                        if not release_writer_start.wait(timeout=3):
                            raise AssertionError("fixture did not release writer startup")

                    turn.writer.start = never_run_writer
                    return turn

                self.backend.edit(self.cid, draft="plain unsent prompt")
                with patch("backend.Turn", side_effect=create), patch.object(
                    Turn, "_startup_session_drained", return_value=shutdown_confirmed
                ):
                    self.backend.send(self.cid, "plain unsent prompt")
                    try:
                        self.assertTrue(writer_start_entered.wait(timeout=2))
                        rid = self.backend.snapshot()["runs"][0]["id"]
                        self.assertIsNotNone(self.turn.process)
                        self.backend.cancel(rid)
                        self.assertTrue(self.turn.cancelled_before_launch)
                        self.assertFalse(self.turn.dispatch_started)
                        self.assertTrue(self.turn.writer_shutdown.is_set())
                    finally:
                        release_writer_start.set()
                        self.turn.worker.join(timeout=3)
                self.assertFalse(self.turn.worker.is_alive())
                self.assertIsNone(self.turn.writer.ident)
                self.assertEqual(self.backend.run(rid)["source"], "unsent_prompt")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], "plain unsent prompt")
                self.assertFalse((self.workspace / "received-start").exists())
                if shutdown_confirmed:
                    self.assertEqual(self.backend.run(rid)["status"], "cancelled")
                    self.assertFalse(self.backend.preference("workspace_writer"))
                else:
                    self.assertEqual(self.backend.run(rid)["status"], "unknown")
                    self.assertEqual(self.backend.preference("workspace_writer"), rid)
                    self.backend.confirm_writer_stopped(rid)

    def test_failed_outcome_commit_retains_undispatched_facts_for_retry(self):
        self.backend.db.execute("""
            CREATE TRIGGER reject_startup_outcome BEFORE UPDATE OF status ON runs
            WHEN NEW.status IN ('failure','unknown')
            BEGIN SELECT RAISE(ABORT, 'cannot save startup outcome'); END
        """)
        with patch("backend.Turn", side_effect=self.create_turn("reader")):
            self.backend.send(self.cid, "plain unsent prompt")
            self.turn.worker.join(timeout=3)
            self.assertFalse(self.turn.worker.is_alive())
        self.assertTrue(self.backend._prelaunch_outcomes)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "")
        self.backend.db.execute("DROP TRIGGER reject_startup_outcome")
        self.assert_undispatched_recovery(self.wait_outcome())
        self.assertFalse(self.backend._prelaunch_outcomes)
