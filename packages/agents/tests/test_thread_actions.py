"""Verify reviewed native metadata changes remain separate from chat history."""

from concurrent.futures import CancelledError
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, ConfirmedThreadActionShutdownError, validate_thread_name
from providers import Provider


EXPECTED = "Reviewed title\n2026-12-12T10:20:30Z"


class ThreadActionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.fixture = self.root / "fixture.json"
        self.entered = self.root / "entered"
        self.cancelled = self.root / "cancelled"
        self.release = self.root / "release"
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text('''from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time

root = Path(__file__).parent
fixture = json.loads((root / "fixture.json").read_text(encoding="utf-8"))
request = json.loads(sys.stdin.readline())
if request != fixture["request"]:
    print(json.dumps({"type": "done", "status": "failure"}), flush=True)
    sys.exit()
if fixture.get("reservation_db"):
    with closing(sqlite3.connect(fixture["reservation_db"])) as history:
        row = history.execute("SELECT value FROM preferences WHERE key='native_thread_action'").fetchone()
    assert row is not None
    reservation = json.loads(row[0])
    assert reservation["action"] == request["action"]
    assert reservation["thread"] == request["thread"]
if fixture["mode"] == "descendant":
    import subprocess

    subprocess.Popen(
        [sys.executable, str(root / "descendant.py")],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 3
    while not (root / "descendant-ready").exists():
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.01)
(root / "entered").touch()
if fixture["mode"] == "cancel":
    command = json.loads(sys.stdin.readline())
    if command == {"op": "cancel"}:
        (root / "cancelled").touch()
    while not (root / "release").exists():
        time.sleep(0.005)
    print(json.dumps({"type": "done", "status": "cancelled"}), flush=True)
else:
    for event in fixture["events"]:
        print(json.dumps(event), flush=True)
    if fixture["mode"] == "hold":
        while not (root / "release").exists():
            time.sleep(0.005)
    if fixture["mode"] == "nonzero":
        sys.exit(9)
''', encoding="utf-8")
        self.provider = Provider("fixture", "Fixture", ("thread_actions", "archive_descendants", "read_only"), self.adapter, inspection=("threads", "archived_threads", "models"))
        self.providers = {"fixture": self.provider}
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.addCleanup(self.release.touch)

    def configure(self, action="archive", *, mode="normal", events=None, verify_reservation=False, **fields):
        request = {"v": 1, "op": "thread_action", "action": action, "thread": "native", "expected": EXPECTED, **fields}
        if action == "archive":
            request["include_descendants"] = True
        if events is None:
            events = [{"type": "done", "status": "success", "thread": "native", "id": action}]
        fixture = {"request": request, "mode": mode, "events": events}
        if verify_reservation:
            fixture["reservation_db"] = str(self.state / "history.sqlite3")
        self.fixture.write_text(json.dumps(fixture), encoding="utf-8")

    def wait_file(self, path):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.005)
        self.fail(f"fixture did not reach {path.name}")

    def wait_cleanup(self, turn):
        self.release.touch()
        turn.worker.join(timeout=3)
        self.assertFalse(turn.worker.is_alive(), "metadata worker did not clean up")
        self.assertIsNone(self.backend._active_thread_action)
        self.assertFalse(self.backend.inspections)

    @staticmethod
    def verified_fixture_shutdown():
        """Supply session evidence for child-free protocol fixtures after a clean exit."""
        from turn import Turn

        original_finish = Turn._finish_process

        def finish(turn):
            code = original_finish(turn)
            if turn.request.get("op") in ("thread_action", "skill_setting", "goal_change") and code == 0 and not turn.forced_kill:
                turn.writer_stopped = True
            return code

        return patch.object(Turn, "_finish_process", finish)

    def test_goal_change_requires_review_and_leaves_no_local_objective(self):
        target = replace(self.provider, capabilities=("thread_goal", "goal_changes"),
                         inspection=("threads", "thread_messages"))
        self.providers["fixture"] = target
        request = {
            "v": 1, "op": "goal_change", "action": "save_paused", "thread": "native",
            "expected": "", "confirm_goal": True, "objective": "Review private notes",
            "budget_action": "set", "token_budget": 800,
        }
        arguments = dict(request, reviewed_provider=target)
        del arguments["v"], arguments["op"]

        with self.assertRaisesRegex(ValueError, "cannot safely clear"):
            self.backend.change_goal(
                "fixture", "native", "Reviewed goal", "clear", reviewed_provider=target, confirm_goal=True,
            )

        for override in (
            {"reviewed_provider": self.provider}, {"confirm_goal": 1}, {"action": "active"},
            {"objective": " "}, {"objective": "é" * 1537}, {"objective": "a\u202eb"},
            {"token_budget": True}, {"token_budget": 2 ** 53}, {"budget_action": "remove"},
            {"action": "clear"}, {"thread": ""}, {"expected": None},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                self.backend.change_goal("fixture", **(arguments | override))
        self.assertFalse(self.entered.exists())
        receipt = {"type": "done", "status": "success", "thread": "native", "id": "save_paused"}
        fixture = {"mode": "normal", "request": request, "events": [receipt]}
        self.fixture.write_text(json.dumps(fixture), encoding="utf-8")
        before = list(self.backend.db.iterdump())
        with self.verified_fixture_shutdown():
            self.backend.change_goal("fixture", **arguments).result(timeout=5)
        self.assertEqual(before, list(self.backend.db.iterdump()))

        for invalid in (dict(receipt, id="clear"), dict(receipt, thread="other"), dict(receipt, text="extra")):
            fixture["events"] = [invalid]
            self.fixture.write_text(json.dumps(fixture), encoding="utf-8")
            with self.verified_fixture_shutdown(), self.assertRaisesRegex(ValueError, "not confirmed"):
                self.backend.change_goal("fixture", **arguments).result(timeout=5)
            interrupted = self.backend.snapshot()["uncertain_action"]
            self.assertEqual(interrupted["action"], "save_paused")
            self.assertNotIn(request["objective"], str(interrupted))
            self.backend.confirm_action_stopped(interrupted["id"])

    def test_profile_change_checks_target_consent_and_exact_receipt(self):
        identifier = "setting-" + "a" * 64
        expected = "Example · user · Enabled"
        target = replace(self.provider, capabilities=("skill_settings",))
        self.providers["fixture"] = target
        request = {
            "v": 1, "op": "skill_setting", "id": identifier, "expected": expected,
            "enabled": False, "confirm_profile": True,
        }

        def change(provider, confirmed):
            return self.backend.change_skill_setting(
                "fixture", identifier, expected, enabled=False,
                reviewed_provider=provider, confirm_profile=confirmed,
            )

        with self.assertRaises(ValueError):
            change(self.provider, True)
        with self.assertRaises(ValueError):
            change(target, False)
        self.assertFalse(self.entered.exists())
        receipt = {"type": "done", "status": "success", "id": identifier, "text": "disabled"}
        fixture = {"mode": "normal", "request": request, "events": [receipt]}
        self.fixture.write_text(json.dumps(fixture), encoding="utf-8")
        before = list(self.backend.db.iterdump())
        with self.verified_fixture_shutdown():
            change(target, True).result(timeout=5)
        self.assertEqual(before, list(self.backend.db.iterdump()))

        for invalid in (dict(receipt, text="enabled"), dict(receipt, thread="unrelated")):
            fixture["events"] = [invalid]
            self.fixture.write_text(json.dumps(fixture), encoding="utf-8")
            with self.verified_fixture_shutdown(), self.assertRaisesRegex(ValueError, "not confirmed"):
                change(target, True).result(timeout=5)
            interrupted = self.backend.snapshot()["uncertain_action"]
            self.assertEqual(interrupted["action"], "skill_setting")
            self.assertNotIn(identifier, str(interrupted))
            self.assertNotIn(expected, str(interrupted))
            self.backend.confirm_action_stopped(interrupted["id"])
            self.assertEqual(before, list(self.backend.db.iterdump()))

    def test_skill_change_keeps_exact_receipt_when_shutdown_fails(self):
        target = replace(self.provider, capabilities=("skill_settings",))
        self.providers["fixture"] = target
        identifier = "setting-" + "c" * 64
        expected = "Sample · repo · Disabled"
        request = {
            "v": 1, "op": "skill_setting", "id": identifier, "expected": expected,
            "enabled": True, "confirm_profile": True,
        }
        success = {"type": "done", "status": "success", "id": identifier, "text": "enabled"}
        for receipt, confirmed in (
            (success, True),
            (dict(success, text="disabled"), False),
            (dict(success, thread="unrelated"), False),
        ):
            with self.subTest(receipt=receipt):
                fixture = {"mode": "nonzero", "request": request, "events": [receipt]}
                self.fixture.write_text(json.dumps(fixture), encoding="utf-8")
                future = self.backend.change_skill_setting(
                    "fixture", identifier, expected, enabled=True, reviewed_provider=target, confirm_profile=True,
                )
                with self.assertRaises(ValueError) as error:
                    future.result(timeout=5)
                self.assertEqual(isinstance(error.exception, ConfirmedThreadActionShutdownError), confirmed)
                if confirmed:
                    self.assertIn("Skill change was confirmed", str(error.exception))
                interrupted = self.backend.snapshot()["uncertain_action"]
                with self.assertRaisesRegex(ValueError, "skill change"):
                    self.backend.send(self.cid, "blocked", read_only=True)
                self.backend.confirm_action_stopped(interrupted["id"])

    def test_wire_actions_are_correlated_transient_and_preserve_reviewed_name(self):
        before = "\n".join(self.backend.db.iterdump())
        for action in ("archive", "restore", "rename"):
            with self.subTest(action=action), self.verified_fixture_shutdown():
                fields = {"search": "title", "cursor": "page!cursor"}
                arguments = {"search": " title ", "cursor": "page!cursor"}
                if action == "archive":
                    arguments["include_descendants"] = True
                if action == "rename":
                    fields["name"] = "Reviewed new name"
                    arguments["name"] = fields["name"]
                self.configure(action, **fields)
                result = self.backend.thread_action("fixture", action, "native", EXPECTED, **arguments)
                self.assertIsNone(result.result(timeout=4))
        self.assertEqual("\n".join(self.backend.db.iterdump()), before)
        self.assertFalse((self.state / "provider-fixture").exists())
        self.assertFalse(self.backend.turns)
        self.assertIsNone(self.backend._active_thread_action)

    def test_names_must_already_be_normalized_printable_and_byte_bounded(self):
        for name in (None, "", " ", " leading", "trailing ", "two  spaces", "line\nline", "tab\tname", "bad\x00name", "é" * 129):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_thread_name(name)
        self.assertEqual(validate_thread_name("é" * 128), "é" * 128)
        self.assertEqual(validate_thread_name("Exact reviewed name"), "Exact reviewed name")

    def test_invalid_inputs_are_rejected_before_launch(self):
        cases = [
            ("delete", "native", EXPECTED, {}),
            ("rename", "native", EXPECTED, {}),
            ("archive", "native", EXPECTED, {"name": "not allowed"}),
            ("archive", "../outside", EXPECTED, {}),
            ("archive", "native", "missing timestamp", {}),
            ("archive", "native", "Title\n2026-02-30T10:20:30Z", {}),
            ("archive", "native", "Title\n2026-12-12T10:20:30.000Z", {}),
            ("archive", "native", "é" * 129 + "\n2026-12-12T10:20:30Z", {}),
            ("archive", "native", EXPECTED, {"search": "bad\nquery"}),
            ("archive", "native", EXPECTED, {"cursor": "bad cursor"}),
        ]
        with patch("backend.Turn") as launch:
            for action, thread, expected, arguments in cases:
                with self.subTest(action=action, expected=expected), self.assertRaises(ValueError):
                    self.backend.thread_action(
                        "fixture", action, thread, expected,
                        include_descendants=action == "archive", **arguments,
                    )
            launch.assert_not_called()

    def test_owner_capability_both_lists_live_work_and_uncertain_writer_are_required(self):
        with patch("backend.Turn") as launch:
            for provider in (
                replace(self.provider, capabilities=()),
                replace(self.provider, inspection=("threads",)),
                replace(self.provider, inspection=("archived_threads",)),
            ):
                self.providers["fixture"] = provider
                with self.assertRaises(ValueError):
                    self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            self.providers["fixture"] = self.provider
            self.backend.owner = False
            with self.assertRaises(ValueError):
                self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            self.backend.owner = True
            with self.backend.db:
                run = self.backend.add_run(self.cid, "fixture", "live")
            with self.assertRaises(ValueError):
                self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            with self.backend.db:
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
                self.backend.set_preference("workspace_writer", "uncertain")
            with self.assertRaises(ValueError):
                self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            launch.assert_not_called()

    def test_archive_rejects_thread_bound_to_local_continuation(self):
        with self.backend.db:
            self.backend.db.execute("INSERT INTO threads VALUES (?,?,?,?)", (self.cid, "fixture", False, "native"))
        before = "\n".join(self.backend.db.iterdump())
        with patch("backend.Turn") as launch, self.assertRaisesRegex(ValueError, "local conversation"):
            self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        launch.assert_not_called()
        self.assertEqual("\n".join(self.backend.db.iterdump()), before)

    def test_older_writer_cannot_reserve_archive_of_pending_child(self):
        with self.backend.db:
            run = self.backend.add_run(self.cid, "fixture", "Branch", source="fork", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (run,))
            self.backend.db.execute("""
                INSERT INTO pending_forks (run,attempt,parent_thread) VALUES (?,?,'parent')
            """, (run, "c" * 64))

        def reserve(connection, action, target):
            reservation = json.dumps({"provider": "fixture", "thread": target, "action": action})
            return connection.execute("""
                INSERT OR IGNORE INTO preferences(key,value) VALUES ('native_thread_action',?)
            """, (reservation,)).rowcount

        with closing(sqlite3.connect(self.state / "history.sqlite3")) as older:
            with self.assertRaises(sqlite3.IntegrityError), older:
                reserve(older, "archive", "unknown")
            with self.backend.db:
                self.backend.db.execute("UPDATE pending_forks SET provisional='child' WHERE run=?", (run,))
            with self.assertRaises(sqlite3.IntegrityError), older:
                reserve(older, "archive", "child")
            self.assertEqual(reserve(older, "archive", "unrelated"), 1)
            older.rollback()
            self.assertEqual(reserve(older, "rename", "child"), 1)
            older.rollback()

    def test_archive_requires_resolving_unidentified_fork_for_same_provider(self):
        with self.backend.db:
            run = self.backend.add_run(self.cid, "fixture", "Branch", source="fork", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (run,))
            self.backend.db.execute("""
                INSERT INTO pending_forks (run,attempt,parent_thread) VALUES (?,?,'parent')
            """, (run, "b" * 64))
        with patch("backend.Turn") as launch, self.assertRaisesRegex(ValueError, "no saved child ID"):
            self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        launch.assert_not_called()

        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET provider='other' WHERE id=?", (run,))
        self.configure("archive")
        with self.verified_fixture_shutdown():
            result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            self.assertIsNone(result.result(timeout=4))

    def test_archive_protects_known_child_until_fork_recovery(self):
        with self.backend.db:
            run = self.backend.add_run(self.cid, "fixture", "Branch", source="fork", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (run,))
            self.backend.db.execute("""
                INSERT INTO pending_forks (run,attempt,parent_thread,provisional)
                VALUES (?,?,'parent','child')
            """, (run, "a" * 64))

        with patch("backend.Turn") as launch, self.assertRaisesRegex(ValueError, "local conversation"):
            self.backend.thread_action("fixture", "archive", "child", EXPECTED, include_descendants=True)
        launch.assert_not_called()

        self.configure("archive")
        with self.verified_fixture_shutdown():
            result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            self.assertIsNone(result.result(timeout=4))

    def test_action_exclusivity_lasts_until_native_cleanup(self):
        from turn import Turn

        done_read = threading.Event()

        def create_turn(*args, **kwargs):
            turn = Turn(*args, **kwargs)
            original_line = turn._line

            def line(final=False):
                if final:
                    # The valid done frame has already returned from _read.
                    done_read.set()
                return original_line(final)

            turn._line = line
            return turn

        self.configure(mode="hold")
        with patch("backend.Turn", side_effect=create_turn):
            result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        self.assertTrue(done_read.wait(timeout=3), "worker did not read the done frame")
        turn = self.backend.inspections[result]
        self.assertTrue(turn.completion_received)
        for read_only in (False, True):
            with self.subTest(read_only=read_only), self.assertRaises(ValueError):
                self.backend.send(self.cid, "new prompt", read_only=read_only)
        with self.assertRaises(ValueError):
            self.backend.thread_action("fixture", "restore", "other", EXPECTED)
        self.assertFalse(result.done())
        with self.verified_fixture_shutdown():
            self.release.touch()
            self.assertIsNone(result.result(timeout=4))
        self.wait_cleanup(turn)
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_interrupted_action_backup_requires_owner_reconciliation_without_replay(self):
        for action in ("archive", "restore", "rename"):
            with self.subTest(action=action):
                for marker in (self.entered, self.cancelled, self.release):
                    marker.unlink(missing_ok=True)
                arguments = {}
                if action == "archive":
                    arguments["include_descendants"] = True
                elif action == "rename":
                    arguments["name"] = "Reviewed replacement title"
                self.configure(action, mode="cancel", verify_reservation=True, **arguments)
                result = self.backend.thread_action("fixture", action, "native", EXPECTED, **arguments)
                self.wait_file(self.entered)
                turn = self.backend.inspections[result]
                self.assertTrue(turn.dispatch_started)
                raw_reservation = self.backend.preference("native_thread_action")
                reservation = json.loads(raw_reservation)
                self.assertEqual(set(reservation), {"id", "provider", "action", "thread", "started", "include_descendants"})
                self.assertTrue(reservation["id"])
                self.assertEqual(reservation["provider"], "fixture")
                self.assertEqual(reservation["action"], action)
                self.assertEqual(reservation["thread"], "native")
                self.assertIs(reservation["include_descendants"], action == "archive")
                self.assertTrue(reservation["started"])
                self.assertEqual(self.backend.snapshot()["uncertain_action"], {})
                with self.assertRaises(ValueError):
                    self.backend.confirm_action_stopped(reservation["id"])
                self.assertEqual(self.backend.preference("native_thread_action"), raw_reservation)

                backup_state = self.root / ("interrupted-" + action)
                backup_state.mkdir(mode=0o700)
                with self.backend.lock, closing(sqlite3.connect(backup_state / "history.sqlite3")) as destination:
                    self.backend.db.backup(destination)
                with patch("backend.Turn") as launch:
                    observer = Backend(self.workspace, backup_state, self.providers, owner=False)
                    try:
                        self.assertEqual(observer.snapshot()["uncertain_action"], {})
                        with self.assertRaises(ValueError):
                            observer.confirm_action_stopped(reservation["id"])
                        self.assertEqual(observer.preference("native_thread_action"), raw_reservation)
                    finally:
                        observer.close()
                        observer.wait_closed()

                    replacement = Backend(self.workspace, backup_state, self.providers)
                    try:
                        self.assertEqual(replacement.snapshot()["uncertain_action"], reservation)
                        self.assertFalse(replacement.snapshot()["runs"])
                        for read_only in (False, True):
                            with self.subTest(read_only=read_only), self.assertRaises(ValueError):
                                replacement.send(self.cid, "new prompt", read_only=read_only)
                        with self.assertRaises(ValueError):
                            replacement.thread_action("fixture", "restore", "other", EXPECTED)
                        for stale_id in ("", "stale-action"):
                            with self.subTest(stale_id=stale_id), self.assertRaises(ValueError):
                                replacement.confirm_action_stopped(stale_id)
                        self.assertEqual(replacement.snapshot()["uncertain_action"], reservation)
                        replacement.confirm_action_stopped(reservation["id"])
                        self.assertEqual(replacement.snapshot()["uncertain_action"], {})
                        self.assertFalse(replacement.preference("native_thread_action"))
                        self.assertFalse(replacement.snapshot()["runs"])
                        self.assertEqual(replacement.messages(self.cid), [])
                        with replacement.lock:
                            replacement._reserve(1)
                        with self.assertRaises(ValueError):
                            replacement.confirm_action_stopped(reservation["id"])
                        launch.assert_not_called()
                    finally:
                        replacement.close()
                        replacement.wait_closed()
                    reopened = Backend(self.workspace, backup_state, self.providers)
                    try:
                        self.assertEqual(reopened.snapshot()["uncertain_action"], {})
                        self.assertFalse(reopened.preference("native_thread_action"))
                        self.assertFalse(reopened.snapshot()["runs"])
                        launch.assert_not_called()
                    finally:
                        reopened.close()
                        reopened.wait_closed()
                self.assertTrue(result.cancel())
                self.wait_file(self.cancelled)
                self.assertEqual(self.backend.preference("native_thread_action"), raw_reservation)
                self.wait_cleanup(turn)
                self.assertEqual(self.backend.snapshot()["uncertain_action"], reservation)
                self.backend.confirm_action_stopped(reservation["id"])
                self.assertFalse(self.backend.preference("native_thread_action"))
                self.assertEqual(self.backend.snapshot()["uncertain_action"], {})

    def test_failure_to_persist_action_barrier_prevents_dispatch(self):
        self.backend.db.execute("""
            CREATE TRIGGER reject_action_reservation BEFORE INSERT ON preferences
            WHEN NEW.key='native_thread_action'
            BEGIN SELECT RAISE(ABORT, 'cannot save action barrier'); END
        """)
        try:
            with patch("backend.Turn") as create_turn, patch("backend.threading.Timer") as create_timer:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot save action barrier"):
                    self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
                create_turn.return_value.worker.start.assert_not_called()
                create_timer.return_value.start.assert_not_called()
            self.assertFalse(self.entered.exists())
            self.assertFalse(self.backend.preference("native_thread_action"))
            self.assertIsNone(self.backend._active_thread_action)
            self.assertFalse(self.backend.inspections)
        finally:
            self.backend.db.execute("DROP TRIGGER reject_action_reservation")

    def test_confirmed_action_survives_failed_barrier_cleanup_until_explicit_clear(self):
        self.configure(mode="hold", verify_reservation=True)
        result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        self.wait_file(self.entered)
        turn = self.backend.inspections[result]
        raw_reservation = self.backend.preference("native_thread_action")
        reservation = json.loads(raw_reservation)
        self.backend.db.execute("""
            CREATE TRIGGER reject_action_cleanup BEFORE DELETE ON preferences
            WHEN OLD.key='native_thread_action'
            BEGIN SELECT RAISE(ABORT, 'cannot clear action barrier'); END
        """)
        try:
            with self.verified_fixture_shutdown():
                self.release.touch()
                self.assertIsNone(result.result(timeout=4), "local cleanup failure changed the confirmed provider outcome")
            self.wait_cleanup(turn)
            self.assertEqual(self.backend.preference("native_thread_action"), raw_reservation)
            self.assertEqual(self.backend.snapshot()["uncertain_action"], reservation)
            for read_only in (False, True):
                with self.subTest(read_only=read_only), self.assertRaises(ValueError):
                    self.backend.send(self.cid, "new prompt", read_only=read_only)
            with self.assertRaises(ValueError):
                self.backend.thread_action("fixture", "restore", "other", EXPECTED)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "cannot clear action barrier"):
                self.backend.confirm_action_stopped(reservation["id"])
            self.assertEqual(self.backend.preference("native_thread_action"), raw_reservation)
        finally:
            self.backend.db.execute("DROP TRIGGER reject_action_cleanup")
        self.backend.confirm_action_stopped(reservation["id"])
        self.assertFalse(self.backend.preference("native_thread_action"))
        self.assertEqual(self.backend.snapshot()["uncertain_action"], {})
        self.assertFalse(self.backend.snapshot()["runs"])

    def verify_pause_after_restart(self):
        reservation = self.backend.snapshot()["uncertain_action"]
        self.assertEqual(reservation["thread"], "native")
        with self.assertRaisesRegex(ValueError, "previous native thread change"):
            self.backend.send(self.cid, "blocked", read_only=True)
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.assertEqual(self.backend.snapshot()["uncertain_action"], reservation)
        with self.assertRaisesRegex(ValueError, "previous native thread change"):
            self.backend.thread_action("fixture", "restore", "other", EXPECTED)
        self.backend.confirm_action_stopped(reservation["id"])
        self.assertFalse(self.backend.snapshot()["uncertain_action"])

    def test_success_must_match_identity_and_other_events_cannot_confirm_action(self):
        for events in (
            [{"type": "done", "status": "success", "thread": "other", "id": "archive"}],
            [{"type": "done", "status": "success", "thread": "native", "id": "restore"}],
            [{"type": "option", "id": "native", "text": "not an action receipt"}],
            [{"type": "done", "status": "unknown"}],
            [{"type": "done", "status": "cancelled"}],
        ):
            with self.subTest(events=events):
                self.configure(events=events)
                result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
                with self.assertRaisesRegex(ValueError, "Refresh"):
                    result.result(timeout=4)
                self.assertIsNone(self.backend._active_thread_action)
                self.verify_pause_after_restart()
        self.configure(events=[{"type": "done", "status": "failure"}])
        with self.verified_fixture_shutdown(), self.assertRaisesRegex(ValueError, "before dispatch"):
            self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True).result(timeout=4)

        self.assertFalse(self.backend.snapshot()["uncertain_action"])

    def test_failed_receipt_with_nonzero_exit_keeps_shutdown_unconfirmed(self):
        self.configure(mode="nonzero", events=[{"type": "done", "status": "failure"}])
        result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        with self.assertRaisesRegex(ValueError, "shutdown was not confirmed"):
            result.result(timeout=4)
        self.verify_pause_after_restart()

    def test_cancel_keeps_exclusivity_until_cleanup_and_read_only_inspect_remains_available(self):
        self.configure(mode="cancel")
        result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        self.wait_file(self.entered)
        turn = self.backend.inspections[result]
        self.assertTrue(result.cancel())
        self.wait_file(self.cancelled)
        with self.assertRaises(CancelledError):
            result.result()
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "read-only prompt", read_only=True)
        self.fixture.write_text(json.dumps({
            "request": {"v": 1, "op": "inspect", "section": "models"},
            "mode": "normal", "events": [{"type": "done", "status": "success"}],
        }), encoding="utf-8")
        self.assertEqual(self.backend.inspect("fixture", "models").result(timeout=4), [])
        self.wait_cleanup(turn)
        self.verify_pause_after_restart()

    def test_timeout_requires_refresh_without_releasing_cleanup_ownership(self):
        callbacks = []
        real_timer = threading.Timer

        class ManualTimer:
            daemon = True

            def __init__(self, callback):
                callbacks.append(callback)

            def start(self):
                pass

            def cancel(self):
                pass

        def timer(seconds, callback):
            if seconds > 100:
                return ManualTimer(callback)
            return real_timer(seconds, callback)

        self.configure(mode="cancel")
        with patch("backend.threading.Timer", side_effect=timer):
            result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            self.wait_file(self.entered)
            turn = self.backend.inspections[result]
            callbacks[0]()
            with self.assertRaisesRegex(ValueError, "timed out.*Refresh"):
                result.result(timeout=1)
            with self.assertRaises(ValueError):
                self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            self.wait_file(self.cancelled)
            self.wait_cleanup(turn)
        self.verify_pause_after_restart()

    def test_close_cancels_metadata_action_and_retains_owner_until_cleanup(self):
        self.configure(mode="cancel")
        result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        self.wait_file(self.entered)
        turn = self.backend.inspections[result]
        self.assertTrue(turn.dispatch_started)
        owner_released = threading.Event()

        def wait_owner():
            self.backend.wait_closed()
            owner_released.set()

        waiter = threading.Thread(target=wait_owner, daemon=True)
        with patch("backend.INSPECTION_CLOSE_SECONDS", 0.05), patch.object(turn, "kill"):
            try:
                self.backend.close()
                self.assertTrue(result.cancelled())
                self.wait_file(self.cancelled)
                waiter.start()
                waiter.join(timeout=0.05)
                self.assertFalse(owner_released.is_set(), "workspace owner released before the dispatched action exited")
            finally:
                self.release.touch()
                if waiter.ident is not None:
                    waiter.join(timeout=3)
            self.assertTrue(owner_released.is_set(), "workspace owner did not release after cleanup")
        self.wait_cleanup(turn)

    def test_worker_start_failure_before_launch_releases_action_slot(self):
        from turn import Turn

        def create_turn(*args, **kwargs):
            turn = Turn(*args, **kwargs)

            def unavailable():
                raise RuntimeError("fixture cannot start worker")

            turn.worker.start = unavailable
            return turn

        with patch("backend.Turn", side_effect=create_turn), self.assertRaisesRegex(ValueError, "Could not start"):
            self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        self.assertIsNone(self.backend._active_thread_action)
        self.assertFalse(self.backend.inspections)
        self.assertFalse(self.entered.exists())

    def test_late_worker_start_failure_keeps_slot_until_actual_cleanup(self):
        from turn import Turn

        self.configure(mode="cancel")

        def create_turn(*args, **kwargs):
            turn = Turn(*args, **kwargs)
            original_start = turn.worker.start

            def started_then_failed():
                original_start()
                self.wait_file(self.entered)
                raise RuntimeError("worker.start failed after launching")

            turn.worker.start = started_then_failed
            return turn

        with patch("backend.Turn", side_effect=create_turn):
            result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        turn = self.backend.inspections[result]
        with self.assertRaisesRegex(ValueError, "startup.*Refresh"):
            result.result(timeout=1)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "read-only prompt", read_only=True)
        self.wait_file(self.cancelled)
        self.wait_cleanup(turn)

    def test_archive_requires_explicit_descendant_confirmation_and_capability(self):
        with patch("backend.Turn") as launch:
            with self.assertRaises(ValueError):
                self.backend.thread_action("fixture", "archive", "native", EXPECTED)
            for value in (False, None, 0, 1, "true"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=value)
            self.providers["fixture"] = replace(self.provider, capabilities=("thread_actions", "read_only"))
            with self.assertRaisesRegex(ValueError, "descendant archiving"):
                self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
            for action in ("restore", "rename"):
                arguments = {"name": "New title"} if action == "rename" else {}
                with self.subTest(action=action), self.assertRaises(ValueError):
                    self.backend.thread_action("fixture", action, "native", EXPECTED, include_descendants=True, **arguments)
            launch.assert_not_called()

    def test_non_archive_does_not_require_archive_capability_or_send_flag(self):
        self.providers["fixture"] = replace(self.provider, capabilities=("thread_actions", "read_only"))
        for action in ("restore", "rename"):
            arguments = {"name": "New title"} if action == "rename" else {}
            self.configure(action, **arguments)
            with self.verified_fixture_shutdown():
                result = self.backend.thread_action(
                    "fixture", action, "native", EXPECTED, include_descendants=False, **arguments,
                )
                self.assertIsNone(result.result(timeout=4))

    @unittest.skipUnless(sys.platform == "linux", "Linux private session verification")
    def test_clean_adapter_exit_does_not_release_action_with_live_session_member(self):
        (self.root / "descendant.py").write_text("""import os
from pathlib import Path
import time

root = Path(__file__).parent
os.setpgrp()
(root / "descendant-ready").touch()
deadline = time.monotonic() + 10
while not (root / "release").exists() and time.monotonic() < deadline:
    time.sleep(0.01)
(root / "descendant-finished").touch()
""", encoding="utf-8")
        self.configure(mode="descendant")
        result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        try:
            with self.assertRaises(ConfirmedThreadActionShutdownError):
                result.result(timeout=5)
            self.assertTrue((self.root / "descendant-ready").exists())
            self.assertFalse((self.root / "descendant-finished").exists())
            self.assertTrue(self.backend.snapshot()["uncertain_action"])
            with self.assertRaisesRegex(ValueError, "previous native thread change"):
                self.backend.send(self.cid, "blocked", read_only=True)
        finally:
            self.release.touch()
            self.wait_file(self.root / "descendant-finished")
        self.verify_pause_after_restart()

    def test_unavailable_session_evidence_requires_explicit_reconciliation(self):
        self.configure("restore")
        with patch("turn.session_drained", return_value=False):
            result = self.backend.thread_action("fixture", "restore", "native", EXPECTED)
            with self.assertRaises(ConfirmedThreadActionShutdownError):
                result.result(timeout=4)
        self.verify_pause_after_restart()

    def test_confirmed_action_with_nonzero_exit_has_distinct_shutdown_error(self):
        self.configure(mode="nonzero")
        result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
        with self.assertRaisesRegex(ConfirmedThreadActionShutdownError, "change was confirmed.*shutdown.*Refresh"):
            result.result(timeout=4)
        self.assertIsNone(self.backend._active_thread_action)
        self.verify_pause_after_restart()

    def test_nonzero_exit_requires_exact_receipt_and_no_extra_events_for_confirmation(self):
        for events in (
            [{"type": "done", "status": "success", "thread": "other", "id": "archive"}],
            [{"type": "done", "status": "success", "thread": "native", "id": "restore"}],
            [
                {"type": "done", "status": "success", "thread": "native", "id": "archive"},
                {"type": "option", "id": "extra", "text": "unexpected trailing frame"},
            ],
        ):
            with self.subTest(events=events):
                self.configure(mode="nonzero", events=events)
                result = self.backend.thread_action("fixture", "archive", "native", EXPECTED, include_descendants=True)
                with self.assertRaises(ValueError) as error:
                    result.result(timeout=4)
                self.assertNotIsInstance(error.exception, ConfirmedThreadActionShutdownError)
                self.verify_pause_after_restart()
