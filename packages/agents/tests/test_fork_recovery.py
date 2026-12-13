"""Check durable fork handoff when terminal delivery or local commit fails."""

from dataclasses import replace
import json
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_native_fork
from providers import load_provider


RECOVERY_FIXTURE = '''
import json
from pathlib import Path
import sys
import time


request = json.loads(sys.stdin.readline())
with Path("requests").open("a", encoding="utf-8") as log:
    print(json.dumps(request), file=log)


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)


if request["op"] == "recover_fork":
    mode = Path("mode").read_text()
    if mode == "pause":
        Path("started").touch()
        while not Path("continue").exists():
            time.sleep(0.01)
    if mode == "extra":
        emit("option", id="bad", text="unexpected")
    token = request["fork_attempt"] if mode != "wrong_attempt" else "bad"
    thread = mode if mode in ("parent", "mismatch") else "child"
    emit("done", status="success", id=token, thread=thread)
    if mode == "bad_exit":
        sys.exit(1)
elif "fork_thread" in request:
    emit("thread", thread="child")
    if request["prompt"] == "committed":
        emit("done", status="success", thread="child")
else:
    emit("thread", thread=request.get("thread", "parent"))
    emit("done", status="success")
'''


class ForkRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_native_fork.NativeForkTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.workspace = self.fixture.workspace
        self.mode = self.workspace / "mode"
        self.mode.write_text("valid")
        provider = self.fixture.provider
        provider.adapter.write_text(RECOVERY_FIXTURE)
        self.fixture.providers["fixture"] = replace(provider, capabilities=provider.capabilities + ("fork_recovery",))

    @property
    def host(self):
        return self.fixture.backend

    def restart(self):
        self.host.close()
        self.fixture.open_history()

    def interrupted(self):
        target = self.fixture.prepare(read_only=True)
        child = self.host.fork_thread(target, "interrupted")
        self.fixture.wait_for(child, "unknown")
        self.restart()
        return child

    def test_fresh_discovery_allows_only_local_recovery_without_provider_cli(self):
        child = self.interrupted()
        assets = self.fixture.provider.adapter.parent
        descriptor = {
            "v": 1, "id": "fixture", "name": "Fixture", "command": ["python3", "adapter.py"],
            "capabilities": self.fixture.providers["fixture"].capabilities,
            "requires": ["python3", "go", "external-cli"],
            "fork_recovery_requires": ["python3", "go"],
        }
        (assets / "agents-provider.json").write_text(json.dumps(descriptor), encoding="utf-8")
        for available in (False, True):
            with patch("providers.shutil.which", side_effect=lambda tool: available and tool == "go"):
                provider = load_provider(assets)
            self.fixture.providers["fixture"] = provider
            self.restart()
            with self.assertRaises(ValueError):
                provider.command()
            chat = next(row for row in self.host.snapshot()["conversations"] if row["id"] == child)
            self.assertEqual(chat["native_fork_recoverable"], available)
            if not available:
                with self.assertRaises(ValueError):
                    self.host.recover_fork(child)
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))
        with self.assertRaises(ValueError):
            self.host.send(child, "No provider available", read_only=True)
        self.assertEqual(len(self.fixture.requests()), 3)

    def test_older_writer_cannot_change_pending_fork_settings(self):
        child = self.interrupted()
        with self.assertRaises(sqlite3.IntegrityError), self.host.db:
            self.host.db.execute("UPDATE conversations SET reasoning='{}' WHERE id=?", (child,))
        with self.assertRaises(sqlite3.IntegrityError), self.host.db:
            self.host.db.execute("UPDATE conversations SET models='{}' WHERE id=?", (child,))
        self.host.edit(child, draft="Unaffected")
        self.restart()
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))
        target = self.host.native_fork_target(child)
        self.assertEqual((target.model, target.reasoning), ("m", "low"))
        self.assertEqual(self.host.conversation(child)["draft"], "Unaffected")

    def test_pending_fork_keeps_model_and_reasoning_pinned(self):
        child = self.interrupted()
        chat = next(row for row in self.host.snapshot()["conversations"] if row["id"] == child)
        self.assertIn("fixture", chat["bound_models"])
        with self.assertRaises(ValueError):
            self.host.edit(child, models={"fixture": "other"})
        with self.assertRaises(ValueError):
            self.host.edit(child, reasoning={"fixture": "high"})
        with self.assertRaises(ValueError):
            self.host.reset_unsupported_settings(child, "fixture", {})
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))
        target = self.host.native_fork_target(child)
        self.assertEqual((target.model, target.reasoning), ("m", "low"))

    def test_recovery_matches_attempt_and_provisional_thread_without_replaying_prompt(self):
        child = self.interrupted()
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))
        first, start, lookup = self.fixture.requests()
        self.assertEqual(first["op"], "start")
        self.assertRegex(start["fork_attempt"], r"^[0-9a-f]{64}$")
        self.assertEqual(lookup, {
            "v": 1, "op": "recover_fork", "read_only": True,
            "fork_thread": "parent", "fork_attempt": start["fork_attempt"], "state_dir": start["state_dir"],
        })
        self.assertNotIn(start["fork_attempt"], str(self.host.snapshot()))
        self.assertIn("No prompt was resent", str(self.host.messages(child)))
        self.restart()
        with self.assertRaises(ValueError):
            self.host.recover_fork(child)
        self.host.send(child, "Continue", read_only=True)
        self.fixture.wait_for(child, "success")
        self.assertEqual(self.fixture.requests()[-1]["thread"], "child")
        self.assertEqual(self.host.native_fork_target(self.fixture.parent).thread, "parent")

    def test_failed_history_commit_is_recoverable_but_writer_release_is_separate(self):
        target = self.fixture.prepare()
        self.host.db.execute("""
            CREATE TEMP TRIGGER lose_receipt BEFORE UPDATE OF status ON runs
            WHEN NEW.source='fork' AND NEW.status='success'
            BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END
        """)
        child = self.host.fork_thread(target, "committed")
        deadline = time.monotonic() + 5
        while not self.host.storage_failure and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.host.storage_failure)
        self.restart()
        writer = self.host.snapshot()["uncertain_writer"]
        self.assertTrue(writer)
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))
        self.assertEqual(self.host.native_fork_target(child).thread, "child")
        self.assertEqual(self.host.snapshot()["uncertain_writer"], writer)

    def test_wrong_receipts_and_failed_exit_cannot_unlock_the_chat(self):
        child = self.interrupted()
        for mode in ("wrong_attempt", "parent", "mismatch", "extra", "bad_exit"):
            self.mode.write_text(mode)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                self.host.recover_fork(child).result(timeout=5)
            with self.assertRaisesRegex(ValueError, "fork"):
                self.host.send(child, "Do not start over")
        self.mode.write_text("valid")
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))

    def pause(self, child):
        self.mode.write_text("pause")
        future = self.host.recover_fork(child)
        deadline = time.monotonic() + 5
        while not (self.workspace / "started").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue((self.workspace / "started").exists())
        return future

    def test_duplicate_or_cancelled_lookup_cannot_bind(self):
        child = self.interrupted()
        future = self.pause(child)
        with self.assertRaises(ValueError):
            self.host.recover_fork(child)
        self.assertTrue(future.cancel())
        (self.workspace / "continue").touch()
        self.restart()
        self.assertIsNone(self.host.native_fork_target(child))

    def test_archived_during_lookup_cannot_bind(self):
        child = self.interrupted()
        future = self.pause(child)
        self.host.edit(child, archived=True)
        (self.workspace / "continue").touch()
        with self.assertRaises(ValueError):
            future.result(timeout=5)
        self.host.edit(child, archived=False)
        self.assertIsNone(self.host.native_fork_target(child))

    def test_save_failure_rolls_back_link_and_allows_retry(self):
        child = self.interrupted()
        self.host.db.execute("""
            CREATE TEMP TRIGGER fail_link BEFORE UPDATE OF status ON runs
            WHEN NEW.source='fork' BEGIN SELECT RAISE(ABORT, 'storage busy'); END
        """)
        with self.assertRaises(ValueError):
            self.host.recover_fork(child).result(timeout=5)
        self.assertFalse(self.host.db.execute("SELECT 1 FROM threads WHERE conversation=?", (child,)).fetchone())
        self.host.db.execute("DROP TRIGGER fail_link")
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))

    def test_recovery_deadline_owns_result_while_history_lock_is_busy(self):
        child = self.interrupted()
        future = self.pause(child)
        with self.host.lock:
            turn = self.host.inspections[future]
            recovery = turn.callback.__self__
            (self.workspace / "continue").touch()
            self.assertTrue(turn.finished.wait(timeout=5))
            recovery.expire()
            with self.assertRaisesRegex(ValueError, "timed out"):
                future.result(timeout=1)
        turn.worker.join(timeout=5)
        self.assertFalse(turn.worker.is_alive())
        self.assertIsNone(self.host.native_fork_target(child))
        self.assertTrue(self.host.recover_fork(child).result(timeout=5))

    def test_already_bound_child_is_not_reassigned(self):
        child = self.interrupted()
        other = self.host.create()
        with self.host.db:
            self.host.db.execute("INSERT INTO threads VALUES (?, 'fixture', 1, 'child')", (other,))
        with self.assertRaises(ValueError):
            self.host.recover_fork(child).result(timeout=5)
        self.assertIsNone(self.host.native_fork_target(child))
        owner = self.host.db.execute("SELECT conversation FROM threads WHERE thread='child'").fetchone()
        self.assertEqual(owner[0], other)
