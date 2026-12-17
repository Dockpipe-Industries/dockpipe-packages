"""Translate installed Claude Code streaming output into Agents provider JSONL."""

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import errno
import json
import os
from pathlib import Path
import queue
import re
import select
import signal
import subprocess
import sys
import threading
import time

MAX_LINE_BYTES = 1024 * 1024
# One Unicode character needs at most six bytes after JSON escaping with
# ensure_ascii=False. Leave space for the event envelope in a 256 KiB line.
DELTA_CHARACTERS = 40 * 1024
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_STREAM_BYTES = 8 * 1024 * 1024
MAX_STREAM_FRAMES = 50000
MAX_TOOL_CALLS = 512
PREFLIGHT_SECONDS = 5
TURN_SECONDS = 300
OUTPUT_IDLE_SECONDS = 2
STREAM_EOF_SECONDS = 2
TERMINAL_DELIVERY_SECONDS = 2
CLEAN_EOF = object()
READER_FAILURE = object()
STREAM_LIMIT = object()
FRAME_LIMIT = object()
CLI_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")


class AdapterError(Exception):
    """An expected request, dependency, authentication, or protocol failure."""


@dataclass(frozen=True)
class StartRequest:
    prompt: str
    model: str | None = None
    thread: str | None = None
    read_only: bool = False
    reasoning: str | None = None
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
        if set(value) - {"v", "op", "prompt", "model", "thread", "read_only", "state_dir", "reasoning"}:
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
                or not CLI_IDENTIFIER.fullmatch(option)
            ):
                raise AdapterError(f"Invalid {field}")
        if "reasoning" in value and value["reasoning"] not in REASONING_EFFORTS:
            raise AdapterError("Invalid Claude reasoning effort")
        return cls(
            prompt, model=value.get("model"), thread=value.get("thread"),
            read_only=value.get("read_only", False), reasoning=value.get("reasoning"),
        )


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
        self.delivery_failed = False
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
            self.delivery_failed = True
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
        try:
            self._enqueue((frame + "\n").encode("utf-8"))
        except AdapterError:
            self.delivery_failed = True
            raise

    def finish(self, status, text):
        frame = json.dumps({"type": "done", "status": status, "text": text})
        final_deadline = time.monotonic() + TERMINAL_DELIVERY_SECONDS
        try:
            self._enqueue((frame + "\n").encode("utf-8"), final=True, final_deadline=final_deadline)
            self._enqueue(None, final=True, final_deadline=final_deadline)
        except AdapterError:
            return False
        started = time.monotonic()
        while self.worker.is_alive():
            if time.monotonic() >= final_deadline:
                return False
            if time.monotonic() - max(started, self.progress) >= OUTPUT_IDLE_SECONDS:
                return False
            self.worker.join(timeout=0.05)

        return not self.delivery_failed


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
        resolved = candidate.resolve(strict=True)
        if resolved.is_relative_to(workspace) or candidate.is_relative_to(workspace):
            continue
        if os.name == "nt" and resolved.suffix.lower() != ".exe":
            continue
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            continue
        return str(resolved)
    raise AdapterError(
        "Claude CLI executable missing. The adapter did not send the prompt. "
        "Check the Claude Code installation and CLAUDE_CLI_BIN."
    )


def agents_owns_process_group():
    """Accept delegated group cleanup only from the direct parent of this leader."""
    if os.name != "posix":
        return False
    identifier = os.getpid()
    return (
        os.environ.get("DOCKPIPE_AGENTS_GROUP_OWNER") == str(os.getppid())
        and os.getsid(0) == identifier
        and os.getpgrp() == identifier
    )


def supports_nonreaping_wait():
    """Whether this platform can observe a child exit while reserving its PID."""
    return all(hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOHANG", "WNOWAIT", "CLD_EXITED"))


class ExitObserver:
    """Observe an owned POSIX child without reaping its group leader."""

    def __init__(self, process):
        self.process = process
        self.kqueue = None
        self.exited = False
        self.status = None
        self.exit_at = None
        self.last_alive_at = getattr(process, "launched_at", time.monotonic())
        self.waitid = supports_nonreaping_wait()
        if self.waitid:
            try:
                self.poll()
                return
            except OSError as error:
                if error.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL):
                    raise
                self.waitid = False
        names = ("kqueue", "kevent", "KQ_FILTER_PROC", "KQ_NOTE_EXIT", "KQ_EV_ADD", "KQ_EV_ONESHOT")
        if not all(hasattr(select, name) for name in names):
            raise AdapterError("This runtime lacks nonreaping Claude process-exit observation")
        observer = select.kqueue()
        try:
            registration = select.kevent(
                process.pid, filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT, fflags=select.KQ_NOTE_EXIT,
            )
            observer.control([registration], 0, 0)
        except Exception:
            observer.close()
            raise AdapterError("Could not register Claude process-exit observation") from None
        self.kqueue = observer

    def poll(self, timeout=0):
        """Return exit evidence; kqueue waits block for the requested bounded interval."""
        if self.exited:
            return True
        checked_at = time.monotonic()
        if self.waitid:
            result = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if result is not None:
                self.exited = True
                self.exit_at = self.last_alive_at
                self.status = result.si_status if result.si_code == os.CLD_EXITED else -result.si_status
            else:
                self.last_alive_at = checked_at
                if timeout:
                    time.sleep(timeout)
            return self.exited
        events = self.kqueue.control(None, 1, timeout)
        self.exited = any(
            event.ident == self.process.pid and event.filter == select.KQ_FILTER_PROC
            and event.fflags & select.KQ_NOTE_EXIT
            for event in events
        )
        if self.exited:
            self.exit_at = self.last_alive_at
        else:
            self.last_alive_at = checked_at
        return self.exited

    def close(self):
        if self.kqueue is not None:
            self.kqueue.close()
            self.kqueue = None


def prepare_exit_observer(process):
    """Register before output readers or prompt dispatch; probes may use bounded waits."""
    if not hasattr(process, "cleanup_lock"):
        process.cleanup_lock = threading.Lock()
    if os.name != "posix" or hasattr(process, "exit_observer"):
        return
    process.exit_observer = None
    try:
        process.exit_observer = ExitObserver(process)
    except AdapterError:
        pass


def process_exit(process):
    """Observe exit without releasing the POSIX process-group identity."""
    if process.returncode is not None:
        return process.returncode
    if os.name != "posix":
        return process.poll()
    observer = getattr(process, "exit_observer", None)
    if observer is not None and observer.poll():
        # Kqueue confirms exit; its raw wait status is obtained only after cleanup.
        return observer.status if observer.status is not None else 0
    return None


def stop_process(process):
    """Serialize containment while retaining the leader's identity until signalling ends."""
    if not hasattr(process, "cleanup_lock"):
        process.cleanup_lock = threading.Lock()
    with process.cleanup_lock:
        _stop_process_locked(process)


def _stop_process_locked(process):
    """Contain aborted groups before waiting; never signal an already reaped leader."""
    observer = getattr(process, "exit_observer", None)
    try:
        if process.returncode is not None:
            return
        if os.name != "posix" or getattr(process, "shared_group", False):
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            return
        try:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            grace = time.monotonic() + 1
            while time.monotonic() < grace:
                remaining = max(0, grace - time.monotonic())
                if observer is not None:
                    if observer.poll(timeout=min(0.05, remaining)):
                        break
                else:
                    time.sleep(min(0.05, remaining))
        finally:
            try:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            finally:
                process.wait(timeout=2)
    finally:
        if observer is not None:
            observer.close()


def wait_for_exit(process, cancelled, expires):
    """Allow bounded natural exit, checking cancellation without cleanup-as-success."""
    observer = getattr(process, "exit_observer", None)
    while True:
        if cancelled.is_set():
            raise AdapterError("Turn cancelled while awaiting Claude CLI exit")
        remaining = expires - time.monotonic()
        if remaining <= 0:
            raise AdapterError("Claude CLI did not exit before its deadline")
        if os.name == "posix" and observer is None:
            raise AdapterError("Cannot confirm CLI exit without releasing process-group ownership")
        if observer is not None:
            if observer.poll(timeout=min(0.05, remaining)):
                # Natural exit has been observed while retaining the group. Clean
                # descendants before the final wait obtains the exact exit status.
                stop_process(process)
                if cancelled.is_set():
                    raise AdapterError("Turn cancelled while awaiting Claude CLI exit")
                return process.returncode
        elif process.poll() is not None:
            if cancelled.is_set():
                raise AdapterError("Turn cancelled while awaiting Claude CLI exit")
            return process.returncode
        else:
            cancelled.wait(timeout=min(0.05, remaining))


def close_owned_stream(worker, stream):
    """Close only when no started worker can still hold the buffered stream lock."""
    if worker is not None and worker.ident is not None:
        worker.join(timeout=0.5)
    if worker is None or not worker.is_alive():
        stream.close()


SIGN_IN_UNVERIFIED = (
    "Could not verify Claude sign-in. The adapter did not send the prompt. "
    "Check claude auth status in a terminal."
)


def launch_cli(arguments, *, stdin, shared_group):
    """Report launch failures before any prompt writer exists."""
    try:
        return subprocess.Popen(
            arguments,
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix" and not shared_group,
        )
    except OSError:
        raise AdapterError(
            "Could not start Claude CLI. The adapter did not send the prompt. "
            "Check that Claude Code can run in a terminal."
        ) from None


def probe(executable: list[str], arguments: list[str], cancelled):
    """Run a bounded metadata probe without exposing its output or credentials."""
    if cancelled.is_set():
        raise AdapterError("Turn cancelled before Claude CLI dependency check")
    output = queue.Queue(maxsize=1)
    collector = None

    def collect():
        output.put(process.stdout.read(MAX_LINE_BYTES + 1))

    shared_group = agents_owns_process_group()
    launched_at = time.monotonic()
    process = launch_cli([*executable, *arguments], stdin=subprocess.DEVNULL, shared_group=shared_group)
    try:
        process.launched_at = launched_at
        process.shared_group = shared_group
        prepare_exit_observer(process)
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
        if len(data) > MAX_LINE_BYTES:
            raise AdapterError("Claude CLI dependency response exceeded the size limit")
        decoded = data.decode("utf-8", errors="strict")
        if wait_for_exit(process, cancelled, deadline):
            if arguments == ["auth", "status"]:
                raise AdapterError(SIGN_IN_UNVERIFIED)
            raise AdapterError("Claude CLI dependency check failed")
        return decoded
    except (queue.Empty, subprocess.TimeoutExpired):
        raise AdapterError("Claude CLI dependency check timed out") from None
    finally:
        try:
            stop_process(process)
        finally:
            close_owned_stream(collector, process.stdout)


def supports_effort(help_text, effort):
    """Read only the choices advertised for --effort, including wrapped lines."""
    option = re.search(r"(?m)^[ \t]*--effort[ \t]+<level>[ \t]+", help_text)
    if not option:
        return False
    description = re.split(r"\n[ \t]*-", help_text[option.end():], maxsplit=1)[0]
    choices = re.search(r"\(([a-z,\s]+)\)", description)
    return bool(choices and effort in [item.strip() for item in choices[1].split(",")])


def validate_cli(executable: list[str], cancelled, read_only, reasoning=None):
    """Require a v2 CLI with structured streaming, resume, and provider-owned sign-in."""
    version = probe(executable, ["--version"], cancelled)
    # Check the entire version reply before allowing a prompt or resume.
    identifier = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
    release = rf"2\.[0-9]+\.[0-9]+(?:-{identifier})?(?:\+{identifier})?"
    if not re.fullmatch(rf"{release}(?:[ \t]+\(Claude Code\))?", version.strip()):
        raise AdapterError(
            "Unsupported Claude CLI version. The adapter did not send the prompt. "
            "Use Claude Code 2.x with streaming and auth status support."
        )
    help_text = probe(executable, ["--help"], cancelled)
    required_flags = (
        "--print", "--output-format", "--include-partial-messages", "--verbose",
        "--resume", "--model", "--permission-mode", "--tools", "--input-format",
    )
    if read_only:
        required_flags += ("--strict-mcp-config", "--safe-mode")
    options = set(re.findall(r"(?<!\S)--[a-zA-Z][a-zA-Z0-9-]*(?=\s|,|$)", help_text))
    if "--disallowedTools" not in options:
        raise AdapterError("Claude CLI cannot disable native delegation tools")
    if any(flag not in options for flag in required_flags):
        raise AdapterError("Claude CLI lacks required structured streaming capabilities")
    if reasoning and not supports_effort(help_text, reasoning):
        raise AdapterError("Claude CLI does not advertise this effort. Choose Provider default or a supported level.")
    try:
        auth = json.loads(probe(executable, ["auth", "status"], cancelled))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AdapterError(SIGN_IN_UNVERIFIED) from error
    if not isinstance(auth, dict) or not isinstance(auth.get("loggedIn"), bool):
        raise AdapterError(SIGN_IN_UNVERIFIED)
    if not auth["loggedIn"]:
        raise AdapterError(
            "Claude CLI is signed out. The adapter did not send the prompt. "
            "Use claude auth login in a terminal."
        )


def parse_stream_decimal(literal):
    """Keep exact costs without letting an extreme exponent discard the result."""
    try:
        return Decimal(literal)
    except InvalidOperation:
        return Decimal("NaN")


def parse_stream_integer(literal):
    """Avoid unbounded integer conversion. Required token counts still reject non-integers."""
    if len(literal) > 20:
        return Decimal("NaN")
    return int(literal)


def reported_cost_micros(value):
    """Round a Claude result's USD amount once without binary floating point."""
    if type(value) not in (int, Decimal):
        return None
    amount = Decimal(value)
    # Bound the amount before quantizing even when the exponent is huge.
    if not amount.is_finite() or amount < 0 or amount >= Decimal("9223372036854.775808"):
        return None
    rounded = amount.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    micros = int(rounded * 1_000_000)
    if micros >= 2**63:
        return None
    return micros


class ClaudeEvents:
    """Normalize Claude CLI records while avoiding duplicate complete-message text."""

    def __init__(self, emit, expected_thread=None):
        self.emit = emit
        self.expected_thread = expected_thread
        self.reported_thread = False
        self.saw_delta = False
        self.result = None
        self.provider_error = ""
        self.tool_calls: dict[tuple[str | None, str], str | None] = {}

    def emit_text(self, text):
        if not isinstance(text, str) or not text:
            return
        for start in range(0, len(text), DELTA_CHARACTERS):
            self.emit("delta", text=text[start:start + DELTA_CHARACTERS])
        self.saw_delta = True

    @staticmethod
    def tool_key(record, call_id):
        parent = record.get("parent_tool_use_id")
        if parent is not None and (not isinstance(parent, str) or not 0 < len(parent) <= 256):
            return None
        if not isinstance(call_id, str) or not 0 < len(call_id) <= 256:
            return None
        return parent, call_id

    def tool_request(self, record, block):
        name = block.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", name):
            name = "tool"
        key = self.tool_key(record, block.get("id"))
        if key is None or key in self.tool_calls or len(self.tool_calls) >= MAX_TOOL_CALLS:
            if key in self.tool_calls:
                self.tool_calls[key] = None
            self.emit("tool", text=name)
            return
        self.tool_calls[key] = name
        self.emit("tool", text=f"{name} · Requested")

    def tool_results(self, record):
        message = record.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
            return
        for block in message["content"]:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            key = self.tool_key(record, block.get("tool_use_id"))
            name = self.tool_calls.get(key)
            if not name:
                continue
            # Keep a tombstone so a replay cannot complete another call.
            self.tool_calls[key] = None
            if block.get("is_error") is True:
                outcome = "Failed"
            elif block.get("is_error") is False:
                outcome = "Completed"
            else:
                outcome = "Result received"
            self.emit("tool", text=f"{name} · {outcome}")

    def accept(self, record):
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise AdapterError("Malformed Claude CLI event")
        event_type = record["type"]
        if self.result is not None:
            if event_type == "result":
                raise AdapterError("Duplicate Claude CLI terminal result")
            if event_type in ("assistant", "user", "stream_event"):
                raise AdapterError("Claude CLI returned conversation events after its terminal result")
        if "session_id" in record:
            thread = record["session_id"]
            if not isinstance(thread, str) or not CLI_IDENTIFIER.fullmatch(thread):
                raise AdapterError("Malformed Claude CLI session ID")
            if self.expected_thread and self.expected_thread != thread:
                raise AdapterError("Claude returned a different session")
            if not self.reported_thread:
                if self.result is not None:
                    raise AdapterError("Claude CLI identified the session only after its terminal result")
                self.expected_thread = thread
                self.reported_thread = True
                self.emit("thread", thread=thread)
        # Claude Code can put the HTTP response body in an assistant error.
        # Keep reading for usage and shutdown evidence without displaying it.
        if event_type == "assistant" and record.get("error") is not None:
            if record["error"] == "authentication_failed":
                self.provider_error = (
                    "Claude sign-in failed during the turn. The CLI may have received the prompt. "
                    "Check claude auth status in a terminal and review what ran before sending again."
                )
            elif not self.provider_error:
                self.provider_error = "Claude reported a provider error. Check the CLI before retrying."
        if self.provider_error and event_type != "result":
            return
        # A nested tool can report text between a top-level delta and its
        # complete message. Only the top-level reply owns the delta flag.
        top_level = record.get("parent_tool_use_id") is None
        if event_type == "stream_event":
            event = record.get("event", {})
            if not isinstance(event, dict):
                raise AdapterError("Malformed Claude CLI stream event")
            delta = event.get("delta", {})
            if event.get("type") == "content_block_delta" and isinstance(delta, dict):
                if top_level and delta.get("type") == "text_delta":
                    self.emit_text(delta.get("text"))
        elif event_type == "assistant":
            message = record.get("message", {})
            if not isinstance(message, dict) or not isinstance(message.get("content", []), list):
                raise AdapterError("Malformed Claude CLI assistant message")
            streamed = self.saw_delta
            for block in message.get("content", []):
                if not isinstance(block, dict):
                    raise AdapterError("Malformed Claude CLI content block")
                if top_level and block.get("type") == "text" and not streamed:
                    self.emit_text(block.get("text"))
                elif block.get("type") == "tool_use":
                    self.tool_request(record, block)
            if top_level:
                self.saw_delta = False
        elif event_type == "user":
            self.tool_results(record)
        elif event_type == "result":
            if "is_error" in record and type(record["is_error"]) is not bool:
                raise AdapterError("Malformed Claude CLI result error flag")
            if "permission_denials" in record and not isinstance(record["permission_denials"], list):
                raise AdapterError("Malformed Claude CLI permission denials")
            self.result = record
            usage = record.get("usage", {})
            if not isinstance(usage, dict):
                raise AdapterError("Malformed Claude CLI usage")
            if "input_tokens" not in usage or "output_tokens" not in usage:
                return
            uncached = usage["input_tokens"]
            cache_reads = usage.get("cache_read_input_tokens", 0)
            cache_writes = usage.get("cache_creation_input_tokens", 0)
            output_tokens = usage["output_tokens"]
            for count in (uncached, cache_reads, cache_writes, output_tokens):
                if type(count) is not int or not 0 <= count < 2**63:
                    raise AdapterError("Malformed Claude CLI token counts")

            # Claude reports three disjoint input categories. The nested
            # cache_creation breakdown is already included in cache_writes.
            input_tokens = uncached + cache_reads + cache_writes
            if input_tokens >= 2**63:
                raise AdapterError("Malformed Claude CLI token counts")
            counters = {"input": input_tokens, "output": output_tokens}
            if "cache_read_input_tokens" in usage:
                counters["cached_input"] = cache_reads

            # The CLI result covers the whole invocation, including tool turns.
            run_tokens = input_tokens + output_tokens
            if run_tokens < 2**63:
                counters["run_tokens"] = run_tokens
            cost = reported_cost_micros(record.get("total_cost_usd"))
            if cost is not None:
                counters["cost_usd_micros"] = cost
            self.emit("usage", **counters)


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


class StreamLimitError(AdapterError):
    """The bounded whole-turn frame budget was exhausted."""


class StreamQueue(queue.Queue):
    """A whole-turn byte/frame budget decouples pipe reads from host delivery."""

    def __init__(self):
        super().__init__()
        self.total_bytes = 0
        self.total_frames = 0
        self.eof_at = None
        self.eof_observed = threading.Event()
        self.failed = threading.Event()
        self.failure = None

    def fail(self, failure):
        """Publish reader faults independently of pending frames or host progress."""
        self.failure = failure
        self.failed.set()

    def failure_outcome(self):
        if not self.failed.is_set():
            return None
        if self.failure is STREAM_LIMIT:
            return "failure", "Claude CLI stream exceeded its total budget"
        if self.failure is FRAME_LIMIT:
            return "failure", "Claude CLI event exceeded the frame limit"
        return "unknown", "Claude CLI stream read failed before completion was confirmed"

    def put(self, item, block=True, timeout=None):
        if isinstance(item, bytes):
            if self.total_bytes + len(item) > MAX_STREAM_BYTES or self.total_frames >= MAX_STREAM_FRAMES:
                raise StreamLimitError("Claude CLI stream exceeded its total budget")
            self.total_bytes += len(item)
            self.total_frames += 1
        return super().put(item, block=block, timeout=timeout)

    def confirm_eof(self):
        """Timestamp clean EOF without waiting for the host to consume buffered frames."""
        self.eof_at = time.monotonic()
        self.eof_observed.set()


class TurnMonitor:
    """Observe exit and contain an inherited pipe independently of host delivery."""

    def __init__(self, process, events):
        self.process = process
        self.events = events
        self.exit_at = None
        self.expired = threading.Event()
        self.finished = threading.Event()
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self._watch, daemon=True)

    def start(self):
        self.worker.start()

    def timely_eof(self):
        """Require EOF within the exit budget, including when its marker is buffered."""
        return self.events.eof_observed.is_set() and (
            self.exit_at is None or self.events.eof_at <= self.exit_at + STREAM_EOF_SECONDS
        )

    def _watch(self):
        try:
            observer = getattr(self.process, "exit_observer", None)
            while not self.stop.is_set():
                if self.events.failed.is_set():
                    stop_process(self.process)
                    return
                if observer is not None:
                    exited = observer.poll(timeout=0.01)
                else:
                    exited = process_exit(self.process) is not None
                    if not exited:
                        self.stop.wait(timeout=0.01)
                if exited:
                    self.exit_at = observer.exit_at if observer is not None else time.monotonic()
                    break
            while not self.stop.is_set() and self.exit_at is not None:
                if self.events.failed.is_set():
                    stop_process(self.process)
                    return
                if self.timely_eof():
                    return
                remaining = self.exit_at + STREAM_EOF_SECONDS - time.monotonic()
                if remaining <= 0:
                    self.expired.set()
                    stop_process(self.process)
                    return
                self.stop.wait(timeout=min(0.01, remaining))
        except Exception:
            self.expired.set()
            stop_process(self.process)
        finally:
            self.finished.set()

    def close(self):
        """Stop observation before the main thread performs ordinary cleanup."""
        self.stop.set()
        if self.worker.ident is not None:
            self.worker.join(timeout=2.5)


def read_events(stream, events, cancelled):
    """Bound each CLI frame and use backpressure instead of an unbounded event queue."""
    completion = CLEAN_EOF
    try:
        while not cancelled.is_set():
            line = stream.readline(MAX_LINE_BYTES + 1)
            if not line:
                events.confirm_eof()
                break
            if len(line) > MAX_LINE_BYTES:
                events.fail(FRAME_LIMIT)
                line = None
            while not cancelled.is_set():
                try:
                    events.put(line, timeout=0.1)
                    break
                except queue.Full:
                    continue
            if line is None:
                break
    except StreamLimitError:
        events.fail(STREAM_LIMIT)
        completion = STREAM_LIMIT
    except Exception:
        # The worker is an ownership boundary: any read fault leaves completion unknown.
        events.fail(READER_FAILURE)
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
    if cancelled.is_set():
        return "cancelled", "Turn cancelled"
    arguments = [
        *executable, "--print", "--input-format", "text", "--output-format", "stream-json",
        "--verbose", "--include-partial-messages", "--permission-mode", "default",
    ]
    # Nested provider agents would bypass the per-worker review in Agents.
    denied_tools = ["Agent", "Task", "TeamCreate", "TeamDelete", "SendMessage", "Workflow"]
    if request.read_only:
        arguments.extend(["--safe-mode", "--tools", "", "--strict-mcp-config"])
        denied_tools.append("mcp__*")
    arguments.extend(["--disallowedTools", ",".join(denied_tools)])
    if request.model:
        arguments.extend(["--model", request.model])
    if request.reasoning:
        arguments.extend(["--effort", request.reasoning])
    if request.thread:
        arguments.extend(["--resume", request.thread])
    events = StreamQueue()
    reader = None
    writer = None
    monitor = None
    shared_group = agents_owns_process_group()
    launched_at = time.monotonic()
    process = launch_cli(arguments, stdin=subprocess.PIPE, shared_group=shared_group)
    try:
        process.launched_at = launched_at
        process.shared_group = shared_group
        prepare_exit_observer(process)
        if os.name == "posix" and process.exit_observer is None:
            raise AdapterError("This runtime cannot safely observe Claude turn completion")
        monitor = TurnMonitor(process, events)
        monitor.start()
        reader = threading.Thread(
            target=read_events, args=(process.stdout, events, cancelled), daemon=True,
        )
        reader.start()
        normalized = ClaudeEvents(emit, request.thread)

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
            reader_failure = events.failure_outcome()
            if reader_failure is not None:
                return reader_failure
            if monitor.expired.is_set():
                return events.failure_outcome() or ("unknown", "Claude CLI stream completion could not be confirmed")
            try:
                line = events.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                raise AdapterError("Claude CLI event exceeded the frame limit")
            if line is STREAM_LIMIT:
                raise AdapterError("Claude CLI stream exceeded its total budget")
            if line is READER_FAILURE:
                return "unknown", "Claude CLI stream read failed before completion was confirmed"
            if line is CLEAN_EOF:
                reader_failure = events.failure_outcome()
                if reader_failure is not None:
                    return reader_failure
                if monitor.expired.is_set() or not monitor.timely_eof():
                    return "unknown", "Claude CLI stream completion could not be confirmed"
                break
            record = json.loads(line, parse_float=parse_stream_decimal, parse_int=parse_stream_integer)
            normalized.accept(record)
        monitor.close()
        try:
            returncode = wait_for_exit(process, cancelled, min(time.monotonic() + 2, deadline.expires))
        except (AdapterError, OSError):
            if cancelled.is_set():
                return "cancelled", "Turn cancelled"
            return "unknown", "Claude CLI natural exit could not be confirmed"
        observer = getattr(process, "exit_observer", None)
        exit_at = monitor.exit_at if monitor.exit_at is not None else getattr(observer, "exit_at", None)
        if exit_at is not None and events.eof_at > exit_at + STREAM_EOF_SECONDS:
            return "unknown", "Claude CLI stream completion could not be confirmed"
        if not normalized.result or not normalized.reported_thread:
            return "unknown", "Claude CLI exited without session or terminal evidence"
        if cancelled.is_set():
            return "cancelled", "Turn cancelled"
        if normalized.provider_error:
            return "failure", normalized.provider_error
        if returncode or normalized.result.get("is_error") is True:
            return "failure", "Claude CLI failed; check provider authentication and permissions"
        if normalized.result.get("permission_denials"):
            return "failure", "Claude CLI denied permission; approve in the provider terminal and retry"
        if normalized.result.get("subtype") != "success":
            return "failure", "Claude CLI did not report success"
        return "success", ""
    finally:
        cancelled.set()
        if monitor is not None:
            monitor.close()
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
        validate_cli(command, cancelled, request.read_only, request.reasoning)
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
    return 0 if output.finish(status, text) else 1


if __name__ == "__main__":
    sys.exit(main())
