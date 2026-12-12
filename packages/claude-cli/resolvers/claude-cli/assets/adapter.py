"""Translate installed Claude Code streaming output into Agents provider JSONL."""

from dataclasses import dataclass, field
import errno
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import threading
import time

MAX_LINE_BYTES = 1024 * 1024
PREFLIGHT_SECONDS = 5
TURN_SECONDS = 300
OUTPUT_IDLE_SECONDS = 2
STREAM_EOF_SECONDS = 2
TERMINAL_DELIVERY_SECONDS = 2
CLEAN_EOF = object()
READER_FAILURE = object()


class AdapterError(Exception):
    """An expected request, dependency, authentication, or protocol failure."""


@dataclass(frozen=True)
class StartRequest:
    prompt: str
    model: str | None = None
    thread: str | None = None
    read_only: bool = False
    prompt_bytes: bytes = field(init=False, repr=False)

    def __post_init__(self):
        """Reject invalid Unicode before any probe or turn process is launched."""
        try:
            encoded = self.prompt.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise AdapterError("Prompt must be valid UTF-8 text") from None
        object.__setattr__(self, "prompt_bytes", encoded)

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


@dataclass
class TurnDeadline:
    """One wall-clock budget shared by turn processing and host delivery."""

    expires: float | None = None

    def start(self):
        """Start once, after dependency probes have completed."""
        if self.expires is None:
            self.expires = time.monotonic() + TURN_SECONDS

    def expired(self):
        return self.expires is not None and time.monotonic() >= self.expires


class HostWriter:
    """Bound delivery without making child cleanup depend on a draining host."""

    def __init__(self, cancelled, deadline=None):
        self.cancelled = cancelled
        self.frames = queue.Queue(maxsize=8)
        self.progress = time.monotonic()
        self.deadline = deadline if deadline is not None else TurnDeadline()
        self.worker = threading.Thread(target=self._write, daemon=True)
        self.worker.start()

    def _write(self):
        try:
            while True:
                frame = self.frames.get()
                if frame is None:
                    return
                remaining = memoryview(frame)
                while remaining:
                    count = os.write(sys.stdout.fileno(), remaining[:4096])
                    if not count:
                        raise BrokenPipeError
                    remaining = remaining[count:]
                    self.progress = time.monotonic()
        except OSError:
            self.cancelled.set()

    def _enqueue(self, frame, final=False, final_deadline=None):
        started = time.monotonic()
        while self.worker.is_alive():
            now = time.monotonic()
            if final_deadline is not None and now >= final_deadline:
                raise AdapterError("Terminal delivery timed out")
            if not final:
                if self.cancelled.is_set():
                    raise AdapterError("Turn cancelled during delivery")
                if self.deadline.expired():
                    raise AdapterError("Claude CLI turn timed out")
            if now - max(started, self.progress) >= OUTPUT_IDLE_SECONDS:
                break
            try:
                self.frames.put(frame, timeout=0.05)
                return
            except queue.Full:
                continue
        raise AdapterError("Host stopped consuming provider events")

    def emit(self, event_type, **fields):
        frame = json.dumps({"type": event_type, **fields}, ensure_ascii=False)
        self._enqueue((frame + "\n").encode("utf-8"))

    def finish(self, status, text):
        frame = json.dumps({"type": "done", "status": status, "text": text})
        final_deadline = time.monotonic() + TERMINAL_DELIVERY_SECONDS
        try:
            self._enqueue((frame + "\n").encode("utf-8"), final=True, final_deadline=final_deadline)
            self._enqueue(None, final=True, final_deadline=final_deadline)
        except AdapterError:
            return
        started = time.monotonic()
        while self.worker.is_alive():
            if time.monotonic() >= final_deadline:
                return
            if time.monotonic() - max(started, self.progress) >= OUTPUT_IDLE_SECONDS:
                return
            self.worker.join(timeout=0.05)


def installed_cli():
    """Only search absolute PATH entries outside the selected workspace."""
    override = os.environ.get("CLAUDE_CLI_BIN")
    if override:
        location = Path(override)
        if not location.is_absolute():
            raise AdapterError("CLAUDE_CLI_BIN must be an absolute executable path")
        candidates = [location]
    else:
        filename = "claude.exe" if os.name == "nt" else "claude"
        candidates = [
            Path(folder) / filename
            for folder in os.get_exec_path()
            if Path(folder).is_absolute()
        ]

    workspace = Path.cwd().resolve()
    for candidate in candidates:
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        resolved = candidate.resolve()
        if resolved.is_relative_to(workspace) or candidate.is_relative_to(workspace):
            continue
        if os.name == "nt" and resolved.suffix.lower() != ".exe":
            continue
        return str(candidate)
    raise AdapterError("Claude CLI executable missing; install Claude Code separately")


def supports_nonreaping_wait():
    """Whether this platform can observe a child exit while reserving its PID."""
    return all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT", "CLD_EXITED"))


def process_exit(process):
    """Observe exit without releasing the POSIX leader's process-group identity."""
    if process.returncode is not None:
        return process.returncode
    if os.name != "posix":
        return process.poll()
    if not supports_nonreaping_wait():
        return None
    if getattr(process, "nonreaping_unavailable", False):
        return None
    try:
        result = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except OSError as error:
        if error.errno in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL):
            process.nonreaping_unavailable = True
            return None
        raise
    if result is None:
        return None
    if result.si_code == os.CLD_EXITED:
        return result.si_status
    return -result.si_status


def stop_process(process):
    """Signal the owned group while its leader is unreaped, then reap exactly once."""
    if os.name != "posix":
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        return
    # A reaped leader no longer reserves its numeric group ID. Never signal it.
    if process.returncode is not None:
        return
    # Verify that an externally reaped child cannot leave a stale group handle.
    try:
        process_exit(process)
    except ChildProcessError:
        process.wait(timeout=0)
        return
    except OSError:
        # An observation failure does not release our unreaped child identity.
        pass
    try:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        grace = time.monotonic() + 1
        while time.monotonic() < grace:
            if process_exit(process) is not None:
                break
            time.sleep(0.01)
    finally:
        try:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        finally:
            # No group signals may be sent after this wait releases the leader's PID.
            process.wait(timeout=2)


def wait_for_exit(process, cancelled, expires):
    """Confirm exit with cancellation checks, preserving POSIX group ownership."""
    if os.name == "posix" and (not supports_nonreaping_wait() or getattr(process, "nonreaping_unavailable", False)):
        # Without WNOWAIT, clean up the still-reserved group before any reap.
        # A child interrupted by cleanup cannot be mistaken for a zero exit.
        stop_process(process)
        if cancelled.is_set():
            raise AdapterError("Turn cancelled while awaiting Claude CLI exit")
        return process.returncode
    while True:
        if cancelled.is_set():
            raise AdapterError("Turn cancelled while awaiting Claude CLI exit")
        if time.monotonic() >= expires:
            raise AdapterError("Claude CLI did not exit before its deadline")
        status = process_exit(process)
        if status is not None:
            return status
        if getattr(process, "nonreaping_unavailable", False):
            stop_process(process)
            if cancelled.is_set():
                raise AdapterError("Turn cancelled while awaiting Claude CLI exit")
            return process.returncode
        cancelled.wait(timeout=0.01)


def close_owned_stream(worker, stream):
    """Close only when no started worker can still hold the buffered stream lock."""
    if worker is not None and worker.ident is not None:
        worker.join(timeout=0.5)
    if worker is None or not worker.is_alive():
        stream.close()


def probe(executable: list[str], arguments: list[str], cancelled):
    """Run a bounded metadata probe without exposing its output or credentials."""
    process = subprocess.Popen(
        [*executable, *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name == "posix",
    )
    output = queue.Queue(maxsize=1)

    def collect():
        output.put(process.stdout.read(MAX_LINE_BYTES + 1))

    collector = None
    try:
        collector = threading.Thread(target=collect, daemon=True)
        collector.start()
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
        returncode = wait_for_exit(process, cancelled, deadline)
        if len(data) > MAX_LINE_BYTES or returncode:
            raise AdapterError("Claude CLI dependency or authentication check failed")
        return data.decode("utf-8", errors="strict")
    except (queue.Empty, subprocess.TimeoutExpired):
        raise AdapterError("Claude CLI dependency check timed out") from None
    finally:
        try:
            stop_process(process)
        finally:
            close_owned_stream(collector, process.stdout)


def validate_cli(executable: list[str], cancelled, read_only):
    """Require a v2 CLI with structured streaming, resume, and provider-owned sign-in."""
    version = probe(executable, ["--version"], cancelled)
    if not re.match(r"2\.\d+\.\d+", version.strip()):
        raise AdapterError("Unsupported Claude CLI version; requires 2.x with streaming and auth status")
    help_text = probe(executable, ["--help"], cancelled)
    required_flags = (
        "--print", "--output-format", "--include-partial-messages", "--verbose",
        "--resume", "--model", "--permission-mode", "--tools", "--input-format",
    )
    if read_only:
        required_flags += ("--strict-mcp-config", "--disallowedTools", "--safe-mode")
    if any(flag not in help_text for flag in required_flags):
        raise AdapterError("Claude CLI lacks required structured streaming capabilities")
    auth = json.loads(probe(executable, ["auth", "status"], cancelled))
    if not isinstance(auth, dict) or auth.get("loggedIn") is not True:
        raise AdapterError("Claude CLI is signed out; use claude auth login in a terminal")


class ClaudeEvents:
    """Normalize Claude CLI records while avoiding duplicate complete-message text."""

    def __init__(self, emit, expected_thread=None):
        self.emit = emit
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
                self.emit("thread", thread=thread)
        event_type = record["type"]
        if event_type == "stream_event":
            event = record.get("event", {})
            if not isinstance(event, dict):
                raise AdapterError("Malformed Claude CLI stream event")
            delta = event.get("delta", {})
            if event.get("type") == "content_block_delta" and isinstance(delta, dict):
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    self.emit("delta", text=delta["text"])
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
                        self.emit("delta", text=block["text"])
                elif block.get("type") == "tool_use":
                    self.emit("tool", text=str(block.get("name", "tool")))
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
            self.emit("usage", input=input_tokens, output=output_tokens)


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
        except (ValueError, RecursionError):
            cancelled.set()
            return
        if not isinstance(value, dict) or value.get("op") == "cancel":
            cancelled.set()
            return
        cancelled.set()
        return


def read_events(stream, events, cancelled):
    """Bound each CLI frame and use backpressure instead of an unbounded event queue."""
    completion = CLEAN_EOF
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
    except Exception:
        # The worker is an ownership boundary: any read fault leaves completion unknown.
        completion = READER_FAILURE
    finally:
        while not cancelled.is_set():
            try:
                events.put(completion, timeout=0.1)
                break
            except queue.Full:
                continue


def run_turn(executable: list[str], request: StartRequest, cancelled, emit, deadline=None):
    """Own one Claude process and return one terminal status after cleanup."""
    deadline = deadline if deadline is not None else TurnDeadline()
    deadline.start()
    arguments = [
        *executable, "--print", "--input-format", "text", "--output-format", "stream-json",
        "--verbose", "--include-partial-messages", "--permission-mode", "default",
    ]
    if request.read_only:
        arguments.extend(["--safe-mode", "--tools", "", "--strict-mcp-config"])
        arguments.extend(["--disallowedTools", "mcp__*"])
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
    reader = None
    writer = None
    try:
        events = queue.Queue(maxsize=32)
        reader = threading.Thread(
            target=read_events, args=(process.stdout, events, cancelled), daemon=True,
        )
        reader.start()
        normalized = ClaudeEvents(emit, request.thread)
        eof_deadline = None

        def write_prompt():
            try:
                process.stdin.write(request.prompt_bytes)
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        writer = threading.Thread(target=write_prompt, daemon=True)
        writer.start()
        while True:
            if cancelled.is_set():
                return "cancelled", "Turn cancelled"
            if deadline.expired():
                return "failure", "Claude CLI turn timed out"
            if eof_deadline is None and process_exit(process) is not None:
                eof_deadline = time.monotonic() + STREAM_EOF_SECONDS
            if eof_deadline is not None and time.monotonic() >= eof_deadline:
                return "unknown", "Claude CLI stream completion could not be confirmed"
            try:
                line = events.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                raise AdapterError("Claude CLI event exceeded the frame limit")
            if line is READER_FAILURE:
                return "unknown", "Claude CLI stream read failed before completion was confirmed"
            if line is CLEAN_EOF:
                break
            normalized.accept(json.loads(line))
        try:
            returncode = wait_for_exit(process, cancelled, min(time.monotonic() + 2, deadline.expires))
        except AdapterError:
            if cancelled.is_set():
                return "cancelled", "Turn cancelled"
            raise
        if not normalized.result or not normalized.reported_thread:
            return "unknown", "Claude CLI exited without session or terminal evidence"
        if cancelled.is_set():
            return "cancelled", "Turn cancelled"
        if returncode or normalized.result.get("is_error") is True:
            return "failure", "Claude CLI failed; check provider authentication and permissions"
        if normalized.result.get("permission_denials"):
            return "failure", "Claude CLI denied permission; approve in the provider terminal and retry"
        if normalized.result.get("subtype") != "success":
            return "failure", "Claude CLI did not report success"
        return "success", ""
    finally:
        cancelled.set()
        try:
            stop_process(process)
        finally:
            # A descendant can retain an inherited pipe. Never acquire a buffered
            # stream lock from the main thread while the owning thread is blocked.
            close_owned_stream(reader, process.stdout)
            close_owned_stream(writer, process.stdin)


def main(command=None):
    """Serve one Agents v1 turn without invoking a shell or handling credentials."""
    cancelled = threading.Event()
    deadline = TurnDeadline()
    output = HostWriter(cancelled, deadline)
    for signal_name in ("SIGTERM", "SIGINT"):
        signal.signal(getattr(signal, signal_name), lambda *_: cancelled.set())
    try:
        raw = read_host_line()
        if not raw or len(raw) > MAX_LINE_BYTES:
            raise AdapterError("Missing or oversized start request")
        request = StartRequest.parse(raw)
        threading.Thread(target=watch_control, args=(cancelled,), daemon=True).start()
        if command is None:
            command = [installed_cli()]
        validate_cli(command, cancelled, request.read_only)
        if cancelled.is_set():
            status, text = "cancelled", "Turn cancelled"
        else:
            status, text = run_turn(command, request, cancelled, output.emit, deadline)
    except AdapterError as error:
        status, text = "failure", str(error)
    except (ValueError, RecursionError, OSError, TypeError, AttributeError, RuntimeError, subprocess.TimeoutExpired):
        status, text = "failure", "Claude CLI protocol or process failure"
    if cancelled.is_set() and status == "failure" and text.startswith("Turn cancelled"):
        status, text = "cancelled", "Turn cancelled"
    output.finish(status, text)


if __name__ == "__main__":
    main()
