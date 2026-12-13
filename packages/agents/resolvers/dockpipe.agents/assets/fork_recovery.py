"""Bounded local reconciliation of previously dispatched native forks."""

from concurrent.futures import Future
import re
import sqlite3
import threading
import time

from turn import MAX_INSPECTION_SECONDS, Turn


class ForkRecovery:
    """Keep an inspection slot until the resolver exits, even after timeout."""

    def __init__(self, backend, conversation):
        self.backend = backend
        self.conversation = conversation
        self.future = Future()
        self.completion = threading.Lock()

    def _pending(self):
        host = self.backend
        if not host.owner or host.storage_failure or host._closing:
            raise ValueError("Reopen Agents before recovering a fork.")
        if host._active_thread_action is not None or host.preference("native_thread_action"):
            raise ValueError("Finish the current provider thread change before recovering a fork.")
        row = host.db.execute("""
            SELECT p.run,p.attempt,p.parent_thread,p.provisional,r.provider,r.read_only
            FROM pending_forks p JOIN runs r ON r.id=p.run
            JOIN conversations c ON c.id=r.conversation
            WHERE c.id=? AND c.archived=0 AND c.lead=r.provider
              AND r.source='fork' AND r.status='unknown'
        """, (self.conversation,)).fetchone()
        if not row or row["run"] in host._reaping_turns or host.live(self.conversation):
            raise ValueError("No interrupted fork is ready for recovery in this chat.")
        provider = host._provider(row["provider"])
        if not {"thread_fork", "fork_recovery", "resume"}.issubset(provider.capabilities):
            raise ValueError("This provider cannot recover interrupted forks.")
        return row

    def start(self):
        """The backend lock protects admission and the pending record."""
        host = self.backend
        host._prune_reaping_turns()
        self.record = self._pending()
        token = self.record["attempt"]
        if len(host.inspections) >= 4 or any(
            turn.request.get("fork_attempt") == token for turn in host.inspections.values()
        ):
            raise ValueError("Wait for the current provider lookup to finish.")
        provider = host._provider(self.record["provider"])
        directory = host.state / ("provider-" + provider.id)
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("The original provider state is unavailable.")
        request = {
            "v": 1,
            "op": "recover_fork",
            "state_dir": str(directory),
            "fork_attempt": token,
            "fork_thread": self.record["parent_thread"],
            "read_only": bool(self.record["read_only"]),
        }
        self.deadline = time.monotonic() + MAX_INSPECTION_SECONDS
        self.turn = Turn(host.workspace, provider, request, self.receive, inspection_deadline=self.deadline)
        self.timer = threading.Timer(MAX_INSPECTION_SECONDS, self.expire)
        self.timer.daemon = True
        host.inspections[self.future] = self.turn
        self.future.add_done_callback(self._cancelled)
        try:
            self.timer.start()
            self.turn.worker.start()
        except RuntimeError as error:
            host.inspections.pop(self.future, None)
            self.future.cancel()
            raise ValueError("Could not start fork recovery.") from error
        return self.future

    def _cancelled(self, result):
        self.timer.cancel()
        if result.cancelled():
            self.turn.cancel()

    def _claim(self):
        with self.completion:
            if self.future.running() or self.future.done():
                return False
            return self.future.set_running_or_notify_cancel()

    def expire(self):
        if self._claim():
            self.turn.cancel()
            self.future.set_exception(ValueError("Provider fork recovery timed out."))

    def receive(self, event):
        if event["type"] != "done":
            raise ValueError("Unexpected response to fork recovery.")
        failure = None
        with self.backend.lock:
            self.backend.inspections.pop(self.future, None)
            if not self._claim():
                return
            try:
                if time.monotonic() >= self.deadline:
                    raise ValueError("Provider fork recovery timed out.")
                self._restore(event)
            except (ValueError, sqlite3.Error) as error:
                failure = error
        if failure is None:
            self.future.set_result(True)
        else:
            self.future.set_exception(ValueError(str(failure)))

    def _restore(self, event):
        host = self.backend
        child = event.get("thread")
        if (
            not self.turn.dispatch_started or event.get("status") != "success"
            or event.get("id") != self.record["attempt"]
            or not isinstance(child, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", child)
            or child == self.record["parent_thread"] or self.record["provisional"] not in (None, child)
        ):
            raise ValueError("No matching saved fork receipt was confirmed. Check the provider before retrying.")

        with host.event_transaction(True):
            host.db.execute("BEGIN IMMEDIATE")
            if self._pending() != self.record:
                raise ValueError("This fork changed during recovery.")
            host.db.execute("""
                INSERT INTO threads (conversation, provider, read_only, thread)
                VALUES (?,?,?,?)
            """, (self.conversation, self.record["provider"], self.record["read_only"], child))
            rid = self.record["run"]
            host.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))
            host.db.execute("DELETE FROM pending_forks WHERE run=?", (rid,))
            host.append(
                rid, "system",
                "Recovered the saved provider thread. The local transcript may be incomplete. No prompt was resent.",
            )
