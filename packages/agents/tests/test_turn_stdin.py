"""Exercise bounded stdin writes when the provider does not read."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"
sys.path.insert(0, str(ASSETS))

from turn import Turn


_KEEP_STDIN_OPEN = dedent("""
    from pathlib import Path
    import time

    Path("detached-reader-ready").touch()
    deadline = time.monotonic() + 12
    while not Path("release-detached-reader").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    Path("detached-reader-exited").touch()
""")

_ADAPTER_WITH_DETACHED_READER = dedent("""
    import os
    from pathlib import Path
    import subprocess
    import sys
    import time

    subprocess.Popen(
        [sys.executable, "-IB", "-c", sys.argv[1]],
        stdin=sys.stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=(os.name == "posix"),
    )
    deadline = time.monotonic() + 12
    while not Path("release-detached-reader").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
""")

_CHECK_COMPLETE_FRAME = dedent("""
    import hashlib
    import json
    import sys

    frame = sys.stdin.buffer.readline()
    json.loads(frame)
    print(json.dumps({
        "type": "done", "status": "success", "text": hashlib.sha256(frame).hexdigest(),
    }), flush=True)
""")


class TurnStdinTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)

    def make_turn(self, request, events, code, *arguments):
        provider = SimpleNamespace(command=lambda: [sys.executable, "-IB", "-c", code, *arguments])
        turn = Turn(self.workspace, provider, request, events.append)
        return turn

    def test_stop_releases_blocked_writer_while_a_detached_reader_lives(self):
        request = {"v": 1, "op": "start", "prompt": "x" * (1024 * 1024)}
        events = []
        turn = self.make_turn(request, events, _ADAPTER_WITH_DETACHED_READER, _KEEP_STDIN_OPEN)
        release = self.workspace / "release-detached-reader"
        exited = self.workspace / "detached-reader-exited"
        ready = self.workspace / "detached-reader-ready"
        first_bytes = threading.Event()
        sent_frame = threading.Event()
        original_write = turn._write_frame

        def observe_write(write_chunk, payload):
            def observe_chunk(chunk):
                count = write_chunk(chunk)
                if count:
                    first_bytes.set()
                return count

            completed = original_write(observe_chunk, payload)
            if completed:
                sent_frame.set()
            return completed

        def cleanup():
            release.touch()
            turn.kill()
            if turn.worker.ident is not None:
                turn.worker.join(timeout=3)
            if turn.writer.ident is not None:
                turn.writer.join(timeout=2)
            deadline = time.monotonic() + 2
            while ready.exists() and not exited.exists() and time.monotonic() < deadline:
                time.sleep(0.01)

        self.addCleanup(cleanup)
        with patch.object(turn, "_write_frame", side_effect=observe_write), patch("turn.CANCEL_CONFIRM_SECONDS", 0.3):
            turn.worker.start()
            self.assertTrue(first_bytes.wait(timeout=3), "the host did not write into the native pipe")
            deadline = time.monotonic() + 3
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "the detached descendant did not inherit stdin")
            self.assertFalse(sent_frame.is_set(), "the fixture did not apply pipe backpressure")
            self.assertTrue(turn.dispatch_started)
            turn.cancel()
            turn.worker.join(timeout=2)
            self.assertFalse(turn.worker.is_alive(), "blocked stdin delayed Stop settlement")
            turn.writer.join(timeout=1)
            self.assertFalse(turn.writer.is_alive())
            self.assertTrue(turn.process.stdin.closed)
            self.assertFalse(exited.exists(), "the test did not keep the detached reader alive")
        self.assertFalse(sent_frame.is_set())
        self.assertEqual([event["status"] for event in events], ["unknown"])
        self.assertFalse(turn.writer_stopped)

    def test_large_jsonl_frame_arrives_in_order_without_losing_bytes(self):
        request = {"v": 1, "op": "start", "prompt": "é\n" * 90_000}
        expected_frame = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
        digest = hashlib.sha256(expected_frame).hexdigest()
        events = []
        turn = self.make_turn(request, events, _CHECK_COMPLETE_FRAME)
        self.addCleanup(turn.kill)
        turn.worker.start()
        turn.worker.join(timeout=8)
        self.assertFalse(turn.worker.is_alive())
        self.assertFalse(turn.writer.is_alive())
        self.assertTrue(turn.process.stdin.closed)
        self.assertEqual(events, [{"type": "done", "status": "success", "text": digest}])
