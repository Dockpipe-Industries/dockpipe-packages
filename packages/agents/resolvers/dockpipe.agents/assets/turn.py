"""A bounded, one-turn JSON Lines connection to an installed resolver."""

import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import threading


MAX_LINE = 256 * 1024
MAX_OUTPUT = 8 * 1024 * 1024
MAX_SECONDS = 30 * 60
TERMINAL = {"success", "failure", "cancelled", "unknown"}


def decode(line):
    if not line.endswith(b"\n") or len(line) > MAX_LINE:
        raise ValueError("Incomplete or oversized provider event.")

    event = json.loads(line.decode("utf-8"))
    if not isinstance(event, dict):
        raise ValueError("Expected a provider event.")

    kind = event.get("type")
    if not isinstance(kind, str) or kind not in ("thread", "delta", "tool", "approval", "usage", "done"):
        raise ValueError("Unsupported provider event.")

    for key in ("id", "thread", "text"):
        if key in event and not isinstance(event[key], str):
            raise ValueError("Invalid event field.")

    if kind == "thread" and not 0 < len(event.get("thread", "")) <= 1024:
        raise ValueError("Expected a thread identity.")
    if kind == "approval" and not 0 < len(event.get("id", "")) <= 512:
        raise ValueError("Expected an approval identity.")
    if kind in ("approval", "tool", "delta") and not event.get("text"):
        raise ValueError("Empty provider message.")
    if kind == "done" and (not isinstance(event.get("status"), str) or event["status"] not in TERMINAL):
        raise ValueError("Invalid terminal status.")
    if kind == "usage":
        for field in ("input", "output"):
            count = event.get(field)
            if type(count) is not int or not 0 <= count < 2**63:
                raise ValueError("Invalid token usage.")
    return event


class Turn:
    def __init__(self, workspace: Path, provider, request, callback):
        self.workspace = workspace
        self.command = provider.command()
        self.request = request
        self.callback = callback
        self.process = None
        self.lock = threading.Lock()
        self.stopping = False
        self.commands = queue.Queue(maxsize=16)
        self.commands.put(request)
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.worker = threading.Thread(target=self._run, daemon=True)

    def _write(self):
        try:
            while True:
                message = self.commands.get()
                if message is None:
                    return
                payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
                self.process.stdin.write(payload + b"\n")
                self.process.stdin.flush()
        except (OSError, ValueError):
            self.kill()
        finally:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def control(self, message):
        with self.lock:
            if self.stopping or not self.process or self.process.poll() is not None:
                raise ValueError("The turn is no longer accepting input.")
            try:
                self.commands.put_nowait(message)
            except queue.Full as error:
                raise ValueError("Wait for the provider to process pending input.") from error

    def cancel(self):
        with self.lock:
            if self.stopping:
                return
            self.stopping = True
            if not self.process or self.process.poll() is not None:
                return
            try:
                self.commands.put_nowait({"op": "cancel"})
            except queue.Full:
                self.kill()
                return

        timer = threading.Timer(5, self.kill)
        timer.daemon = True
        timer.start()

    def kill(self):
        process = self.process
        if process is None or process.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass

    def _read(self):
        size = 0
        for _ in range(50000):
            line = self.process.stdout.readline(MAX_LINE + 1)
            size += len(line)
            if size > MAX_OUTPUT:
                raise ValueError("Turn exceeded output budget.")
            event = decode(line)
            if event["type"] == "done":
                return event
            self.callback(event)
        raise ValueError("Too many events.")

    def _run(self):
        deadline = threading.Timer(MAX_SECONDS, self.cancel)
        deadline.daemon = True
        terminal = {
            "type": "done",
            "status": "unknown",
            "text": "Lost provider confirmation. Check the native session before continuing.",
        }
        try:
            with self.lock:
                if self.stopping:
                    terminal = {"type": "done", "status": "cancelled"}
                    return
                self.process = subprocess.Popen(
                    self.command,
                    cwd=self.workspace,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=os.name == "posix",
                )
            deadline.start()
            self.writer.start()
            result = self._read()
            with self.lock:
                self.stopping = True
            self.commands.put(None, timeout=1)
            code = self.process.wait(timeout=5)
            if not self.process.stdout.read(1) and (code == 0 or result["status"] != "success"):
                terminal = result
        except (ValueError, OSError, subprocess.SubprocessError, RecursionError, queue.Full):
            if self.process is None:
                terminal = {"type": "done", "status": "failure", "text": "Cannot start provider."}
        finally:
            deadline.cancel()
            self.kill()
            if self.process:
                self.process.wait()
                self.process.stdout.close()
                if self.writer.is_alive():
                    try:
                        self.commands.put_nowait(None)
                    except queue.Full:
                        pass
                    self.writer.join(timeout=1)
            self.callback(terminal)
