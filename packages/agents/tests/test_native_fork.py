"""Native forks require a distinct, durable provider thread."""

from dataclasses import replace
import json
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider


FAKE = """
import json
import sys
from pathlib import Path


request = json.loads(sys.stdin.readline())
with Path("requests").open("a", encoding="utf-8") as log:
    print(json.dumps(request), file=log)


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)


if "fork_thread" not in request:
    initial_thread = "writable" if request["prompt"].startswith("First edit") else "parent"
    emit("thread", thread=request.get("thread", initial_thread))
    emit("done", status="success")
else:
    mode = request["prompt"]
    if mode != "silent":
        child = request["fork_thread"] if mode == "replay" else "child"
        emit("thread", thread=child)
    if mode == "duplicate":
        emit("thread", thread="second")
    if mode in ("pause", "slow"):
        if mode == "pause":
            emit("question", id="choice", text="Continue?", options=[])
        control = json.loads(sys.stdin.readline())
        emit("done", status="cancelled" if control["op"] == "cancel" else "failure")
    elif mode == "missing":
        emit("done", status="success")
    elif mode == "failure":
        emit("done", status="failure", thread="child")
    else:
        emit("done", status="success", thread="second" if mode == "mismatch" else "child")
"""


class NativeForkTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        adapter = self.root / "adapter.py"
        adapter.write_text(FAKE, encoding="utf-8")
        capabilities = ("thread_fork", "resume", "read_only", "model", "reasoning", "question", "cancel")
        self.provider = Provider("fixture", "Fixture", capabilities, adapter)
        self.providers = {"fixture": self.provider}
        self.open_history()
        self.parent = self.backend.create()
        self.backend.edit(self.parent, models={"fixture": "m", "other": "private"}, reasoning={"fixture": "low"})

    def open_history(self):
        self.backend = Backend(self.workspace, self.root / "state", self.providers)
        self.addCleanup(self.backend.close)

    def requests(self):
        lines = (self.workspace / "requests").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def wait_for(self, cid, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            snapshot = self.backend.snapshot()
            runs = [run for run in snapshot["runs"] if run["conversation"] == cid]
            if runs and runs[0]["status"] == status:
                run = runs[0]
                if status == "success" and not run["read_only"] and snapshot["uncertain_writer"]:
                    # The fixture exits without descendants. Hosts without
                    # Linux session evidence require explicit confirmation.
                    self.assertEqual(snapshot["uncertain_writer"], run["id"])
                    cleanup = self.backend._reaping_turns.get(run["id"])
                    if cleanup:
                        cleanup.worker.join(timeout=2)
                        self.assertFalse(cleanup.worker.is_alive())
                    self.backend.confirm_writer_stopped(run["id"])
                return run
            time.sleep(0.01)
        self.fail(f"Expected {status}, saw {runs}")

    def prepare(self, read_only=False):
        self.backend.send(self.parent, "Original prompt", read_only=read_only)
        self.wait_for(self.parent, "success")
        self.backend.edit(self.parent, draft="Keep the parent draft")
        target = self.backend.native_fork_target(self.parent)
        self.assertEqual(target.thread, "parent")
        self.assertEqual(target.read_only, read_only)
        return target

    def test_historical_fork_requires_capability_and_valid_point(self):
        target = self.prepare(read_only=True)
        point = "point-" + "a" * 64
        with self.assertRaises(ValueError):
            self.backend.fork_thread(target, "Branch", point=point)
        with self.assertRaises(ValueError):
            self.backend.inspect("fixture", "fork_points", thread="parent")
        self.providers["fixture"] = replace(self.provider, capabilities=self.provider.capabilities + ("fork_points",))
        for invalid in ("", "turn-1", point + "0", True):
            with self.assertRaises(ValueError):
                self.backend.fork_thread(target, "Branch", point=invalid)
        self.assertEqual(len(self.requests()), 1)
        child = self.backend.fork_thread(target, "Branch", point=point)
        self.wait_for(child, "success")
        request = self.requests()[-1]
        self.assertEqual(request["fork_thread"], "parent")
        self.assertEqual(request["fork_point"], point)
        self.assertTrue(request["read_only"])
        self.assertNotIn(point, str(self.backend.messages(child)))
        self.backend.send(child, "Continue", read_only=True)
        self.wait_for(child, "success")
        self.assertNotIn("fork_point", self.requests()[-1])

    def test_fixture_can_continue_without_automatic_session_proof(self):
        with patch("turn.session_drained", return_value=False):
            child = self.backend.fork_thread(self.prepare(), "Fork without automatic release")
            self.wait_for(child, "success")
            self.assertFalse(self.backend.snapshot()["uncertain_writer"])
            self.backend.send(child, "Continue")
            self.wait_for(child, "success")
            self.assertEqual(self.requests()[-1]["thread"], "child")

    def test_separate_children_and_exact_resume_after_restart(self):
        target = self.prepare()
        child = self.backend.fork_thread(target, "Try a different route")
        self.wait_for(child, "success")
        request = self.requests()[1]
        self.assertEqual(request["prompt"], "Try a different route")
        self.assertEqual(request["fork_thread"], "parent")
        self.assertNotIn("thread", request)
        self.assertEqual(request["model"], "m")
        self.assertEqual(request["reasoning"], "low")
        self.assertFalse(request["read_only"])
        self.assertNotIn("Original prompt", str(self.backend.messages(child)))
        self.assertEqual(self.backend.conversation(self.parent)["draft"], "Keep the parent draft")
        self.assertEqual(json.loads(self.backend.conversation(child)["models"]), {"fixture": "m"})
        self.assertEqual(self.backend.native_fork_target(child).thread, "child")
        self.backend.close()
        self.open_history()
        for cid, expected in ((child, "child"), (self.parent, "parent")):
            self.backend.send(cid, "Continue")
            self.wait_for(cid, "success")
            request = self.requests()[-1]
            self.assertNotIn("fork_thread", request)
            self.assertEqual(request["thread"], expected)

    def test_revalidation_precedes_child_creation(self):
        self.assertIsNone(self.backend.native_fork_target(self.parent))
        target = self.prepare()
        for field, value in {
            "thread": "other",
            "provider": "other",
            "workspace": "/other",
            "source_run": "other",
            "read_only": True,
            "model": "other",
            "reasoning": "high",
        }.items():
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.backend.fork_thread(replace(target, **{field: value}), "Go")
        for invalid in (" ", "\0", "é" * 50001):
            with self.assertRaises(ValueError):
                self.backend.fork_thread(target, invalid)
        for key in ("both", "archived"):
            self.backend.edit(self.parent, **{key: True})
            self.assertIsNone(self.backend.native_fork_target(self.parent))
            self.backend.edit(self.parent, **{key: False})
        self.backend.send(self.parent, "Advance")
        self.wait_for(self.parent, "success")
        with self.assertRaises(ValueError):
            self.backend.fork_thread(target, "Stale")
        self.assertEqual(len(self.backend.snapshot()["conversations"]), 1)
        self.assertEqual(len(self.requests()), 2)

    def test_writable_review_expires_after_another_send_in_the_same_thread(self):
        child = self.backend.fork_thread(self.prepare(read_only=True), "Look around")
        self.wait_for(child, "success")
        self.backend.edit(child, draft="First edit")
        fresh = self.backend.review_history(child, "fixture", read_only=False)
        self.assertEqual(fresh.thread, "")
        self.backend.send(child, "First edit", expected_writable_history=fresh)
        self.wait_for(child, "success")
        self.assertFalse(self.requests()[-1]["read_only"])
        self.assertNotIn("thread", self.requests()[-1])

        reviewed = self.backend.review_history(child, "fixture", read_only=False)
        self.backend.send(child, "Another edit")
        self.wait_for(child, "success")
        self.assertEqual(self.requests()[-1]["thread"], reviewed.thread)
        self.backend.edit(child, draft="Reviewed edit")
        before = self.requests()
        with self.assertRaisesRegex(ValueError, "writable history"):
            self.backend.send(child, "Reviewed edit", expected_writable_history=reviewed)
        self.assertEqual(self.requests(), before)
        self.assertEqual(self.backend.conversation(child)["draft"], "Reviewed edit")
        self.backend.send(child, "Inspect again", read_only=True)
        self.wait_for(child, "success")
        self.assertEqual(self.requests()[-1]["thread"], "child")

    def test_read_only_child_remains_resumable_when_first_run_leaves_activity(self):
        child = self.backend.fork_thread(self.prepare(read_only=True), "Look around")
        self.wait_for(child, "success")
        self.assertTrue(self.requests()[-1]["read_only"])
        with self.backend.db:
            for number in range(105):
                rid = self.backend.add_run(self.parent, "fixture", f"Another run {number}")
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))
        self.backend.close()
        self.open_history()
        snapshot = self.backend.snapshot()
        self.assertFalse(any(row["conversation"] == child for row in snapshot["runs"]))
        chat = next(row for row in snapshot["conversations"] if row["id"] == child)
        self.assertEqual(chat["native_fork_mode"], "read_only")
        self.assertFalse(chat["native_fork_blocked"])
        self.assertEqual(chat["native_fork_provider"], "fixture")
        self.backend.send(child, "Inspect again", read_only=True)
        self.wait_for(child, "success")
        self.assertEqual(self.requests()[-1]["thread"], "child")

    def test_missing_capabilities_invalidate_target(self):
        target = self.prepare(read_only=True)
        for missing in ("resume", "thread_fork", "read_only", "reasoning", "model"):
            capabilities = tuple(item for item in self.provider.capabilities if item != missing)
            self.providers["fixture"] = replace(self.provider, capabilities=capabilities)
            self.assertIsNone(self.backend.native_fork_target(self.parent))
            with self.assertRaises(ValueError):
                self.backend.fork_thread(target, "No")
        self.assertEqual(len(self.requests()), 1)

    def test_missing_or_wrong_receipt_never_falls_back_to_fresh_thread(self):
        target = self.prepare(read_only=True)
        for mode in ("silent", "missing", "mismatch", "duplicate", "replay", "failure"):
            with self.subTest(mode=mode):
                child = self.backend.fork_thread(target, mode)
                self.wait_for(child, "failure" if mode == "failure" else "unknown")
                self.assertIsNone(self.backend.native_fork_target(child))
                with self.assertRaisesRegex(ValueError, "fork"):
                    self.backend.send(child, "Do not start over")
        self.assertEqual(len(self.requests()), 7)
        self.assertEqual(self.backend.db.execute("SELECT COUNT(*) FROM threads").fetchone()[0], 1)

    def test_older_scheduler_cannot_start_a_fresh_thread_in_an_unconfirmed_fork(self):
        target = self.prepare(read_only=True)
        child = self.backend.fork_thread(target, "missing")
        self.wait_for(child, "unknown")
        self.backend.close()

        # Exercise the previous scheduler's insert without loading any new
        # host code on this connection. The old host knows only normal starts.
        older = sqlite3.connect(self.root / "state" / "history.sqlite3")
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "Unconfirmed provider fork"), older:
                older.execute("""
                    INSERT INTO runs (id,conversation,provider,status,parent,objective,source,read_only)
                    VALUES ('fresh',?,'fixture','running','','Unexpected start','prompt',1)
                """, (child,))
        finally:
            older.close()

        self.open_history()
        self.assertEqual(len(self.requests()), 2)
        self.backend.send(self.parent, "Resume original", read_only=True)
        self.wait_for(self.parent, "success")
        self.assertEqual(self.requests()[-1]["thread"], "parent")

    def test_cannot_bind_another_conversations_thread(self):
        target = self.prepare()
        first = self.backend.fork_thread(target, "First")
        self.wait_for(first, "success")
        second = self.backend.fork_thread(target, "Alias")
        self.wait_for(second, "unknown")
        self.assertIsNone(self.backend.native_fork_target(second))
        self.assertEqual(self.backend.native_fork_target(first).thread, "child")

    def test_read_only_parent_can_resume_while_child_is_running(self):
        child = self.backend.fork_thread(self.prepare(read_only=True), "slow")
        run = self.wait_for(child, "running")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with self.backend.lock:
                if self.backend.turns[run["id"]].fork_child == "child":
                    break
            time.sleep(0.01)
        else:
            self.fail("No provisional child event")
        self.assertIsNone(self.backend.native_fork_target(child))
        self.backend.send(self.parent, "Continue original", read_only=True)
        self.wait_for(self.parent, "success")
        self.assertEqual(self.requests()[-1]["thread"], "parent")
        self.backend.cancel(run["id"])
        self.wait_for(child, "cancelled")

    def test_stop_before_receipt_leaves_only_the_parent_bound(self):
        target = self.prepare()
        child = self.backend.fork_thread(target, "pause")
        run = self.wait_for(child, "question")
        self.assertFalse(self.requests()[-1]["read_only"])
        with self.assertRaises(ValueError):
            self.backend.send(self.parent, "Advance")
        self.backend.cancel(run["id"])
        self.wait_for(child, "cancelled")
        self.assertIsNone(self.backend.native_fork_target(child))
        self.assertEqual(self.backend.native_fork_target(self.parent), target)

    def test_rejected_writer_and_worker_start_preserve_parent(self):
        target = self.prepare()
        with self.backend.db:
            self.backend.set_preference("workspace_writer", "unknown")
        with self.assertRaises(ValueError):
            self.backend.fork_thread(target, "Blocked")
        self.assertEqual(len(self.backend.snapshot()["conversations"]), 1)
        with self.backend.db:
            self.backend.set_preference("workspace_writer", "")
        with patch("threading.Thread.start", side_effect=RuntimeError("No worker")):
            child = self.backend.fork_thread(target, "First prompt")
        self.wait_for(child, "failure")
        self.assertEqual(self.backend.conversation(self.parent)["draft"], "Keep the parent draft")
        self.assertIn("First prompt", str(self.backend.messages(child)))
        self.assertEqual(len(self.requests()), 1)
