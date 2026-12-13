"""Exercise child process timing and each independently installed launch script."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


PACKAGE = Path(__file__).resolve().parents[1]
ASSETS = PACKAGE / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from providers import Provider
from turn import Turn


class TurnProcessTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.provider = Provider(
            "fixture", "Fixture", ("resume",), Path(__file__).resolve().with_name("worker.py"),
            inspection=("models",),
        )

    def run_turn(self, request):
        events = []
        turn = Turn(self.workspace, self.provider, request, events.append)
        self.addCleanup(turn.kill)
        turn.worker.start()
        turn.worker.join(timeout=8)
        self.assertFalse(turn.worker.is_alive(), "provider worker did not terminate")
        self.assertEqual(events[-1]["type"], "done")
        return turn, events

    def test_inspection_allows_a_cold_build_before_timing_out(self):
        # Scale the real deadlines for an offline fixture. With the old
        # 30-second budget, cancellation kills it before the first event.
        real_timer = threading.Timer

        def accelerated_timer(seconds, callback):
            return real_timer(seconds / 100, callback)

        request = {"v": 1, "op": "inspect", "section": "models"}
        with patch.dict(os.environ, {"DOCKPIPE_TEST_COLD_INSPECTION": "1"}), patch(
            "turn.threading.Timer", side_effect=accelerated_timer
        ):
            turn, events = self.run_turn(request)
        self.assertEqual([event["type"] for event in events], ["option", "done"])
        self.assertEqual(events[-1]["status"], "success")
        self.assertTrue(turn.writer_stopped)

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "WNOWAIT"), "Linux process state")
    def test_forced_stop_reaches_native_claude_and_inherited_child(self):
        fixture = PACKAGE.parent / "claude-cli/tests/launch_fixture.py"
        provider = Provider("claude", "Claude", (), fixture)
        pid_file = self.workspace / "native"
        child_file = self.workspace / "native.child"
        events = []
        turn = Turn(self.workspace, provider, {"v": 1, "op": "start", "prompt": "hang"}, events.append)
        self.addCleanup(turn.kill)
        environment = {"FAKE_CLAUDE_PID": str(pid_file), "FAKE_CLAUDE_SCENARIO": "hang"}
        with patch.dict(os.environ, environment):
            turn.worker.start()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if child_file.exists() and child_file.read_text().strip():
                    break
                time.sleep(0.02)
            self.assertTrue(child_file.exists())
            pids = [int(path.read_text()) for path in (pid_file, child_file)]
            self.assertTrue(all(os.getpgid(pid) == turn.process.pid for pid in pids))
            turn.kill()
            turn.worker.join(timeout=8)
        self.assertFalse(turn.worker.is_alive())
        self.assertFalse(turn.writer_stopped)
        self.assertEqual(events[-1]["status"], "unknown")
        for pid in pids:
            status = Path(f"/proc/{pid}/stat")
            try:
                state = status.read_text().rsplit(")", 1)[1].split()[0]
            except FileNotFoundError:
                continue
            self.assertEqual(state, "Z", "native process survived forced teardown")

    def test_cancel_before_launch_has_no_outstanding_writer(self):
        events = []
        request = {"v": 1, "op": "start", "state_dir": str(self.workspace)}
        turn = Turn(self.workspace, self.provider, request, events.append)
        turn.cancel()
        turn.worker.start()
        turn.worker.join(timeout=2)
        self.assertFalse(turn.worker.is_alive())
        self.assertIsNone(turn.process)
        self.assertEqual(events, [{"type": "done", "status": "cancelled"}])
        self.assertTrue(turn.writer_stopped)

    def test_continuous_output_cannot_extend_stop_or_overall_timeout(self):
        for stop in ("manual", "timeout"):
            with self.subTest(stop=stop):
                events = []
                started = threading.Event()

                def collect(event):
                    events.append(event)
                    if event["type"] == "delta":
                        started.set()

                request = {
                    "v": 1, "op": "start", "state_dir": str(self.workspace),
                    "prompt": "continuous output",
                }
                turn = Turn(self.workspace, self.provider, request, collect)
                self.addCleanup(turn.kill)
                with patch("turn.CANCEL_CONFIRM_SECONDS", 0.2), patch(
                    "turn.MAX_SECONDS", 0.4 if stop == "timeout" else 10
                ):
                    turn.worker.start()
                    self.assertTrue(started.wait(timeout=2), "fixture did not begin streaming")
                    if stop == "manual":
                        turn.cancel()
                    turn.worker.join(timeout=4)
                self.assertFalse(turn.worker.is_alive())
                self.assertEqual(events[-1]["status"], "unknown")
                self.assertTrue(turn.forced_kill)
                self.assertFalse(turn.writer_stopped)

    def test_done_does_not_disable_deadline_during_eof_or_exit_wait(self):
        real_timer = threading.Timer

        class ManualDeadline:
            def __init__(self, callback):
                self.callback = callback
                self.daemon = True

            def start(self):
                pass

            def cancel(self):
                pass

            def fire(self):
                self.callback()

        for prompt in ("done then delayed eof", "done then delayed exit"):
            with self.subTest(prompt=prompt):
                events = []
                deadlines = []
                phase_entered = threading.Event()
                release = self.workspace / "release-done-cleanup"
                release.unlink(missing_ok=True)
                request = {"v": 1, "op": "start", "state_dir": str(self.workspace), "prompt": prompt}
                turn = Turn(self.workspace, self.provider, request, events.append)
                original_line = turn._line
                original_finish = turn._finish_process

                def timer(seconds, callback):
                    if seconds == 100:
                        deadline = ManualDeadline(callback)
                        deadlines.append(deadline)
                        return deadline
                    return real_timer(seconds, callback)

                def line(final=False):
                    if final and prompt == "done then delayed eof":
                        phase_entered.set()
                    return original_line(final)

                def finish_process():
                    if prompt == "done then delayed exit":
                        phase_entered.set()
                    return original_finish()

                with patch("turn.MAX_SECONDS", 100), patch("turn.CANCEL_CONFIRM_SECONDS", 0.2):
                    with patch("turn.threading.Timer", side_effect=timer):
                        with patch.object(turn, "_line", side_effect=line), patch.object(
                            turn, "_finish_process", side_effect=finish_process
                        ):
                            try:
                                turn.worker.start()
                                self.assertTrue(phase_entered.wait(timeout=3), "fixture did not reach completion cleanup")
                                self.assertTrue(turn.completion_received)
                                self.assertIsNone(turn.cancelled_at, "deadline fired before done was observed")
                                with self.assertRaisesRegex(ValueError, "no longer accepting input"):
                                    turn.control({"op": "steer", "text": "too late"})
                                self.assertEqual(len(deadlines), 1)
                                triggered = time.monotonic()
                                with turn.lock:
                                    turn.deadline_at = triggered
                                deadlines[0].fire()
                                release.touch()
                                turn.worker.join(timeout=2)
                                self.assertFalse(turn.worker.is_alive())
                                self.assertLess(time.monotonic() - triggered, 1.5)
                            finally:
                                release.touch()
                                if turn.worker.is_alive():
                                    turn.kill()
                                    turn.worker.join(timeout=2)
                self.assertEqual(events[-1]["status"], "unknown")
                self.assertIsNotNone(turn.cancelled_at)
                self.assertTrue(turn.forced_kill)

    def test_done_with_timely_eof_and_exit_preserves_success(self):
        request = {"v": 1, "op": "start", "state_dir": str(self.workspace), "prompt": "done with quick cleanup"}
        with patch("turn.MAX_SECONDS", 1):
            turn, events = self.run_turn(request)
        self.assertEqual(events[-1]["status"], "success")
        self.assertIsNone(turn.cancelled_at)

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "WNOWAIT"), "Linux session observation")
    def test_separate_group_with_closed_pipes_keeps_writer_reserved(self):
        request = {
            "v": 1, "op": "start", "state_dir": str(self.workspace),
            "prompt": "separate process group",
        }
        turn, events = self.run_turn(request)
        self.assertEqual(events[-1]["status"], "success")
        self.assertFalse(turn.writer_stopped)

    def test_uncontained_writer_exit_is_not_confirmed_for_generic_provider(self):
        request = {
            "v": 1, "op": "start", "state_dir": str(self.workspace),
            "prompt": "clean eof",
        }
        events = []
        turn = Turn(self.workspace, self.provider, request, events.append)
        turn.owns_group = False
        self.addCleanup(turn.kill)
        turn.worker.start()
        turn.worker.join(timeout=4)
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(events[-1]["status"], "success")
        self.assertFalse(turn.writer_stopped)

    @unittest.skipUnless(os.name == "posix", "POSIX process group fixture")
    def test_only_an_open_stdout_invalidates_identical_success_events(self):
        request = {"v": 1, "op": "start", "state_dir": str(self.workspace), "thread": "fixture-thread"}
        clean, clean_events = self.run_turn({**request, "prompt": "clean eof"})
        leaking, leaking_events = self.run_turn({**request, "prompt": "leak"})
        expected_thread = {"type": "thread", "thread": "fixture-thread"}
        self.assertEqual(clean_events[0], expected_thread)
        self.assertEqual(leaking_events[0], expected_thread)
        self.assertEqual(clean_events[-1]["status"], "success")
        self.assertEqual(leaking_events[-1]["status"], "unknown")
        self.assertEqual(clean.writer_stopped, clean.owns_group and sys.platform == "linux")
        self.assertFalse(leaking.writer_stopped)
        self.assertTrue(leaking.forced_kill)
        self.assertFalse(leaking.reader.is_alive())


_SCOPE_FIXTURE = '''#!/usr/bin/env python3
import fcntl
import os
from pathlib import Path
import sys
import time

workspace = Path(os.environ["DOCKPIPE_WORKDIR"])
assert sys.argv[1:] == ["scope", "resolver", "dockpipe.agents", "assets-dir", "--workdir", str(workspace)]
fd = os.open(workspace, os.O_RDONLY)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    pass
else:
    raise RuntimeError("scope did not inherit the workspace lock")
finally:
    os.close(fd)

active = workspace / "extracting"
active.mkdir()
try:
    (workspace / "entered").touch()
    deadline = time.monotonic() + 5
    while not (workspace / "release").exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("test did not release the mock resolver extraction")
        time.sleep(0.01)
    time.sleep(0.03)
    print(workspace / "assets")
finally:
    active.rmdir()
'''


@unittest.skipUnless(os.name == "posix", "POSIX resolver extraction lock fixture")
class ResolverLaunchTests(unittest.TestCase):
    def test_all_launchers_share_one_lock_without_gnu_flock(self):
        bash = shutil.which("bash")
        if not bash:
            self.skipTest("Bash is unavailable")
        with TemporaryDirectory() as directory:
            workspace = Path(directory) / "workspace with spaces"
            workspace.mkdir()
            programs = Path(directory) / "programs"
            programs.mkdir()
            (programs / "python3").symlink_to(sys.executable)
            cli = programs / "dockpipe"
            cli.write_text(_SCOPE_FIXTURE, encoding="utf-8")
            cli.chmod(0o700)
            assets = workspace / "assets"
            assets.mkdir()
            (assets / "desktop.py").write_text("import sys\nprint(sys.argv[1])\n", encoding="utf-8")
            (assets / "windows.py").write_text("print('snapshot')\n", encoding="utf-8")
            env = os.environ | {"PATH": str(programs), "DOCKPIPE_BIN": str(cli), "DOCKPIPE_WORKDIR": str(workspace)}
            scripts = {
                name: PACKAGE / "workflows" / ("agents." + name) / "launch.sh"
                for name in ("active", "attention", "chat", "recent")
            }
            scripts["snapshot"] = ASSETS / "ui/snapshot/assets/snapshot.sh"
            processes = {}
            try:
                for name, script in scripts.items():
                    processes[name] = subprocess.Popen(
                        [bash, str(script)], cwd=workspace, env=env, text=True,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    )
                    if len(processes) == 1:
                        deadline = time.monotonic() + 3
                        while not (workspace / "entered").exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue((workspace / "entered").exists(), "scope did not enter the extraction fixture")
                self.assertTrue((workspace / "extracting").is_dir())
                (workspace / "release").touch()
                for name, process in processes.items():
                    stdout, stderr = process.communicate(timeout=5)
                    self.assertEqual(process.returncode, 0, stderr)
                    self.assertEqual(stdout.strip(), name, stderr)
            finally:
                (workspace / "release").touch()
                for process in processes.values():
                    if process.poll() is None:
                        process.kill()
                    process.communicate()
