"""Verify completion while queued controls cannot make progress on stdin."""

import json
import os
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

            class BlockedControlInput:
                def __init__(self, stream):
                    self.stream = stream

                def write(self, payload):
                    message = json.loads(payload)
                    if message["op"] == "start":
                        return self.stream.write(payload)
                    control_writes.append(message)
                    blocked_write.set()
                    if not release_write.wait(timeout=5):
                        raise OSError("fixture stdin write watchdog expired")
                    # Model an already in-flight write settling after done.
                    # No adapter receipt is fabricated for this command.
                    return len(payload)

                def flush(self):
                    return self.stream.flush()

                def close(self):
                    return self.stream.close()

            real_popen = subprocess.Popen

            def launch(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                process.stdin = BlockedControlInput(process.stdin)
                return process

            turn = Turn(workspace, provider, {"v": 1, "op": "start", "prompt": "fixture"}, collect)
            original_line = turn._line

            def read_line(final=False):
                if final:
                    final_verification.set()
                return original_line(final)

            with patch("turn.subprocess.Popen", side_effect=launch), patch.object(turn, "_line", side_effect=read_line):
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
