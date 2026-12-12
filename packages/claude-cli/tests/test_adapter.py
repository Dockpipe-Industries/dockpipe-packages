"""Portable protocol and process ownership tests using a fake installed CLI."""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
ADAPTER = PACKAGE_ROOT / "resolvers" / "claude-cli" / "assets" / "adapter.py"
FAKE = Path(__file__).with_name("fake_claude.py")
spec = importlib.util.spec_from_file_location("claude_cli_adapter", ADAPTER)
adapter = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = adapter
spec.loader.exec_module(adapter)


class AdapterTests(unittest.TestCase):
    def run_adapter(self, scenario="success", request=None, cancel=False, close_input=False):
        """Keep host input open until completion, as required by the cancel protocol."""
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "claude"
            executable.write_text(f"#!{sys.executable}\n" + FAKE.read_text().split("\n", 1)[1])
            executable.chmod(0o700)
            capture = Path(directory) / "capture.json"
            environment = {
                **os.environ,
                "CLAUDE_CLI_BIN": str(executable),
                "FAKE_CLAUDE_SCENARIO": scenario,
                "FAKE_CLAUDE_CAPTURE": str(capture),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            if scenario == "missing":
                environment["CLAUDE_CLI_BIN"] = str(Path(directory) / "missing")
            process = subprocess.Popen(
                [sys.executable, str(ADAPTER)], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment,
            )
            try:
                start = request or {"v": 1, "op": "start", "prompt": "Hello"}
                process.stdin.write(json.dumps(start) + "\n")
                process.stdin.flush()
                if cancel:
                    time.sleep(0.3)
                    process.stdin.write(json.dumps({"op": "cancel"}) + "\n")
                    process.stdin.flush()
                if close_input:
                    process.stdin.close()
                process.wait(timeout=8)
                events = [json.loads(line) for line in process.stdout.read().splitlines()]
                self.assertEqual(process.returncode, 0, process.stderr.read())
                terminal = [event for event in events if event["type"] == "done"]
                self.assertEqual(len(terminal), 1)
                self.assertEqual(events[-1], terminal[0])
                captured = json.loads(capture.read_text()) if capture.exists() else None
                return events, captured
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                for stream in (process.stdin, process.stdout, process.stderr):
                    if not stream.closed:
                        stream.close()

    def test_stream_resume_usage_and_safe_arguments(self):
        events, captured = self.run_adapter(request={
            "v": 1, "op": "start", "prompt": "--dangerously-skip-permissions $(touch /tmp/no)",
            "model": "sonnet", "thread": "native-session-123", "read_only": True,
        })
        self.assertEqual(events[-1]["status"], "success")
        self.assertEqual([event["text"] for event in events if event["type"] == "delta"], ["Hello"])
        self.assertIn({"type": "usage", "input": 12, "output": 3}, events)
        self.assertIn({"type": "thread", "thread": "native-session-123"}, events)
        self.assertIn({"type": "tool", "text": "Read"}, events)
        arguments = captured["arguments"]
        self.assertEqual(arguments[arguments.index("--resume") + 1], "native-session-123")
        self.assertEqual(arguments[arguments.index("--tools") + 1], "")
        self.assertEqual(arguments[arguments.index("--permission-mode") + 1], "default")
        self.assertNotIn(captured["prompt"], arguments)
        self.assertNotIn("--dangerously-skip-permissions", arguments)

    def test_refuses_a_different_session_and_preserves_unknown_usage(self):
        events = adapter.ClaudeEvents("expected")
        with self.assertRaises(adapter.AdapterError):
            events.accept({"type": "system", "session_id": "other"})

        with mock.patch.object(adapter, "emit") as emit:
            events.accept({"type": "result", "subtype": "success"})
        emit.assert_not_called()

    def test_expected_failures(self):
        for scenario in (
            "missing", "version", "capabilities", "signed_out", "malformed",
            "oversized", "revoked", "permission",
        ):
            with self.subTest(scenario=scenario):
                events, _ = self.run_adapter(scenario)
                self.assertEqual(events[-1]["status"], "failure")
                self.assertNotIn("secret token", json.dumps(events))

    def test_unknown_exit_is_not_success(self):
        events, _ = self.run_adapter("no_result")
        self.assertEqual(events[-1]["status"], "unknown")

    def test_cancel_and_eof(self):
        for close_input in (False, True):
            events, _ = self.run_adapter("hang", cancel=not close_input, close_input=close_input)
            self.assertEqual(events[-1]["status"], "cancelled")

    def test_rejects_unsupported_actions_and_option_injection(self):
        for changes in ({"op": "approve"}, {"thread": "--continue"}, {"read_only": "true"}):
            request = {"v": 1, "op": "start", "prompt": "hello", **changes}
            events, captured = self.run_adapter(request=request)
            self.assertEqual(events[-1]["status"], "failure")
            self.assertIsNone(captured)

    def test_timeout_reaps_owned_process(self):
        if os.name != "posix":
            self.skipTest("POSIX process-group proof")
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pid"
            environment = {
                **os.environ, "FAKE_CLAUDE_SCENARIO": "hang", "FAKE_CLAUDE_PID": str(pid_file),
            }
            with mock.patch.dict(os.environ, environment), mock.patch.object(adapter, "TURN_SECONDS", 0.1):
                with mock.patch("sys.stdout", new=io.StringIO()):
                    status, _ = adapter.run_turn(str(FAKE), adapter.StartRequest("test"), threading.Event())
            self.assertEqual(status, "failure")
            pid = int(pid_file.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
