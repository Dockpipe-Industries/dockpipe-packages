"""Portable protocol and process ownership tests using a fake installed CLI."""

from contextlib import contextmanager
from decimal import Decimal
import errno
import importlib.util
import io
import json
import os
import queue
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
ADAPTER = PACKAGE_ROOT / "resolvers" / "claude-cli" / "assets" / "adapter.py"
FAKE = Path(__file__).with_name("fake_claude.py")
spec = importlib.util.spec_from_file_location("claude_cli_adapter", ADAPTER)
adapter = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = adapter
spec.loader.exec_module(adapter)


@contextmanager
def blocked_output_pipe():
    """Keep the read end open without draining a single provider frame."""
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb"), os.fdopen(writer, "wb", buffering=0) as output:
        os.set_blocking(writer, False)
        # A pipe may have space for a short terminal event even when a
        # block-sized write would block. Fill that final gap as well.
        for chunk in (b"x" * 4096, b"x"):
            while True:
                try:
                    os.write(writer, chunk)
                except BlockingIOError:
                    break
        os.set_blocking(writer, True)
        yield output


class AdapterTests(unittest.TestCase):
    def run_adapter(self, scenario="success", request=None, cancel=False, close_input=False, extra_environment=None):
        """Keep host input open until completion, as required by the cancel protocol."""
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.json"
            environment = {
                **os.environ,
                "FAKE_CLAUDE_SCENARIO": scenario,
                "FAKE_CLAUDE_CAPTURE": str(capture),
                "PYTHONDONTWRITEBYTECODE": "1",
                **(extra_environment or {}),
            }
            command = [sys.executable, str(Path(__file__).with_name("launch_fixture.py"))]
            if scenario == "missing":
                command = [sys.executable, str(ADAPTER)]
                environment["CLAUDE_CLI_BIN"] = str(Path(directory) / "missing")
            process = subprocess.Popen(
                command, stdin=subprocess.PIPE,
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

    def test_explicit_effort_is_checked_and_forwarded_once_on_resume(self):
        descriptor = json.loads(ADAPTER.with_name("agents-provider.json").read_text())
        self.assertIn("reasoning", descriptor["capabilities"])
        self.assertEqual(tuple(descriptor["reasoning_efforts"]), adapter.REASONING_EFFORTS)
        for level in descriptor["reasoning_efforts"]:
            with self.subTest(level=level):
                events, captured = self.run_adapter(request={
                    "v": 1, "op": "start", "prompt": "Review", "model": "opus",
                    "reasoning": level, "thread": "native-session-123", "read_only": True,
                })
                self.assertEqual(events[-1]["status"], "success")
                args = captured["arguments"]
                self.assertEqual(args.count("--effort"), 1)
                self.assertEqual(args[args.index("--effort") + 1], level)
                self.assertEqual(args[args.index("--resume") + 1], "native-session-123")
                self.assertIn("--safe-mode", args)

    def test_effort_requires_exact_cli_support_only_when_selected(self):
        request = {"v": 1, "op": "start", "prompt": "Hello"}
        events, captured = self.run_adapter("no_effort", request=request)
        self.assertEqual(events[-1]["status"], "success")
        self.assertNotIn("--effort", captured["arguments"])
        for scenario in ("no_effort", "limited_effort"):
            events, captured = self.run_adapter(scenario, request={**request, "reasoning": "max"})
            self.assertIsNone(captured)
            self.assertEqual(events[-1]["status"], "failure")
            self.assertIn("Provider default", events[-1]["text"])
        for invalid in ("none", "ultra", "HIGH", "--model", "", None, 1, ["low"]):
            with self.assertRaisesRegex(adapter.AdapterError, "Invalid Claude reasoning"):
                adapter.StartRequest.parse(json.dumps({**request, "reasoning": invalid}))

    def test_writable_turns_exclude_native_delegation_on_start_and_resume(self):
        for thread in ("", "native-session-123"):
            with self.subTest(thread=thread):
                request = {"v": 1, "op": "start", "prompt": "Hello"}
                if thread:
                    request["thread"] = thread
                events, captured = self.run_adapter(request=request)
                self.assertEqual(events[-1]["status"], "success")
                arguments = captured["arguments"]
                self.assertEqual(arguments.count("--disallowedTools"), 1)
                denied = arguments[arguments.index("--disallowedTools") + 1].split(",")
                self.assertCountEqual(denied, ["Agent", "Task", "TeamCreate", "TeamDelete", "SendMessage", "Workflow"])
                self.assertNotIn("--tools", arguments)

    def test_missing_native_delegation_filter_blocks_dispatch(self):
        events, captured = self.run_adapter("no_tool_filter")
        self.assertIsNone(captured)
        self.assertEqual(events[-1]["status"], "failure")
        self.assertIn("native delegation", events[-1]["text"])

    def test_similar_option_names_cannot_satisfy_required_cli_flags(self):
        request = {"v": 1, "op": "start", "prompt": "Do not send", "read_only": True}
        for option in (
            "--print", "--input-format", "--output-format", "--include-partial-messages",
            "--verbose", "--resume", "--model", "--permission-mode", "--tools",
            "--safe-mode", "--strict-mcp-config",
        ):
            with self.subTest(option=option):
                events, captured = self.run_adapter(
                    "similar_option", request, extra_environment={"FAKE_CLAUDE_REPLACED_OPTION": option},
                )
                self.assertIsNone(captured)
                self.assertEqual(events[-1]["status"], "failure")
                self.assertIn("capabilities", events[-1]["text"])

    def test_unavailable_sign_in_check_preserves_privacy_and_blocks_dispatch(self):
        for scenario in ("auth_unavailable", "auth_malformed", "auth_invalid_flag", "signed_out"):
            with self.subTest(scenario=scenario):
                events, captured = self.run_adapter(scenario)
                self.assertIsNone(captured)
                self.assertEqual(events[-1]["status"], "failure")
                message = events[-1]["text"]
                self.assertIn("did not send the prompt", message)
                self.assertNotIn("private diagnostic", json.dumps(events))
                if scenario == "signed_out":
                    self.assertIn("signed out", message)
                else:
                    self.assertIn("claude auth status", message)
                    self.assertNotIn("signed out", message)

    def test_stream_resume_usage_and_safe_arguments(self):
        events, captured = self.run_adapter(request={
            "v": 1, "op": "start", "prompt": "--dangerously-skip-permissions $(touch /tmp/no)",
            "model": "sonnet", "thread": "native-session-123", "read_only": True,
        })
        self.assertEqual(events[-1]["status"], "success")
        self.assertEqual([event["text"] for event in events if event["type"] == "delta"], ["Hello"])
        self.assertIn({"type": "usage", "input": 12, "output": 3, "run_tokens": 15}, events)
        self.assertIn({"type": "thread", "thread": "native-session-123"}, events)
        self.assertIn({"type": "tool", "text": "Read"}, events)
        arguments = captured["arguments"]
        self.assertEqual(arguments[arguments.index("--resume") + 1], "native-session-123")
        self.assertEqual(arguments[arguments.index("--tools") + 1], "")
        denied = arguments[arguments.index("--disallowedTools") + 1].split(",")
        self.assertIn("mcp__*", denied)
        self.assertIn("Agent", denied)
        self.assertIn("--strict-mcp-config", arguments)
        self.assertIn("--safe-mode", arguments)
        self.assertEqual(arguments[arguments.index("--permission-mode") + 1], "default")
        self.assertNotIn(captured["prompt"], arguments)
        self.assertNotIn("--dangerously-skip-permissions", arguments)

    def test_nested_text_cannot_replace_or_duplicate_the_resumed_reply(self):
        events, captured = self.run_adapter("nested_text", request={
            "v": 1, "op": "start", "prompt": "Continue", "thread": "native-session-123",
        })
        self.assertEqual(events[-1]["status"], "success")
        arguments = captured["arguments"]
        self.assertEqual(arguments[arguments.index("--resume") + 1], "native-session-123")
        self.assertEqual([event["text"] for event in events if event["type"] == "delta"], ["Hello", "Follow-up"])
        self.assertNotIn("private", json.dumps(events))

    def test_nested_assistant_text_is_not_a_worker_answer(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit)
        events.accept({
            "type": "assistant", "parent_tool_use_id": "nested",
            "message": {"content": [
                {"type": "text", "text": "private child reply"},
                {"type": "tool_use", "id": "call", "name": "Read"},
            ]},
        })
        events.accept({
            "type": "user", "parent_tool_use_id": "nested",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "call", "is_error": False}]},
        })
        self.assertEqual(emit.call_args_list, [
            mock.call("tool", text="Read · Requested"),
            mock.call("tool", text="Read · Completed"),
        ])

    def test_tool_outcomes_are_correlated_without_exposing_content(self):
        events, _ = self.run_adapter("tools")
        self.assertEqual(events[-1]["status"], "success")
        self.assertNotIn("private", json.dumps(events))
        labels = [event["text"] for event in events if event["type"] == "tool"]
        self.assertEqual(labels, [
            "Read", "Read · Requested", "Glob · Requested", "Grep · Requested",
            "Grep · Failed", "Read · Result received", "Glob · Completed",
        ])

    def test_tool_result_requires_one_matching_request_within_parent(self):
        labels = []
        stream = adapter.ClaudeEvents(lambda kind, text: labels.append(text))

        def request(parent, name):
            block = {"type": "tool_use", "id": "a", "name": name}
            stream.accept({
                "type": "assistant", "parent_tool_use_id": parent,
                "message": {"content": [block]},
            })

        def result(parent):
            block = {"type": "tool_result", "tool_use_id": "a", "is_error": 0}
            stream.accept({
                "type": "user", "parent_tool_use_id": parent,
                "message": {"content": [block]},
            })

        result(None)
        request(None, "Read")
        result("child")
        request("child", "Glob")
        request("child", "Grep")
        result("child")
        result(None)
        result(None)
        request(None, "Read")
        result(None)
        self.assertEqual(labels, [
            "Read · Requested", "Glob · Requested", "Grep", "Read · Result received", "Read",
        ])

    def test_tool_tracking_is_bounded_and_names_are_plain_identifiers(self):
        labels = []
        stream = adapter.ClaudeEvents(lambda kind, text: labels.append(text))
        with mock.patch.object(adapter, "MAX_TOOL_CALLS", 1):
            stream.accept({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "a", "name": "Read"},
                {"type": "tool_use", "id": "b", "name": "Glob"},
                {"type": "tool_use", "id": [], "name": {"private": 1}},
                {"type": "tool_use", "id": "c", "name": "Read · Completed"},
            ]}})
            stream.accept({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "b", "is_error": True},
                {"type": "tool_result", "tool_use_id": "a", "is_error": False},
            ]}})
        self.assertEqual(labels, ["Read · Requested", "Glob", "tool", "tool", "Read · Completed"])

    def test_result_carries_rounded_usd_micros_with_token_counts(self):
        events, _ = self.run_adapter("cost")
        self.assertEqual(events[-1]["status"], "success")
        usage = [event for event in events if event["type"] == "usage"]
        self.assertEqual(usage, [{"type": "usage", "input": 12, "output": 3, "run_tokens": 15, "cost_usd_micros": 12346}])

    def test_unrepresentable_cost_preserves_valid_result_and_usage(self):
        for scenario in ("extreme_exponent", "extreme_integer"):
            with self.subTest(scenario=scenario):
                events, _ = self.run_adapter(scenario)
                self.assertEqual(events[-1]["status"], "success")
                usage = [event for event in events if event["type"] == "usage"]
                self.assertEqual(usage, [{"type": "usage", "input": 12, "output": 3, "run_tokens": 15}])

    def test_large_text_fits_agents_frames_after_utf8_and_json_escaping(self):
        for text in ("a" * 270000, "🌱" * 70000, "\x01" * 50000, '\t"\\' * 50000):
            for streamed in (False, True):
                with self.subTest(streamed=streamed, first=text[0]):
                    fragments = []

                    def emit(kind, **fields):
                        self.assertEqual(kind, "delta")
                        line = json.dumps({"type": kind, **fields}, ensure_ascii=False) + "\n"
                        self.assertLessEqual(len(line.encode("utf-8")), 256 * 1024)
                        self.assertTrue(fields["text"])
                        fragments.append(fields["text"])

                    events = adapter.ClaudeEvents(emit)
                    if streamed:
                        events.accept({"type": "stream_event", "event": {
                            "type": "content_block_delta", "delta": {"type": "text_delta", "text": text},
                        }})
                    events.accept({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
                    self.assertEqual("".join(fragments), text)

    def test_empty_stream_text_keeps_complete_message_fallback(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit)
        events.accept({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": ""}},
        })
        events.accept({"type": "assistant", "message": {"content": [
            {"type": "text", "text": ""},
            {"type": "text", "text": "Complete message"},
            {"type": "text", "text": ""},
            {"type": "text", "text": " continued"},
        ]}})
        self.assertEqual(emit.call_args_list, [
            mock.call("delta", text="Complete message"),
            mock.call("delta", text=" continued"),
        ])

    def test_empty_text_keeps_whitespace_tools_and_terminal_usage(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit)
        for text in ("", " ", "", "\n", ""):
            events.accept({
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
            })
        events.accept({"type": "assistant", "message": {"content": [
            {"type": "text", "text": " \n"},
            {"type": "tool_use", "id": "write-1", "name": "Write"},
        ]}})
        events.accept({"type": "assistant", "message": {"content": [{"type": "text", "text": ""}]}})
        events.accept({"type": "result", "is_error": True, "usage": {"input_tokens": 3, "output_tokens": 0}})
        self.assertEqual(emit.call_args_list, [
            mock.call("delta", text=" "),
            mock.call("delta", text="\n"),
            mock.call("tool", text="Write · Requested"),
            mock.call("usage", input=3, output=0, run_tokens=3),
        ])
        self.assertTrue(events.result["is_error"])

    def test_usage_counts_cache_reads_and_writes_once(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit)
        events.accept({
            "type": "result",
            "usage": {
                "input_tokens": 2,
                "output_tokens": 4,
                "cache_read_input_tokens": 16016,
                "cache_creation_input_tokens": 9952,
                "cache_creation": {"ephemeral_5m_input_tokens": 9952},
            },
        })
        emit.assert_called_once_with("usage", input=25970, output=4, cached_input=16016, run_tokens=25974)

    def test_cache_counts_preserve_zero_and_storage_limits(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit)
        usage = {
            "input_tokens": 1,
            "output_tokens": 1,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 2**63 - 2,
        }
        events.accept({"type": "result", "usage": usage})
        emit.assert_called_once_with("usage", input=2**63 - 1, output=1, cached_input=0)

        emit.reset_mock()
        events = adapter.ClaudeEvents(emit)
        usage["cache_creation_input_tokens"] += 1
        with self.assertRaises(adapter.AdapterError):
            events.accept({"type": "result", "usage": usage})
        emit.assert_not_called()

    def test_rejects_invalid_cache_counts(self):
        for field in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            for invalid in (False, -1, None, "1", 1.5, 2**63):
                with self.subTest(field=field, invalid=invalid):
                    emit = mock.Mock()
                    events = adapter.ClaudeEvents(emit)
                    usage = {"input_tokens": 1, "output_tokens": 2, field: invalid}
                    with self.assertRaises(adapter.AdapterError):
                        events.accept({"type": "result", "usage": usage})
                    emit.assert_not_called()

    def test_cost_handles_zero_precision_and_signed_storage_limit(self):
        for amount, expected in (
            (0, 0),
            (1, 1_000_000),
            (Decimal("1.23456749"), 1_234_567),
            (Decimal("0.0000005"), 1),
            (Decimal("9223372036854.775807"), 2**63 - 1),
            (Decimal("9223372036854.7758075"), None),
        ):
            with self.subTest(amount=amount):
                self.assertEqual(adapter.reported_cost_micros(amount), expected)

    def test_unusable_optional_cost_preserves_usage_without_guessing(self):
        for amount in (None, False, "1", [], {}, -1, Decimal("NaN"), Decimal("Infinity"), Decimal("1e999999")):
            with self.subTest(amount=amount):
                emit = mock.Mock()
                events = adapter.ClaudeEvents(emit)
                events.accept({
                    "type": "result",
                    "usage": {"input_tokens": 3, "output_tokens": 1},
                    "total_cost_usd": amount,
                })
                emit.assert_called_once_with("usage", input=3, output=1, run_tokens=4)

    def test_refuses_a_different_session_and_preserves_unknown_usage(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit, "expected")
        with self.assertRaises(adapter.AdapterError):
            events.accept({"type": "system", "session_id": "other"})

        events.accept({"type": "result", "subtype": "success"})
        emit.assert_not_called()

    def test_error_suppresses_later_deltas_without_skipping_session_checks(self):
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit, "initial")
        events.accept({"type": "assistant", "error": "authentication_failed"})
        events.accept({"type": "stream_event", "event": {
            "type": "content_block_delta", "delta": {"type": "text_delta", "text": "private"},
        }})
        events.accept({"type": "assistant", "message": {"content": [{"type": "text", "text": "private"}]}})
        emit.assert_not_called()
        with self.assertRaises(adapter.AdapterError):
            events.accept({"type": "result", "session_id": "other"})

    def test_structured_assistant_errors_never_become_replies_or_tool_activity(self):
        for scenario in ("auth_error", "api_error", "conflicting_error"):
            with self.subTest(scenario=scenario):
                events, _ = self.run_adapter(scenario)
                self.assertEqual([item["type"] for item in events], ["thread", "usage", "done"])
                self.assertEqual(events[-1]["status"], "failure")
                self.assertEqual(events[1]["run_tokens"], 5)
                self.assertNotIn("private provider diagnostic", json.dumps(events))
                if scenario == "auth_error":
                    self.assertIn("claude auth status", events[-1]["text"])
                    self.assertIn("may have received the prompt", events[-1]["text"])

    def test_missing_cli_during_resume_explains_that_the_prompt_was_withheld(self):
        request = adapter.StartRequest("Private draft", thread="private-thread", read_only=True)
        cancelled = threading.Event()
        emit = mock.Mock()
        for stage in ("probe", "turn"):
            with self.subTest(stage=stage):
                failure = FileNotFoundError("private executable path")
                with mock.patch.object(adapter.subprocess, "Popen", side_effect=failure) as launch:
                    with self.assertRaises(adapter.AdapterError) as raised:
                        if stage == "probe":
                            adapter.validate_cli(["claude"], cancelled, request.read_only)
                        else:
                            adapter.run_turn(["claude"], request, cancelled, emit)
                launch.assert_called_once()
                emit.assert_not_called()
                message = str(raised.exception)
                self.assertIn("did not send the prompt", message)
                self.assertNotIn("private", message.lower())

    def test_resume_withholds_prompt_until_cli_version_is_unambiguous(self):
        initial, _ = self.run_adapter()
        self.assertEqual(initial[-1]["status"], "success")
        thread = next(event["thread"] for event in initial if event["type"] == "thread")
        request = {
            "v": 1, "op": "start", "thread": thread,
            "prompt": "Continue the private draft", "read_only": True,
        }
        for scenario in ("missing", "version"):
            with self.subTest(scenario=scenario):
                events, captured = self.run_adapter(scenario, request)
                self.assertIsNone(captured)
                self.assertEqual([event["type"] for event in events], ["done"])
                self.assertEqual(events[0]["status"], "failure")
                self.assertIn("did not send the prompt", events[0]["text"])

        for version in ("2.1.99invalid", "2.1.99.4", "2.1.99 (Claude Code)\n3.0.0", "2.１.99"):
            with self.subTest(version=version):
                events, captured = self.run_adapter(
                    "version_output", request, extra_environment={"FAKE_CLAUDE_VERSION": version},
                )
                self.assertIsNone(captured)
                self.assertEqual([event["type"] for event in events], ["done"])
                self.assertEqual(events[0]["status"], "failure")
                self.assertIn("Unsupported Claude CLI version", events[0]["text"])
                self.assertNotIn(thread, events[0]["text"])
                self.assertNotIn(request["prompt"], events[0]["text"])

        for version in ("2.1.99", "2.1.99 (Claude Code)", "2.1.99-rc.1+build.7 (Claude Code)"):
            with self.subTest(version=version):
                events, captured = self.run_adapter(
                    "version_output", request, extra_environment={"FAKE_CLAUDE_VERSION": version},
                )
                self.assertEqual(events[-1]["status"], "success")
                arguments = captured["arguments"]
                self.assertEqual(arguments[arguments.index("--resume") + 1], thread)
                self.assertEqual(captured["prompt"], request["prompt"])

    def test_expected_failures(self):
        for scenario in (
            "missing", "version", "capabilities", "signed_out", "malformed",
            "oversized", "revoked", "permission",
        ):
            with self.subTest(scenario=scenario):
                events, _ = self.run_adapter(scenario)
                self.assertEqual(events[-1]["status"], "failure")
                self.assertNotIn("secret token", json.dumps(events))

    def test_malformed_identity_and_terminal_evidence_cannot_become_success(self):
        for scenario in (
            "invalid_session", "invalid_terminal_session", "invalid_error_flag",
            "invalid_denials", "trailing_assistant",
        ):
            with self.subTest(scenario=scenario):
                events, _ = self.run_adapter(scenario)
                self.assertEqual(events[-1]["status"], "failure")
                self.assertNotIn("private", json.dumps(events))
                if scenario == "invalid_session":
                    self.assertEqual([event["type"] for event in events], ["done"])

    def test_only_resumable_session_ids_reach_the_consumer(self):
        for session in (None, True, 1, [], {}, "", "--resume", "a\nb", "a" * 257):
            with self.subTest(session=session):
                emit = mock.Mock()
                events = adapter.ClaudeEvents(emit)
                with self.assertRaises(adapter.AdapterError):
                    events.accept({"type": "system", "session_id": session})
                emit.assert_not_called()

        session = "a" * 256
        emit = mock.Mock()
        events = adapter.ClaudeEvents(emit)
        events.accept({"type": "system", "session_id": session})
        events.accept({"type": "result", "session_id": session, "permission_denials": []})
        events.accept({"type": "system", "session_id": session})
        emit.assert_called_once_with("thread", thread=session)
        request = {"v": 1, "op": "start", "prompt": "continue", "thread": session}
        self.assertEqual(adapter.StartRequest.parse(json.dumps(request)).thread, session)

    def test_terminal_result_cannot_acquire_identity_or_content_from_later_events(self):
        for record in (
            {"type": "system", "session_id": "late"},
            {"type": "stream_event"},
            {"type": "user"},
            {"type": "assistant"},
        ):
            with self.subTest(record=record):
                emit = mock.Mock()
                events = adapter.ClaudeEvents(emit)
                events.accept({"type": "result", "subtype": "success"})
                with self.assertRaises(adapter.AdapterError):
                    events.accept(record)
                emit.assert_not_called()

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
            with mock.patch.dict(os.environ, environment), mock.patch.object(adapter, "TURN_SECONDS", 1):
                status, _ = adapter.run_turn(
                    [sys.executable, str(FAKE)], adapter.StartRequest("test"), threading.Event(), mock.Mock()
                )
            self.assertEqual(status, "failure")
            self.assert_exited(int(pid_file.read_text()))
            self.assert_exited(int(pid_file.with_suffix(".child").read_text()))

    def test_dependency_probes_do_not_consume_the_shared_turn_budget(self):
        events, _ = self.run_adapter(
            "slow_probes", extra_environment={"FAKE_CLAUDE_TURN_SECONDS": "0.5"},
        )
        self.assertEqual(events[-1]["status"], "success")

    def test_host_delivery_uses_the_same_started_deadline(self):
        deadline = adapter.TurnDeadline()
        with mock.patch.object(adapter.os, "write", side_effect=lambda _fd, frame: len(frame)):
            with mock.patch.object(adapter.sys, "stdout") as output:
                output.fileno.return_value = 1
                writer = adapter.HostWriter(threading.Event(), deadline)
                self.assertIs(writer.deadline, deadline)
                deadline.expires = time.monotonic() - 1
                with self.assertRaisesRegex(adapter.AdapterError, "turn timed out"):
                    writer.emit("delta", text="late")
                writer.finish("failure", "Turn timed out")

    def test_thread_start_failures_reap_and_close_successfully_spawned_children(self):
        original_popen = subprocess.Popen
        original_start = threading.Thread.start
        for operation, failed_start in (("probe", 1), ("turn", 1), ("turn", 2), ("turn", 3)):
            with self.subTest(operation=operation, failed_start=failed_start):
                processes = []
                starts = 0

                def record_process(*args, **kwargs):
                    process = original_popen(*args, **kwargs)
                    processes.append(process)
                    return process

                def start_or_fail(worker):
                    nonlocal starts
                    starts += 1
                    if starts == failed_start:
                        raise RuntimeError("injected thread startup failure")
                    original_start(worker)

                command = [sys.executable, "-c", "import time; time.sleep(30)"]
                with mock.patch.object(adapter.subprocess, "Popen", side_effect=record_process):
                    with mock.patch.object(threading.Thread, "start", autospec=True, side_effect=start_or_fail):
                        with self.assertRaisesRegex(RuntimeError, "injected thread startup"):
                            if operation == "probe":
                                adapter.probe(command, [], threading.Event())
                            else:
                                adapter.run_turn(command, adapter.StartRequest("test"), threading.Event(), mock.Mock())
                self.assertEqual(len(processes), 1)
                self.assertIsNotNone(processes[0].poll())
                self.assertTrue(processes[0].stdout.closed)
                if processes[0].stdin is not None:
                    self.assertTrue(processes[0].stdin.closed)

    def test_buffered_records_after_child_exit_are_drained_before_success(self):
        original_reader = adapter.read_events

        def delayed_reader(stream, events, cancelled):
            class DelayedStream:
                def __init__(self):
                    self.after_result = False

                def readline(self, maximum):
                    if self.after_result:
                        time.sleep(0.3)
                    line = stream.readline(maximum)
                    try:
                        self.after_result = json.loads(line).get("type") == "result"
                    except (ValueError, AttributeError):
                        self.after_result = False
                    return line

            original_reader(DelayedStream(), events, cancelled)

        for scenario in ("trailing_malformed", "trailing_duplicate", "trailing_conflict"):
            with self.subTest(scenario=scenario):
                with mock.patch.dict(os.environ, {"FAKE_CLAUDE_SCENARIO": scenario}):
                    with mock.patch.object(adapter, "read_events", side_effect=delayed_reader):
                        with self.assertRaises((adapter.AdapterError, ValueError)):
                            adapter.run_turn(
                                [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                                threading.Event(), mock.Mock(),
                            )

    @unittest.skipUnless(os.name == "posix", "POSIX inherited pipe cleanup")
    def test_descendant_held_stdout_is_unknown_and_cleaned_up(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pid"
            environment = {"FAKE_CLAUDE_SCENARIO": "held_stdout", "FAKE_CLAUDE_PID": str(pid_file)}
            with mock.patch.dict(os.environ, environment):
                with mock.patch.object(adapter, "STREAM_EOF_SECONDS", 0.2):
                    status, text = adapter.run_turn(
                        [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                        threading.Event(), mock.Mock(),
                    )
            self.assertEqual(status, "unknown")
            self.assertIn("completion could not be confirmed", text)
            self.assert_exited(int(pid_file.read_text()))
            self.assert_exited(int(pid_file.with_suffix(".child").read_text()))

    def test_invalid_prompt_unicode_fails_before_any_cli_launch(self):
        with mock.patch.object(adapter.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(adapter.AdapterError, "valid UTF-8"):
                adapter.StartRequest("invalid surrogate: \ud800")
        launch.assert_not_called()
        events, captured = self.run_adapter(request={"v": 1, "op": "start", "prompt": "\ud800"})
        self.assertEqual(events[-1]["status"], "failure")
        self.assertIsNone(captured)

    def test_reader_exception_cannot_confirm_success(self):
        original_reader = adapter.read_events

        def faulting_reader(stream, events, cancelled):
            class FaultingStream:
                def __init__(self):
                    self.after_result = False

                def readline(self, maximum):
                    if self.after_result:
                        raise OSError("injected read fault")
                    line = stream.readline(maximum)
                    self.after_result = json.loads(line).get("type") == "result"
                    return line

            original_reader(FaultingStream(), events, cancelled)

        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_SCENARIO": "success"}):
            with mock.patch.object(adapter, "read_events", side_effect=faulting_reader):
                status, text = adapter.run_turn(
                    [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                    threading.Event(), mock.Mock(),
                )
        self.assertEqual(status, "unknown")
        self.assertIn("stream read failed", text)

    def test_cancel_after_stdout_eof_is_honored_while_waiting_for_exit(self):
        cancelled = threading.Event()
        original_wait = adapter.wait_for_exit
        entered = threading.Event()

        def cancel_on_exit_wait(process, control, expires):
            entered.set()
            control.set()
            return original_wait(process, control, expires)

        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_SCENARIO": "closed_stdout_wait"}):
            with mock.patch.object(adapter, "wait_for_exit", side_effect=cancel_on_exit_wait):
                status, _ = adapter.run_turn(
                    [sys.executable, str(FAKE)], adapter.StartRequest("test"), cancelled, mock.Mock(),
                )
        self.assertTrue(entered.is_set())
        self.assertEqual(status, "cancelled")

    @unittest.skipUnless(os.name == "posix", "POSIX inherited stdout lifetime")
    def test_exit_eof_deadline_expires_even_with_continuous_descendant_records(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pid"
            environment = {"FAKE_CLAUDE_SCENARIO": "flood_after_exit", "FAKE_CLAUDE_PID": str(pid_file)}
            started = time.monotonic()
            with mock.patch.dict(os.environ, environment):
                with mock.patch.object(adapter, "STREAM_EOF_SECONDS", 0.15):
                    status, _ = adapter.run_turn(
                        [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                        threading.Event(), mock.Mock(),
                    )
            self.assertEqual(status, "unknown")
            self.assertLess(time.monotonic() - started, 2)
            self.assert_exited(int(pid_file.read_text()))
            self.assert_exited(int(pid_file.with_suffix(".child").read_text()))

    @unittest.skipUnless(os.name == "posix", "POSIX group signal ordering")
    def test_group_signals_precede_reaping_with_and_without_wnowait(self):
        original_signal = os.killpg
        original_wait = subprocess.Popen.wait
        original_waitid = getattr(os, "waitid", None)
        for nonreaping in (True, False):
            if nonreaping and not adapter.supports_nonreaping_wait():
                continue
            with self.subTest(nonreaping=nonreaping):
                operations = []

                def signal_group(pid, signal_number):
                    operations.append(("signal", signal_number))
                    return original_signal(pid, signal_number)

                def reap(process, *args, **kwargs):
                    result = original_wait(process, *args, **kwargs)
                    operations.append(("reap", process.pid))
                    return result

                def observe(*args):
                    self.assertTrue(args[2] & os.WNOWAIT)
                    operations.append(("observe", args[1]))
                    return original_waitid(*args)

                process = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True,
                )
                try:
                    with mock.patch.object(adapter, "supports_nonreaping_wait", return_value=nonreaping):
                        with mock.patch.object(adapter.os, "killpg", side_effect=signal_group):
                            with mock.patch.object(subprocess.Popen, "wait", autospec=True, side_effect=reap):
                                if nonreaping:
                                    with mock.patch.object(adapter.os, "waitid", side_effect=observe):
                                        adapter.prepare_exit_observer(process)
                                        adapter.stop_process(process)
                                else:
                                    adapter.stop_process(process)
                    kinds = [operation[0] for operation in operations]
                    self.assertIn("signal", kinds)
                    self.assertEqual(kinds[-1], "reap")
                    self.assertEqual(kinds.count("reap"), 1)
                    self.assertTrue(all(kind != "reap" for kind in kinds[:-1]))
                    self.assert_exited(process.pid)
                    # Repeated cleanup cannot signal a recycled numeric group ID.
                    with mock.patch.object(adapter.os, "killpg") as signals:
                        adapter.stop_process(process)
                    signals.assert_not_called()
                finally:
                    if process.returncode is None:
                        process.kill()
                        process.wait()

    @unittest.skipUnless(os.name == "posix", "POSIX process-group fallback")
    def test_unobserved_metadata_exit_preserves_group_for_cleanup(self):
        process = SimpleNamespace(exit_observer=None, wait=mock.Mock())
        with self.assertRaisesRegex(adapter.AdapterError, "process-group ownership"):
            adapter.wait_for_exit(process, threading.Event(), time.monotonic() + 1)
        process.wait.assert_not_called()

    def test_oversized_probe_does_not_reap_before_cleanup(self):
        with mock.patch.object(adapter, "MAX_LINE_BYTES", 4):
            with mock.patch.object(adapter, "wait_for_exit") as wait:
                with self.assertRaisesRegex(adapter.AdapterError, "size limit"):
                    adapter.probe([sys.executable, "-c", "print('oversized')"], [], threading.Event())
                wait.assert_not_called()

    def test_reader_observed_eof_preserves_buffered_validation_after_eof_budget(self):
        observed = []

        def slow_emit(kind, **fields):
            observed.append(kind)
            time.sleep(0.08)

        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_SCENARIO": "success"}):
            with mock.patch.object(adapter, "STREAM_EOF_SECONDS", 0.05):
                status, _ = adapter.run_turn(
                    [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                    threading.Event(), slow_emit,
                )
        self.assertEqual(status, "success")
        self.assertIn("usage", observed)

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "waitid"), "POSIX kqueue emulation")
    def test_kqueue_registration_precedes_reader_and_observes_natural_exit(self):
        original_reader = adapter.read_events
        original_waitid = os.waitid
        operations = []
        timeouts = []

        class FakeKqueue:
            def __init__(self):
                self.pid = None

            def control(self, changes, maximum, timeout):
                if changes:
                    self.pid = changes[0].ident
                    operations.append("registered")
                    return []
                timeouts.append(timeout)
                result = original_waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if result is not None:
                    return [SimpleNamespace(ident=self.pid, filter=1, fflags=8)]
                if timeout:
                    time.sleep(timeout)
                return []

            def close(self):
                operations.append("closed")

        def reader(*args):
            operations.append("reader")
            original_reader(*args)

        def kevent(ident, **fields):
            return SimpleNamespace(ident=ident, **fields)

        replacements = {
            "kqueue": FakeKqueue, "kevent": kevent, "KQ_FILTER_PROC": 1,
            "KQ_NOTE_EXIT": 8, "KQ_EV_ADD": 2, "KQ_EV_ONESHOT": 4,
        }
        for scenario in ("closed_stdout_wait", "held_stdout"):
            with self.subTest(scenario=scenario):
                operations.clear()
                timeouts.clear()
                with mock.patch.multiple(adapter.select, create=True, **replacements):
                    with mock.patch.object(adapter, "supports_nonreaping_wait", return_value=False):
                        with mock.patch.object(adapter, "read_events", side_effect=reader):
                            with mock.patch.dict(os.environ, {"FAKE_CLAUDE_SCENARIO": scenario}):
                                with mock.patch.object(adapter, "STREAM_EOF_SECONDS", 0.2):
                                    status, _ = adapter.run_turn(
                                        [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                                        threading.Event(), mock.Mock(),
                                    )
                self.assertEqual(status, "success" if scenario == "closed_stdout_wait" else "unknown")
                self.assertLess(operations.index("registered"), operations.index("reader"))
                self.assertIn("closed", operations)
                self.assertLess(len(timeouts), 100)
                if scenario == "closed_stdout_wait":
                    self.assertTrue(any(timeout > 0 for timeout in timeouts))

    @unittest.skipUnless(os.name == "posix", "POSIX observer refusal")
    def test_unsupported_observation_rejects_turn_before_prompt_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = Path(directory) / "capture.json"
            with mock.patch.dict(os.environ, {"FAKE_CLAUDE_CAPTURE": str(capture)}):
                with mock.patch.object(adapter, "ExitObserver", side_effect=adapter.AdapterError("unsupported")):
                    with self.assertRaisesRegex(adapter.AdapterError, "cannot safely observe"):
                        adapter.run_turn(
                            [sys.executable, str(FAKE)], adapter.StartRequest("must not dispatch"),
                            threading.Event(), mock.Mock(),
                        )
            # The fixture opens its capture before waiting on stdin; an empty
            # file confirms that no prompt was supplied to the refused child.
            if capture.exists():
                self.assertEqual(capture.read_bytes(), b"")

    def test_dropped_event_remains_a_transport_failure_after_final_delivery(self):
        writer = object.__new__(adapter.HostWriter)
        writer.delivery_failed = False
        writer.worker = mock.Mock()
        writer.worker.is_alive.return_value = False
        writer._enqueue = mock.Mock(side_effect=[adapter.AdapterError("stalled host"), None, None])
        with self.assertRaises(adapter.AdapterError):
            writer.emit("delta", text="dropped")
        self.assertFalse(writer.finish("failure", "host recovered"))
        self.assertEqual(writer._enqueue.call_count, 3)

    def test_cancellation_during_blocking_exit_observation_wins_for_all_statuses(self):
        for status in (0, 1):
            with self.subTest(status=status):
                entered = threading.Event()
                release = threading.Event()
                cancelled = threading.Event()

                def poll(timeout):
                    entered.set()
                    self.assertTrue(release.wait(timeout=1))
                    return True

                observer = SimpleNamespace(poll=poll)
                process = SimpleNamespace(exit_observer=observer, returncode=None)

                def cancel_during_poll():
                    if entered.wait(timeout=1):
                        cancelled.set()
                        release.set()

                worker = threading.Thread(target=cancel_during_poll)
                worker.start()
                try:
                    with mock.patch.object(adapter, "stop_process", side_effect=lambda child: setattr(child, "returncode", status)):
                        with self.assertRaisesRegex(adapter.AdapterError, "Turn cancelled"):
                            adapter.wait_for_exit(process, cancelled, time.monotonic() + 2)
                finally:
                    release.set()
                    worker.join(timeout=1)

    def test_large_buffered_stream_is_not_mistaken_for_an_inherited_pipe(self):
        received = []

        def slow_emit(kind, **fields):
            received.append(kind)
            time.sleep(0.01)

        with mock.patch.dict(os.environ, {"FAKE_CLAUDE_SCENARIO": "burst"}):
            with mock.patch.object(adapter, "STREAM_EOF_SECONDS", 0.05):
                status, _ = adapter.run_turn(
                    [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                    threading.Event(), slow_emit,
                )
        self.assertEqual(status, "success")
        self.assertGreater(received.count("delta"), 32)

    @unittest.skipUnless(os.name == "posix", "POSIX containment independent of host delivery")
    def test_exit_monitor_contains_descendant_while_host_emission_is_blocked(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pid"
            checked = False

            def slow_emit(kind, **fields):
                nonlocal checked
                if checked:
                    return
                checked = True
                child_file = pid_file.with_suffix(".child")
                for _ in range(100):
                    if child_file.exists() and child_file.stat().st_size:
                        break
                    time.sleep(0.01)
                time.sleep(0.15)
                self.assert_exited(int(child_file.read_text()))

            environment = {"FAKE_CLAUDE_SCENARIO": "held_stdout", "FAKE_CLAUDE_PID": str(pid_file)}
            with mock.patch.dict(os.environ, environment):
                with mock.patch.object(adapter, "STREAM_EOF_SECONDS", 0.05):
                    status, _ = adapter.run_turn(
                        [sys.executable, str(FAKE)], adapter.StartRequest("test"),
                        threading.Event(), slow_emit,
                    )
            self.assertTrue(checked)
            self.assertEqual(status, "unknown")

    @unittest.skipUnless(os.name == "posix", "POSIX aborted probe process group")
    def test_aborted_unobserved_probe_contains_startup_descendants_before_reaping(self):
        with tempfile.TemporaryDirectory() as directory:
            child_pid = Path(directory) / "child"
            code = (
                "import pathlib,subprocess,sys\n"
                "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
                "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
                "print('metadata',flush=True)\n"
            )
            with mock.patch.object(adapter, "ExitObserver", side_effect=adapter.AdapterError("unavailable")):
                with mock.patch.object(adapter, "PREFLIGHT_SECONDS", 0.1):
                    with self.assertRaises(adapter.AdapterError):
                        adapter.probe([sys.executable, "-c", code, str(child_pid)], [], threading.Event())
            self.assert_exited(int(child_pid.read_text()))

    def test_whole_stream_budget_is_explicit_and_bounded(self):
        frames = adapter.StreamQueue()
        with mock.patch.object(adapter, "MAX_STREAM_BYTES", 8):
            frames.put(b"12345678")
            with self.assertRaises(adapter.StreamLimitError):
                frames.put(b"9")
        self.assertEqual(frames.total_bytes, 8)
        self.assertEqual(frames.qsize(), 1)

    @unittest.skipUnless(os.name == "posix", "POSIX refused turn startup containment")
    def test_refused_turn_contains_descendants_started_before_prompt_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            child_pid = Path(directory) / "child"
            code = (
                "import pathlib,subprocess,sys\n"
                "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
                "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
            )

            def unavailable(process):
                for _ in range(100):
                    if child_pid.exists() and child_pid.stat().st_size:
                        break
                    time.sleep(0.01)
                raise adapter.AdapterError("observer unavailable")

            with mock.patch.object(adapter, "ExitObserver", side_effect=unavailable):
                with self.assertRaisesRegex(adapter.AdapterError, "cannot safely observe"):
                    adapter.run_turn(
                        [sys.executable, "-c", code, str(child_pid)], adapter.StartRequest("never sent"),
                        threading.Event(), mock.Mock(),
                    )
            self.assert_exited(int(child_pid.read_text()))

    @unittest.skipUnless(os.name == "posix", "POSIX executable alias fixture")
    def test_executable_selection_launches_canonical_target_after_alias_retarget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace, trusted, evil = root / "workspace", root / "trusted", root / "workspace" / "evil"
            for path in (workspace, trusted, evil):
                path.mkdir(exist_ok=True)
            alias = root / "workspace-alias"
            alias.symlink_to(workspace, target_is_directory=True)
            route = workspace / "route"
            for target, label in ((trusted, "trusted"), (evil, "untrusted")):
                executable = target / "claude"
                executable.write_text(f"#!{sys.executable}\nprint({label!r})\n")
                executable.chmod(0o700)
            for override in (True, False):
                with self.subTest(override=override):
                    route.symlink_to(trusted, target_is_directory=True)
                    environment = {
                        "CLAUDE_CLI_BIN": str(alias / "route" / "claude") if override else "",
                        "PATH": str(alias / "route"),
                    }
                    with mock.patch.object(Path, "cwd", return_value=workspace):
                        with mock.patch.dict(os.environ, environment):
                            selected = adapter.installed_cli()
                    self.assertEqual(selected, str(trusted / "claude"))
                    route.unlink()
                    route.symlink_to(evil, target_is_directory=True)
                    result = subprocess.run([selected], capture_output=True, text=True, check=True, timeout=2)
                    self.assertEqual(result.stdout.strip(), "trusted")
                    route.unlink()

    def test_queue_allocation_failure_precedes_any_cli_launch(self):
        with mock.patch.object(adapter.subprocess, "Popen") as launch:
            with mock.patch.object(adapter.queue, "Queue", side_effect=MemoryError("probe queue")):
                with self.assertRaises(MemoryError):
                    adapter.probe(["unused"], [], threading.Event())
            launch.assert_not_called()
            with mock.patch.object(adapter, "StreamQueue", side_effect=MemoryError("turn queue")):
                with self.assertRaises(MemoryError):
                    adapter.run_turn(["unused"], adapter.StartRequest("test"), threading.Event(), mock.Mock())
            launch.assert_not_called()

    def test_reader_limit_is_available_before_buffered_frames_are_consumed(self):
        frames = adapter.StreamQueue()
        data = io.BytesIO(b"12345\n12345\n")
        with mock.patch.object(adapter, "MAX_STREAM_BYTES", 8):
            adapter.read_events(data, frames, threading.Event())
        self.assertEqual(frames.failure_outcome(), ("failure", "Claude CLI stream exceeded its total budget"))
        self.assertEqual(frames.get_nowait(), b"12345\n")
        self.assertIs(frames.get_nowait(), adapter.STREAM_LIMIT)

    @unittest.skipUnless(os.name == "posix", "POSIX no-observer reaped cancellation")
    def test_cleanup_never_signals_already_reaped_group(self):
        process = SimpleNamespace(exit_observer=None, returncode=0)
        with mock.patch.object(adapter.os, "killpg") as signals:
            adapter.stop_process(process)
        signals.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX inherited group guard")
    def test_shared_group_requires_direct_parent_and_current_session_leader(self):
        with mock.patch.object(adapter.os, "getpid", return_value=101):
            with mock.patch.object(adapter.os, "getppid", return_value=100):
                for owner, session, group, expected in (
                    ("100", 101, 101, True), ("99", 101, 101, False),
                    ("100", 99, 101, False), ("100", 101, 99, False),
                ):
                    with self.subTest(owner=owner, session=session, group=group):
                        with mock.patch.dict(os.environ, {"DOCKPIPE_AGENTS_GROUP_OWNER": owner}):
                            with mock.patch.object(adapter.os, "getsid", return_value=session):
                                with mock.patch.object(adapter.os, "getpgrp", return_value=group):
                                    self.assertEqual(adapter.agents_owns_process_group(), expected)

    def test_shared_group_cleanup_controls_only_the_direct_child(self):
        process = SimpleNamespace(
            shared_group=True, returncode=None, poll=mock.Mock(return_value=None),
            terminate=mock.Mock(), wait=mock.Mock(return_value=0), kill=mock.Mock(),
        )
        with mock.patch.object(adapter.os, "killpg", create=True) as group_signals:
            adapter.stop_process(process)
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=1)
        group_signals.assert_not_called()

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "waitid"), "POSIX parent-owned forced Stop")
    def test_parent_owned_group_contains_native_cli_after_adapter_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "pid"
            child_file = pid_file.with_suffix(".child")
            environment = {
                **os.environ, "DOCKPIPE_AGENTS_GROUP_OWNER": str(os.getpid()),
                "FAKE_CLAUDE_SCENARIO": "hang", "FAKE_CLAUDE_PID": str(pid_file),
            }
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("launch_fixture.py"))],
                env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                process.stdin.write(b'{"v":1,"op":"start","prompt":"fixture"}\n')
                process.stdin.flush()
                for _ in range(200):
                    if child_file.exists() and child_file.stat().st_size:
                        break
                    time.sleep(0.01)
                native_pid = int(pid_file.read_text())
                descendant_pid = int(child_file.read_text())
                self.assertEqual(os.getpgid(native_pid), process.pid)
                self.assertEqual(os.getpgid(descendant_pid), process.pid)
                os.kill(process.pid, signal.SIGKILL)
                # The parent retains the adapter leader until group containment.
                os.killpg(process.pid, signal.SIGKILL)
                self.assertEqual(process.wait(timeout=2), -signal.SIGKILL)
                self.assert_exited(native_pid)
                self.assert_exited(descendant_pid)
            finally:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=2)
                process.stdin.close()
                process.stdout.close()

    def test_terminal_delivery_has_its_own_absolute_bound(self):
        writer = object.__new__(adapter.HostWriter)
        writer.frames = queue.Queue(maxsize=1)
        writer.frames.put(b"queued data")
        writer.progress = time.monotonic()
        writer.worker = mock.Mock()
        writer.worker.is_alive.return_value = True
        started = time.monotonic()
        with mock.patch.object(adapter, "TERMINAL_DELIVERY_SECONDS", 0.05):
            delivered = writer.finish("failure", "Turn timed out")
        self.assertFalse(delivered)
        self.assertLess(time.monotonic() - started, 0.5)

    def assert_exited(self, pid):
        for _ in range(100):
            try:
                os.kill(pid, 0)
                stat = Path(f"/proc/{pid}/stat")
                if stat.exists() and stat.read_bytes().rsplit(b") ", 1)[1].startswith(b"Z "):
                    return
            except (ProcessLookupError, FileNotFoundError):
                return
            time.sleep(0.02)
        self.fail(f"Fixture process {pid} survived cleanup")

    def test_untrusted_working_directory_is_excluded_from_lookup(self):
        with tempfile.TemporaryDirectory() as workspace:
            name = "claude.exe" if os.name == "nt" else "claude"
            fake = Path(workspace) / name
            fake.touch(mode=0o700)
            with mock.patch.object(Path, "cwd", return_value=Path(workspace)):
                with mock.patch.dict(os.environ, {"PATH": workspace, "CLAUDE_CLI_BIN": ""}):
                    with self.assertRaises(adapter.AdapterError):
                        adapter.installed_cli()

    def test_slow_progress_preserves_complete_frames(self):
        received = bytearray()

        def slow_write(_fd, contents):
            time.sleep(0.025)
            received.extend(contents)
            return len(contents)

        with mock.patch.object(adapter, "OUTPUT_IDLE_SECONDS", 0.2):
            with mock.patch.object(adapter.os, "write", side_effect=slow_write):
                with mock.patch.object(adapter.sys, "stdout") as output:
                    output.fileno.return_value = 1
                    writer = adapter.HostWriter(threading.Event())
                    writer.emit("delta", text="d" * 65536)
                    writer.finish("success", "")

        events = [json.loads(frame) for frame in received.splitlines()]
        self.assertEqual(events[0]["text"], "d" * 65536)
        self.assertEqual(events[1]["status"], "success")

    def test_nested_json_is_a_protocol_error(self):
        nested = "[" * 2000 + "0" + "]" * 2000
        payload = '{"v":1,"op":"start","prompt":"test","state_dir":' + nested + '}\n'
        result = subprocess.run(
            [sys.executable, str(ADAPTER)], input=payload, text=True, capture_output=True,
            check=True, timeout=5,
        )
        self.assertEqual(json.loads(result.stdout)["status"], "failure")

    @unittest.skipUnless(os.name == "posix", "POSIX child liveness probe")
    def test_blocked_output_cannot_prevent_child_cleanup(self):
        with tempfile.TemporaryDirectory() as directory, blocked_output_pipe() as output:
            pid = Path(directory) / "pid"
            blocked = Path(directory) / "blocked-delta"
            environment = {
                **os.environ,
                "FAKE_CLAUDE_SCENARIO": "flood",
                "FAKE_CLAUDE_PID": str(pid),
                "FAKE_CLAUDE_BLOCKED_DELTA": str(blocked),
            }
            with subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("launch_fixture.py"))],
                env=environment, stdin=subprocess.PIPE, stdout=output,
            ) as process:
                try:
                    process.stdin.write(b'{"v":1,"op":"start","prompt":"test"}\n')
                    process.stdin.flush()
                    for _ in range(200):
                        if blocked.exists():
                            break
                        time.sleep(0.02)
                    else:
                        self.fail("No provider delta blocked on host output before cancellation")
                    process.stdin.write(b'{"op":"cancel"}\n')
                    process.stdin.flush()
                    self.assertNotEqual(process.wait(timeout=6), 0)
                    self.assert_exited(int(pid.read_text()))
                finally:
                    if process.poll() is None:
                        process.kill()


if __name__ == "__main__":
    unittest.main()
