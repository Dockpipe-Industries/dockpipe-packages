"""Exercise Stop when the runtime cannot start its cancellation timer."""

import os
from pathlib import Path
import queue
import signal
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from providers import Provider
from turn import Turn


class TurnCancelTimerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        adapter = self.workspace / "adapter.py"
        adapter.write_text(
            """import json
import sys
import time

json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "fixture-thread"}), flush=True)
while True:
    time.sleep(0.05)
""",
            encoding="utf-8",
        )
        self.provider = Provider("fixture", "Fixture", (), adapter)
        self.request = {"v": 1, "op": "start", "prompt": "fixture"}

    def failing_timer(self):
        timer = Mock()
        timer.start.side_effect = RuntimeError("can't start new thread")
        return timer

    def test_failed_stop_timer_forces_running_provider_to_exit(self):
        events = []
        started = threading.Event()

        def collect(event):
            events.append(event)
            if event["type"] == "thread":
                started.set()

        turn = Turn(self.workspace, self.provider, self.request, collect)
        try:
            turn.worker.start()
            self.assertTrue(started.wait(timeout=3), "fixture did not begin running")
            timer = self.failing_timer()
            with patch("turn.threading.Timer", return_value=timer) as create_timer:
                turn.cancel()
            create_timer.assert_called_once_with(5, turn.kill)
            timer.start.assert_called_once_with()
            turn.worker.join(timeout=3)
            self.assertFalse(turn.worker.is_alive(), "forced Stop did not settle")
            self.assertIsNotNone(turn.process.returncode)
            self.assertTrue(turn.forced_kill)
            self.assertFalse(turn.writer_stopped)
            self.assertEqual(events[-1]["status"], "unknown")
        finally:
            if turn.worker.is_alive():
                turn.kill()
                turn.worker.join(timeout=3)

    def test_failed_stop_timer_can_force_exit_while_reaping(self):
        turn = Turn(self.workspace, self.provider, self.request, lambda event: None)
        turn.owns_group = False
        turn.completion_received = True
        turn.deadline_at = time.monotonic() - 1
        process = Mock(pid=99, returncode=None)
        process.wait.return_value = 1
        turn.process = process
        outcome = queue.Queue()

        def reap():
            try:
                outcome.put(turn._finish_process())
            except Exception as error:
                outcome.put(error)

        with patch("turn.threading.Timer", return_value=self.failing_timer()), patch("turn.os.killpg", create=True) as kill_group:
            worker = threading.Thread(target=reap, daemon=True)
            worker.start()
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive(), "synchronous Stop deadlocked while reaping")
            self.assertEqual(outcome.get_nowait(), 1)
            self.assertTrue(turn.forced_kill)
            self.assertFalse(turn.writer_stopped)
            if os.name == "posix":
                kill_group.assert_called_once_with(process.pid, signal.SIGKILL)
            else:
                process.kill.assert_called_once_with()

    def test_started_stop_timer_preserves_the_grace_period(self):
        turn = Turn(self.workspace, self.provider, self.request, lambda event: None)
        turn.process = Mock(returncode=None)
        turn.completion_received = True
        timer = Mock()
        with patch("turn.threading.Timer", return_value=timer) as create_timer, patch.object(turn, "kill") as kill:
            turn.cancel()
        create_timer.assert_called_once_with(5, kill)
        timer.start.assert_called_once_with()
        self.assertTrue(timer.daemon)
        kill.assert_not_called()

    def test_no_timer_for_unstarted_inspection_or_completed_worker(self):
        for operation, completed in (("start", False), ("inspect", False), ("start", True)):
            with self.subTest(operation=operation, completed=completed):
                request = {**self.request, "op": operation}
                turn = Turn(self.workspace, self.provider, request, lambda event: None)
                if completed:
                    turn.finished.set()
                    turn.process = Mock(returncode=0)
                with patch("turn.threading.Timer") as create_timer:
                    turn.cancel()
                create_timer.assert_not_called()
                self.assertTrue(turn.stopping)

    def test_failed_stalled_launch_timer_reports_one_unknown_completion(self):
        events = []
        turn = Turn(self.workspace, self.provider, self.request, events.append)
        turn.launch_pending = True
        with patch("turn.threading.Timer", return_value=self.failing_timer()):
            turn.cancel()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["status"], "unknown")
        self.assertTrue(turn.cancelled_before_launch)
        self.assertTrue(turn.terminal_delivered.is_set())
        self.assertTrue(turn.writer_shutdown.is_set())
        turn._complete({"type": "done", "status": "cancelled"})
        self.assertEqual(len(events), 1)
