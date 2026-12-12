"""Recover plain drafts only when every route is proven not to have launched."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, PartialStartError
from providers import Provider
from turn import Turn


class UnsentDraftTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        adapter = Path(__file__).resolve().with_name("worker.py")
        self.providers = {
            name: Provider(name, name.title(), ("resume", "read_only"), adapter)
            for name in ("first", "second")
        }
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(lambda: self.backend.close())
        self.cid = self.backend.create()
        self.held = {}
        self.releases = {}
        self.addCleanup(self.release_workers)

    def release_workers(self):
        for release in self.releases.values():
            release.set()
        for turn in self.held.values():
            if turn.worker.ident is None:
                continue
            turn.worker.join(timeout=3)
            if turn.worker.is_alive():
                turn.kill()
                turn.worker.join(timeout=3)

    def hold_turn(self, workspace, provider, request, callback):
        turn = Turn(workspace, provider, request, callback)
        turn.command = [str(self.root / "missing-adapter")]
        release = threading.Event()

        def run_when_released():
            release.wait()
            turn._run()

        turn.worker = threading.Thread(target=run_when_released, daemon=True)
        self.held[provider.id] = turn
        self.releases[provider.id] = release
        return turn

    def send_held(self, prompt="draft B", **arguments):
        self.backend.edit(self.cid, draft=prompt)
        with patch("backend.Turn", side_effect=self.hold_turn):
            self.backend.send(self.cid, prompt, **arguments)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "")

    def finish(self, provider="first"):
        self.releases[provider].set()
        self.held[provider].worker.join(timeout=3)
        self.assertFalse(self.held[provider].worker.is_alive())

    def test_launch_failure_restores_plain_prompt_without_automatic_suffix(self):
        with self.backend.db:
            previous = self.backend.add_run(self.cid, "first", "sent A")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (previous,))
        self.send_held()
        self.assertIn("[Agents] Optional:", self.held["first"].request["prompt"])
        self.finish()
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")
        self.assertEqual(self.backend.last_prompt(self.cid), "sent A")
        self.assertFalse(self.backend._draft_recovery)
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_stop_before_launch_restores_draft_and_keeps_cancelled_status(self):
        self.send_held()
        run = self.backend.snapshot()["runs"][0]
        self.backend.cancel(run["id"])
        self.finish()
        self.assertEqual(self.backend.run(run["id"])["status"], "cancelled")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")
        self.assertFalse(self.backend._draft_recovery)

    def test_successful_new_draft_or_explicit_clear_prevents_recovery(self):
        for new_draft in ("new draft C", ""):
            with self.subTest(new_draft=new_draft):
                self.send_held()
                self.backend.edit(self.cid, draft=new_draft)
                self.assertFalse(self.backend._draft_recovery)
                self.finish()
                self.assertEqual(self.backend.conversation(self.cid)["draft"], new_draft)

    def test_failed_new_draft_commit_keeps_recovery_eligible(self):
        self.send_held()
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as observer:
            observer.execute("BEGIN")
            observer.execute("SELECT * FROM conversations").fetchall()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.backend.edit(self.cid, draft="new C that could not be saved")
            self.assertIn(self.cid, self.backend._draft_recovery)
        self.finish()
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")

    def test_all_unsent_broadcast_routes_restore_only_after_last_route_finishes(self):
        self.backend.edit(self.cid, both=True)
        self.send_held(broadcast=True)
        self.finish("first")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "")
        self.finish("second")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")
        self.assertFalse(self.backend._draft_recovery)

    def test_partially_dispatched_or_uncertain_broadcast_never_restores_whole_draft(self):
        for prompt in ("sent successfully", "broken"):
            with self.subTest(prompt=prompt):
                self.backend.edit(self.cid, both=True)
                self.send_held(prompt, broadcast=True)
                self.held["first"].command = self.providers["first"].command()
                self.finish("first")
                self.assertFalse(self.backend._draft_recovery)
                self.finish("second")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], "")

    def test_thread_start_failure_counts_as_unsent_when_other_route_cannot_launch(self):
        self.backend.edit(self.cid, both=True, draft="draft B")

        def create_turn(workspace, provider, request, callback):
            turn = self.hold_turn(workspace, provider, request, callback)
            if provider.id == "second":
                def unavailable():
                    raise RuntimeError("no thread")

                turn.worker.start = unavailable
            return turn

        with patch("backend.Turn", side_effect=create_turn), self.assertRaises(PartialStartError):
            self.backend.send(self.cid, "draft B", broadcast=True)
        self.finish("first")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")
        self.assertFalse(self.backend._draft_recovery)

    def test_locked_outcome_retries_and_restores_the_draft_once(self):
        self.send_held()
        rid = self.backend.snapshot()["runs"][0]["id"]
        with self.block_history_commit():
            self.finish()
            for _ in range(2):
                snapshot = self.backend.snapshot()
                self.assertEqual(snapshot["runs"][0]["status"], "running")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], "")
            self.assertIn(rid, self.backend._prelaunch_outcomes)

        for _ in range(2):
            run = self.backend.snapshot()["runs"][0]
            self.assertEqual(run["status"], "failure")
            self.assertEqual(run["source"], "unsent_prompt")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertFalse(self.backend._prelaunch_outcomes)
        self.assertFalse(self.backend._draft_recovery)
        notices = [row["text"] for row in self.backend.messages(self.cid) if row["role"] == "system"]
        self.assertEqual(notices.count("Cannot start provider."), 1)

    def test_new_edit_after_terminal_commit_failure_wins_over_recovery(self):
        for draft in ("new draft C", ""):
            with self.subTest(draft=draft):
                self.send_held()
                rid = self.backend.snapshot()["runs"][0]["id"]
                with self.block_history_commit():
                    self.finish()
                    self.assertIn(rid, self.backend._prelaunch_outcomes)

                self.backend.edit(self.cid, draft=draft)
                self.backend.snapshot()
                self.assertEqual(self.backend.run(rid)["status"], "failure")
                self.assertEqual(self.backend.conversation(self.cid)["draft"], draft)

    def test_both_failed_routes_retry_before_restoring_broadcast_draft(self):
        self.backend.edit(self.cid, both=True)
        self.send_held(broadcast=True)
        with self.block_history_commit():
            self.finish("first")
            self.finish("second")
            self.assertEqual(len(self.backend._prelaunch_outcomes), 2)
            self.assertEqual(self.backend.conversation(self.cid)["draft"], "")

        snapshot = self.backend.snapshot()
        self.assertEqual({run["status"] for run in snapshot["runs"]}, {"failure"})
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")
        self.assertFalse(self.backend._prelaunch_outcomes)

    def test_close_retries_before_reopen_can_mark_the_run_unknown(self):
        self.send_held()
        rid = self.backend.snapshot()["runs"][0]["id"]
        with self.block_history_commit():
            self.finish()
            self.assertIn(rid, self.backend._prelaunch_outcomes)

        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.run(rid)["status"], "failure")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "draft B")

    @contextmanager
    def block_history_commit(self):
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as observer:
            observer.execute("BEGIN")
            observer.execute("SELECT id FROM runs").fetchall()
            yield
