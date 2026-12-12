"""Bound inspection results independently of child startup and cleanup."""

from pathlib import Path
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


class InspectionDeadlineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        adapter = root / "adapter.py"
        adapter.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "if sys.stdin.readline():\n"
            "    Path('inspection-dispatched').touch()\n",
            encoding="utf-8",
        )
        provider = Provider("fixture", "Fixture", (), adapter, inspection=("models",))
        self.backend = Backend(workspace, root / "history", {"fixture": provider})
        self.closed = False
        self.addCleanup(self.close_backend)
        self.marker = workspace / "inspection-dispatched"

    def close_backend(self):
        if not self.closed:
            self.backend.close()
            self.closed = True

    def test_timeout_before_spawn_does_not_launch_adapter(self):
        queued = threading.Event()
        release = threading.Event()
        launch = Turn._launch_inspection

        def launch_after_deadline(turn):
            queued.set()
            if not release.wait(timeout=3):
                raise RuntimeError("test did not release the launch gate")
            return launch(turn)

        with patch("backend.MAX_INSPECTION_SECONDS", 0.3), patch.object(
            Turn, "_launch_inspection", launch_after_deadline,
        ), patch.object(Turn, "_spawn") as spawn:
            future = self.backend.inspect("fixture", "models")
            turn = self.backend.inspections[future]
            try:
                self.assertTrue(queued.wait(timeout=1))
                with self.assertRaisesRegex(ValueError, "lookup timed out"):
                    future.result(timeout=2)
                self.assertIs(self.backend.inspections[future], turn)
            finally:
                release.set()
                turn.worker.join(timeout=3)

            self.assertFalse(turn.worker.is_alive())
            spawn.assert_not_called()
        self.assertFalse(self.backend.inspections)

    def test_late_spawn_keeps_slot_until_reaped_without_dispatch(self):
        entered = threading.Event()
        release_spawn = threading.Event()
        waiting_to_reap = threading.Event()
        release_reap = threading.Event()
        spawn = Turn._spawn
        completed = []
        completion_called = threading.Event()

        def completed_once(result):
            completed.append(result.exception())
            completion_called.set()

        class DelayedReap:
            def __init__(self, child):
                self.child = child
                self.waits = 0

            def __getattr__(self, name):
                return getattr(self.child, name)

            def wait(self, timeout):
                self.waits += 1
                if self.waits == 1:
                    raise subprocess.TimeoutExpired(self.child.args, timeout)
                waiting_to_reap.set()
                if not release_reap.wait(timeout=3):
                    raise RuntimeError("test did not release child reaping")
                return self.child.wait(timeout=timeout)

        def delayed_spawn(turn):
            entered.set()
            if not release_spawn.wait(timeout=3):
                raise RuntimeError("test did not release subprocess startup")
            return DelayedReap(spawn(turn))

        with patch("backend.MAX_INSPECTION_SECONDS", 0.3), patch.object(Turn, "_spawn", delayed_spawn):
            future = self.backend.inspect("fixture", "models")
            turn = self.backend.inspections[future]
            future.add_done_callback(completed_once)
            try:
                self.assertTrue(entered.wait(timeout=1))
                with self.assertRaisesRegex(ValueError, "lookup timed out"):
                    future.result(timeout=2)
                self.assertIs(self.backend.inspections[future], turn)
                self.assertIsNone(turn.process)
                release_spawn.set()

                self.assertTrue(waiting_to_reap.wait(timeout=2))
                self.assertIs(self.backend.inspections[future], turn)
                self.assertIsNone(turn.writer.ident)
            finally:
                release_spawn.set()
                release_reap.set()
                turn.worker.join(timeout=3)

        self.assertFalse(turn.worker.is_alive())
        self.assertFalse(self.backend.inspections)
        self.assertIsNotNone(turn.process.returncode)
        self.assertTrue(turn.process.stdin.closed)
        self.assertTrue(turn.process.stdout.closed)
        self.assertFalse(self.marker.exists())
        self.assertTrue(completion_called.wait(timeout=1))
        self.assertEqual(len(completed), 1)
        self.assertIs(completed[0], future.exception())

    def test_close_bounds_wait_for_pending_spawn_and_prevents_dispatch(self):
        entered = threading.Event()
        release = threading.Event()
        spawn = Turn._spawn

        def delayed_spawn(turn):
            entered.set()
            if not release.wait(timeout=3):
                raise RuntimeError("test did not release subprocess startup")
            return spawn(turn)

        with patch("backend.INSPECTION_CLOSE_SECONDS", 0.05), patch.object(Turn, "_spawn", delayed_spawn):
            future = self.backend.inspect("fixture", "models")
            turn = self.backend.inspections[future]
            try:
                self.assertTrue(entered.wait(timeout=1))
                started = time.monotonic()
                self.close_backend()
                self.assertLess(time.monotonic() - started, 1)
                self.assertTrue(future.cancelled())
                self.assertIs(self.backend.inspections[future], turn)
                self.assertTrue(turn.worker.is_alive())
            finally:
                release.set()
                turn.worker.join(timeout=3)

        self.assertFalse(turn.worker.is_alive())
        self.assertFalse(self.backend.inspections)
        self.assertIsNotNone(turn.process.returncode)
        self.assertFalse(self.marker.exists())
