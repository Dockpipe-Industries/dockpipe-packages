"""A bounded, one-turn JSON Lines connection to an installed resolver."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import queue
import selectors
import signal
import subprocess
import sys
import threading
import time


MAX_LINE = 256 * 1024
MAX_OUTPUT = 8 * 1024 * 1024
MAX_SECONDS = 30 * 60
CANCEL_CONFIRM_SECONDS = 6
# A source adapter can probe its toolchain for 10 seconds and build for 120.
MAX_INSPECTION_SECONDS = 10 + 120 + 30
PROVIDER_CHANGES = ("thread_action", "skill_setting", "goal_change")
INSPECTIONS = ("inspect", "recover_fork", *PROVIDER_CHANGES)
TERMINAL = {"success", "failure", "cancelled", "unknown"}
_STDOUT_CHUNK_BYTES = 16 * 1024
_STDOUT_WAIT_SECONDS = 0.05
_STDIN_CHUNK_BYTES = 16 * 1024
_STDIN_WAIT_SECONDS = 0.05
_STDIN_WINDOWS_INITIAL_WAIT_SECONDS = 0.001


EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def _windows_stdout_chunks(descriptor, finished):
    # Python before 3.12 has no Windows os.set_blocking(). Configure only
    # the parent's anonymous byte pipe read end, and use ReadFile directly
    # to distinguish an empty open pipe from EOF on those versions.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    set_state = kernel.SetNamedPipeHandleState
    set_state.argtypes = (wintypes.HANDLE, dword_pointer, dword_pointer, dword_pointer)
    set_state.restype = wintypes.BOOL
    read_file = kernel.ReadFile
    read_file.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, dword_pointer, wintypes.LPVOID)
    read_file.restype = wintypes.BOOL

    handle = msvcrt.get_osfhandle(descriptor)
    byte_pipe_nowait = wintypes.DWORD(1)  # PIPE_READMODE_BYTE | PIPE_NOWAIT
    broken_pipe = 109  # ERROR_BROKEN_PIPE
    no_data = 232  # ERROR_NO_DATA
    disconnected = 233  # ERROR_PIPE_NOT_CONNECTED
    if not set_state(handle, ctypes.byref(byte_pipe_nowait), None, None):
        error = ctypes.get_last_error()
        if error not in (broken_pipe, disconnected):
            raise ctypes.WinError(error)
        # The writer already closed. Remaining bytes and EOF cannot block.

    buffer = ctypes.create_string_buffer(_STDOUT_CHUNK_BYTES)
    count = wintypes.DWORD()
    while not finished.is_set():
        if read_file(handle, buffer, len(buffer), ctypes.byref(count), None):
            if count.value:
                yield ctypes.string_at(buffer, count.value)
                continue
        else:
            error = ctypes.get_last_error()
            if error in (broken_pipe, disconnected):
                yield b""
                return
            if error != no_data:
                raise ctypes.WinError(error)
        finished.wait(_STDOUT_WAIT_SECONDS)


def _stdout_chunks(descriptor, finished):
    if os.name == "nt":
        yield from _windows_stdout_chunks(descriptor, finished)
        return

    os.set_blocking(descriptor, False)
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_READ)
        while not finished.is_set():
            if not selector.select(timeout=_STDOUT_WAIT_SECONDS):
                continue
            try:
                chunk = os.read(descriptor, _STDOUT_CHUNK_BYTES)
            except BlockingIOError:
                continue
            yield chunk
            if not chunk:
                return


def _windows_stdin_chunk_writer(descriptor, shutdown):
    # WriteFile exposes byte-mode partial writes unambiguously, including
    # on Python versions where Windows os.set_blocking is unavailable.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    set_state = kernel.SetNamedPipeHandleState
    set_state.argtypes = (wintypes.HANDLE, dword_pointer, dword_pointer, dword_pointer)
    set_state.restype = wintypes.BOOL
    write_file = kernel.WriteFile
    write_file.argtypes = (wintypes.HANDLE, ctypes.c_char_p, wintypes.DWORD, dword_pointer, wintypes.LPVOID)
    write_file.restype = wintypes.BOOL

    handle = msvcrt.get_osfhandle(descriptor)
    byte_pipe_nowait = wintypes.DWORD(1)  # PIPE_READMODE_BYTE | PIPE_NOWAIT
    if not set_state(handle, ctypes.byref(byte_pipe_nowait), None, None):
        raise ctypes.WinError(ctypes.get_last_error())

    def write_chunk(chunk):
        written = wintypes.DWORD()
        retry_delay = _STDIN_WINDOWS_INITIAL_WAIT_SECONDS
        while not shutdown.is_set():
            if not write_file(handle, chunk, len(chunk), ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if written.value:
                return written.value
            # Windows selectors cannot wait on an anonymous pipe. Poll
            # only while it makes no progress, with an interruptible wait.
            shutdown.wait(retry_delay)
            retry_delay = min(_STDIN_WAIT_SECONDS, retry_delay * 2)
        return 0

    return write_chunk


@contextmanager
def _stdin_chunk_writer(descriptor, shutdown):
    if os.name == "nt":
        yield _windows_stdin_chunk_writer(descriptor, shutdown)
        return

    os.set_blocking(descriptor, False)
    with selectors.DefaultSelector() as selector:
        selector.register(descriptor, selectors.EVENT_WRITE)

        def write_chunk(chunk):
            while not shutdown.is_set():
                try:
                    return os.write(descriptor, chunk)
                except BlockingIOError:
                    selector.select(timeout=_STDIN_WAIT_SECONDS)
            return 0

        yield write_chunk


def display_field(value, limit):
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value.isprintable()
        and len(value.encode("utf-8")) <= limit
    )


def validate_question_content(event):
    options = event.get("options")
    if not display_field(event.get("text"), 512) or not isinstance(options, list) or len(options) > 16:
        raise ValueError("Invalid provider question.")
    identifiers = set()
    labels = set()
    for option in options:
        if not isinstance(option, dict) or not display_field(option.get("id"), 512):
            raise ValueError("Expected a question option identity.")
        if "allow_other" in option:
            raise ValueError("Other answers are declared only on form fields.")
        label = option.get("label")
        description = option.get("description", "")
        if not display_field(label, 128) or (description != "" and not display_field(description, 512)):
            raise ValueError("Invalid question option.")
        if option["id"] in identifiers or label.strip().casefold() in labels:
            raise ValueError("Ambiguous question options.")
        identifiers.add(option["id"])
        labels.add(label.strip().casefold())


def validate_question(event):
    """Validate legacy questions and bounded forms with optional Other text."""
    if "allow_other" in event:
        raise ValueError("Other answers are declared only on form fields.")
    if "fields" not in event:
        validate_question_content(event)
        return
    fields = event["fields"]
    if (
        set(event) != {"type", "id", "fields"}
        or not isinstance(fields, list)
        or not 1 <= len(fields) <= 8
    ):
        raise ValueError("Invalid provider question form.")
    identifiers = set()
    for field in fields:
        if not isinstance(field, dict) or set(field) - {"id", "header", "text", "options", "allow_other"}:
            raise ValueError("Invalid question form field.")
        identifier = field.get("id")
        if not display_field(identifier, 512) or identifier in identifiers:
            raise ValueError("Ambiguous question form field identity.")
        header = field.get("header", "")
        if header != "" and not display_field(header, 128):
            raise ValueError("Invalid question field header.")
        validate_question_content(field)
        if "allow_other" in field and (type(field["allow_other"]) is not bool or not field["options"]):
            raise ValueError("Other answers require a choice field and a boolean flag.")
        for option in field["options"]:
            if set(option) - {"id", "label", "description"}:
                raise ValueError("Invalid question form option.")
        identifiers.add(identifier)
    if len(fields) == 1 and not fields[0].get("allow_other", False):
        raise ValueError("A one-field form must allow an Other text answer.")


def decode(line, inspection=False):
    if not line.endswith(b"\n") or len(line) > MAX_LINE:
        raise ValueError("Incomplete or oversized provider event.")

    event = json.loads(line.decode("utf-8"))
    if not isinstance(event, dict):
        raise ValueError("Expected a provider event.")

    kind = event.get("type")
    allowed = ("thread", "delta", "tool", "terminal", "approval", "decision_received", "question", "answer_received", "usage", "rate_limit_reached", "done")
    if inspection:
        allowed = ("option", "done")
    if not isinstance(kind, str) or kind not in allowed:
        raise ValueError("Unsupported provider event.")

    for key in ("id", "thread", "text"):
        if key in event and not isinstance(event[key], str):
            raise ValueError("Invalid event field.")
        if key in event:
            event[key].encode("utf-8")

    if kind == "rate_limit_reached" and set(event) != {"type"}:
        raise ValueError("Invalid rate limit alert.")

    if kind == "option":
        efforts = event.get("efforts", [])
        if not isinstance(efforts, list) or any(item not in EFFORTS for item in efforts):
            raise ValueError("Invalid reasoning options.")
        if not 0 < len(event.get("id", "")) <= 256 or not 0 < len(event.get("text", "")) <= 4096:
            raise ValueError("Invalid provider option.")
        return {"type": "option", "id": event["id"], "text": event["text"], "efforts": efforts}

    if kind in ("question", "answer_received") and not display_field(event.get("id"), 512):
        raise ValueError("Expected a question identity.")
    if kind == "question":
        validate_question(event)
    if kind == "thread" and not 0 < len(event.get("thread", "")) <= 1024:
        raise ValueError("Expected a thread identity.")
    if kind in ("approval", "decision_received") and not 0 < len(event.get("id", "")) <= 512:
        raise ValueError("Expected an approval identity.")
    if kind == "approval" and type(event.get("denial_ends_turn", False)) is not bool:
        raise ValueError("Invalid denial behavior.")
    if kind == "approval" and "approval_kind" in event:
        if event["approval_kind"] not in ("command_execution", "workspace_change"):
            raise ValueError("Invalid approval kind.")
    if kind in ("approval", "tool", "delta", "terminal") and not event.get("text"):
        raise ValueError("Empty provider message.")
    if kind == "done" and (not isinstance(event.get("status"), str) or event["status"] not in TERMINAL):
        raise ValueError("Invalid terminal status.")
    if kind == "usage":
        optional = ("cached_input", "reasoning_output", "cost_usd_micros", "run_tokens", "context_window")
        for field in ("input", "output", *optional):
            if field in optional and field not in event:
                continue
            count = event.get(field)
            if type(count) is not int or not 0 <= count < 2**63:
                raise ValueError("Invalid provider usage.")
        if event.get("context_window") == 0:
            raise ValueError("A reported context window must be positive.")
        if "run_tokens" in event and event["run_tokens"] < event["input"] + event["output"]:
            raise ValueError("Run usage cannot be lower than the reported call.")
    return event


def confirms_provider_change(request, result):
    """Match the receipt independently of the provider process exit status."""
    if result.get("type") != "done" or result.get("status") != "success":
        return False
    if request.get("op") == "goal_change":
        return result == {
            "type": "done", "status": "success", "thread": request["thread"], "id": request["action"],
        }
    if request.get("op") == "skill_setting":
        state = "enabled" if request["enabled"] else "disabled"
        return result == {"type": "done", "status": "success", "id": request["id"], "text": state}
    return (
        request.get("op") == "thread_action"
        and result.get("thread") == request["thread"]
        and result.get("id") == request["action"]
    )


def session_drained(leader):
    """Check the entire private session while its exited leader pins the ID."""
    if sys.platform != "linux":
        return False

    try:
        if os.getsid(leader) != leader or os.readlink("/proc/self") != str(os.getpid()):
            return False
        observed_leader = False
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdecimal():
                    continue
                pid = int(entry.name)
                if pid == leader:
                    observed_leader = True
                    continue
                try:
                    if os.getsid(pid) == leader:
                        return False
                except ProcessLookupError:
                    # This process exited between enumeration and observation.
                    continue
        return observed_leader
    except OSError:
        return False


class Turn:
    def __init__(self, workspace: Path, provider, request, callback, *, inspection_deadline=None):
        self.workspace = workspace
        self.provider = provider
        self.installation_current = getattr(provider, "installation_current", None)
        if request.get("op") == "recover_fork":
            self.command = provider.command(recover_fork=True)
        else:
            self.command = provider.command()
        if sys.platform == "linux" and request.get("op") in PROVIDER_CHANGES:
            guard = Path(__file__).resolve().with_name("action_guard.py")
            self.command = [sys.executable, "-I", "-B", str(guard), str(provider.adapter)]
        self.owns_group = os.name == "posix" and hasattr(os, "waitid") and hasattr(os, "WNOWAIT")
        self.request = request
        self.terminal_conversation = None
        self.terminal_bytes_remaining = 0
        self.terminal_wire_bytes = 0
        self.terminal_ended_with_cr = False
        self.received_thread = None
        self.review_thread = None
        self.fork_child = None
        self.inspection = request.get("op") in INSPECTIONS
        self.callback = callback
        self.process = None
        self.parent_run = ""
        self.launch_pending = False
        self.terminal_reported = False
        self.terminal_delivered = threading.Event()
        # Host-owned evidence; adapter events cannot assert non-dispatch.
        self.launch_failed = False
        self.cancelled_before_launch = False
        self.dispatch_started = False
        self.blocked_request_id = None
        self._expected_receipts = set()
        self.startup_failed_before_dispatch = False
        self.confirmed_action_shutdown = False
        self.writer_stopped = False
        self.forced_kill = False
        self.lock = threading.Lock()
        # EOF teardown can reach the synchronous Stop fallback while it
        # already holds the process reaping lock.
        self.reap_lock = threading.RLock()
        self.stopping = False
        self.completion_received = False
        self.deadline_at = inspection_deadline
        self.cancelled_at = None
        self.finished = threading.Event()
        self.lines = queue.Queue(maxsize=8)
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.commands = queue.Queue(maxsize=16)
        self.commands.put(request)
        self.writer_shutdown = threading.Event()
        self.writer_wakeup = threading.Event()
        self.writer_wakeup.set()
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.start_gate = None
        self.comparison_gate = None
        # Desktop shutdown can stop waiting before Popen returns. Keep an
        # inspection owner alive through interpreter shutdown to reap it.
        self.worker = threading.Thread(target=self._run, daemon=not self.inspection)

    def _stop_writer_locked(self):
        """Wake an idle writer without needing space in the control queue."""
        self.writer_shutdown.set()
        self.writer_wakeup.set()

    def _claim_write(self, message):
        # The single writer and completion serialize admission here. A
        # successful claim owns just this frame, even if done arrives while
        # the pipe is blocked. No pipe operation may hold the state lock.
        with self.lock:
            if self.writer_shutdown.is_set() or self.completion_received:
                return False
            operation = message.get("op")
            if operation in ("start", "compact") and self._launch_stopped_locked():
                self.cancelled_before_launch = True
                return False
            if operation in INSPECTIONS and self._launch_stopped_locked():
                return False
            if operation in ("start", "compact") or operation in INSPECTIONS:
                self.dispatch_started = True
            elif operation != "cancel" and self._launch_stopped_locked():
                # Stop may win after dequeue but before this writer claims input.
                return False
            if operation in ("answer", "decision"):
                self._expected_receipts.add((operation + "_received", message["id"]))
            return True

    def _verify_interactive_reply(self, message):
        """Keep resolver lookup off the UI thread and outside the Stop lock."""
        operation = message.get("op")
        if operation != "answer" and not (operation == "decision" and message.get("allow") is True):
            return True
        if self.installation_current is None:
            return True
        with self.lock:
            if self.writer_shutdown.is_set() or self.completion_received or self._launch_stopped_locked():
                return False
        if self.installation_current():
            # _claim_write checks for completion and Stop again after discovery.
            return True
        with self.lock:
            if self.writer_shutdown.is_set() or self.completion_received or self._launch_stopped_locked():
                return False
            self.blocked_request_id = message["id"]
        self.cancel()
        return False

    def _write(self):
        try:
            with _stdin_chunk_writer(self.process.stdin.fileno(), self.writer_shutdown) as write_chunk:
                while not self.writer_shutdown.is_set():
                    self.writer_wakeup.wait()
                    self.writer_wakeup.clear()
                    while not self.writer_shutdown.is_set():
                        try:
                            message = self.commands.get_nowait()
                        except queue.Empty:
                            break
                        if not self._verify_interactive_reply(message):
                            continue
                        payload = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
                        if not self._claim_write(message):
                            if message is self.request:
                                return
                            # Drop stale input and leave the writer available for Stop.
                            continue
                        if not self._write_frame(write_chunk, payload):
                            return
        except (OSError, ValueError):
            if not self.writer_shutdown.is_set() and not self._exited():
                self.kill()
        finally:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def _write_frame(self, write_chunk, payload):
        """Write an admitted frame in order until it finishes or shutdown wins."""
        offset = 0
        while offset < len(payload) and not self.writer_shutdown.is_set():
            written = write_chunk(payload[offset:offset + _STDIN_CHUNK_BYTES])
            if written == 0:
                return False
            offset += written
        return offset == len(payload)

    def control(self, message):
        with self.lock:
            if self.request.get("op") == "compact" and (not isinstance(message, dict) or message.get("op") != "cancel"):
                raise ValueError("Compaction accepts cancellation only.")
            if "review" in self.request and (not isinstance(message, dict) or message.get("op") != "cancel"):
                raise ValueError("Native reviews accept cancellation only.")
            if self._launch_stopped_locked() or self.completion_received or not self.process or self._exited():
                raise ValueError("The turn is no longer accepting input.")
            try:
                self.commands.put_nowait(message)
                self.writer_wakeup.set()
            except queue.Full as error:
                raise ValueError("Wait for the provider to process pending input.") from error

    def cancel(self):
        force = False
        with self.lock:
            if self.stopping:
                return
            self.stopping = True
            self.cancelled_at = time.monotonic()
            if self.request.get("op") in ("start", "compact") and not self.dispatch_started:
                # Stop owns writer admission here even if the writer never
                # runs its first claim. Shutdown proof remains independent.
                self.cancelled_before_launch = True
                self._stop_writer_locked()
            if self.finished.is_set():
                return
            if not self.process:
                if self.inspection or not self.launch_pending:
                    return
                target = self._report_stalled_launch
                delay = CANCEL_CONFIRM_SECONDS
            else:
                target = self.kill
                delay = 5
            if self.process and not self.completion_received and not self._exited():
                # Producers share this lock. The writer can still own a single
                # frame, but queued input must never delay or displace Stop.
                if self.dispatch_started:
                    while True:
                        try:
                            self.commands.get_nowait()
                        except queue.Empty:
                            break
                try:
                    self.commands.put_nowait({"op": "cancel"})
                    self.writer_wakeup.set()
                except queue.Full:
                    force = True

        if force:
            self.kill()
            return
        timer = threading.Timer(delay, target)
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError:
            target()

    def _report_stalled_launch(self):
        """Bound Stop feedback while the original worker still owns Popen."""
        with self.lock:
            if not self.launch_pending or self.process is not None or self.terminal_reported:
                return
            self.cancelled_before_launch = True
            self._stop_writer_locked()
            self.terminal_reported = True
        try:
            self.callback({
                "type": "done", "status": "unknown",
                "text": "Prompt was not sent, but adapter launch and shutdown are unconfirmed. Check its processes before continuing.",
            })
        finally:
            self.terminal_delivered.set()

    def _complete(self, terminal):
        with self.lock:
            already_reported = self.terminal_reported
            self.terminal_reported = True
        if already_reported:
            # The stalled-launch timer may own the callback. Keep this worker
            # alive until it returns so Close cannot release its history DB.
            self.terminal_delivered.wait()
            return
        try:
            self.callback(terminal)
        finally:
            self.terminal_delivered.set()

    def _check_timeouts(self):
        """Keep the overall deadline and cancellation grace active through teardown."""
        now = time.monotonic()
        with self.lock:
            expired = self.deadline_at is not None and now >= self.deadline_at
        if expired:
            self.cancel()
        with self.lock:
            cancelled_at = self.cancelled_at
        if cancelled_at is not None and now - cancelled_at >= CANCEL_CONFIRM_SECONDS:
            raise ValueError("Provider ignored cancellation.")

    def _exited(self):
        process = self.process
        if os.name != "posix":
            return process.poll() is not None
        if process.returncode is not None:
            return True
        if not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"):
            return False
        try:
            flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
            return os.waitid(os.P_PID, process.pid, flags) is not None
        except ChildProcessError:
            return True

    def _environment(self):
        environment = os.environ.copy()
        environment.pop("DOCKPIPE_AGENTS_GROUP_OWNER", None)
        if self.owns_group:
            environment["DOCKPIPE_AGENTS_GROUP_OWNER"] = str(os.getpid())
        return environment

    def _finish_process(self):
        # The leader remains unreaped while we terminate residual members of
        # its private group. A delayed timer can never target a recycled ID.
        if self.owns_group:
            deadline = time.monotonic() + 5
            while True:
                self._check_timeouts()
                observed = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                if observed is not None:
                    break
                if time.monotonic() >= deadline:
                    raise ValueError("Provider did not exit after EOF.")
                time.sleep(0.01)

        with self.reap_lock:
            if self.owns_group and self.process.returncode is None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            # Only a metadata read can finish on the adapter's exit alone.
            # A thread mutation may still have a live provider descendant.
            contained = self.request.get("op") == "inspect" or (
                self.owns_group and self.process.returncode is None and session_drained(self.process.pid)
            )
            exit_deadline = time.monotonic() + 5
            while True:
                self._check_timeouts()
                remaining = exit_deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("Provider did not exit after EOF.")
                try:
                    code = self.process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            self.writer_stopped = contained and code == 0 and not self.forced_kill
            return code

    def kill(self):
        # Keep the POSIX group leader unreaped until EOF or forced teardown.
        # Never signal a reused group ID from a delayed cancellation timer.
        with self.reap_lock:
            process = self.process
            if process is None or process.returncode is not None:
                return
            try:
                self.forced_kill = True
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass

    def _pump(self):
        # The reader owns the descriptor until it exits, even if a native
        # descendant keeps the other end open after adapter shutdown.
        pending = bytearray()
        try:
            with self.process.stdout as stream, closing(_stdout_chunks(stream.fileno(), self.finished)) as chunks:
                for chunk in chunks:
                    if not chunk:
                        if not pending or self._queue_stdout(bytes(pending)):
                            self._queue_stdout(b"")
                        return

                    scan_from = len(pending)
                    pending.extend(chunk)
                    while pending:
                        newline = pending.find(b"\n", scan_from, MAX_LINE)
                        if newline < 0:
                            if len(pending) > MAX_LINE:
                                self._queue_stdout(bytes(pending[:MAX_LINE + 1]))
                                return
                            break
                        line_size = newline + 1
                        if not self._queue_stdout(bytes(pending[:line_size])):
                            return
                        del pending[:line_size]
                        scan_from = 0
        except (OSError, ValueError):
            self._queue_stdout(None)

    def _queue_stdout(self, line):
        while not self.finished.is_set():
            try:
                self.lines.put(line, timeout=_STDOUT_WAIT_SECONDS)
                return True
            except queue.Full:
                continue
        return False

    def _pipe_timeout(self, maximum):
        """Share the remaining Stop budget across EOF reads and both I/O joins."""
        with self.lock:
            if self.cancelled_at is None:
                return maximum
            remaining = self.cancelled_at + CANCEL_CONFIRM_SECONDS - time.monotonic()
        return max(0, min(maximum, remaining))

    def _line(self, final=False):
        started = time.monotonic()
        exited_at = None
        while True:
            self._check_timeouts()
            now = time.monotonic()
            if final and now - started >= 5:
                raise ValueError("Timed out waiting for provider EOF.")
            try:
                line = self.lines.get(timeout=self._pipe_timeout(0.2))
                if line is None:
                    raise ValueError("Provider stream failed.")
                return line
            except queue.Empty:
                now = time.monotonic()
                if self._exited():
                    exited_at = exited_at or now
                    if now - exited_at >= 1:
                        raise ValueError("Provider stream did not close.")

    def _read(self):
        size = 0
        limit = 1024 * 1024 if self.inspection else MAX_OUTPUT
        for _ in range(1001 if self.inspection else 50000):
            line = self._line()
            size += len(line)
            if size > limit:
                raise ValueError("Turn exceeded output budget.")
            event = decode(line, self.inspection)
            if event["type"] in ("decision_received", "answer_received"):
                # History records intent before the writer checks the resolver.
                # Only an admitted reply can have a corresponding receipt.
                receipt = (event["type"], event["id"])
                with self.lock:
                    if receipt not in self._expected_receipts:
                        raise ValueError("Unexpected control receipt.")
                    self._expected_receipts.remove(receipt)
            if self.request.get("op") == "compact":
                if event["type"] not in ("thread", "tool", "usage", "done"):
                    raise ValueError("Unexpected event during context compaction.")
                if event["type"] == "thread" and (self.received_thread or event["thread"] != self.request["thread"]):
                    raise ValueError("Unexpected compaction thread.")
                if event["type"] == "done" and event["status"] == "success" and (
                    not self.received_thread or event.get("thread") != self.request["thread"]
                ):
                    raise ValueError("Context compaction was not confirmed.")
            if event["type"] == "thread":
                self.received_thread = event["thread"]
            if event["type"] == "done":
                with self.lock:
                    self.completion_received = True
                    self._stop_writer_locked()
                return event
            self.callback(event)
        raise ValueError("Too many events.")

    def _spawn(self):
        return subprocess.Popen(
            self.command,
            cwd=self.workspace,
            env=self._environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix",
        )

    def _launch_stopped_locked(self):
        # A delayed timer callback must not admit an expired first frame.
        return self.stopping or (self.deadline_at is not None and time.monotonic() >= self.deadline_at)

    def _launch_inspection(self):
        with self.lock:
            if self._launch_stopped_locked():
                self.cancelled_before_launch = True
                return False
        # Popen can block. Leave the state lock available for cancellation, and
        # attach even a late child so finalization can kill and reap it.
        process = self._spawn()
        with self.lock:
            self.process = process
            return not self._launch_stopped_locked()

    def _launch_chat(self):
        with self.lock:
            if self._launch_stopped_locked():
                self.cancelled_before_launch = True
                return False
            self.launch_pending = True

        # The OS may block in process creation. Stop must be able to record
        # cancellation even before there is a process handle to signal.
        try:
            process = self._spawn()
        except BaseException:
            with self.lock:
                self.launch_pending = False
            raise
        with self.lock:
            self.process = process
            self.launch_pending = False
            if self._launch_stopped_locked():
                # The initial writer has never run. Finalization owns the late
                # process and must reap it before reporting the unsent prompt.
                self.cancelled_before_launch = True
                return False
            return True

    def _startup_session_drained(self, deadline):
        """Observe an undispatched child's exit before reaping its pinned group."""
        if not self.owns_group or sys.platform != "linux":
            return False
        while True:
            if time.monotonic() >= deadline:
                return False
            try:
                observed = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except OSError:
                return False
            if observed is not None:
                return session_drained(self.process.pid)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.01, remaining))

    def _verify_launch(self):
        """Check installed routes in parallel before either comparison adapter starts."""
        current = False
        try:
            current = self.installation_current is None or self.installation_current()
        finally:
            if not current and self.comparison_gate is not None:
                self.comparison_gate.abort()
        if not current or self.comparison_gate is None:
            return current
        try:
            self.comparison_gate.wait()
        except threading.BrokenBarrierError:
            return False
        return True

    def _run(self):
        if self.start_gate is not None and not self.start_gate():
            return
        deadline = None
        reap_pending = False
        terminal = {
            "type": "done",
            "status": "unknown",
            "text": "Lost provider confirmation. Check the native session before continuing.",
        }
        try:
            try:
                # Run the bounded resolver lookup off the UI thread. The launch
                # methods recheck cancellation after the lookup returns.
                if not self._verify_launch():
                    with self.lock:
                        self.cancelled_before_launch = self.stopping
                        self.launch_failed = not self.stopping
                    message = "Cannot verify the selected provider. Reopen Agents before retrying."
                    if self.comparison_gate is not None:
                        message = "Could not verify both providers. Neither prompt was sent. Check provider setup."
                    terminal = {
                        "type": "done",
                        "status": "failure",
                        "text": message,
                    }
                    return
                if self.inspection:
                    if self.deadline_at is None:
                        self.deadline_at = time.monotonic() + MAX_INSPECTION_SECONDS
                        deadline = threading.Timer(MAX_INSPECTION_SECONDS, self.cancel)
                        deadline.daemon = True
                        deadline.start()
                    if not self._launch_inspection():
                        terminal = {"type": "done", "status": "cancelled"}
                        return
                else:
                    # Include process creation in the turn budget. A stalled
                    # launch retains its cleanup owner after cancellation.
                    self.deadline_at = time.monotonic() + MAX_SECONDS
                    deadline = threading.Timer(MAX_SECONDS, self.cancel)
                    deadline.daemon = True
                    deadline.start()
                    if not self._launch_chat():
                        terminal = {"type": "done", "status": "cancelled"}
                        return
                self.reader.start()
                self.writer.start()
            except RuntimeError as error:
                if isinstance(error, RecursionError):
                    raise
                with self.lock:
                    # Close writer admission before checking whether its first
                    # frame could have started, even if Thread.start raised late.
                    self._stop_writer_locked()
                    self.startup_failed_before_dispatch = not self.dispatch_started
                if self.startup_failed_before_dispatch:
                    terminal = {
                        "type": "done", "status": "failure",
                        "text": "Provider I/O could not start. Prompt was not sent.",
                    }
                return
            result = self._read()
            if self._line(final=True):
                raise ValueError("Unexpected data after completion.")
            code = self._finish_process()
            if not self.writer_stopped and confirms_provider_change(self.request, result):
                self.confirmed_action_shutdown = True
            with self.lock:
                timely = self.cancelled_at is None and time.monotonic() < self.deadline_at
            if result["status"] != "success" or code == 0 and timely:
                terminal = result
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError, queue.Full):
            if self.process is None:
                with self.lock:
                    self.cancelled_before_launch = self.stopping
                    self.launch_failed = not self.stopping
                if self.cancelled_before_launch:
                    terminal = {"type": "done", "status": "cancelled"}
                else:
                    terminal = {"type": "done", "status": "failure", "text": "Cannot start provider."}
        finally:
            with self.lock:
                self._stop_writer_locked()
            self.finished.set()
            if self.process is None:
                self.writer_stopped = True
            if deadline is not None:
                deadline.cancel()
            self.kill()
            undispatched_chat = (
                not self.inspection and not self.dispatch_started
                and (self.cancelled_before_launch or self.startup_failed_before_dispatch)
            )
            if self.process:
                cleanup_by = time.monotonic() + self._pipe_timeout(1)
                if undispatched_chat:
                    with self.lock:
                        if self.cancelled_at is not None:
                            cleanup_by = self.cancelled_at + CANCEL_CONFIRM_SECONDS
                drained = undispatched_chat and self._startup_session_drained(cleanup_by)
                while True:
                    try:
                        with self.reap_lock:
                            timeout = 1 if self.inspection else self._pipe_timeout(1)
                            if undispatched_chat:
                                timeout = max(0, cleanup_by - time.monotonic())
                            self.process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        if not self.inspection:
                            reap_pending = True
                            break
                        # Inspection slots remain owned until the child exits.
                        # Chat ownership continues after its bounded callback.
                    else:
                        if undispatched_chat:
                            self.writer_stopped = drained
                        break
                if self.reader.ident is None:
                    self.process.stdout.close()
                elif self.reader.is_alive():
                    self.reader.join(timeout=self._pipe_timeout(1))
                if self.writer.ident is None:
                    self.process.stdin.close()
                elif self.writer.is_alive():
                    self.writer.join(timeout=self._pipe_timeout(1))
            if undispatched_chat and not self.writer_stopped:
                terminal = {
                    "type": "done", "status": "unknown",
                    "text": "Prompt was not sent, but provider shutdown is unconfirmed. Check its processes before continuing.",
                }
            elif self.cancelled_before_launch and not self.dispatch_started and self.writer_stopped:
                terminal = {"type": "done", "status": "cancelled"}
            try:
                self._complete(terminal)
            finally:
                if reap_pending:
                    # Report within Stop's budget while the existing owner
                    # keeps waiting for the child. The reservation stays held.
                    while True:
                        try:
                            with self.reap_lock:
                                self.process.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            continue
                        break
