"""Verify completion while queued controls cannot make progress on stdin."""

import io
import os
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from providers import Provider
from turn import Turn


class TurnWriterTests(unittest.TestCase):
    def test_receipts_require_one_matching_writer_claim(self):
        provider = Provider("fixture", "Fixture", (), Path(__file__).resolve())
        for operation in ("answer", "decision"):
            with self.subTest(operation=operation):
                events = []
                turn = Turn(Path.cwd(), provider, {"op": "start"}, events.append)
                receipt = {"type": operation + "_received", "id": "pending"}
                line = (json.dumps(receipt) + "\n").encode()
                turn.lines.put(line)
                with self.assertRaisesRegex(ValueError, "Unexpected control receipt"):
                    turn._read()
                self.assertFalse(events)

                self.assertTrue(turn._claim_write({"op": operation, "id": "pending"}))
                turn.lines.put(line)
                turn.lines.put(line)
                with self.assertRaisesRegex(ValueError, "Unexpected control receipt"):
                    turn._read()
                self.assertEqual(events, [receipt])

    def test_completion_wakes_idle_writer_and_closes_stdin(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            adapter = workspace / "adapter.py"
            adapter.write_text('''import json
import sys

json.loads(sys.stdin.readline())
print(json.dumps({"type": "done", "status": "success"}), flush=True)
sys.stdin.read()
''', encoding="utf-8")
            events = []
            provider = Provider("fixture", "Fixture", (), adapter)
            turn = Turn(workspace, provider, {"v": 1, "op": "start", "prompt": "fixture"}, events.append)
            try:
                turn.worker.start()
                turn.worker.join(timeout=3)
                self.assertFalse(turn.worker.is_alive(), "completion did not close idle writer stdin")
                self.assertFalse(turn.writer.is_alive())
            finally:
                if turn.worker.is_alive():
                    turn.kill()
                    turn.worker.join(timeout=3)
            self.assertEqual(events[-1], {"type": "done", "status": "success"})
            self.assertFalse(turn.forced_kill)

    def test_full_control_queue_does_not_block_success_or_send_after_done(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            adapter = workspace / "adapter.py"
            release_done = workspace / "release-done"
            adapter.write_text('''import json
from pathlib import Path
import sys
import time

request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "fixture-thread"}), flush=True)
while not Path("release-done").exists():
    time.sleep(0.005)
print(json.dumps({"type": "done", "status": "success"}), flush=True)
''', encoding="utf-8")
            provider = Provider("fixture", "Fixture", ("resume", "steer"), adapter)
            events = []
            ready = threading.Event()
            blocked_write = threading.Event()
            release_write = threading.Event()
            final_verification = threading.Event()
            control_writes = []

            def collect(event):
                events.append(event)
                if event["type"] == "thread":
                    ready.set()

            turn = Turn(workspace, provider, {"v": 1, "op": "start", "prompt": "fixture"}, collect)
            original_line = turn._line
            original_write = turn._write_frame

            def blocked_control_frame(write_chunk, payload):
                message = json.loads(payload)
                if message["op"] == "start":
                    return original_write(write_chunk, payload)
                control_writes.append(message)
                blocked_write.set()
                if not release_write.wait(timeout=5):
                    raise OSError("fixture stdin write watchdog expired")
                # Model an admitted write blocked until after done. The
                # fixture does not fabricate any provider receipt for it.
                return True

            def read_line(final=False):
                if final:
                    final_verification.set()
                return original_line(final)

            with (
                patch.object(turn, "_write_frame", side_effect=blocked_control_frame),
                patch.object(turn, "_line", side_effect=read_line),
            ):
                try:
                    turn.worker.start()
                    self.assertTrue(ready.wait(timeout=2), "adapter did not receive start")
                    turn.control({"op": "steer", "text": "already in flight"})
                    self.assertTrue(blocked_write.wait(timeout=2), "writer did not enter blocked stdin")
                    for index in range(16):
                        turn.control({"op": "steer", "text": f"queued {index}"})
                    self.assertTrue(turn.commands.full())
                    release_done.touch()
                    self.assertTrue(final_verification.wait(timeout=2), "full controls queue prevented EOF verification")
                    self.assertTrue(turn.completion_received)
                    with self.assertRaisesRegex(ValueError, "no longer accepting input"):
                        turn.control({"op": "steer", "text": "after completion"})
                    release_write.set()
                    turn.worker.join(timeout=3)
                    self.assertFalse(turn.worker.is_alive(), "completion did not settle")
                    self.assertFalse(turn.writer.is_alive(), "writer did not stop after its in-flight write")
                finally:
                    release_done.touch()
                    release_write.set()
                    if turn.worker.is_alive():
                        turn.kill()
                        turn.worker.join(timeout=3)
            self.assertEqual(events[-1], {"type": "done", "status": "success"})
            self.assertEqual(control_writes, [{"op": "steer", "text": "already in flight"}])
            self.assertFalse(turn.forced_kill)
            if sys.platform == "linux" and hasattr(os, "WNOWAIT"):
                self.assertTrue(turn.writer_stopped, "clean contained completion retained the writer reservation")

    def test_stop_preempts_unclaimed_input(self):
        for fill_queue in (False, True):
            with self.subTest(full=fill_queue):
                self._check_stop_preempts_input(fill_queue)

    def _check_stop_preempts_input(self, fill_queue):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            adapter = workspace / "adapter.py"
            adapter.write_text('''import json
from pathlib import Path
import sys

json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "fixture-thread"}), flush=True)
operations = []
for line in sys.stdin:
    operation = json.loads(line)["op"]
    operations.append(operation)
    if operation == "cancel":
        break
Path("operations.json").write_text(json.dumps(operations), encoding="utf-8")
print(json.dumps({"type": "done", "status": "cancelled"}), flush=True)
''', encoding="utf-8")
            ready = threading.Event()
            waiting = threading.Event()
            release = threading.Event()
            provider = Provider("fixture", "Fixture", ("resume", "steer"), adapter)
            events = []

            def record(event):
                events.append(event)
                if event["type"] == "thread":
                    ready.set()

            turn = Turn(workspace, provider, {"op": "start"}, record)
            claim = turn._claim_write

            def pause_before_claim(message):
                if message["op"] == "answer":
                    waiting.set()
                    if not release.wait(timeout=5):
                        raise OSError("dispatch watchdog expired")
                return claim(message)

            with patch.object(turn, "_claim_write", side_effect=pause_before_claim):
                try:
                    turn.worker.start()
                    self.assertTrue(ready.wait(timeout=2))
                    turn.control({"op": "answer", "id": "first", "text": "unsent"})
                    self.assertTrue(waiting.wait(timeout=2))
                    turn.control({"op": "decision", "id": "next", "allow": False})
                    if fill_queue:
                        for index in range(turn.commands.maxsize - 1):
                            turn.control({"op": "steer", "text": f"queued {index}"})
                    self.assertEqual(turn.commands.full(), fill_queue)
                    turn.cancel()
                    release.set()
                    turn.worker.join(timeout=3)
                    self.assertFalse(turn.worker.is_alive())
                    self.assertFalse(turn.forced_kill)
                    received = (workspace / "operations.json").read_text(encoding="utf-8")
                    self.assertEqual(json.loads(received), ["cancel"])
                    self.assertEqual(events[-1], {"type": "done", "status": "cancelled"})
                finally:
                    release.set()
                    if turn.worker.is_alive():
                        turn.kill()
                        turn.worker.join(timeout=3)

    def test_completion_before_dispatch_abandons_unclaimed_control(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            adapter = workspace / "adapter.py"
            adapter.write_text('''import json
from pathlib import Path
import sys
import time

json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "fixture-thread"}), flush=True)
while not Path("release-done").exists():
    time.sleep(0.005)
print(json.dumps({"type": "done", "status": "success"}), flush=True)
Path("after-completion").write_bytes(sys.stdin.buffer.read())
''', encoding="utf-8")
            ready = threading.Event()
            waiting = threading.Event()
            release = threading.Event()
            provider = Provider("fixture", "Fixture", ("resume", "steer"), adapter)
            turn = Turn(workspace, provider, {"op": "start"}, lambda event: ready.set())
            claim = turn._claim_write

            def pause_before_claim(message):
                if message["op"] == "steer":
                    waiting.set()
                    if not release.wait(timeout=5):
                        raise OSError("dispatch watchdog expired")
                return claim(message)

            with patch.object(turn, "_claim_write", side_effect=pause_before_claim):
                try:
                    turn.worker.start()
                    self.assertTrue(ready.wait(timeout=2))
                    turn.control({"op": "steer", "text": "abandon this"})
                    self.assertTrue(waiting.wait(timeout=2))
                    (workspace / "release-done").touch()
                    self.assertTrue(turn.writer_shutdown.wait(timeout=2))
                    self.assertTrue(turn.completion_received)
                    release.set()
                    turn.worker.join(timeout=3)
                    self.assertFalse(turn.worker.is_alive())
                    self.assertEqual((workspace / "after-completion").read_bytes(), b"")
                finally:
                    release.set()
                    if turn.worker.is_alive():
                        turn.kill()
                        turn.worker.join(timeout=3)

    def test_cancel_budget_includes_blocked_reader_cleanup(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            adapter = workspace / "adapter.py"
            adapter.write_text('''import json
import sys
import time

json.loads(sys.stdin.readline())
print(json.dumps({"type": "done", "status": "cancelled"}), flush=True)
time.sleep(10)
''', encoding="utf-8")
            provider = Provider("fixture", "Fixture", (), adapter)
            events = []
            completed = threading.Event()
            blocked = threading.Event()
            release = threading.Event()

            def collect(event):
                events.append(event)
                completed.set()

            turn = Turn(workspace, provider, {"op": "start"}, collect)

            def held_stream():
                # Deliberately ignore the shutdown signal to test the join
                # deadline independently of the real interruptible reader.
                with turn.process.stdout as stream:
                    turn.lines.put(stream.readline())
                    blocked.set()
                    release.wait(timeout=5)

            turn.reader = threading.Thread(target=held_stream, daemon=True)
            with patch("turn.CANCEL_CONFIRM_SECONDS", 0.15):
                try:
                    turn.worker.start()
                    self.assertTrue(blocked.wait(timeout=2))
                    self.assertTrue(turn.writer_shutdown.wait(timeout=2))
                    turn.cancel()
                    self.assertTrue(completed.wait(timeout=0.85), "cleanup reset the Stop budget")
                    self.assertTrue(turn.reader.is_alive())
                    self.assertFalse(turn.writer_stopped)
                    self.assertEqual(events[-1]["status"], "unknown")
                finally:
                    release.set()
                    turn.kill()
                    turn.worker.join(timeout=3)
                    if turn.reader.ident is not None:
                        turn.reader.join(timeout=2)

    def test_expired_stop_reports_unknown_before_waiting_for_reap(self):
        with TemporaryDirectory() as directory:
            workspace = Path(directory)
            provider = Provider("fixture", "Fixture", (), Path(__file__).with_name("worker.py"))
            events = []
            order = []
            timeouts = []

            def collect(event):
                order.append("callback")
                events.append(event)

            class SlowProcess:
                def __init__(self):
                    self.stdin = io.BytesIO()
                    self.stdout = io.BytesIO()

                def wait(self, timeout):
                    timeouts.append(timeout)
                    if len(timeouts) == 1:
                        order.append("timeout")
                        raise subprocess.TimeoutExpired("fixture", timeout)
                    order.append("reaped")
                    return 0

            turn = Turn(workspace, provider, {"op": "start"}, collect)
            process = SlowProcess()
            self.addCleanup(process.stdin.close)
            self.addCleanup(process.stdout.close)

            def stop_during_read():
                with turn.lock:
                    turn.stopping = True
                    turn.cancelled_at = 0
                raise ValueError("Provider ignored cancellation.")

            with (
                patch.object(turn, "_spawn", return_value=process),
                patch.object(turn.reader, "start"),
                patch.object(turn.writer, "start"),
                patch.object(turn, "kill"),
                patch.object(turn, "_read", side_effect=stop_during_read),
                patch("turn.CANCEL_CONFIRM_SECONDS", 0),
            ):
                turn._run()

            self.assertEqual(order, ["timeout", "callback", "reaped"])
            self.assertEqual(timeouts[0], 0)
            self.assertFalse(turn.writer_stopped)
            self.assertEqual(events[-1]["status"], "unknown")
