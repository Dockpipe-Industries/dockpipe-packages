"""Translate installed Claude Code streaming output into Agents provider JSONL."""

from dataclasses import dataclass
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

MAX_LINE_BYTES = 1024 * 1024
PREFLIGHT_SECONDS = 5
TURN_SECONDS = 300


class AdapterError(Exception):
    """An expected request, dependency, authentication, or protocol failure."""


@dataclass(frozen=True)
class StartRequest:
    prompt: str
    model: str | None = None
    thread: str | None = None
    read_only: bool = False

    @classmethod
    def parse(cls, raw: str):
        """Validate the v1 start message before invoking any external command."""
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise AdapterError("Expected a start object")
        if set(value) - {"v", "op", "prompt", "model", "thread", "read_only", "state_dir"}:
            raise AdapterError("Unsupported request field")
        if type(value.get("v")) is not int or value.get("v") != 1 or value.get("op") != "start":
            raise AdapterError("Expected v1 start")
        prompt = value.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise AdapterError("Prompt must be nonempty text")
        if type(value.get("read_only", False)) is not bool:
            raise AdapterError("read_only must be a boolean")
        if "state_dir" in value and not isinstance(value["state_dir"], str):
            raise AdapterError("state_dir must be a path string")
        for field in ("model", "thread"):
            option = value.get(field)
            if option is not None and (
                not isinstance(option, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", option)
            ):
                raise AdapterError(f"Invalid {field}")
        return cls(prompt, value.get("model"), value.get("thread"), value.get("read_only", False))


def emit(event_type: str, **fields):
    """Write exactly one framed provider event; never write CLI diagnostics."""
    print(json.dumps({"type": event_type, **fields}), flush=True)


def stop_process(process):
    """Terminate and reap the owned CLI process group, escalating after a grace period."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        if os.name != "posix":
            process.kill()
    finally:
        # A leader can exit before its descendants; close the entire owned group.
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.wait(timeout=2)


def probe(executable: str, arguments: list[str], cancelled):
    """Run a bounded metadata probe without exposing its output or credentials."""
    process = subprocess.Popen(
        [executable, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    )
    output = queue.Queue(maxsize=1)

    def collect():
        output.put(process.stdout.read(MAX_LINE_BYTES + 1))

    threading.Thread(target=collect, daemon=True).start()
    try:
        deadline = time.monotonic() + PREFLIGHT_SECONDS
        while True:
            if cancelled.is_set():
                raise AdapterError("Turn cancelled during Claude CLI dependency check")
            if time.monotonic() >= deadline:
                raise AdapterError("Claude CLI dependency check timed out")
            try:
                data = output.get(timeout=0.1)
                break
            except queue.Empty:
                continue
        process.wait(timeout=max(0.1, deadline - time.monotonic()))
        if len(data) > MAX_LINE_BYTES or process.returncode:
            raise AdapterError("Claude CLI dependency or authentication check failed")
        return data.decode("utf-8", errors="strict")
    except (queue.Empty, subprocess.TimeoutExpired):
        raise AdapterError("Claude CLI dependency check timed out") from None
    finally:
        stop_process(process)
        process.stdout.close()


def validate_cli(executable: str, cancelled):
    """Require a v2 CLI with structured streaming, resume, and provider-owned sign-in."""
    version = probe(executable, ["--version"], cancelled)
    if not re.match(r"2\.\d+\.\d+", version.strip()):
        raise AdapterError("Unsupported Claude CLI version; requires 2.x with streaming and auth status")
    help_text = probe(executable, ["--help"], cancelled)
    required_flags = (
        "--print", "--output-format", "--include-partial-messages", "--verbose",
        "--resume", "--model", "--permission-mode", "--tools", "--input-format",
    )
    if any(flag not in help_text for flag in required_flags):
        raise AdapterError("Claude CLI lacks required structured streaming capabilities")
    auth = json.loads(probe(executable, ["auth", "status"], cancelled))
    if not isinstance(auth, dict) or auth.get("loggedIn") is not True:
        raise AdapterError("Claude CLI is signed out; use claude auth login in a terminal")


class ClaudeEvents:
    """Normalize Claude CLI records while avoiding duplicate complete-message text."""

    def __init__(self, expected_thread=None):
        self.expected_thread = expected_thread
        self.reported_thread = False
        self.saw_delta = False
        self.result = None

    def accept(self, record):
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise AdapterError("Malformed Claude CLI event")
        thread = record.get("session_id")
        if isinstance(thread, str) and thread:
            if self.expected_thread and self.expected_thread != thread:
                raise AdapterError("Claude returned a different session")
            if not self.reported_thread:
                self.expected_thread = thread
                self.reported_thread = True
                emit("thread", thread=thread)
        event_type = record["type"]
        if event_type == "stream_event":
            event = record.get("event", {})
            if not isinstance(event, dict):
                raise AdapterError("Malformed Claude CLI stream event")
            delta = event.get("delta", {})
            if event.get("type") == "content_block_delta" and isinstance(delta, dict):
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    emit("delta", text=delta["text"])
                    self.saw_delta = True
        elif event_type == "assistant":
            message = record.get("message", {})
            if not isinstance(message, dict) or not isinstance(message.get("content", []), list):
                raise AdapterError("Malformed Claude CLI assistant message")
            for block in message.get("content", []):
                if not isinstance(block, dict):
                    raise AdapterError("Malformed Claude CLI content block")
                if block.get("type") == "text" and not self.saw_delta:
                    if isinstance(block.get("text"), str):
                        emit("delta", text=block["text"])
                elif block.get("type") == "tool_use":
                    emit("tool", text=str(block.get("name", "tool")))
            self.saw_delta = False
        elif event_type == "result":
            if self.result is not None:
                raise AdapterError("Duplicate Claude CLI terminal result")
            self.result = record
            usage = record.get("usage", {})
            if not isinstance(usage, dict):
                raise AdapterError("Malformed Claude CLI usage")
            if "input_tokens" not in usage or "output_tokens" not in usage:
                return
            input_tokens = usage["input_tokens"]
            output_tokens = usage["output_tokens"]
            if type(input_tokens) is not int or type(output_tokens) is not int:
                raise AdapterError("Malformed Claude CLI token counts")
            if input_tokens < 0 or output_tokens < 0:
                raise AdapterError("Malformed Claude CLI token counts")
            emit("usage", input=input_tokens, output=output_tokens)


def read_host_line():
    """Read without buffered-stdin locks held by a thread at interpreter shutdown."""
    frame = bytearray()
    while len(frame) <= MAX_LINE_BYTES:
        character = os.read(sys.stdin.fileno(), 1)
        if not character:
            break
        frame.extend(character)
        if character == b"\n":
            break
    return bytes(frame)


def watch_control(cancelled):
    """Treat cancel requests, invalid controls, and closed host input as cancellation."""
    while True:
        line = read_host_line()
        if not line or len(line) > MAX_LINE_BYTES:
            cancelled.set()
            return
        try:
            value = json.loads(line)
        except (ValueError, UnicodeError):
            cancelled.set()
            return
        if not isinstance(value, dict) or value.get("op") == "cancel":
            cancelled.set()
            return
        cancelled.set()
        return


def read_events(stream, events, cancelled):
    """Bound each CLI frame and use backpressure instead of an unbounded event queue."""
    try:
        while not cancelled.is_set():
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_LINE_BYTES:
                line = None
            while not cancelled.is_set():
                try:
                    events.put(line, timeout=0.1)
                    break
                except queue.Full:
                    continue
            if line is None:
                break
    finally:
        while not cancelled.is_set():
            try:
                events.put(b"", timeout=0.1)
                break
            except queue.Full:
                continue


def run_turn(executable: str, request: StartRequest, cancelled):
    """Own one Claude process and return one terminal status after cleanup."""
    arguments = [
        executable, "--print", "--input-format", "text", "--output-format", "stream-json",
        "--verbose", "--include-partial-messages", "--permission-mode", "default",
    ]
    if request.read_only:
        arguments.extend(["--tools", ""])
    if request.model:
        arguments.extend(["--model", request.model])
    if request.thread:
        arguments.extend(["--resume", request.thread])
    process = subprocess.Popen(
        arguments,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    )
    events = queue.Queue(maxsize=32)
    reader = threading.Thread(
        target=read_events, args=(process.stdout, events, cancelled), daemon=True,
    )
    reader.start()
    normalized = ClaudeEvents(request.thread)
    deadline = time.monotonic() + TURN_SECONDS
    try:
        def write_prompt():
            try:
                process.stdin.write(request.prompt.encode("utf-8"))
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        writer = threading.Thread(target=write_prompt, daemon=True)
        writer.start()
        while True:
            if cancelled.is_set():
                return "cancelled", "Turn cancelled"
            if time.monotonic() >= deadline:
                return "failure", "Claude CLI turn timed out"
            try:
                line = events.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                raise AdapterError("Claude CLI event exceeded the frame limit")
            if not line:
                break
            normalized.accept(json.loads(line))
        try:
            returncode = process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            raise AdapterError("Claude CLI did not exit after its stream closed") from None
        if not normalized.result or not normalized.reported_thread:
            return "unknown", "Claude CLI exited without session or terminal evidence"
        if returncode or normalized.result.get("is_error") is True:
            return "failure", "Claude CLI failed; check provider authentication and permissions"
        if normalized.result.get("permission_denials"):
            return "failure", "Claude CLI denied permission; approve in the provider terminal and retry"
        if normalized.result.get("subtype") != "success":
            return "failure", "Claude CLI did not report success"
        return "success", ""
    finally:
        cancelled.set()
        stop_process(process)
        reader.join(timeout=2)
        writer.join(timeout=2)
        process.stdout.close()
        if not process.stdin.closed:
            process.stdin.close()


def main():
    """Serve one Agents v1 turn without invoking a shell or handling credentials."""
    cancelled = threading.Event()
    for signal_name in ("SIGTERM", "SIGINT"):
        signal.signal(getattr(signal, signal_name), lambda *_: cancelled.set())
    try:
        raw = read_host_line()
        if not raw or len(raw) > MAX_LINE_BYTES:
            raise AdapterError("Missing or oversized start request")
        request = StartRequest.parse(raw)
        threading.Thread(target=watch_control, args=(cancelled,), daemon=True).start()
        executable = shutil.which(os.environ.get("CLAUDE_CLI_BIN", "claude"))
        if not executable:
            raise AdapterError("Claude CLI executable missing; install Claude Code separately")
        validate_cli(executable, cancelled)
        if cancelled.is_set():
            status, text = "cancelled", "Turn cancelled"
        else:
            status, text = run_turn(executable, request, cancelled)
    except AdapterError as error:
        status, text = "failure", str(error)
    except (ValueError, UnicodeError, OSError, TypeError, AttributeError):
        status, text = "failure", "Claude CLI protocol or process failure"
    if cancelled.is_set() and status == "failure" and text.startswith("Turn cancelled"):
        status, text = "cancelled", "Turn cancelled"
    emit("done", status=status, text=text)


if __name__ == "__main__":
    main()
