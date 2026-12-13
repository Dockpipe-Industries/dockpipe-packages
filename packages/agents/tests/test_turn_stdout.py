"""Exercise bounded stdout framing and release without provider EOF."""

import os
from pathlib import Path
from queue import Empty
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"
sys.path.insert(0, str(ASSETS))

from turn import MAX_LINE, Turn, decode


_KEEP_STDOUT_OPEN = dedent("""
    import os
    from pathlib import Path
    import time

    if os.name == "posix":
        os.setpgrp()
    Path("descendant-ready").touch()
    deadline = time.monotonic() + 12
    while not Path("release-descendant").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    Path("descendant-exited").touch()
""")

_ADAPTER_WITH_INHERITING_CHILD = dedent("""
    import json
    from pathlib import Path
    import subprocess
    import sys
    import time

    json.loads(sys.stdin.buffer.readline())
    descendant = subprocess.Popen(
        [sys.executable, "-IB", "-c", sys.argv[1]],
        stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while not Path("descendant-ready").exists():
        if descendant.poll() is not None or time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.01)
    print(json.dumps({"type": "done", "status": "success"}), flush=True)
""")


class TurnStdoutTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)

    def test_descendant_can_keep_its_handle_open_after_reader_releases_stdout(self):
        provider = SimpleNamespace(command=lambda: [
            sys.executable, "-IB", "-c", _ADAPTER_WITH_INHERITING_CHILD, _KEEP_STDOUT_OPEN,
        ])
        events = []
        turn = Turn(self.workspace, provider, {"v": 1, "op": "start", "prompt": "fixture"}, events.append)
        release = self.workspace / "release-descendant"
        exited = self.workspace / "descendant-exited"
        ready = self.workspace / "descendant-ready"

        def cleanup():
            release.touch()
            turn.kill()
            if turn.worker.ident is not None:
                turn.worker.join(timeout=3)
            deadline = time.monotonic() + 2
            while ready.exists() and not exited.exists() and time.monotonic() < deadline:
                time.sleep(0.01)

        self.addCleanup(cleanup)
        turn.worker.start()
        turn.worker.join(timeout=8)

        self.assertFalse(turn.worker.is_alive(), "open descendant stdout prevented settlement")
        self.assertTrue(ready.exists(), "the descendant never inherited stdout")
        self.assertFalse(exited.exists(), "the test did not keep the descendant alive")
        self.assertEqual([event["status"] for event in events], ["unknown"])
        self.assertFalse(turn.writer_stopped)
        self.assertFalse(turn.reader.is_alive())
        self.assertTrue(turn.process.stdout.closed)

    def test_stdout_preserves_split_lines_crlf_and_incomplete_final_frame(self):
        first = b'{"type":"delta","text":"one"}\r\n'
        second = b'{"type":"delta","text":"two"}\n'
        trailing = b'{"type":'
        lines = self.read_chunks([first[:8], first[8:] + second + trailing[:2], trailing[2:], b""])

        self.assertEqual(lines, [first, second, trailing, b""])
        self.assertEqual(decode(lines[0]), {"type": "delta", "text": "one"})
        with self.assertRaisesRegex(ValueError, "Incomplete or oversized"):
            decode(lines[2])

    def test_stdout_preserves_frame_byte_limit_across_chunks(self):
        prefix = b'{"type":"delta","text":"'
        suffix = b'"}\n'
        boundary = prefix + b"x" * (MAX_LINE - len(prefix) - len(suffix)) + suffix
        lines = self.read_chunks([boundary[:-1], boundary[-1:], b""])
        self.assertEqual(lines, [boundary, b""])
        self.assertEqual(decode(lines[0])["type"], "delta")

        overlong = boundary[:-1] + b" \n"
        lines = self.read_chunks([overlong[:-2], overlong[-2:], b"unread after limit\n", b""])
        self.assertEqual(lines, [overlong])
        with self.assertRaisesRegex(ValueError, "Incomplete or oversized"):
            decode(lines[0])

    def read_chunks(self, chunks):
        provider = SimpleNamespace(command=lambda: [])
        turn = Turn(self.workspace, provider, {"op": "start"}, lambda _event: None)
        sample = self.workspace / "fixture-pipe"
        sample.touch()
        with sample.open("rb") as stream:
            turn.process = SimpleNamespace(stdout=stream)
            with patch("turn._stdout_chunks", side_effect=lambda *_args: (part for part in chunks)):
                turn._pump()
            self.assertTrue(stream.closed)

        lines = []
        while True:
            try:
                lines.append(turn.lines.get_nowait())
            except Empty:
                return lines
