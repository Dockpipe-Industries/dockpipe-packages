"""Bound inspection results independently of child startup and cleanup."""

import atexit
from importlib.util import find_spec
from contextlib import contextmanager
import os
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


class ManualInspectionDeadline:
    def __init__(self):
        self.now = 1000
        self.expiry = None
        self.callback = None

    def monotonic(self):
        return self.now

    def create_timer(self, seconds, callback):
        self.expiry = self.now + seconds
        self.callback = callback
        return self

    def start(self):
        pass

    def cancel(self):
        self.callback = None

    def expire(self):
        self.now = self.expiry
        self.callback()


@contextmanager
def manual_inspection_deadline():
    clock = ManualInspectionDeadline()
    with patch("backend.time", clock), patch("turn.time", clock), patch(
        "backend.threading.Timer", side_effect=clock.create_timer,
    ):
        yield clock


class InspectionDeadlineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        root = self.root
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

        with manual_inspection_deadline() as clock, patch.object(
            Turn, "_launch_inspection", launch_after_deadline,
        ), patch.object(Turn, "_spawn") as spawn:
            future = self.backend.inspect("fixture", "models")
            turn = self.backend.inspections[future]
            try:
                self.assertTrue(queued.wait(timeout=2))
                clock.expire()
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

        with manual_inspection_deadline() as clock, patch.object(Turn, "_spawn", delayed_spawn):
            future = self.backend.inspect("fixture", "models")
            turn = self.backend.inspections[future]
            future.add_done_callback(completed_once)
            try:
                self.assertTrue(entered.wait(timeout=2))
                clock.expire()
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


    @unittest.skipUnless(find_spec("PySide6"), "PySide6 is required for desktop shutdown checks.")
    def test_desktop_exit_reaps_the_adapter_started_before_spawn_returns(self):
        root = self.root
        (root / "adapter.py").write_text(
            """from pathlib import Path
import sys
import time

Path("adapter-started").touch()
deadline = time.monotonic() + 10
while not Path("allow-adapter-work").exists():
    if time.monotonic() >= deadline:
        sys.exit(0)
    time.sleep(0.01)
Path("adapter-work-completed").touch()
if sys.stdin.readline():
    Path("inspection-dispatched").touch()
""",
            encoding="utf-8",
        )
        environment = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        with subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), "desktop-shutdown-fixture", str(root)],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as host:
            try:
                wait_for_marker(root / "desktop-returned")
                with self.assertRaises(subprocess.TimeoutExpired):
                    host.wait(timeout=0.3)
                self.assertFalse((root / "adapter-reaped").exists())

                (root / "return-spawn").touch()
                output, _ = host.communicate(timeout=6)
                self.assertEqual(host.returncode, 0, output)
                self.assertEqual((root / "host-finalized").read_text(encoding="utf-8"), "reaped")
                self.assertFalse((root / "workspace" / "adapter-work-completed").exists())
                self.assertFalse(self.marker.exists())
            finally:
                (root / "return-spawn").touch()
                (root / "workspace" / "allow-adapter-work").touch()
                if host.poll() is None:
                    host.kill()
                host.communicate(timeout=3)


def wait_for_marker(path):
    deadline = time.monotonic() + 7
    while not path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for {path.name}")
        time.sleep(0.01)


def desktop_shutdown_fixture(root):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QWidget

    import desktop
    import ui_main

    workspace = root / "workspace"
    provider = Provider("fixture", "Fixture", (), root / "adapter.py", inspection=("models",))
    spawn = Turn._spawn
    reaped = root / "adapter-reaped"

    def blocked_spawn(turn):
        child = spawn(turn)
        callback = turn.callback

        def record_reap(event):
            if child.returncode is not None:
                reaped.touch()
            callback(event)

        turn.callback = record_reap
        try:
            wait_for_marker(root / "return-spawn")
        except RuntimeError:
            child.kill()
            child.communicate(timeout=2)
            raise
        return child

    def open_window(backend, view):
        window = QWidget()
        backend.inspect("fixture", "models")
        wait_for_marker(workspace / "adapter-started")
        QTimer.singleShot(0, QApplication.instance().quit)
        return window

    def report_exit():
        state = "reaped" if reaped.exists() else "unreaped"
        (root / "host-finalized").write_text(state, encoding="utf-8")

    atexit.register(report_exit)
    with patch.dict(os.environ, {"DOCKPIPE_WORKDIR": str(workspace)}), patch(
        "desktop.package_state", return_value=root / "desktop-state",
    ), patch("desktop.discover", return_value={"fixture": provider}), patch(
        "ui_main.create_window", side_effect=open_window,
    ), patch("backend.INSPECTION_CLOSE_SECONDS", 0.05), patch.object(Turn, "_spawn", blocked_spawn):
        result = desktop.main("chat")
    (root / "desktop-returned").touch()
    return result


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "desktop-shutdown-fixture":
        sys.exit(desktop_shutdown_fixture(Path(sys.argv[2])))
    unittest.main()
