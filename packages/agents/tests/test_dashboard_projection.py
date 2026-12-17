"""Dashboard polling must not read private chat content from SQLite."""

from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

from backend import Backend


class DashboardProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        self.backend = Backend(workspace, root / "state", {})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.draft = "a" * 65536
        self.backend.edit(self.cid, draft=self.draft)
        with self.backend.db as db:
            db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective, approval_text, input, run_tokens)
                VALUES ('r', ?, 'fake', 'approval', '', 'private', 'private', 17, 101)
            """, (self.cid,))

    def test_chat_refresh_limits_drafts_to_the_current_and_requested_conversations(self):
        other = self.backend.create()
        archived = self.backend.create()
        self.backend.edit(other, draft="Other draft")
        self.backend.edit(archived, draft="Archived draft", archived=True)
        with self.backend.db as db:
            db.execute("UPDATE conversations SET updated=1")
            db.execute("UPDATE conversations SET updated=2 WHERE id=?", (archived,))

        full = self.backend.snapshot()["conversations"]
        self.assertEqual([row["id"] for row in full], [archived, self.cid, other])

        def check(current, requested, expected):
            snapshot = self.backend.snapshot(draft_targets=(current, requested))
            rows = snapshot["conversations"]
            self.assertEqual([row["id"] for row in rows if "draft" in row], expected)
            for row, original in zip(rows, full, strict=True):
                fields = original.copy()
                if original["id"] not in expected:
                    del fields["draft"]
                self.assertEqual(row, fields)

        check(None, None, [self.cid])
        check("deleted", other, [self.cid, other])
        check(other, "removed", [other])
        check(other, archived, [archived, other])
        check(archived, archived, [archived])
        self.assertEqual(self.backend.snapshot()["conversations"], full)

    def test_chat_refresh_keeps_worker_objectives_and_approval_scope_without_lead_prompts(self):
        other = self.backend.create()
        with self.backend.db as db:
            db.execute("UPDATE runs SET approval_text='Review this change' WHERE id='r'")
            db.executemany("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'fake', ?, ?, ?)
            """, (
                ("worker", self.cid, "running", "r", "Check the results"),
                ("completed", other, "success", "", "Other private prompt"),
                ("finished-worker", other, "success", "completed", "Review the edits"),
            ))

        full = self.backend.snapshot()["runs"]
        prompts = [run["objective"] for run in full if not run["parent"]]
        self.assertEqual(prompts, ["private", "Other private prompt"])
        for targets in ((None, None), (self.cid, other), (other, None)):
            with self.subTest(targets=targets):
                projected = self.backend.snapshot(draft_targets=targets)["runs"]
                for run, original in zip(projected, full, strict=True):
                    expected = original.copy()
                    if not original["parent"]:
                        expected["objective"] = None
                    self.assertEqual(run, expected)
        self.assertEqual(self.backend.snapshot()["runs"], full)

    def test_saved_filters_are_scoped_to_one_view_and_one_workspace(self):
        state = self.backend.state
        observer = Backend(self.backend.workspace, state, {}, owner=False)
        self.addCleanup(observer.close)
        observer.save_dashboard_filters("active", "codex", "workers")
        observer.save_dashboard_filters("attention", None, "waiting")
        observer.save_dashboard_filters("recent", "claude", None)
        reopened = Backend(self.backend.workspace, state, {}, owner=False)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.dashboard_filters("active"), ("codex", "workers"))
        self.assertEqual(reopened.dashboard_filters("attention"), (None, "waiting"))
        self.assertEqual(reopened.dashboard_filters("recent"), ("claude", None))
        self.assertEqual(self.backend.take_focus(), "")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], self.draft)
        other = state.parent / "second-workspace"
        other.mkdir()
        separate = Backend(other, state.parent / "second-state", {}, owner=False)
        self.addCleanup(separate.close)
        self.assertEqual(separate.dashboard_filters("active"), (None, None))
        reopened.save_dashboard_filters("active", None, None)
        self.assertEqual(observer.dashboard_filters("active"), (None, None))
        self.assertEqual(observer.dashboard_filters("recent"), ("claude", None))

    def test_invalid_or_busy_filter_updates_preserve_the_previous_choice(self):
        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.close)
        observer.save_dashboard_filters("attention", "claude", "paused")
        for view, provider, activity in (
            ("attention", False, None),
            ("attention", None, []),
            ("recent", "codex", "workers"),
            ("attention", "private text", "waiting"),
            ("active", "codex", "idle"),
            ("workspace_writer", "claude", "waiting"),
        ):
            with self.subTest(view=view), self.assertRaises(ValueError):
                observer.save_dashboard_filters(view, provider, activity)
        timeout = observer.db.execute("PRAGMA busy_timeout").fetchone()[0]
        with self.backend.db:
            self.backend.db.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                observer.save_dashboard_filters("attention", None, None)
        self.assertEqual(observer.db.execute("PRAGMA busy_timeout").fetchone()[0], timeout)
        self.assertEqual(observer.dashboard_filters("attention"), ("claude", "paused"))
        with self.backend.db:
            self.backend.set_preference("dashboard_filters.attention", "private text/obsolete")
        self.assertEqual(observer.dashboard_filters("attention"), (None, None))

    def test_activity_uses_only_metadata_and_chat_keeps_draft(self):
        reads = set()

        def observe(action, table, column, database, origin):
            if action == sqlite3.SQLITE_READ:
                reads.add((table, column))
            return sqlite3.SQLITE_OK

        self.backend.db.set_authorizer(observe)
        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        self.assertIn(("conversations", "id"), reads)
        self.assertIn(("runs", "status"), reads)
        self.assertNotIn(("conversations", "draft"), reads)
        self.assertNotIn(("conversations", "title"), reads)
        self.assertNotIn(("runs", "objective"), reads)
        self.assertNotIn(("runs", "approval_text"), reads)
        self.assertEqual(snapshot["runs"][0]["input"], 17)
        self.assertEqual(snapshot["runs"][0]["run_tokens"], 101)
        self.assertEqual(snapshot["conversations"][0]["id"], self.cid)
        self.assertEqual(self.backend.snapshot()["conversations"][0]["draft"], self.draft)

    def test_activity_only_loads_chats_with_visible_tasks_and_deduplicates_workers(self):
        for _ in range(30):
            self.backend.create()
        other = self.backend.create()
        self.backend.edit(self.cid, title="Worker chat")
        with self.backend.db as db:
            db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective,
                                  cached_input, reasoning_output, context_window, cost_usd_micros)
                VALUES ('worker', ?, 'fake', 'question', 'r', 'private', 0, 5, 2000, 0)
            """, (self.cid,))
            db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES ('failed', ?, 'fake', 'failure', '', 'private')
            """, (other,))

        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=True)
        self.assertCountEqual([row["id"] for row in snapshot["conversations"]], [self.cid, other])
        chat = next(row for row in snapshot["conversations"] if row["id"] == self.cid)
        self.assertEqual(chat["title"], "Worker chat")
        worker, lead, failed = snapshot["runs"]
        self.assertEqual(worker["worker_number"], 1)
        self.assertEqual(worker["cached_input"], 0)
        self.assertEqual(worker["reasoning_output"], 5)
        self.assertEqual(worker["context_window"], 2000)
        self.assertEqual(worker["cost_usd_micros"], 0)
        self.assertIsNone(lead["cost_usd_micros"])
        self.assertEqual(failed["id"], "failed")
        self.assertNotIn("Worker chat", str(snapshot["runs"]))

    def test_worker_counts_include_filtered_siblings_only_on_the_same_lead_turn(self):
        other = self.backend.create()
        insert = """
            INSERT INTO runs (id, conversation, provider, status, parent, objective)
            VALUES (?, ?, 'fake', ?, ?, 'private objective')
        """
        with self.backend.db as db:
            db.executemany(insert, [
                ("done", self.cid, "success", "r"),
                ("stopped", self.cid, "cancelled", "r"),
                ("lost", self.cid, "unknown", "r"),
                ("error", self.cid, "failure", "r"),
                ("waiting", self.cid, "question", "r"),
                ("stopping", self.cid, "cancelling", "r"),
                ("deciding", self.cid, "approval", "r"),
                ("working", self.cid, "running", "r"),
                ("other-turn", self.cid, "success", "earlier"),
                ("other-chat", other, "approval", "r"),
            ])
            db.executemany(insert, (
                (f"recent-{number}", self.cid, "failure", "") for number in range(100)
            ))
        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        runs = {row["id"]: row for row in snapshot["runs"]}
        self.assertNotIn("lost", runs)
        self.assertNotIn("error", runs)
        self.assertNotIn("worker_counts", runs["r"])
        self.assertNotIn("private objective", str(snapshot))
        for worker in ("waiting", "stopping", "deciding", "working"):
            self.assertEqual(runs[worker]["worker_counts"], {
                "success": 1, "failure": 1, "unknown": 1, "cancelled": 1, "active": 4,
            })
            self.assertEqual(runs[worker]["active_worker_counts"], {
                "question": 1, "cancelling": 1, "approval": 1, "running": 1,
            })
            self.assertNotIn("sibling_outcomes", runs[worker])

    def test_activity_refresh_skips_old_history_and_merges_the_newest_alerts(self):
        db = self.backend.db
        insert = """
            INSERT INTO runs (id, conversation, provider, status, parent, objective)
            VALUES (?, ?, 'fake', ?, '', '')
        """
        with db:
            db.executemany(insert, ((f"old-{index}", self.cid, "success") for index in range(10_000)))

        for phase in ("success", "alerts"):
            if phase == "alerts":
                with db:
                    db.executemany(insert, (
                        (f"alert-{index}", self.cid, "failure" if index % 2 else "unknown")
                        for index in range(10_000)
                    ))

            # Count SQLite work instead of timing a particular machine. A
            # scan of either history exceeds this budget by a wide margin.
            db.set_progress_handler(lambda: 1, 100_000)
            try:
                snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
            finally:
                db.set_progress_handler(None, 0)
            expected = ["r"]
            if phase == "alerts":
                expected.extend(f"alert-{index}" for index in range(9999, 9899, -1))
            self.assertEqual([run["id"] for run in snapshot["runs"]], expected)

    def test_archived_alerts_do_not_slow_refresh_or_focus_revalidation(self):
        archived = self.backend.create()
        self.backend.edit(archived, archived=True)
        db = self.backend.db
        with db:
            db.execute("UPDATE runs SET status='failure' WHERE id='r'")
            db.executemany("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'fake', ?, '', '')
            """, (
                (f"hidden-{index}", archived, "unknown" if index % 2 else "failure")
                for index in range(10000)
            ))
        revision = self.backend.run("r")["status_revision"]
        db.set_progress_handler(lambda: 1, 50000)
        try:
            snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
            self.assertEqual([run["id"] for run in snapshot["runs"]], ["r"])
            self.assertTrue(self.backend.matches_alert(self.cid, "r", revision))
        finally:
            db.set_progress_handler(None, 0)

        self.backend.edit(archived, archived=False)
        self.assertFalse(self.backend.matches_alert(self.cid, "r", revision))
        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        self.assertEqual(len(snapshot["runs"]), 100)
        self.assertEqual(snapshot["runs"][0]["id"], "hidden-9999")
        self.backend.edit(archived, archived=True)
        self.assertTrue(self.backend.matches_alert(self.cid, "r", revision))

    def test_request_filters_are_saved_separately_and_follow_live_requests(self):
        self.backend.save_dashboard_filters("active", "fake", "approval")
        self.backend.save_dashboard_filters("attention", None, "question")
        self.backend.save_dashboard_filters("recent", None, "approval")
        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.close)
        self.assertEqual(observer.dashboard_filters("active"), ("fake", "approval"))
        self.assertEqual(observer.dashboard_filters("attention"), (None, "question"))
        self.assertEqual(observer.dashboard_filters("recent"), (None, "approval"))

        with self.backend.db as db:
            db.executemany("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'peer', ?, 'r', 'private')
            """, [("older", self.cid, "question"), ("newer", self.cid, "success")])
        for status, approvals, questions in (
            ("approval", 1, 1),
            ("question", 0, 2),
            ("success", 0, 1),
        ):
            with self.backend.db as db:
                db.execute("UPDATE runs SET status=? WHERE id='r'", (status,))
            snapshot = observer.dashboard_snapshot(recent=True, show_titles=False)
            chat, = snapshot["conversations"]
            self.assertEqual(chat["approval_count"], approvals)
            self.assertEqual(chat["question_count"], questions)
            self.assertEqual(chat["waiting_count"], approvals + questions)
            self.assertEqual(chat["latest_run"]["status"], "success")
            self.assertNotIn("private", str(snapshot))
        self.assertEqual(self.backend.take_focus(), "")

    def test_recent_reads_only_latest_run_metadata_and_scopes_workers_to_the_chat(self):
        other = self.backend.create()
        db = self.backend.db
        with db:
            db.executemany("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'fake', 'success', '', 'private')
            """, ((f"old-{index}", self.cid) for index in range(10_000)))
            db.executemany("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective, input, output)
                VALUES (?, ?, 'helper', ?, 'r', 'private', 0, NULL)
            """, [
                ("unrelated", other, "failure"),
                ("first", self.cid, "success"),
                ("latest", self.cid, "question"),
            ])
        reads = set()

        def observe(action, table, column, database, origin):
            if action == sqlite3.SQLITE_READ:
                reads.add((table, column))
            return sqlite3.SQLITE_OK

        db.set_authorizer(observe)
        db.set_progress_handler(lambda: 1, 100_000)
        try:
            snapshot = self.backend.dashboard_snapshot(recent=True, show_titles=False)
        finally:
            db.set_progress_handler(None, 0)
            db.set_authorizer(None)
        self.assertEqual(snapshot["runs"], [])
        chat = next(row for row in snapshot["conversations"] if row["id"] == self.cid)
        latest = chat["latest_run"]
        self.assertEqual((chat["active_count"], chat["waiting_count"]), (2, 2))
        unrelated = next(row for row in snapshot["conversations"] if row["id"] == other)
        self.assertEqual((unrelated["active_count"], unrelated["waiting_count"]), (0, 0))
        self.assertEqual(latest["worker_number"], 2)
        self.assertEqual(latest["worker_counts"], {"success": 1, "active": 1})
        self.assertEqual(latest["active_worker_counts"], {"question": 1})
        self.assertEqual((latest["provider"], latest["status"]), ("helper", "question"))
        self.assertEqual(latest["input"], 0)
        self.assertIsNone(latest["output"])
        self.assertNotIn("private", str(snapshot))
        for field in ("draft", "title"):
            self.assertNotIn(("conversations", field), reads)
        for field in ("objective", "approval_text", "thread"):
            self.assertNotIn(("runs", field), reads)
        self.assertFalse(any(table == "messages" for table, _ in reads))

    def test_unsent_filter_is_saved_only_for_views_with_delivery_history(self):
        self.backend.save_dashboard_filters("attention", "claude", "unsent")
        self.backend.save_dashboard_filters("recent", "codex", "unsent")
        self.backend.save_dashboard_filters("active", None, "workers")
        with self.assertRaises(ValueError):
            self.backend.save_dashboard_filters("active", None, "unsent")

        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.close)
        self.assertEqual(observer.dashboard_filters("attention"), ("claude", "unsent"))
        self.assertEqual(observer.dashboard_filters("recent"), ("codex", "unsent"))
        self.assertEqual(observer.dashboard_filters("active"), (None, "workers"))

    def test_delivery_flag_is_limited_to_confirmed_non_delivery_without_prompt_access(self):
        def restrict(action, table, column, database, origin):
            if action == sqlite3.SQLITE_READ and (
                table == "messages" or column in ("objective", "approval_text", "draft", "title", "thread")
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db = self.backend.db
        db.set_authorizer(restrict)
        self.addCleanup(db.set_authorizer, None)
        sources = (
            "unsent_worker", "unsent_summary", "unsent_prompt", "unsent_compact",
            "worker", "summary", "prompt", "legacy",
        )
        for source in sources:
            with self.subTest(source=source):
                with db:
                    db.execute("UPDATE runs SET status='failure', source=? WHERE id='r'", (source,))
                alert = self.backend.dashboard_snapshot(recent=False, show_titles=False)["runs"][0]
                recent = self.backend.dashboard_snapshot(recent=True, show_titles=False)["conversations"][0]
                for run in (alert, recent["latest_run"]):
                    self.assertEqual(bool(run.get("unsent")), source.startswith("unsent_"))
                    self.assertNotIn("source", run)
                    self.assertNotIn("private", str(run))

    def test_recent_refresh_and_link_checks_stay_bounded_with_tied_timestamps(self):
        db = self.backend.db
        with db:
            db.execute("UPDATE conversations SET updated=0 WHERE id=?", (self.cid,))
            db.executemany("""
                INSERT INTO conversations (id, title, updated, lead, archived)
                VALUES (?, 'Private title', 1, 'fake', ?)
            """, ((f"chat-{number}", number % 2) for number in range(10_000)))

        expected = [f"chat-{number}" for number in range(9998, 9958, -2)]
        db.set_progress_handler(lambda: 1, 50_000)
        try:
            snapshot = self.backend.dashboard_snapshot(recent=True, show_titles=False)
            rows = snapshot["conversations"]
            self.assertEqual([row["id"] for row in rows], expected)
            self.assertTrue(all("title" not in row for row in rows))
            last = rows[-1]
            self.assertTrue(self.backend.matches_recent_link(last["id"], last["routing_revision"]))
            with db:
                db.execute("UPDATE conversations SET archived=0 WHERE id='chat-9999'")
            self.assertFalse(self.backend.matches_recent_link(last["id"], last["routing_revision"]))
            refreshed = self.backend.dashboard_snapshot(recent=True, show_titles=True)
            self.assertEqual([row["id"] for row in refreshed["conversations"]], ["chat-9999", *expected[:-1]])
        finally:
            db.set_progress_handler(None, 0)

    def test_recent_only_reads_visible_conversations(self):
        for _ in range(21):
            self.backend.create()
        archived = self.backend.create()
        self.backend.edit(archived, archived=True)
        snapshot = self.backend.dashboard_snapshot(recent=True, show_titles=True)
        self.assertEqual(snapshot["runs"], [])
        rows = snapshot["conversations"]
        self.assertEqual(len(rows), 20)
        self.assertNotIn(archived, {row["id"] for row in rows})
        self.assertNotIn(self.cid, {row["id"] for row in rows})
        self.assertTrue(all("title" in row and "draft" not in row for row in rows))

    def test_reserved_file_edit_links_to_the_successful_source_until_released(self):
        with self.backend.db as db:
            db.execute("UPDATE runs SET status='success' WHERE id='r'")
            self.backend._reserve_writer("r", file_token="first-reservation")
        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.close)

        def alerts():
            return observer.dashboard_snapshot(recent=False, show_titles=False)["runs"]

        first, = alerts()
        self.assertEqual((first["id"], first["status"]), ("r", "success"))
        self.assertTrue(first["writes_paused"])
        self.assertNotIn("first-reservation", str(first))
        self.assertNotIn("private", str(first))
        observer.focus(self.cid, "r", alert_revision=first["status_revision"])
        self.assertEqual(self.backend.take_focus(), (self.cid, "r", first["status_revision"]))
        self.assertEqual(self.backend.preference("workspace_writer"), "first-reservation")

        observer.focus(self.cid, "r", alert_revision=first["status_revision"])
        self.backend.confirm_writer_stopped("first-reservation")
        self.assertEqual(alerts(), [])
        with self.backend.db:
            self.backend._reserve_writer("r", file_token="replacement")
        second, = alerts()
        self.assertNotEqual(first["status_revision"], second["status_revision"])
        self.assertFalse(self.backend.take_focus())
        with self.assertRaisesRegex(ValueError, "alert changed"):
            observer.focus(self.cid, "r", alert_revision=first["status_revision"])

        observer.focus(self.cid, "r", alert_revision=second["status_revision"])
        with self.backend.db as db:
            db.execute("UPDATE conversations SET archived=1 WHERE id=?", (self.cid,))
        self.assertEqual(alerts(), [])
        self.assertFalse(self.backend.take_focus())

    def test_paused_writer_is_unique_and_never_exposes_archived_tasks(self):
        with self.backend.db as db:
            db.execute("UPDATE runs SET status='unknown' WHERE id='r'")
            self.backend.set_preference("workspace_writer", "r")
            self.backend.set_preference("writer_details", "private metadata")
        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        run, = snapshot["runs"]
        self.assertTrue(run["writes_paused"])
        self.assertNotIn("private", str(snapshot))
        with self.backend.db as db:
            db.execute("UPDATE conversations SET archived=1 WHERE id=?", (self.cid,))
        self.assertFalse(self.backend.dashboard_snapshot(recent=False, show_titles=True)["runs"])
        self.assertFalse(self.backend.matches_alert(self.cid, "r", run["status_revision"]))

    def test_attention_caps_only_visible_failures_and_unknowns(self):
        archived = self.backend.create()
        self.backend.edit(archived, archived=True)
        with self.backend.db as db:
            insert = """
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES (?, ?, 'fake', ?, '', '')
            """
            db.execute(insert, ("old", self.cid, "failure"))
            db.execute(insert, ("still-visible", self.cid, "unknown"))
            db.executemany(insert, [
                (f"failure-{index}", self.cid, "failure") for index in range(99)
            ])
            db.executemany(insert, [
                (f"archived-{index}", archived, "failure") for index in range(100)
            ])
            db.executemany(insert, [
                (f"success-{index}", self.cid, "success") for index in range(100)
            ])
            db.executemany(insert, [
                (f"question-{index}", self.cid, "question") for index in range(101)
            ])

        dashboard = self.backend.dashboard_snapshot(recent=False, show_titles=False)
        alerts = [run["id"] for run in dashboard["runs"]]
        self.assertEqual(len(alerts), 202)
        self.assertEqual(alerts[:101], [f"question-{index}" for index in reversed(range(101))])
        self.assertEqual(alerts[101], "r")
        self.assertEqual(alerts[102], "failure-98")
        self.assertEqual(alerts[-1], "still-visible")
        self.assertNotIn("old", alerts)

        chat = self.backend.snapshot()
        terminal = [run["id"] for run in chat["runs"] if run["status"] == "success"]
        self.assertEqual(terminal, [f"success-{index}" for index in reversed(range(100))])
        self.assertEqual(len(chat["runs"]), 202)
