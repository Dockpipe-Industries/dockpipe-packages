"""Exercise the orchestration contract with independent subprocesses and durable history."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import closing, contextmanager
from dataclasses import replace
import json
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import (
    Backend, DuplicateWorkerError, LocalThreadLink, PartialStartError, PendingReceipt, WorkerSettings, validate_model,
)
from providers import Provider, load_provider
from turn import Turn, decode
from windows import notify_chat_closed, register, snapshot


class ConversationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name) / "project"
        self.workspace.mkdir()
        self.state = Path(directory.name) / "history"
        self.providers = {}
        for name in ("first", "second"):
            self.providers[name] = Provider(
                name, name.title(), ("model", "resume", "approval", "read_only", "steer", "question"),
                Path(__file__).resolve().with_name("worker.py"),
                inspection=("models", "account"),
            )
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(lambda: self.backend.close())
        self.cid = self.backend.create()

    def test_run_poll_waits_for_worker_transaction_to_finish(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "inspect")
        original = self.backend.run(rid)["status"]
        polling = threading.Event()

        def read_status():
            polling.set()
            return self.backend.run(rid)["status"]

        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.backend.lock:
                try:
                    self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))
                    result = executor.submit(read_status)
                    self.assertTrue(polling.wait(2))
                    with self.assertRaises(FutureTimeout):
                        result.result(timeout=0.1)
                finally:
                    self.backend.db.rollback()
            self.assertEqual(result.result(timeout=2), original)

    def test_sidebar_draft_flags_do_not_include_other_draft_contents(self):
        other = self.backend.create(draft="Private notes 🌱")
        archived = self.backend.create(draft="Private archive")
        self.backend.edit(archived, archived=True)

        def sidebar():
            snapshot = self.backend.snapshot(draft_targets=(self.cid, None))
            return {row["id"]: row for row in snapshot["conversations"]}

        rows = sidebar()
        self.assertFalse(rows[self.cid]["has_draft"])
        for cid in (other, archived):
            self.assertIs(rows[cid]["has_draft"], True)
            self.assertNotIn("draft", rows[cid])
        self.assertNotIn("Private", str(rows))
        self.backend.edit(other, draft="")
        self.assertFalse(sidebar()[other]["has_draft"])
        dashboard = self.backend.dashboard_snapshot(recent=True, show_titles=False)
        self.assertTrue(all("has_draft" not in row for row in dashboard["conversations"]))

    def test_sidebar_index_upgrades_existing_chats_and_tracks_older_writers(self):
        other = self.backend.create(draft="🌱" * 8192)
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as writer:
            writer.execute("DROP INDEX IF EXISTS conversation_sidebar")
            with writer:
                writer.execute("UPDATE conversations SET updated=1")
            self.backend.close()
            self.backend = Backend(self.workspace, self.state, self.providers)

            indexes = writer.execute("PRAGMA index_list(conversations)")
            self.assertIn("conversation_sidebar", {row[1] for row in indexes})
            rows = self.backend.snapshot(draft_targets=(None, None))["conversations"]
            self.assertEqual([row["id"] for row in rows], [self.cid, other])
            self.assertEqual(rows[0]["draft"], "")
            self.assertTrue(rows[1]["has_draft"])
            self.assertNotIn("draft", rows[1])
            revision = rows[1]["routing_revision"]

            with writer:
                writer.execute("""
                    UPDATE conversations SET draft=NULL, lead='second', updated=2 WHERE id=?
                """, (other,))
            rows = self.backend.snapshot(draft_targets=(self.cid, None))["conversations"]
            self.assertEqual(rows[0]["id"], other)
            self.assertFalse(rows[0]["has_draft"])
            self.assertEqual(rows[0]["lead"], "second")
            self.assertEqual(rows[0]["routing_revision"], revision + 1)
            self.assertEqual(writer.execute("PRAGMA integrity_check").fetchone(), ("ok",))

    def release_fixture_writer(self):
        if sys.platform != "linux" or not hasattr(os, "waitid") or not hasattr(os, "WNOWAIT"):
            writer = self.backend.snapshot()["uncertain_writer"]
            self.assertTrue(writer)
            self.backend.confirm_writer_stopped(writer)

    def requests(self, provider):
        return [json.loads(p.read_text()) for p in (self.state / ("provider-" + provider)).glob("*.json")]

    def wait(self, status, count=1):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            runs = self.backend.snapshot()["runs"]
            selected = [run for run in runs if run["status"] == status]
            if len(selected) == count:
                return selected
            time.sleep(0.01)
        self.fail(f"Did not reach {status}: {runs}")

    def test_file_reference_is_an_explicit_visible_suffix_for_one_turn(self):
        provider = self.providers["first"]
        self.providers["first"] = replace(provider, capabilities=provider.capabilities + ("workspace_files", "file_reference"))
        self.backend.edit(self.cid, draft="Review café")
        for path in ("../secret", "/tmp/file", "docs/line\nbreak", "file "):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.backend.file_reference_target(self.cid, path, read_only=False)
        target = self.backend.file_reference_target(self.cid, "docs/résumé notes.md", read_only=False)
        self.assertEqual(target.prompt, "Review café\n\n@docs/résumé notes.md")
        for options in ({"read_only": True}, {"broadcast": True}, {"capture_output_from": "first"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.backend.send(self.cid, target.prompt, expected_file=target, **options)
        self.backend.edit(self.cid, draft="Different")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.send(self.cid, target.prompt, expected_file=target)
        self.assertFalse(self.backend.snapshot()["runs"])
        self.backend.edit(self.cid, draft="Review café")
        self.backend.send(self.cid, target.prompt, expected_file=target)
        self.wait("success")
        request, = self.requests("first")
        self.assertEqual(request["prompt"], target.prompt)
        self.assertEqual(request["file_reference"], target.path)
        self.assertEqual(self.backend.last_prompt(self.cid), target.prompt)
        self.backend.edit(self.cid, draft="Review café")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.send(self.cid, target.prompt, expected_file=target)

    def test_reviewed_file_paths_reject_location_and_request_changes(self):
        provider = self.providers["first"]
        capabilities = provider.capabilities + ("workspace_files", "file_reference", "file_references")
        self.providers["first"] = replace(provider, capabilities=capabilities)
        self.backend.edit(self.cid, draft="Compare")
        paths = ("docs/first.md", "docs/second.md")
        target = self.backend.file_reference_target(self.cid, paths, read_only=True)
        self.assertEqual(target.workspace, self.workspace)
        self.assertEqual(target.state_dir, self.state / "provider-first")
        for field in ("workspace", "state_dir"):
            changed = replace(target, **{field: self.state / "other"})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "route changed"):
                self.backend.send(self.cid, target.prompt, read_only=True, expected_file=changed)

        prepare = self.backend._request
        for key, value in (
            ("prompt", "Different"), ("state_dir", str(self.state / "other")), ("read_only", False),
            ("file_reference", "extra.txt"), ("skill_id", "extra"), ("terminal_output", True),
        ):
            def change_request(*args, **kwargs):
                request = prepare(*args, **kwargs)
                request[key] = value
                return request

            with (
                self.subTest(key=key),
                patch.object(self.backend, "_request", side_effect=change_request),
                self.assertRaisesRegex(ValueError, "file reference request changed"),
            ):
                self.backend.send(self.cid, target.prompt, read_only=True, expected_file=target)
        self.assertEqual(self.requests("first"), [])
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Compare")

    def test_multiple_file_references_bind_the_complete_draft_and_lead(self):
        provider = self.providers["first"]
        capabilities = provider.capabilities + ("workspace_files", "file_reference")
        self.providers["first"] = replace(provider, capabilities=capabilities)
        self.backend.edit(self.cid, draft="Compare café")
        paths = ("docs/résumé notes.md", "docs/図.md")
        with self.assertRaisesRegex(ValueError, "only one"):
            self.backend.file_reference_target(self.cid, paths, read_only=False)
        self.providers["first"] = replace(provider, capabilities=capabilities + ("file_references",))
        for invalid in ((), ("a", "a"), ("a", "../b"), tuple("abcde")):
            with self.subTest(paths=invalid), self.assertRaises(ValueError):
                self.backend.file_reference_target(self.cid, invalid, read_only=False)
        target = self.backend.file_reference_target(self.cid, paths, read_only=False)
        self.assertEqual(target.prompt, "Compare café\n\n@docs/résumé notes.md\n@docs/図.md")
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, target.prompt, expected_file=target, broadcast=True)
        self.backend.send(self.cid, target.prompt, expected_file=target)
        self.wait("success")
        request, = self.requests("first")
        self.assertEqual(request["file_references"], list(paths))
        self.assertNotIn("file_reference", request)
        self.assertEqual(self.backend.last_prompt(self.cid), target.prompt)

    def test_inspect_is_opt_in_cancellable_and_transient(self):
        with self.assertRaises(ValueError):
            self.backend.inspect("first", "plugins")
        future = self.backend.inspect("first", "models")
        self.assertEqual(future.result(timeout=5)[0]["efforts"], ["high"])
        self.assertTrue(self.backend.inspect("first", "account").cancel())
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertFalse(self.requests("first"))

    def test_local_thread_link_is_scoped_by_provider_and_access_mode(self):
        other = self.backend.create()
        with self.backend.lock, self.backend.db:
            self.backend.db.executemany(
                "INSERT INTO threads (conversation, provider, read_only, thread) VALUES (?, ?, ?, ?)",
                [(self.cid, "first", 1, "same-id"), (other, "second", 0, "same-id")],
            )
        self.assertEqual(self.backend.local_thread_link("first", "same-id"), LocalThreadLink(self.cid, True))
        self.assertEqual(self.backend.local_thread_link("second", "same-id"), LocalThreadLink(other, False))
        self.assertIsNone(self.backend.local_thread_link("first", "other-id"))
        with self.assertRaises(ValueError):
            self.backend.local_thread_link("first", "bad id")
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_thread_page_links_resolve_only_displayed_leads_and_workers_in_one_query(self):
        other = self.backend.create()
        with self.backend.db as db:
            db.executemany(
                "INSERT INTO threads (conversation, provider, read_only, thread) VALUES (?, ?, ?, ?)",
                [(self.cid, "first", 1, "shared"), (other, "second", 0, "shared"), (other, "first", 0, "hidden")],
            )
            parent = self.backend.add_run(other, "first", "private lead")
            worker = self.backend.add_run(other, "first", "private objective", parent=parent, source="worker")
            db.execute("INSERT INTO worker_threads (run, provider, thread) VALUES (?, 'first', 'child')", (worker,))
            db.execute("UPDATE runs SET status='success'")
        queries = []
        db.set_trace_callback(queries.append)
        try:
            page = ["shared", "child"] + [f"missing-{index}" for index in range(62)]
            links = self.backend.local_thread_links("first", page)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(queries), 1)
        self.assertEqual(links, {
            "shared": LocalThreadLink(self.cid, True),
            "child": LocalThreadLink(other, False, worker),
        })
        self.assertEqual(self.backend.local_thread_links("second", page), {"shared": LocalThreadLink(other, False)})
        self.assertEqual(self.backend.local_thread_links("first", []), {})
        for invalid in (page + ["hidden"], ["shared", "bad id"], ["shared", None]):
            with self.assertRaises(ValueError):
                self.backend.local_thread_links("first", invalid)
        self.assertFalse(self.requests("first"))
        self.assertFalse(self.requests("second"))

    def test_worker_cannot_claim_lead_or_sibling_thread(self):
        self.backend.send(self.cid, "mismatch", read_only=True)
        self.wait("success")
        self.backend.delegate(self.cid, "first", "mismatch")
        self.wait("unknown")
        self.assertEqual(self.backend.review_history(self.cid, "first").thread, "someone-else")
        self.backend.edit(self.cid, both=True)
        self.backend.delegate(self.cid, "second", "mismatch")
        self.wait("success", 2)
        self.backend.delegate(self.cid, "second", "mismatch")
        self.wait("unknown", 2)
        self.assertFalse(self.backend.review_history(self.cid, "second").thread)

    def test_conflicting_worker_thread_events_and_receipts_are_unknown(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        for count, prompt in enumerate(("change worker thread", "conflicting worker receipt"), 1):
            self.backend.delegate(self.cid, "first", prompt)
            self.wait("unknown", count)
        self.assertIsNone(self.backend.local_thread_link("first", "changed-worker-thread"))
        self.assertEqual(self.backend.run(self.backend.preview_summary(self.cid).parent)["status"], "success")

    def test_worker_thread_link_is_local_and_never_becomes_a_continuation(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.backend.delegate(self.cid, "first", "mismatch")
        self.wait("success", 2)
        review = self.backend.preview_summary(self.cid)
        worker, = review.workers
        self.assertNotIn("someone-else", review.prompt)
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        link = self.backend.local_thread_link("first", "someone-else")
        self.assertIsNotNone(link)
        self.assertEqual(link.conversation, self.cid)
        self.assertTrue(link.read_only)
        self.assertEqual(link.worker_run, worker)
        self.assertIsNone(self.backend.local_thread_link("second", "someone-else"))
        self.backend.send(self.cid, "resume", read_only=True)
        self.wait("success", 3)
        resumed, = [request for request in self.requests("first") if request["prompt"] == "resume"]
        self.assertEqual(resumed["thread"], review.thread)
        other = self.backend.create()
        self.backend.send(other, "mismatch", read_only=True)
        self.wait("unknown")
        self.assertFalse(self.backend.review_history(other, "first").thread)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Worker threads"), self.backend.db:
            self.backend.db.execute("INSERT INTO threads VALUES (?, 'first', 1, 'someone-else')", (other,))
        self.backend.delete(self.cid)
        self.assertIsNone(self.backend.local_thread_link("first", "someone-else"))

    def test_correlated_thread_survives_cancellation(self):
        self.backend.send(self.cid, "thread after cancel")
        run = self.wait("running")[0]
        deadline = time.monotonic() + 5
        while not self.requests_ready() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.requests_ready())
        self.backend.cancel(run["id"])
        self.wait("cancelled")
        self.assertEqual(self.backend.run(run["id"])["source"], "prompt")
        self.assertEqual(self.backend.last_prompt(self.cid), "thread after cancel")
        thread = self.backend.db.execute("SELECT thread FROM threads").fetchone()[0]
        self.release_fixture_writer()
        self.backend.send(self.cid, "continue")
        self.wait("success")
        self.assertTrue(any(request.get("thread") == thread for request in self.requests("first")))

    def requests_ready(self):
        return any((self.state / "provider-first").glob("*.json"))

    def test_pinned_provider_model_requires_new_conversation(self):
        fixture = self.providers["first"]
        self.providers["codex"] = Provider("codex", "Codex", fixture.capabilities, fixture.adapter)
        self.backend.edit(self.cid, lead="codex")
        self.backend.send(self.cid, "start", model="selected")
        self.wait("success")
        self.assertEqual(self.backend.snapshot()["conversations"][0]["bound_models"], ["codex"])
        with self.assertRaises(ValueError):
            self.backend.edit(self.cid, reasoning={"codex": "low"})
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "conflicting", model="other")
        self.release_fixture_writer()
        self.backend.send(self.cid, "same", model="selected")
        self.wait("success", 2)

    def test_missing_thread_evidence_cannot_confirm_success(self):
        self.backend.send(self.cid, "unlinked")
        run, = self.wait("unknown")
        self.assertIn("native thread", self.backend.messages(self.cid)[-1]["text"])
        self.assertEqual(self.backend.snapshot()["uncertain_writer"], run["id"])

    def test_conflicting_lead_receipt_does_not_confirm_or_redirect_the_saved_thread(self):
        self.backend.send(self.cid, "matching receipt")
        self.wait("success")
        self.release_fixture_writer()
        original = self.backend.review_history(self.cid, "first", read_only=False).thread
        self.assertTrue(original)
        self.backend.send(self.cid, "conflicting lead receipt")
        run, = self.wait("unknown")
        self.assertEqual(self.backend.snapshot()["uncertain_writer"], run["id"])
        self.assertEqual(self.backend.review_history(self.cid, "first", read_only=False).thread, original)
        self.assertIsNone(self.backend.local_thread_link("first", "changed-worker-thread"))
        self.assertNotIn("changed-worker-thread", str(self.backend.messages(self.cid)))

    def test_conflicting_writable_worker_receipt_keeps_reservation_after_restart(self):
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        objective = "conflicting worker receipt"
        route = self.backend.worker_route(self.cid, "first", write_objective=objective)
        self.backend.delegate(self.cid, "first", objective, reviewed_route=route)
        worker, = self.wait("unknown")
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.snapshot()["uncertain_writer"], worker["id"])
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.backend.send(self.backend.create(), "do not write")
        self.backend.send(self.backend.create(), "inspect only", read_only=True)
        self.wait("success", 2)
        self.assertEqual(self.backend.snapshot()["uncertain_writer"], worker["id"])
        self.backend.confirm_writer_stopped(worker["id"])
        self.assertFalse(self.backend.snapshot()["uncertain_writer"])

    def test_unclosed_provider_stream_is_unknown(self):
        self.backend.send(self.cid, "leak")
        self.wait("unknown")

    def test_only_one_writer_across_conversations(self):
        self.backend.send(self.cid, "hold")
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.backend.send(self.backend.create(), "conflict")

    def test_read_only_target_binds_draft_provider_and_exact_history(self):
        self.backend.edit(self.cid, draft="Inspect only", both=True)
        target = self.backend.read_only_target(self.cid)
        self.assertFalse(target.history.thread)

        def submit(reviewed):
            self.backend.send(self.cid, "Inspect only", read_only=True, expected_read_only=reviewed)

        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Inspect only", expected_read_only=target)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Inspect only", broadcast=True, read_only=True, expected_read_only=target)
        self.backend.edit(self.cid, draft="Changed")
        with self.assertRaises(ValueError):
            submit(target)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Changed", read_only=True, expected_read_only=target)
        self.assertNotIn("Inspect only", repr(target))
        self.backend.edit(self.cid, draft="Inspect only")
        with patch.dict(self.providers, first=replace(target.provider, name="Other")):
            with self.assertRaises(ValueError):
                submit(target)
        self.assertEqual(self.backend.snapshot()["runs"], [])
        submit(target)
        self.wait("success")
        self.backend.edit(self.cid, draft="Inspect only")
        current = self.backend.read_only_target(self.cid)
        self.assertTrue(current.history.thread)
        self.assertTrue(current.history.latest_run)
        with self.assertRaises(ValueError):
            submit(target)
        with self.assertRaises(ValueError):
            submit(replace(current, history=replace(current.history, latest_run="stale")))
        submit(current)
        self.wait("success", 2)
        self.assertFalse(self.requests("second"))
        self.assertTrue(all(request["read_only"] for request in self.requests("first")))
        self.assertIn(current.history.thread, [request.get("thread") for request in self.requests("first")])
        messages = self.backend.messages(self.cid)
        self.assertTrue(messages)
        self.assertTrue(all(message["read_only"] for message in messages))

    def test_comparison_cannot_launch_while_the_other_resolver_is_being_checked(self):
        self.backend.edit(self.cid, both=True, draft="Compare")
        for name, provider in self.providers.items():
            self.providers[name] = replace(provider, resolver_name=name)
        checking = threading.Event()
        release = threading.Event()
        checked = threading.Event()

        def verify(provider):
            if provider.id == "first":
                checked.set()
                return True
            checking.set()
            release.wait(timeout=5)
            return False

        with patch.object(Provider, "installation_current", verify), patch.object(Turn, "_launch_chat") as launch:
            launch.return_value = False
            try:
                self.backend.send(self.cid, "Compare", broadcast=True)
                self.assertTrue(checking.wait(timeout=2))
                self.assertTrue(checked.wait(timeout=2))
                self.assertEqual(len(self.backend.snapshot()["runs"]), 2)
            finally:
                release.set()
            self.wait("failure", 2)
            launch.assert_not_called()
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Compare")

    def test_comparison_lookup_timeout_blocks_late_success_and_keeps_new_draft(self):
        self.backend.edit(self.cid, both=True, draft="Compare")
        for name, provider in self.providers.items():
            self.providers[name] = replace(provider, resolver_name=name)
        release = threading.Event()
        gate = threading.Barrier(2, timeout=0.05)

        def verify(provider):
            if provider.id == "second":
                release.wait(timeout=5)
            return True

        with patch.object(Provider, "installation_current", verify), patch("backend.threading.Barrier", return_value=gate):
            try:
                self.backend.send(self.cid, "Compare", broadcast=True)
                self.wait("failure")
                self.assertTrue(gate.broken)
                self.backend.edit(self.cid, draft="Next message")
            finally:
                release.set()
            self.wait("failure", 2)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Next message")
        self.assertFalse(self.requests("first"))
        self.assertFalse(self.requests("second"))

    def test_stopping_one_comparison_during_lookup_lets_the_other_verified_route_continue(self):
        self.backend.edit(self.cid, both=True, draft="Compare")
        for name, provider in self.providers.items():
            self.providers[name] = replace(provider, resolver_name=name)
        checking = threading.Event()
        release = threading.Event()

        def verify(provider):
            if provider.id == "second":
                checking.set()
                release.wait(timeout=5)
            return True

        with patch.object(Provider, "installation_current", verify):
            try:
                self.backend.send(self.cid, "Compare", broadcast=True)
                self.assertTrue(checking.wait(timeout=2))
                runs = self.backend.snapshot()["runs"]
                second, = [row for row in runs if row["provider"] == "second"]
                self.backend.cancel(second["id"])
            finally:
                release.set()
            self.wait("cancelled")
            self.wait("success")
        self.assertFalse(self.requests("second"))
        self.assertEqual([request["prompt"] for request in self.requests("first")], ["Compare"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "")

    def test_retry_uses_only_latest_failed_read_only_lead_text_and_keeps_draft(self):
        self.backend.edit(self.cid, draft="Private draft", both=True)
        with self.backend.db:
            failed = self.backend.add_run(self.cid, "first", "Original question", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (failed,))
        target = self.backend.read_only_target(self.cid, retry_run=failed)
        self.assertEqual(target.draft, "Original question")
        self.assertEqual(target.source_draft, "Private draft")
        self.assertNotIn("Private draft", repr(target))

        def submit(**options):
            self.backend.send(self.cid, target.draft, read_only=True, expected_read_only=target, **options)

        with self.assertRaises(ValueError):
            submit(broadcast=True)
        with self.assertRaises(ValueError):
            self.backend.read_only_target(self.cid, selection="Private", retry_run=failed)
        self.backend.edit(self.cid, draft="Updated private draft")
        with self.assertRaises(ValueError):
            submit()
        self.assertFalse(self.requests("first"))
        self.backend.edit(self.cid, draft="Private draft")
        submit()
        self.wait("success")
        request, = self.requests("first")
        self.assertEqual(request["prompt"], "Original question")
        self.assertTrue(request["read_only"])
        self.assertFalse(self.requests("second"))
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Private draft")
        with self.assertRaises(ValueError):
            submit()

    def test_retry_refuses_other_providers_workers_writes_and_uncertain_outcomes(self):
        for provider, access, parent, source, status in (
            ("second", True, "", "prompt", "failure"),
            ("first", False, "", "prompt", "failure"),
            ("first", True, "", "review", "failure"),
            ("first", True, "", "summary", "failure"),
            ("first", True, "", "prompt", "unknown"),
            ("first", True, "", "prompt", "success"),
            ("first", True, "", "prompt", "cancelled"),
            ("first", True, "parent", "worker", "failure"),
        ):
            with self.backend.db:
                rid = self.backend.add_run(self.cid, provider, "Ignored", parent, source, access)
                self.backend.db.execute("UPDATE runs SET status=? WHERE id=?", (status, rid))
            with self.subTest(provider=provider, source=source, status=status), self.assertRaises(ValueError):
                self.backend.read_only_target(self.cid, retry_run=rid)

    def test_read_only_excerpt_binds_the_draft_and_sends_only_to_the_lead(self):
        draft = "Private introduction\nVisible text\nPrivate conclusion"
        self.backend.edit(self.cid, draft=draft, both=True)
        for invalid in ("", "   ", "Visible conclusion", True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.backend.read_only_target(self.cid, selection=invalid)
        target = self.backend.read_only_target(self.cid, selection="Visible text")
        self.assertNotIn("Private", repr(target))
        self.assertNotIn("Visible text", repr(target))

        def submit(text="Visible text", **options):
            self.backend.send(self.cid, text, read_only=True, expected_read_only=target, **options)

        with self.assertRaises(ValueError):
            submit(draft)
        with self.assertRaises(ValueError):
            submit(broadcast=True)
        with self.assertRaises(ValueError):
            submit(image={"unexpected": True})
        self.backend.edit(self.cid, draft=draft + " changed")
        with self.assertRaises(ValueError):
            submit()
        self.assertFalse(self.backend.snapshot()["runs"])
        self.backend.edit(self.cid, draft=draft)
        submit()
        self.wait("success")
        self.assertEqual([request["prompt"] for request in self.requests("first")], ["Visible text"])
        self.assertFalse(self.requests("second"))
        self.assertEqual(self.backend.conversation(self.cid)["draft"], draft)
        self.assertNotIn("Private", str(self.backend.messages(self.cid)))
        with self.assertRaises(ValueError):
            submit()

    def test_comparison_excerpt_binds_the_entire_source_and_both_exact_prompts(self):
        draft = "Private introduction\nVisible text\nPrivate conclusion"
        self.backend.edit(self.cid, draft=draft, both=True)
        for invalid in ("", "   ", "Visible conclusion", True):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.backend.broadcast_target(self.cid, capture=False, selection=invalid)
        review = self.backend.broadcast_target(self.cid, capture=False, selection="Visible text")
        self.assertEqual(review.lead.draft, review.peer.draft)
        self.assertNotIn("Private", repr(review))

        def submit(target, text="Visible text"):
            self.backend.send(self.cid, text, broadcast=True, expected_broadcast=target)

        with self.assertRaises(ValueError):
            submit(review, draft)
        with self.assertRaises(ValueError):
            submit(replace(review, peer=replace(review.peer, draft=draft)))
        self.backend.edit(self.cid, draft=draft + " changed")
        with self.assertRaises(ValueError):
            submit(review)
        self.assertFalse(self.backend.snapshot()["runs"])
        self.backend.edit(self.cid, draft=draft)
        submit(review)
        self.wait("success", 2)
        for provider in ("first", "second"):
            self.assertEqual([request["prompt"] for request in self.requests(provider)], ["Visible text"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], draft)
        self.assertNotIn("Private", str(self.backend.messages(self.cid)))

    def test_comparison_requires_both_exact_read_only_routes_before_launch(self):
        self.backend.edit(self.cid, draft="Compare", both=True)
        review = self.backend.broadcast_target(self.cid, capture=False)

        def submit(target, **kwargs):
            self.backend.send(self.cid, "Compare", broadcast=True, expected_broadcast=target, **kwargs)

        self.backend.edit(self.cid, draft="Different text")
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Different text", broadcast=True, expected_broadcast=review)
        self.backend.edit(self.cid, draft="Compare")
        with self.assertRaises(ValueError):
            submit(review, capture_output_from="first")
        self.backend.edit(self.cid, lead="second")
        with self.assertRaises(ValueError):
            submit(review)
        self.backend.edit(self.cid, lead="first")
        with self.assertRaises(ValueError):
            submit(review)
        review = self.backend.broadcast_target(self.cid, capture=False)
        with patch.dict(self.providers, second=replace(self.providers["second"], read_only_tools="disabled")):
            with self.assertRaises(ValueError):
                submit(review)
        self.assertFalse(self.backend.snapshot()["runs"])
        submit(review)
        self.wait("success", 2)
        self.backend.edit(self.cid, draft="Compare")
        current = self.backend.broadcast_target(self.cid, capture=False)
        self.assertNotEqual(current.lead.history.thread, current.peer.history.thread)
        for role in ("lead", "peer"):
            route = getattr(current, role)
            for field in ("thread", "latest_run"):
                history = replace(route.history, **{field: "stale"})
                changed = replace(current, **{role: replace(route, history=history)})
                with self.subTest(role=role, field=field), self.assertRaises(ValueError):
                    submit(changed)
        self.assertEqual(len(self.backend.snapshot()["runs"]), 2)
        submit(current)
        self.wait("success", 4)
        for route in (current.lead, current.peer):
            requests = self.requests(route.provider.id)
            self.assertEqual(len(requests), 2)
            self.assertIn(route.history.thread, [request.get("thread") for request in requests])

    def test_reviewed_text_cannot_move_to_another_workspace_or_history_store(self):
        self.backend.edit(self.cid, draft="Compare", both=True)
        single = self.backend.read_only_target(self.cid)
        pair = self.backend.broadcast_target(self.cid, capture=False)
        other_workspace = self.workspace.parent / "another-project"
        other_workspace.mkdir()
        changed_workspace = replace(single, workspace=other_workspace)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Compare", read_only=True, expected_read_only=changed_workspace)
        changed_peer = replace(pair.peer, workspace=other_workspace)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Compare", broadcast=True, expected_broadcast=replace(pair, peer=changed_peer))
        self.assertFalse(self.backend.snapshot()["runs"])
        for workspace in (self.workspace, other_workspace):
            state = self.state.parent / ("other-history-" + workspace.name)
            other = Backend(workspace, state, self.providers)
            self.addCleanup(other.close)
            local = other.create(draft="Compare")
            with other.db:
                other.db.execute("UPDATE conversations SET id=? WHERE id=?", (self.cid, local))
            other.edit(self.cid, both=True)
            self.assertEqual(other.read_only_target(self.cid).history, single.history)
            for options in (
                {"read_only": True, "expected_read_only": single},
                {"broadcast": True, "expected_broadcast": pair},
            ):
                with self.subTest(workspace=workspace, mode=next(iter(options))):
                    with patch.object(other, "_start") as start:
                        with self.assertRaises(ValueError):
                            other.send(self.cid, "Compare", **options)
                        start.assert_not_called()
                    self.assertFalse(other.snapshot()["runs"])
                    self.assertEqual(other.conversation(self.cid)["draft"], "Compare")

    def test_read_only_request_drift_aborts_all_reviewed_routes_before_launch(self):
        self.backend.edit(self.cid, draft="Compare", both=True)
        build_request = self.backend._request
        for broadcast, changed_provider in ((False, "first"), (True, "first"), (True, "second")):
            if broadcast:
                target = self.backend.broadcast_target(self.cid, capture=False)
                options = {"broadcast": True, "expected_broadcast": target}
            else:
                target = self.backend.read_only_target(self.cid)
                options = {"read_only": True, "expected_read_only": target}

            for field, value in (
                ("thread", "different-thread"),
                ("read_only", False),
                ("read_only", 1),
                ("model", "different-model"),
                ("reasoning", "high"),
                ("prompt", "unreviewed text"),
                ("terminal_output", True),
                ("state_dir", str(self.state / "different-provider")),
                ("file_reference", "unexpected.txt"),
                ("images", ["unexpected image"]),
                ("skill_id", "unexpected-skill"),
                ("op", "inspect"),
                ("v", True),
                ("rate_limit_alert", True),
            ):
                def changed_request(chat, provider, *args, **kwargs):
                    request = build_request(chat, provider, *args, **kwargs)
                    if provider.id == changed_provider:
                        request[field] = value
                    return request

                with self.subTest(broadcast=broadcast, provider=changed_provider, field=field):
                    with patch.object(self.backend, "_request", side_effect=changed_request):
                        with patch.object(self.backend, "_start") as start:
                            with self.assertRaisesRegex(ValueError, "read-only request changed"):
                                self.backend.send(self.cid, "Compare", **options)
                            start.assert_not_called()
                    self.assertFalse(self.backend.snapshot()["runs"])
                    self.assertEqual(self.backend.conversation(self.cid)["draft"], "Compare")

    def test_comparison_partial_failure_preserves_both_threads_without_automatic_replay(self):
        models = {"first": "model-one", "second": "model-two"}
        self.backend.edit(self.cid, lead="second", both=True, models=models, draft="comparison failure")
        target = self.backend.broadcast_target(self.cid, capture=False)
        self.assertEqual(target.lead.provider.id, "second")
        self.backend.send(self.cid, target.draft, broadcast=True, expected_broadcast=target)
        failed, = self.wait("failure")
        completed, = self.wait("success")
        self.assertEqual(failed["provider"], "second")
        self.assertEqual(completed["provider"], "first")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "")

        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.conversation(self.cid)["lead"], "second")
        self.backend.edit(self.cid, lead="first", draft="Compare again")
        followup = self.backend.broadcast_target(self.cid, capture=False)
        self.assertEqual(followup.lead.provider.id, "first")
        self.assertNotEqual(followup.lead.history.thread, followup.peer.history.thread)
        for route in (followup.lead, followup.peer):
            self.assertTrue(route.history.thread)
            request, = self.requests(route.provider.id)
            self.assertEqual(request["prompt"], "comparison failure")
            self.assertNotIn("thread", request)
            self.assertTrue(request["read_only"])
            self.assertEqual(request["model"], models[route.provider.id])

        self.backend.send(self.cid, followup.draft, broadcast=True, expected_broadcast=followup)
        self.wait("success", 3)
        for route in (followup.lead, followup.peer):
            requests = self.requests(route.provider.id)
            self.assertEqual(len(requests), 2)
            resumed, = [request for request in requests if request.get("thread")]
            self.assertEqual(resumed["thread"], route.history.thread)
            self.assertEqual(resumed["prompt"], "Compare again")
            self.assertEqual(resumed["model"], models[route.provider.id])
            self.assertTrue(resumed["read_only"])

    def test_resume_and_separate_read_only_conversations(self):
        self.backend.send(self.cid, "private", model="one")
        self.wait("success")
        self.assertFalse(self.requests("second"))
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "shared", broadcast=True)
        self.wait("success", 3)
        self.release_fixture_writer()
        self.backend.send(self.cid, "continue")
        self.wait("success", 4)

        other = self.requests("second")
        self.assertEqual(len(other), 1)
        self.assertEqual(other[0]["prompt"], "shared")
        self.assertTrue(other[0]["read_only"])
        first = {r["prompt"].splitlines()[0]: r for r in self.requests("first")}
        self.assertEqual(first["private"]["model"], "one")
        self.assertNotIn("thread", first["shared"])
        threads = dict(self.backend.db.execute(
            "SELECT read_only,thread FROM threads WHERE provider='first'"
        ))
        self.assertNotEqual(threads[0], threads[1])
        self.assertEqual(first["continue"]["thread"], threads[0])

    def test_summary_rejects_changed_request_without_consuming_reports_or_draft(self):
        self.backend.edit(self.cid, both=True, draft="Private draft")
        build = self.backend._request
        for read_only in (True, False):
            with self.backend.db:
                parent = self.backend.add_run(self.cid, "first", "lead", read_only=read_only)
                for objective, answer in (("visible", "Share this"), ("private", "Withheld answer")):
                    worker = self.backend.add_run(self.cid, "second", objective, parent=parent, source="worker")
                    self.backend.append(worker, "assistant", answer)
                self.backend.db.execute("UPDATE runs SET status='success'")
                self.backend.db.execute(
                    "INSERT INTO threads(conversation, provider, read_only, thread) VALUES (?, 'first', ?, ?)",
                    (self.cid, read_only, "reader" if read_only else "writer"),
                )
            review = replace(self.backend.preview_summary(self.cid), status_only=frozenset({2}))
            self.assertNotIn("Withheld answer", review.prompt)
            for field, value in (
                ("prompt", review.prompt + "Withheld answer"),
                ("thread", "another-thread"),
                ("read_only", not read_only),
                ("model", "another-model"),
                ("reasoning", "high"),
                ("state_dir", str(self.state / "provider-second")),
                ("terminal_output", True),
                ("file_reference", "private.txt"),
            ):
                def changed_request(*args, **kwargs):
                    request = build(*args, **kwargs)
                    request[field] = value
                    return request

                with self.subTest(read_only=read_only, field=field):
                    with (
                        patch.object(self.backend, "_request", side_effect=changed_request),
                        patch.object(self.backend, "_schedule", side_effect=AssertionError("scheduled summary")),
                        self.assertRaisesRegex(ValueError, "summary request changed"),
                    ):
                        self.backend.summarize(self.cid, review)
                    self.assertFalse(self.backend.preference("workspace_writer"))
                    self.assertEqual(self.backend.conversation(self.cid)["draft"], "Private draft")
                    self.assertEqual(self.backend.preview_summary(self.cid).workers, review.workers)

    def test_unreviewed_send_cannot_create_a_summary_by_preserving_the_draft(self):
        with (
            patch.object(self.backend, "_schedule", side_effect=AssertionError("scheduled summary")),
            self.assertRaisesRegex(ValueError, "Review the worker reports"),
        ):
            self.backend.send(self.cid, "Unreviewed summary", preserve_draft=True)

    def test_handoff_rechecks_both_access_histories_before_changing_lead(self):
        for read_only in (False, True):
            with self.subTest(read_only=read_only):
                histories = tuple(
                    self.backend.review_history(self.cid, "second", read_only=mode)
                    for mode in (False, True)
                )
                with self.backend.db:
                    run = self.backend.add_run(self.cid, "second", "Later turn", read_only=read_only)
                    self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
                with self.assertRaisesRegex(ValueError, "history changed"):
                    self.backend.edit(self.cid, lead="second", expected_lead_histories=histories)
                self.assertEqual(self.backend.conversation(self.cid)["lead"], "first")

    def test_earlier_file_results_cannot_resolve_later_worker_requests_after_restart(self):
        histories = (
            ("codex", "File change", ("Completed", "Requested")),
            ("claude", "Edit", ("Requested", "Completed", "Completed", "Requested")),
            ("claude", "Write", ("Requested", "Requested", "Completed", "Completed")),
        )
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (parent,))
            for provider, tool, events in histories:
                worker = self.backend.add_run(self.cid, provider, "edit", parent=parent, source="worker")
                for event in events:
                    self.backend.append(worker, "tool", f"{tool} · {event}")
                self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))

        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        review = self.backend.preview_summary(self.cid)
        missing = [dict(item.edit_events).get("Missing result", 0) for item in review.evidence]
        self.assertEqual(missing, [1, 1, 0])
        self.assertNotIn("file warning:", review.prompt)
        shared = replace(review, shared_file_warnings=frozenset({2}))
        self.assertIn("Worker 2 file warning: file operation outcome unconfirmed", shared.prompt)
        self.assertNotIn("Worker 1 file warning:", shared.prompt)
        self.assertNotIn("Edit ·", shared.prompt)
        self.assertFalse(self.requests("first"))

    def test_worker_edit_outcomes_are_checked_per_tool_before_synthesis(self):
        histories = (
            ("codex", ("File change",)),
            ("claude", ("Edit · Requested", "Write · Completed")),
            ("codex", ("File change · Requested", "File change · Patch updated", "File change · Completed")),
            ("claude", ("Edit · Requested", "Write · Requested", "Write · Completed", "Edit · Completed")),
        )
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            for provider, labels in histories:
                worker = self.backend.add_run(self.cid, provider, "edit", parent=parent, source="worker")
                for label in labels:
                    self.backend.append(worker, "tool", label)
                self.backend.append(worker, "system", "Edit · Completed")
                self.backend.append(worker, "tool", "File change private.txt")
                self.backend.append(worker, "assistant", "Done")
            self.backend.db.execute("UPDATE runs SET status='success'")

        review = self.backend.preview_summary(self.cid)
        self.assertEqual([item.has_unconfirmed_edit for item in review.evidence], [True, True, False, False])
        self.assertEqual(review.evidence[0].edit_events, (("Untracked", 1),))
        self.assertNotIn("file warning:", review.prompt)
        shared = replace(review, shared_file_warnings=frozenset({1, 2}))
        for number in (1, 2):
            self.assertIn(f"Worker {number} file warning: file operation outcome unconfirmed", shared.prompt)
        self.assertNotIn("private.txt", shared.prompt)

    def test_summary_shares_only_an_opted_in_worker_file_recheck(self):
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            worker = self.backend.add_run(self.cid, "codex", "edit", parent=parent, source="worker")
            self.backend.append(worker, "tool", "Diff update\n+private.txt")
            self.backend.append(worker, "assistant", "Reviewed")
            self.backend.add_run(self.cid, "second", "inspect", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='success'")
        original = self.backend.preview_summary(self.cid)
        with self.assertRaisesRegex(ValueError, "File warnings changed"):
            replace(original, shared_file_warnings=frozenset({1}))

        with self.backend.db:
            self.backend._reserve_writer(worker, file_token="local-save")
            self.backend._release_writer("local-save")
        current = self.backend.preview_summary(self.cid)
        self.assertEqual(current.prompt, original.prompt)
        shared = replace(current, shared_file_warnings=frozenset({1}))
        warning = "Worker 1 file warning: reported file state may be outdated. Verify claims before relying on them.\n"
        self.assertIn(warning, shared.prompt)
        self.assertEqual(shared.prompt.replace(warning, ""), original.prompt)
        self.assertNotIn("private.txt", shared.prompt)
        self.assertNotIn("local-save", shared.prompt)
        self.backend._validate_summary(self.cid, shared)
        with self.assertRaisesRegex(ValueError, "File warnings changed"):
            replace(shared, status_only=frozenset({1}))
        with self.assertRaisesRegex(ValueError, "File warnings changed"):
            replace(shared, shared_file_warnings=frozenset({2}))

        with self.backend.db:
            self.backend._reserve_writer(worker, file_token="another-save")
            self.backend._release_writer("another-save")
        with self.assertRaisesRegex(ValueError, "Workspace activity changed"):
            self.backend.summarize(self.cid, shared)
        self.assertFalse(self.requests("first"))
        self.assertFalse(self.backend.preview_summary(self.cid).shared_file_warnings)

    def test_summary_identifies_only_shared_responses_without_worker_text(self):
        answers = ("", " \n\t", " " * 6000 + "private middle" + " " * 6000, "[truncated]", "Found two files.")
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            for number, answer in enumerate(answers, start=1):
                worker = self.backend.add_run(self.cid, "first", f"Task {number}", parent=parent, source="worker")
                if answer:
                    self.backend.append(worker, "assistant", answer)
            self.backend.db.execute("UPDATE runs SET status='success'")

        review = self.backend.preview_summary(self.cid)
        notice = "No response text is included for "
        self.assertEqual([report.worker for report in review.empty_response_reports], [1, 2, 3])
        self.assertIn(notice + "Worker 1, Worker 2, Worker 3.", review.prompt)
        self.assertNotIn("private middle", review.prompt)
        records = json.loads(review.prompt.splitlines()[-1])
        self.assertEqual(records[3]["answer"], "[truncated]")
        self.assertEqual(records[4]["answer"], "Found two files.")
        with self.assertRaisesRegex(ValueError, "worker response with text"):
            replace(review, omitted_objectives=frozenset({3}))
        self.assertIn("[truncated]", replace(review, omitted_objectives=frozenset({4})).prompt)

        limited = replace(review, status_only=frozenset({1}), omitted_answers=frozenset({2}))
        self.assertEqual([report.worker for report in limited.empty_response_reports], [3])
        self.assertIn(notice + "Worker 3.", limited.prompt)
        hidden = replace(limited, omitted_answers=frozenset({2, 3}))
        self.assertFalse(hidden.empty_response_reports)
        self.assertNotIn(notice, hidden.prompt)
        self.assertNotIn("Worker 3 response", hidden.prompt)

    def test_summary_status_only_excludes_text_but_still_binds_the_worker_batch(self):
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            first = self.backend.add_run(self.cid, "first", "public", parent=parent, source="worker")
            second = self.backend.add_run(self.cid, "first", "private task", parent=parent, source="worker")
            self.backend.append(first, "assistant", "visible report")
            self.backend.append(second, "assistant", "private answer")
            self.backend.db.execute("UPDATE runs SET status='success'")

        original = self.backend.preview_summary(self.cid)
        for invalid in ({2}, frozenset({True}), frozenset({3}), frozenset({1, 2})):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(original, status_only=invalid)

        for invalid in ({2}, frozenset({True}), frozenset({3})):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                replace(original, omitted_answers=invalid)
        with self.assertRaises(ValueError):
            replace(original, omitted_answers=frozenset({1}), omitted_objectives=frozenset({1}))
        with self.assertRaises(ValueError):
            replace(original, omitted_answers=frozenset({2}), status_only=frozenset({2}))

        review = replace(original, status_only=frozenset({2}))
        records = json.loads(review.prompt.splitlines()[-1])
        self.assertEqual(records[0]["answer"], "visible report")
        self.assertEqual(records[1], {"worker": 2, "provider": "first", "status": "success", "status_only": True})
        self.assertNotIn("private", review.prompt)
        with self.backend.db:
            self.backend.append(second, "assistant", "later")
        with patch.object(self.backend, "_request") as prepare:
            with self.assertRaisesRegex(ValueError, "worker batch"):
                self.backend.summarize(self.cid, review)
            prepare.assert_not_called()

    def test_worker_dispatch_excludes_a_late_revocation_and_releases_after_failure(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)
        observer.db.execute("PRAGMA busy_timeout=0")

        def revoke_while_preparing(*args, **kwargs):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                observer.edit(self.cid, both=False)
            raise ValueError("Stopped before scheduling")

        for access in ("read_objective", "write_objective"):
            with self.subTest(access=access):
                self.backend.edit(self.cid, both=True)
                route = self.backend.worker_route(self.cid, "second", **{access: "Check fixture"})
                with patch.object(self.backend, "_request", side_effect=revoke_while_preparing):
                    with self.assertRaisesRegex(ValueError, "Stopped before scheduling"):
                        self.backend.delegate(self.cid, "second", "Check fixture", reviewed_route=route)
                observer.edit(self.cid, both=False)
                with self.assertRaisesRegex(ValueError, "changed"):
                    self.backend.delegate(self.cid, "second", "Check fixture", reviewed_route=route)
        self.assertFalse(self.requests("second"))
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertEqual(len(self.backend.snapshot()["runs"]), 1)

    def test_summary_cannot_switch_leads_after_final_report_comparison(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.backend.delegate(self.cid, "first", "report")
        self.wait("success", 2)
        self.backend.edit(self.cid, draft="Retained")
        review = self.backend.preview_summary(self.cid)
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)
        observer.db.execute("PRAGMA busy_timeout=0")
        prepare = self.backend._request

        def switch_before_send(*args, **kwargs):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                observer.edit(self.cid, lead="second")
            return prepare(*args, **kwargs)

        with patch.object(self.backend, "_request", side_effect=switch_before_send):
            self.backend.summarize(self.cid, review)
        self.wait("success", 3)
        self.assertFalse(self.requests("second"))
        self.assertIn(review.prompt, [request["prompt"] for request in self.requests("first")])
        observer.edit(self.cid, lead="second")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Retained")

    def test_historical_worker_reports_require_the_original_conversation_and_cannot_be_sent(self):
        other = self.backend.create()
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "Earlier turn")
            worker = self.backend.add_run(self.cid, "second", "Review", parent=parent, source="worker")
            self.backend.append(worker, "assistant", "Recorded result")
            self.backend.db.execute("UPDATE runs SET status='success'")
        self.backend.edit(self.cid, lead="second", both=True)
        with self.assertRaisesRegex(ValueError, "conversation"):
            self.backend.worker_reports_for_run(other, worker)
        with self.assertRaisesRegex(ValueError, "worker run"):
            self.backend.worker_reports_for_run(self.cid, parent)
        batch = self.backend.worker_reports_for_run(self.cid, worker)
        self.assertEqual(batch.lead_id, "first")
        self.assertEqual(batch.reports[0].answer, "Recorded result")
        with self.assertRaisesRegex(ValueError, "Review the worker reports"):
            self.backend.summarize(self.cid, batch)
        self.assertFalse(self.backend.can_summarize(self.cid))

    def test_writable_worker_reports_stay_with_the_original_lead_across_handoff(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "lead")
        lead, = self.wait("success")
        self.release_fixture_writer()
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)

        objective = "review fixture edit"
        route = self.backend.worker_route(self.cid, "second", write_objective=objective)
        self.backend.delegate(self.cid, "second", objective, reviewed_route=route)
        worker, = self.wait("approval")
        target = self.workspace / "worker-note.txt"
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "Stop the current tasks"):
            observer.edit(self.cid, lead="second")
        self.backend.decide(worker["id"], worker["approval_id"], True)
        self.wait("success", 2)
        self.release_fixture_writer()
        self.assertEqual(target.read_text(), "Reviewed edit")

        review = self.backend.preview_summary(self.cid)
        observer.edit(self.cid, lead="second", draft="Keep this draft")
        historical = observer.worker_reports_for_run(self.cid, worker["id"])
        self.assertEqual(historical.parent, lead["id"])
        self.assertEqual(historical.lead_id, "first")
        self.assertEqual(historical.reports, review.reports)
        with self.assertRaisesRegex(ValueError, "lead changed"):
            self.backend.summarize(self.cid, review)
        observer.edit(self.cid, lead="first")
        with self.assertRaisesRegex(ValueError, "routing changed"):
            self.backend.summarize(self.cid, review)
        self.assertEqual(len(self.requests("first")), 1)
        self.assertEqual(len(self.requests("second")), 1)

        fresh = self.backend.preview_summary(self.cid)
        self.assertEqual(fresh.prompt, review.prompt)
        report, = json.loads(fresh.prompt.splitlines()[-1])
        self.assertEqual((report["worker"], report["provider"]), (1, "second"))
        self.assertEqual(report["answer"], "Saved the reviewed edit")
        self.backend.summarize(self.cid, fresh)
        self.wait("success", 3)
        self.release_fixture_writer()
        summary, = [item for item in self.requests("first") if item["prompt"] == fresh.prompt]
        self.assertEqual(summary["thread"], review.thread)
        self.assertFalse(summary["read_only"])
        self.assertEqual(len(self.requests("second")), 1)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep this draft")

    def test_restored_chat_requires_new_summary_review_but_draft_edits_do_not(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.backend.delegate(self.cid, "first", "inspect")
        self.wait("success", 2)
        original = self.backend.preview_summary(self.cid)
        self.backend.edit(self.cid, draft="Keep this", title="Notes", both=False)
        self.backend.edit(self.backend.create(), both=True)
        self.assertEqual(original, self.backend.preview_summary(self.cid))

        self.backend.edit(self.cid, archived=True)
        self.backend.edit(self.cid, archived=False)
        fresh = self.backend.preview_summary(self.cid)
        self.assertEqual(original.prompt, fresh.prompt)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(self.cid, original)
        self.backend.summarize(self.cid, fresh)
        self.wait("success", 3)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep this")

    def test_writable_summary_inspected_during_a_file_save_cannot_authorize_a_later_send(self):
        with self.backend.db:
            lead = self.backend.add_run(self.cid, "first", "lead")
            self.backend.add_run(self.cid, "first", "inspect", parent=lead, source="worker", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='success'")
            self.backend._reserve_writer(lead, file_token="fixture-save")
        with patch.object(self.backend, "_file_writer", threading.Event()):
            availability = self.backend.summary_availability(self.cid)
            self.assertIn("Dockpipe Files", availability.blocked_reason)
            during_save = self.backend.preview_summary(self.cid)
            with self.assertRaisesRegex(ValueError, "may still be editing"):
                self.backend.summarize(self.cid, during_save)
        self.assertFalse(self.backend.can_summarize(self.cid))
        self.backend.confirm_writer_stopped("fixture-save")
        self.assertTrue(self.backend.can_summarize(self.cid))
        with self.assertRaisesRegex(ValueError, "blocked during review"):
            self.backend.summarize(self.cid, during_save)
        self.assertFalse(self.requests("first"))

    def test_writable_summary_requires_fresh_review_after_restart_or_workspace_activity(self):
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        self.backend.delegate(self.cid, "first", "inspect")
        self.wait("success", 2)
        original = self.backend.preview_summary(self.cid)
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        restored = self.backend.preview_summary(self.cid)
        self.assertEqual(restored.prompt, original.prompt)
        with self.assertRaisesRegex(ValueError, "session changed"):
            self.backend.summarize(self.cid, original)

        other = self.backend.create()
        self.backend.send(other, "edit elsewhere")
        self.wait("success", 3)
        self.release_fixture_writer()
        with self.assertRaisesRegex(ValueError, "Workspace activity changed"):
            self.backend.summarize(self.cid, restored)
        current = self.backend.preview_summary(self.cid)
        self.assertEqual(current.prompt, original.prompt)
        self.assertNotIn(self.backend.preference("writer_generation"), current.prompt)
        self.assertEqual(len(self.requests("first")), 3)
        self.backend.summarize(self.cid, current)
        self.wait("success", 4)

    def test_summary_rejects_a_new_review_in_the_same_read_only_thread(self):
        self.backend.edit(self.cid, draft="Keep the draft")
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead", read_only=True)
            worker = self.backend.add_run(self.cid, "first", "inspect", parent=parent, source="worker", read_only=True)
            self.backend.append(worker, "assistant", "Report")
            self.backend.db.execute("UPDATE runs SET status='success'")
            self.backend.db.execute(
                "INSERT INTO threads(conversation, provider, read_only, thread) VALUES (?, 'first', 1, 'same-thread')",
                (self.cid,),
            )
        initial = self.backend.preview_summary(self.cid)
        with self.backend.db:
            review = self.backend.add_run(self.cid, "first", "Independent review", source="review", read_only=True)
            self.backend.append(review, "assistant", "Private review notes")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (review,))
        current = self.backend.preview_summary(self.cid)
        self.assertEqual(initial.prompt, current.prompt)
        self.assertEqual(initial.thread, current.thread)
        self.assertEqual(initial.parent, current.parent)
        with patch.object(self.backend, "_request", side_effect=AssertionError("stale dispatch")):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.backend.summarize(self.cid, initial)
        self.assertEqual(current.history.latest_run, review)
        self.assertNotIn("Private review notes", current.prompt)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep the draft")
        self.assertFalse(self.requests("first"))

    def test_summary_review_binds_lead_settings_thread_and_identical_worker_batches(self):
        def add_batch():
            with self.backend.db:
                parent = self.backend.add_run(self.cid, "first", "lead")
                worker = self.backend.add_run(self.cid, "first", "inspect", parent=parent, source="worker")
                self.backend.append(worker, "assistant", "Same report")
                self.backend.db.execute("UPDATE runs SET status='success'")

        add_batch()
        review = self.backend.preview_summary(self.cid)
        with patch.object(self.backend, "_request") as prepare:
            self.backend.edit(self.cid, models={"first": "other"})
            with self.assertRaisesRegex(ValueError, "lead settings"):
                self.backend.summarize(self.cid, review)
            review = self.backend.preview_summary(self.cid)
            self.backend.edit(self.cid, reasoning={"first": "high"})
            with self.assertRaisesRegex(ValueError, "lead settings"):
                self.backend.summarize(self.cid, review)
            review = self.backend.preview_summary(self.cid)
            with self.backend.db:
                self.backend.db.execute(
                    "INSERT INTO threads(conversation, provider, read_only, thread) VALUES (?, 'first', 0, 'new-thread')",
                    (self.cid,),
                )
            with self.assertRaisesRegex(ValueError, "thread"):
                self.backend.summarize(self.cid, review)
            review = self.backend.preview_summary(self.cid)
            add_batch()
            replacement = self.backend.preview_summary(self.cid)
            self.assertEqual(review.prompt, replacement.prompt)
            self.assertNotEqual(review.workers, replacement.workers)
            with self.assertRaisesRegex(ValueError, "worker batch"):
                self.backend.summarize(self.cid, review)
            prepare.assert_not_called()

    def test_summary_prompt_numbers_same_provider_workers_and_excludes_local_references(self):
        self.backend.edit(self.cid, both=True, draft="Private unsent draft")
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.backend.edit(self.cid, draft="Private unsent draft")
        self.backend.delegate(self.cid, "first", "Compare versions")
        # Repeat the exact task after completion. Both reports must retain
        # their own worker numbers even when every request field matches.
        self.wait("success", 2)
        self.backend.delegate(self.cid, "first", "Compare versions")
        self.backend.delegate(self.cid, "second", "hold")
        self.wait("success", 3)
        pending = self.wait("running")[0]
        self.backend.cancel(pending["id"])
        self.wait("cancelled")
        review = self.backend.preview_summary(self.cid)
        reports = json.loads(review.prompt.splitlines()[-1])
        self.assertEqual(
            [(row["worker"], row["provider"], row["status"]) for row in reports],
            [(1, "first", "success"), (2, "first", "success"), (3, "second", "cancelled")],
        )
        for private in (self.cid, review.parent, review.thread, *review.workers, str(self.workspace), "Private unsent draft"):
            self.assertNotIn(private, review.prompt)
        self.backend.summarize(self.cid, review)
        self.wait("success", 4)
        summaries = [request for request in self.requests("first") if request["prompt"] == review.prompt]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["thread"], review.thread)
        self.assertTrue(summaries[0]["read_only"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Private unsent draft")

    def test_summary_escapes_plain_text_separators_within_report_budget(self):
        self.backend.send(self.cid, "Review storage")
        self.wait("success")
        objective = "Check 10\u00a0MiB.\u0085Report\u2028each\u2029failure."
        self.backend.delegate(self.cid, "first", objective)
        worker = next(run for run in self.wait("success", 2) if run["parent"])
        with self.backend.db:
            self.backend.append(worker["id"], "assistant", "\u2029" * 2000 + "Done.")
        review = self.backend.preview_summary(self.cid)
        record, = json.loads(review.prompt.splitlines()[-1])
        self.assertEqual(record["objective"], objective)
        self.assertIn("[truncated]", record["answer"])
        self.assertTrue(record["answer"].endswith("\u2029Done."))
        self.assertLessEqual(len(json.dumps(record["answer"]).encode("utf-8")), 5500)

    def test_summary_exposes_format_controls_without_rewriting_worker_data(self):
        self.backend.send(self.cid, "Review formatting")
        self.wait("success")
        objective = "Check café 🧪\u200b and literal \\u200b."
        self.backend.delegate(self.cid, "first", objective)
        worker = next(run for run in self.wait("success", 2) if run["parent"])
        ending = "A\u202eB\U000e0001."
        with self.backend.db:
            self.backend.append(worker["id"], "assistant", "\U000e0001" * 800 + ending)
        review = self.backend.preview_summary(self.cid)
        payload = review.prompt.splitlines()[-1]
        self.assertTrue(payload.isprintable())
        self.assertIn("café 🧪", payload)
        self.assertIn(r"A\u202eB\udb40\udc01.", payload)
        record, = json.loads(payload)
        self.assertEqual(record["objective"], objective)
        self.assertTrue(record["answer"].endswith(ending))
        self.assertEqual(review.shared_excerpts, ["Worker 1 response"])
        self.assertLessEqual(len(json.dumps(record["answer"]).encode("utf-8")), 5500)

    def test_worker_summary_inherits_read_only_and_limits_report(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "compare", broadcast=True)
        self.wait("success", 2)
        self.backend.delegate(self.cid, "second", "inspect")
        worker = next(run for run in self.wait("success", 3) if run["parent"])
        with self.backend.db:
            self.backend.append(worker["id"], "assistant", "Initial assessment\n" + "large" * 25000)
            self.backend.append(worker["id"], "assistant", "🧪\t\x01" * 2000)
            self.backend.append(worker["id"], "assistant", "\nConclusion: ")
            self.backend.append(worker["id"], "assistant", "blocked by missing data")
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        preview = self.backend.preview_summary(self.cid)
        answer = json.loads(preview.prompt.splitlines()[-1])[0]["answer"]
        self.assertIn("Initial assessment", answer)
        self.assertIn("[truncated]", answer)
        self.assertTrue(answer.endswith("\nConclusion: blocked by missing data"))
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False).encode("utf-8")), 5500)
        with self.backend.db:
            self.backend.append(worker["id"], "assistant", " (updated)")
        with self.assertRaisesRegex(ValueError, "results changed"):
            self.backend.summarize(self.cid, preview)
        preview = self.backend.preview_summary(self.cid)
        self.backend.summarize(self.cid, preview)
        self.wait("success", 4)
        self.assertTrue(all(request["read_only"] for request in self.requests("first")))
        self.assertEqual(self.backend.last_prompt(self.cid), "compare")

    def test_failed_worker_does_not_leave_a_running_task(self):
        self.backend.edit(self.cid, draft="retain unsent text")
        with patch("threading.Thread.start", side_effect=RuntimeError("no threads")):
            with self.assertRaises(ValueError):
                self.backend.send(self.cid, "start")
        self.wait("failure")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "retain unsent text")
        self.assertFalse(self.backend.snapshot()["uncertain_writer"])
        self.assertFalse(self.backend.turns)

    def test_invalid_model_and_invalid_utf8_are_rejected(self):
        with self.assertRaises(ValueError):
            self.backend.edit(self.cid, models={"codex": "bad model"})
        with self.assertRaises(ValueError):
            decode(b'{"type":"done","status":"success","text":"\\ud800"}\n')

    def test_third_provider_allows_individual_workers_but_not_broadcast(self):
        self.backend.edit(self.cid, both=True)
        self.providers["third"] = Provider("third", "Third", ("read_only",), self.providers["first"].adapter)
        self.assertEqual(self.backend.worker_options(self.cid), ["first", "second", "third"])
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "review", broadcast=True)
        self.backend.send(self.cid, "single")
        self.wait("success")
        self.backend.delegate(self.cid, "second", "check")
        self.wait("success", 2)
        self.backend.delegate(self.cid, "third", "verify")
        self.wait("success", 3)

    def test_failed_worker_start_consumes_committed_proposal(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        self.assertEqual(lead["approval_kind"], "delegation")
        with patch("threading.Thread.start", side_effect=RuntimeError("no threads")):
            with self.assertRaises(ValueError):
                self.backend.decide(lead["id"], lead["approval_id"], True)
        self.assertNotIn(lead["id"], self.backend.proposals)
        self.wait("failure")
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.run(lead["id"])["status"], "success")

    def test_worker_numbers_follow_dispatch_across_pages_and_filtered_activity(self):
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            first = self.backend.add_run(self.cid, "first", "one", parent, "worker")
            second = self.backend.add_run(self.cid, "first", "two", parent, "worker")
            self.backend.append(second, "assistant", "early")
            self.backend.append(first, "assistant", "late")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id!=?", (second,))
        activity = self.backend.dashboard_snapshot(recent=False, show_titles=False)["runs"]
        self.assertEqual([(run["id"], run["worker_number"]) for run in activity], [(second, 2)])
        self.assertNotIn("objective", activity[0])

        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (second,))
        rows = self.backend.messages(self.cid)
        self.assertEqual([row["worker_number"] for row in rows], [None, 1, 2, 2, 1])
        previous = self.backend.messages(self.cid, before=rows[-1]["first_sequence"])
        self.assertEqual(previous[-1]["worker_number"], 2)
        reports = json.loads(self.backend.preview_summary(self.cid).prompt.splitlines()[-1])
        self.assertEqual([(r["worker"], r["answer"]) for r in reports], [(1, "late"), (2, "early")])

        with self.backend.db:
            for _ in range(101):
                parent = self.backend.add_run(self.cid, "first", "next turn")
            fresh = self.backend.add_run(self.cid, "first", "one", parent, "worker")
            self.backend.db.execute("UPDATE runs SET status='success'")
        recent = {row["id"]: row for row in self.backend.snapshot()["runs"]}
        self.assertNotIn(second, recent)
        self.assertEqual(recent[fresh]["worker_number"], 1)
        self.assertEqual(self.backend.selected_run(self.cid, second)["worker_number"], 2)

    def test_worker_threshold_sums_across_providers_and_survives_restart(self):
        self.backend.edit(self.cid, both=True)
        self.backend.set_worker_token_threshold(104)
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.backend.delegate(self.cid, "second", "one")
        self.wait("success", 2)
        route = self.backend.worker_route(self.cid, "first", read_objective="two")
        self.assertEqual(route["reported_tokens"], 52)
        self.assertEqual(route["token_threshold"], 104)
        self.backend.delegate(self.cid, "first", "two", reviewed_route=route)
        self.wait("success", 3)
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertFalse(self.backend.can_delegate(self.cid))
        self.assertTrue(self.backend.can_summarize(self.cid))
        with self.assertRaisesRegex(ValueError, "104 of 104"):
            self.backend.delegate(self.cid, "second", "blocked")
        self.assertEqual(len(self.requests("second")), 1)
        self.backend.send(self.cid, "next lead", read_only=True)
        self.wait("success", 4)
        self.assertEqual(self.backend.worker_route(self.cid, "second")["reported_tokens"], 0)

    def test_worker_threshold_waits_for_terminal_usage_and_blocks_missing_reports(self):
        self.backend.set_worker_token_threshold(500)
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.backend.delegate(self.cid, "first", "hold")
        worker = self.wait("running")[0]
        with self.assertRaisesRegex(ValueError, "Wait for the current worker"):
            self.backend.delegate(self.cid, "first", "too early")
        self.backend.cancel(worker["id"])
        self.wait("cancelled")
        with self.assertRaisesRegex(ValueError, "usage is unconfirmed"):
            self.backend.delegate(self.cid, "first", "unknown usage")
        self.backend.set_worker_token_threshold(0)
        self.assertTrue(self.backend.can_delegate(self.cid))

    def test_approval_cannot_use_a_replaced_worker_threshold(self):
        self.backend.edit(self.cid, both=True)
        self.backend.set_worker_token_threshold(100)
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        self.assertEqual(lead["worker_route"]["token_threshold"], 100)
        self.backend.set_worker_token_threshold(0)
        with self.assertRaisesRegex(ValueError, "Worker settings changed"):
            self.backend.decide(lead["id"], lead["approval_id"], True)
        self.assertFalse(self.requests("second"))
        self.backend.decide(lead["id"], lead["approval_id"], False)

    def test_worker_threshold_uses_latest_run_total_even_with_duplicate_snapshots(self):
        self.backend.set_worker_token_threshold(100)
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (parent,))
            child = self.backend.add_run(self.cid, "first", "worker", parent=parent)
        for counts in ((60, 10, 70), (50, 10, 130), (50, 10, 130)):
            self.backend._event(child, {
                "type": "usage", "input": counts[0], "output": counts[1], "run_tokens": counts[2],
            })
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (child,))
        self.assertEqual(self.backend.run(child)["input"], 50)
        with self.assertRaisesRegex(ValueError, "130 of 100"):
            self.backend.delegate(self.cid, "first", "blocked")
        self.backend.set_worker_token_threshold(131)
        self.assertTrue(self.backend.can_delegate(self.cid))

    def test_worker_threshold_identifies_the_unconfirmed_worker_in_dispatch_order(self):
        self.backend.set_worker_token_threshold(500)
        with self.backend.db as db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            self.backend.add_run(self.cid, "second", "private one", parent=parent)
            missing = self.backend.add_run(self.cid, "first", "private two", parent=parent)
            third = self.backend.add_run(self.cid, "first", "private three", parent=parent)
            db.execute("UPDATE runs SET status='success', run_tokens=17")
            db.execute("UPDATE runs SET run_tokens=NULL WHERE id=?", (missing,))

        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        message = self.backend.worker_budget_message(self.cid)
        self.assertIn("Worker 2 usage is unconfirmed", message)
        self.assertIn("No run total", message)
        self.assertEqual(self.backend.delegation_budget(self.cid).unconfirmed_run, missing)
        self.assertNotIn("private", message)
        self.assertFalse(self.backend.can_delegate(self.cid))

        with self.backend.db as db:
            db.execute("UPDATE runs SET status='cancelled', run_tokens=12 WHERE id=?", (missing,))
        message = self.backend.worker_budget_message(self.cid)
        self.assertIn("Worker 2 usage is unconfirmed", message)
        self.assertIn("cancelled", message)
        self.assertNotIn("No run total", message)
        self.assertFalse(self.backend.can_delegate(self.cid))

        with self.backend.db as db:
            db.execute("UPDATE runs SET status='failure', source='unsent_worker' WHERE id=?", (missing,))
        message = self.backend.worker_budget_message(self.cid)
        self.assertIn("Worker 2 usage is unconfirmed", message)
        self.assertIn("not sent", message)
        self.assertNotIn("failed", message)

        with self.backend.db as db:
            db.execute("UPDATE runs SET status='success', source='worker' WHERE id=?", (missing,))
            db.execute("UPDATE runs SET run_tokens=NULL WHERE id=?", (third,))
        self.assertEqual(self.backend.delegation_budget(self.cid).unconfirmed_run, third)
        self.backend.set_worker_token_threshold(0)
        self.assertFalse(self.backend.delegation_budget(self.cid).unconfirmed_run)

    def test_worker_threshold_requires_explicit_run_totals_even_after_success(self):
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead")
            child = self.backend.add_run(self.cid, "first", "worker", parent=parent)
            self.backend.db.execute(
                "UPDATE runs SET status='success', input=5, output=7, cached_input=4, reasoning_output=6"
            )
        self.backend.set_worker_token_threshold(13)
        self.assertFalse(self.backend.can_delegate(self.cid))
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET run_tokens=12 WHERE id=?", (child,))
        self.assertEqual(self.backend.worker_route(self.cid, "first")["reported_tokens"], 12)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET run_tokens=? WHERE id=?", (2**63 - 1, child))
        self.assertTrue(self.backend.worker_budget_reached(self.cid))
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET input=0, output=0, run_tokens=0 WHERE id=?", (child,))
        self.assertTrue(self.backend.can_delegate(self.cid))
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (child,))
        self.assertFalse(self.backend.can_delegate(self.cid))

    def test_worker_threshold_rejects_invalid_settings_and_observers(self):
        for invalid in (-1, True, "17", 1_000_000_001):
            with self.assertRaises(ValueError):
                self.backend.set_worker_token_threshold(invalid)
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        self.addCleanup(observer.close)
        with self.assertRaisesRegex(ValueError, "Open chat"):
            observer.set_worker_token_threshold(1)
        self.backend.send(self.cid, "lead")
        self.wait("success")
        with self.backend.db:
            self.backend.set_preference("worker_token_threshold", "invalid")
        with self.assertRaisesRegex(ValueError, "Invalid worker token threshold"):
            self.backend.delegate(self.cid, "first", "blocked")

    def test_history_cap_preserves_pending_requests_and_stored_worker_eligibility(self):
        other = self.backend.create()
        with self.backend.db:
            lead = self.backend.add_run(self.cid, "first", "lead")
            for index in range(8):
                self.backend.add_run(self.cid, "second", f"child {index}", parent=lead)
            for index in range(101):
                self.backend.add_run(other, "second", f"done {index}")
            self.backend.db.execute("UPDATE runs SET status='success'")
            for index in range(101):
                rid = self.backend.add_run(other, "first", f"pending {index}")
                self.backend.db.execute("UPDATE runs SET status='approval' WHERE id=?", (rid,))
        runs = self.backend.snapshot()["runs"]
        self.assertEqual(sum(row["status"] == "approval" for row in runs), 101)
        self.assertEqual(sum(row["status"] == "success" for row in runs), 100)
        self.assertTrue(self.backend.can_summarize(self.cid))
        self.assertTrue(self.backend.worker_budget_reached(self.cid))
        self.assertFalse(self.backend.can_delegate(self.cid))
        with self.assertRaisesRegex(ValueError, "budget"):
            self.backend.delegate(self.cid, "first", "ninth worker")

    def renewed_summary_after_write_attempt(self, preview, attempt):
        fresh = self.backend.preview_summary(self.cid)
        self.assertNotEqual(fresh.writer_generation, preview.writer_generation)
        self.assertNotEqual(attempt["id"], preview.history.latest_run)
        history = replace(preview.history, latest_run=attempt["id"])
        self.assertEqual(fresh, replace(preview, writer_generation=fresh.writer_generation, history=history))
        with self.assertRaisesRegex(ValueError, "Workspace activity changed"):
            self.backend.summarize(self.cid, preview)
        return fresh

    def test_unsent_summary_can_be_reviewed_again_without_replaying_unknown_runs(self):
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        self.backend.delegate(self.cid, "first", "report")
        self.wait("success", 2)
        preview = self.backend.preview_summary(self.cid)
        with patch("threading.Thread.start", side_effect=RuntimeError("no threads")):
            with self.assertRaises(ValueError):
                self.backend.summarize(self.cid, preview)
        failed = self.wait("failure")[0]
        self.assertEqual(failed["source"], "unsent_summary")
        self.assertTrue(self.backend.can_summarize(self.cid))
        self.renewed_summary_after_write_attempt(preview, failed)
        with self.backend.db:
            self.backend.db.execute(
                "UPDATE runs SET source='summary', status='unknown' WHERE id=?", (failed["id"],)
            )
        self.assertFalse(self.backend.can_summarize(self.cid))

    def test_restore_skips_only_proven_unsent_prompts(self):
        self.backend.send(self.cid, "first sent", read_only=True)
        self.wait("success")
        with patch("turn.subprocess.Popen", side_effect=OSError("cannot launch")):
            self.backend.send(self.cid, "no process", read_only=True)
            self.wait("failure")
        with patch("threading.Thread.start", side_effect=RuntimeError("no threads")):
            with self.assertRaises(ValueError):
                self.backend.send(self.cid, "no thread", read_only=True)
        failures = self.wait("failure", 2)
        self.assertEqual([run["source"] for run in failures], ["unsent_prompt", "unsent_prompt"])
        self.assertEqual(self.backend.last_prompt(self.cid), "first sent")
        transcript = str(self.backend.messages(self.cid))
        self.assertIn("no process", transcript)
        self.assertIn("no thread", transcript)

        with self.backend.lock, self.backend.db:
            rid, turn = self.backend._schedule(
                self.cid, self.providers["first"], "sent but failed", {"read_only": True}
            )
            self.backend.turns[rid] = turn
            self.backend._event(rid, {"type": "done", "status": "failure", "launch_failed": True})
        self.assertEqual(self.backend.last_prompt(self.cid), "sent but failed")

    def test_prelaunch_cancellation_preserves_last_prompt_and_worker_reports(self):
        self.backend.send(self.cid, "sent lead")
        self.wait("success")
        self.release_fixture_writer()
        self.backend.delegate(self.cid, "first", "report")
        self.wait("success", 2)
        preview = self.backend.preview_summary(self.cid)

        for summary in (False, True):
            with self.subTest(summary=summary):
                release = threading.Event()
                staged = []

                def create_held_turn(workspace, provider, request, callback):
                    turn = Turn(workspace, provider, request, callback)

                    def run_after_release():
                        release.wait()
                        turn._run()

                    turn.worker = threading.Thread(target=run_after_release, daemon=True)
                    staged.append(turn)
                    return turn

                try:
                    with patch("backend.Turn", side_effect=create_held_turn), patch("turn.subprocess.Popen") as launch:
                        if summary:
                            self.backend.summarize(self.cid, preview)
                        else:
                            self.backend.send(self.cid, "never dispatched")
                        run = self.wait("running")[0]
                        self.backend.cancel(run["id"])
                        release.set()
                        staged[0].worker.join(timeout=2)
                        self.assertFalse(staged[0].worker.is_alive())
                        launch.assert_not_called()
                finally:
                    release.set()
                    for turn in staged:
                        turn.worker.join(timeout=2)
                cancelled = self.backend.run(run["id"])
                self.assertEqual(cancelled["status"], "cancelled")
                self.assertEqual(cancelled["source"], "unsent_summary" if summary else "unsent_prompt")
                self.assertEqual(self.backend.last_prompt(self.cid), "sent lead")
                preview = self.renewed_summary_after_write_attempt(preview, cancelled)
                self.assertTrue(self.backend.can_summarize(self.cid))
                self.assertFalse(self.backend.preference("workspace_writer"))

    def test_summary_launch_failure_preserves_reports_for_review(self):
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        self.backend.delegate(self.cid, "first", "report")
        self.wait("success", 2)
        preview = self.backend.preview_summary(self.cid)
        with patch("turn.subprocess.Popen", side_effect=OSError("cannot launch")):
            self.backend.summarize(self.cid, preview)
            failed = self.wait("failure")[0]
        self.assertEqual(failed["source"], "unsent_summary")
        self.assertTrue(self.backend.can_summarize(self.cid))
        self.renewed_summary_after_write_attempt(preview, failed)
        self.assertIn("Cannot start provider.", str(self.backend.messages(self.cid)))

    def test_adapter_failure_cannot_claim_summary_was_unsent(self):
        # Wire fields cannot confer host-owned launch evidence.
        for status in ("failure", "unknown", "cancelled"):
            with self.subTest(status=status), self.backend.lock, self.backend.db:
                request = {"read_only": True}
                rid, turn = self.backend._schedule(
                    self.cid, self.providers["first"], "reports", request, source="summary"
                )
                self.backend.turns[rid] = turn
                self.backend._event(rid, {
                    "type": "done", "status": status, "launch_failed": True, "cancelled_before_launch": True,
                })
                self.assertEqual(self.backend.run(rid)["source"], "summary")

    def test_final_proposal_line_is_independent_of_delta_size(self):
        objective = "Inspect the configuration and report any differences. " + "é" * 100
        proposal = json.dumps({"delegate": "second", "objective": objective})
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "request")
            self.backend.append(rid, "assistant", "First line\n")
            for character in proposal + "\n  ":
                self.backend.append(rid, "assistant", character)
            self.assertEqual(self.backend._final_answer_line(rid), proposal)
            self.backend.append(rid, "assistant", "x" * 70000)
            self.assertEqual(self.backend._final_answer_line(rid), "")

    def test_diff_status_tracks_the_last_patch_per_worker_across_pages(self):
        with self.backend.db:
            lead = self.backend.add_run(self.cid, "first", "lead")
            worker = self.backend.add_run(self.cid, "codex", "edit", lead, "worker")
            sibling = self.backend.add_run(self.cid, "codex", "other", lead, "worker")
            self.backend.append(worker, "tool", "Diff update\n+same")
            self.backend.append(worker, "tool", "Diff update\n+same")
            self.backend.append(worker, "assistant", "Diff update\n+reply")
            self.backend.append(sibling, "tool", "Diff update\n+other")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (sibling,))

        updates = [row for row in self.backend.messages(self.cid) if row["role"] != "user"]
        earlier, latest, reply, other = updates
        self.assertEqual(earlier["diff_status"], "superseded")
        self.assertEqual(latest["diff_status"], "running")
        self.assertNotIn("diff_status", reply)
        self.assertEqual(other["diff_status"], "success")
        before = latest["first_sequence"]
        page = self.backend.messages(self.cid, run_id=worker, before=before)
        self.assertEqual(page[-1]["diff_status"], "superseded")
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (worker,))
        refreshed = self.backend.messages(self.cid, run_id=worker)
        self.assertEqual(refreshed[-2]["diff_status"], "cancelled")

    def test_latest_run_plan_seeks_only_the_selected_worker_after_restart(self):
        with self.backend.db:
            lead = self.backend.add_run(self.cid, "first", "lead")
            worker = self.backend.add_run(self.cid, "codex", "inspect", lead, "worker")
            self.backend.append(worker, "tool", "Plan update\nInitial plan")
            self.backend.append(worker, "tool", "Plan update v1\n- [pending] Revised plan")
            self.backend.append(worker, "assistant", "Plan update\nIgnore this reply")
            for _ in range(4001):
                self.backend.append(worker, "tool", "Progress")
            sibling = self.backend.add_run(self.cid, "codex", "other", lead, "worker")
            self.backend.append(sibling, "tool", "Plan update\nSibling plan")
            self.backend.append(lead, "tool", "Plan update\nOther provider")
            self.backend.db.execute("UPDATE runs SET status='success'")
            self.backend.db.execute("DROP INDEX run_plan_updates")
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertIsNone(self.backend.latest_run_plan(self.backend.create(), worker))
        self.assertIsNone(self.backend.latest_run_plan(self.cid, lead))
        self.assertIsNone(self.backend.latest_run_plan(self.cid, None))
        self.assertEqual(self.backend.latest_plan(self.cid)["run"], sibling)
        self.backend.db.set_progress_handler(lambda: 1, 1000)
        try:
            plan = self.backend.latest_run_plan(self.cid, worker)
        finally:
            self.backend.db.set_progress_handler(None, 0)
        self.assertEqual(plan["run"], worker)
        self.assertEqual(plan["worker_number"], 1)
        self.assertEqual(plan["text"], "Plan update v1\n- [pending] Revised plan")

    def test_latest_run_diff_seeks_past_a_full_page_without_reading_sibling_output(self):
        with self.backend.db:
            lead = self.backend.add_run(self.cid, "first", "lead")
            worker = self.backend.add_run(self.cid, "codex", "write", lead, "worker")
            self.backend.append(worker, "tool", "Diff update\n+first")
            self.backend.append(worker, "tool", "Diff update\n+last")
            self.backend.append(worker, "assistant", "Diff update\n+not a tool")
            for _ in range(4001):
                self.backend.append(worker, "tool", "Progress")
            sibling = self.backend.add_run(self.cid, "codex", "another", lead, "worker")
            self.backend.append(sibling, "tool", "Diff update\n+sibling")
            self.backend.append(lead, "tool", "Diff update\n+wrong provider")
            self.backend.db.execute("UPDATE runs SET status='success'")

        page = self.backend.messages(self.cid, run_id=worker)
        self.assertTrue(page[0]["has_earlier"])
        self.assertTrue(all(row["text"] == "Progress" for row in page))
        other = self.backend.create()
        self.assertIsNone(self.backend.latest_run_diff(other, worker))
        self.assertIsNone(self.backend.latest_run_diff(self.cid, lead))

        # Recreate the sparse index from a history written before this feature.
        with self.backend.db:
            self.backend.db.execute("DROP INDEX run_diff_updates")
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.backend.db.set_progress_handler(lambda: 1, 1000)
        try:
            sequence, body = self.backend.latest_run_diff(self.cid, worker)
        finally:
            self.backend.db.set_progress_handler(None, 0)
        self.assertLess(sequence, page[0]["first_sequence"])
        self.assertEqual(body, "+last")

    def test_transcript_pages_can_reassemble_fragmented_reply(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "original prompt")
            self.backend.append(rid, "assistant", "start")
            for _ in range(4000):
                self.backend.append(rid, "assistant", "x")
        page = self.backend.messages(self.cid)
        self.assertEqual(len(page), 1)
        self.assertTrue(page[0]["has_earlier"])
        previous = self.backend.messages(self.cid, before=page[0]["first_sequence"])
        self.assertEqual(previous[0]["text"], "original prompt")
        self.assertFalse(previous[0].get("has_earlier"))
        self.assertEqual(previous[1]["text"] + page[0]["text"], "start" + "x" * 4000)

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "WNOWAIT"), "Verified writer shutdown required")
    def test_worker_deadline_expires_pending_decision_and_releases_confirmed_writer(self):
        self.backend.send(self.cid, "lead")
        lead, = self.wait("success")
        objective = "expire write request"
        route = self.backend.worker_route(self.cid, "first", write_objective=objective)
        with patch("turn.MAX_SECONDS", 1):
            self.backend.delegate(self.cid, "first", objective, reviewed_route=route)
            worker, = self.wait("approval")
            self.assertEqual(worker["parent"], lead["id"])
            self.assertEqual(self.backend.preference("workspace_writer"), worker["id"])
            cancelled, = self.wait("cancelled")
        self.assertEqual(cancelled["id"], worker["id"])
        self.assertFalse(cancelled["approval_id"])
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertEqual(self.backend.run(lead["id"])["status"], "success")
        with self.assertRaisesRegex(ValueError, "expired"):
            self.backend.decide(worker["id"], worker["approval_id"], False)
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", objective, reviewed_route=route)

    def test_worker_reviews_expire_when_the_workspace_reopens(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        read = self.backend.worker_route(self.cid, "second", read_objective="inspect")
        write = self.backend.worker_route(self.cid, "second", write_objective="edit fixture")

        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        for route, objective in ((write, "edit fixture"), (read, "inspect")):
            with self.subTest(objective=objective), self.assertRaisesRegex(ValueError, "changed"):
                self.backend.delegate(self.cid, "second", objective, reviewed_route=route)

        self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertEqual(len(self.backend.snapshot()["runs"]), 1)
        self.assertFalse(self.requests("second"))
        fresh = self.backend.worker_route(self.cid, "second", write_objective="edit fixture")
        self.backend.delegate(self.cid, "second", "edit fixture", reviewed_route=fresh)
        self.wait("success", 2)
        self.assertTrue((self.workspace / "worker-note.txt").exists())

    def test_revoked_worker_reviews_stay_expired_after_reenable_and_restart(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        read = self.backend.worker_route(self.cid, "second", read_objective="inspect")
        write = self.backend.worker_route(self.cid, "second", write_objective="edit fixture")
        self.backend.edit(self.cid, both=False)
        self.backend.edit(self.cid, both=True)
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        for route, objective in ((read, "inspect"), (write, "edit fixture")):
            with self.subTest(objective=objective), self.assertRaisesRegex(ValueError, "changed"):
                self.backend.delegate(self.cid, "second", objective, reviewed_route=route)
        self.assertFalse(self.requests("second"))
        self.assertFalse((self.workspace / "worker-note.txt").exists())
        self.assertEqual(len(self.backend.snapshot()["runs"]), 1)
        fresh = self.backend.worker_route(self.cid, "second", read_objective="inspect")
        self.backend.delegate(self.cid, "second", "inspect", reviewed_route=fresh)
        self.wait("success", 2)

    def test_new_chat_accepts_explicit_available_lead_without_changing_the_default(self):
        self.backend.set_default_lead("first")
        with self.assertRaisesRegex(ValueError, "is unavailable"):
            self.backend.create(lead="removed")
        selected = self.backend.create(lead="second")
        ordinary = self.backend.create()
        self.assertEqual(self.backend.conversation(selected)["lead"], "second")
        self.assertEqual(self.backend.conversation(ordinary)["lead"], "first")
        self.assertEqual(len(self.backend.snapshot()["conversations"]), 3)
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_routing_change_rechecks_chat_and_committed_revision(self):
        self.backend.edit(self.cid, draft="Keep private")
        original = self.backend.conversation(self.cid)
        target = (self.cid, original["lead"], original["routing_revision"])
        other = self.backend.create()
        with self.assertRaisesRegex(ValueError, "routing settings changed"):
            self.backend.edit(other, expected_route=target, both=True)
        self.assertFalse(self.backend.conversation(other)["both"])

        self.backend.edit(self.cid, expected_route=target, both=True)
        self.backend.edit(self.cid, both=False)
        with self.assertRaisesRegex(ValueError, "routing settings changed"):
            self.backend.edit(self.cid, expected_route=target, lead="second")
        saved = self.backend.conversation(self.cid)
        self.assertEqual(saved["lead"], original["lead"])
        self.assertFalse(saved["both"])
        self.assertEqual(saved["draft"], "Keep private")
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_revoked_broadcast_review_stays_expired_after_reenable(self):
        self.backend.edit(self.cid, both=True, draft="Compare")
        review = self.backend.broadcast_target(self.cid, capture=False)
        self.backend.edit(self.cid, both=False)
        self.backend.edit(self.cid, both=True)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Compare", broadcast=True, expected_broadcast=review)
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Compare")

    def test_worker_capture_requires_current_support_and_one_reviewed_objective(self):
        provider = self.providers["first"]
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        settings = WorkerSettings("", "", capture_output=True)

        def review():
            return self.backend.worker_route(self.cid, "first", read_objective="inspect", settings=settings)

        with self.assertRaisesRegex(ValueError, "cannot capture"):
            review()
        self.providers["first"] = replace(provider, capabilities=provider.capabilities + ("terminal_output",))
        route = review()
        self.providers["first"] = provider
        with self.assertRaisesRegex(ValueError, "cannot capture"):
            self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.providers["first"] = route["_worker"]
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", "changed", reviewed_route=route)
        self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.wait("success", 2)
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.backend.delegate(self.cid, "first", "next")
        self.wait("success", 3)
        requests = {request["prompt"]: request for request in self.requests("first")}
        self.assertIs(requests["inspect"]["terminal_output"], True)
        self.assertNotIn("terminal_output", requests["next"])

    def test_reviewed_worker_override_can_replace_an_unavailable_effort(self):
        provider = self.providers["first"]
        self.providers["first"] = replace(
            provider, capabilities=provider.capabilities + ("reasoning",), reasoning_efforts=("low", "high"),
        )
        self.backend.edit(self.cid, reasoning={"first": "high"})
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        self.providers["first"] = replace(self.providers["first"], reasoning_efforts=("low",))
        self.assertNotIn("first", self.backend.worker_options(self.cid))
        with self.assertRaises(ValueError):
            self.backend.delegate(self.cid, "first", "inherit")

        route = self.backend.worker_route(
            self.cid, "first", read_objective="inspect", settings=WorkerSettings("", "low"),
        )
        self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.wait("success", 2)
        requests = {request["prompt"]: request for request in self.requests("first")}
        self.assertEqual(requests["inspect"]["reasoning"], "low")
        self.assertNotIn("first", self.backend.worker_options(self.cid))

    def test_worker_model_and_effort_are_scoped_to_one_fresh_thread(self):
        provider = self.providers["first"]
        self.providers["first"] = replace(
            provider, capabilities=provider.capabilities + ("reasoning",), reasoning_efforts=("low", "high"),
        )
        self.backend.edit(self.cid, models={"first": "lead-model"}, reasoning={"first": "high"})
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        override = WorkerSettings("worker-model", "low")
        route = self.backend.worker_route(self.cid, "first", read_objective="inspect", settings=override)
        self.assertEqual((route["model"], route["reasoning"]), ("worker-model", "low"))
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", "inspect", reviewed_route=dict(route, model="changed"))
        self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.wait("success", 2)
        defaults = self.backend.worker_route(self.cid, "first", read_objective="defaults", settings=WorkerSettings("", ""))
        self.backend.delegate(self.cid, "first", "defaults", reviewed_route=defaults)
        self.wait("success", 3)
        self.backend.delegate(self.cid, "first", "inherit")
        self.wait("success", 4)
        self.backend.send(self.cid, "continue", read_only=True)
        self.wait("success", 5)
        requests = {request["prompt"]: request for request in self.requests("first")}
        self.assertEqual(requests["inspect"]["model"], "worker-model")
        self.assertEqual(requests["inspect"]["reasoning"], "low")
        self.assertNotIn("thread", requests["inspect"])
        self.assertNotIn("model", requests["defaults"])
        self.assertNotIn("reasoning", requests["defaults"])
        for prompt in ("lead", "inherit", "continue"):
            self.assertEqual(requests[prompt]["model"], "lead-model")
            self.assertEqual(requests[prompt]["reasoning"], "high")
        self.assertIn("thread", requests["continue"])

    def test_worker_request_settings_survive_restart_without_entering_the_lead_prompt(self):
        provider = self.providers["first"]
        self.providers["first"] = replace(provider, capabilities=provider.capabilities + ("reasoning",))
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        override = WorkerSettings("local-worker-model", "high")
        route = self.backend.worker_route(self.cid, "first", read_objective="inspect", settings=override)
        self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.wait("success", 2)
        self.backend.delegate(self.cid, "first", "other")
        self.wait("success", 3)
        self.backend.edit(self.cid, models={"first": "next-model"}, reasoning={"first": "low"})
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        review = self.backend.preview_summary(self.cid)
        worker, other = review.evidence
        self.assertEqual(worker.requested_model, "local-worker-model")
        self.assertEqual(worker.requested_reasoning, "high")
        self.assertEqual((other.requested_model, other.requested_reasoning), ("", ""))
        self.assertNotIn("local-worker-model", review.prompt)
        self.assertNotIn("requested_reasoning", review.prompt)
        selected = self.backend.selected_run(self.cid, review.workers[0])
        self.assertEqual(selected["requested_model"], "local-worker-model")
        self.assertEqual(selected["requested_reasoning"], "high")
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET requested_model='changed' WHERE id=?", (review.workers[0],))
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(self.cid, review)
        self.assertEqual(len(self.requests("first")), 3)

    def test_worker_settings_respect_capabilities_and_distinct_prompt_limits(self):
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        prompt = "é" * 4001
        with self.assertRaisesRegex(ValueError, "8000"):
            self.backend.worker_route(self.cid, "first", write_objective=prompt)
        with self.assertRaisesRegex(ValueError, "reasoning"):
            self.backend.worker_route(self.cid, "first", read_objective="inspect", settings=WorkerSettings("", "high"))
        route = self.backend.worker_route(self.cid, "first", read_objective=prompt)
        self.backend.delegate(self.cid, "first", prompt, reviewed_route=route)
        self.wait("success", 2)
        self.assertIn(prompt, [request["prompt"] for request in self.requests("first")])

    def test_read_only_worker_review_cannot_be_replayed(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        preview = self.backend.worker_route(self.cid, "first")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.delegate(self.cid, "first", "inspect", reviewed_route=preview)
        route = self.backend.worker_route(self.cid, "first", read_objective="inspect")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.delegate(self.cid, "first", "different context", reviewed_route=route)
        self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.wait("success", 2)
        with self.assertRaisesRegex(ValueError, "review|changed"):
            self.backend.delegate(self.cid, "first", "inspect", reviewed_route=dict(route))
        self.assertEqual(len(self.backend.snapshot()["runs"]), 2)

    def test_fresh_review_does_not_duplicate_a_live_worker_with_the_same_settings(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        first = self.backend.worker_route(self.cid, "first", read_objective="hold")
        self.backend.delegate(self.cid, "first", "hold", reviewed_route=first)
        self.wait("running")

        duplicate = self.backend.worker_route(self.cid, "first", read_objective="hold")
        with self.assertRaisesRegex(DuplicateWorkerError, "already active"):
            self.backend.delegate(self.cid, "first", "hold", reviewed_route=duplicate)
        with self.assertRaisesRegex(ValueError, "already active"):
            self.backend.delegate(self.cid, "first", "hold")
        self.assertEqual(len(self.backend.snapshot()["runs"]), 2)

        alternative = self.backend.worker_route(
            self.cid, "first", read_objective="hold", settings=WorkerSettings("other-model", ""),
        )
        self.backend.delegate(self.cid, "first", "hold", reviewed_route=alternative)
        workers = self.wait("running", 2)
        self.assertEqual({run["requested_model"] for run in workers}, {"", "other-model"})
        for worker in workers:
            self.backend.cancel(worker["id"])
        self.wait("cancelled", 2)

    def test_waiting_and_stopping_workers_still_occupy_their_task(self):
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "lead", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (parent,))
            child = self.backend.add_run(
                self.cid, "first", "inspect", parent=parent, source="worker", read_only=True,
                requested_model="", requested_reasoning="",
            )
        for status in ("approval", "question", "cancelling"):
            with self.subTest(status=status):
                with self.backend.db:
                    self.backend.db.execute("UPDATE runs SET status=? WHERE id=?", (status, child))
                route = self.backend.worker_route(self.cid, "first", read_objective="inspect")
                with self.assertRaisesRegex(ValueError, "already active"):
                    self.backend.delegate(self.cid, "first", "inspect", reviewed_route=route)
        self.assertEqual(self.requests("first"), [])
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (child,))
        retry = self.backend.worker_route(self.cid, "first", read_objective="inspect")
        self.backend.delegate(self.cid, "first", "inspect", reviewed_route=retry)
        self.wait("success", 2)

    def test_distinct_reviews_allow_parallel_tasks_but_cancellation_requires_fresh_review(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        first = self.backend.worker_route(self.cid, "first", read_objective="hold")
        second = self.backend.worker_route(self.cid, "first", read_objective="report")
        self.backend.delegate(self.cid, "first", "hold", reviewed_route=first)
        worker, = self.wait("running")
        self.backend.delegate(self.cid, "first", "report", reviewed_route=second)
        self.wait("success", 2)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.delegate(self.cid, "first", "hold", reviewed_route=first)
        self.backend.cancel(worker["id"])
        self.wait("cancelled")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.delegate(self.cid, "first", "hold", reviewed_route=first)
        retry = self.backend.worker_route(self.cid, "first", read_objective="hold")
        self.backend.delegate(self.cid, "first", "hold", reviewed_route=retry)
        replacement, = self.wait("running")
        self.assertNotEqual(replacement["id"], worker["id"])
        self.backend.cancel(replacement["id"])
        self.wait("cancelled", 2)

    def test_writable_worker_binds_objective_and_expires_after_one_dispatch(self):
        self.backend.send(self.cid, "lead")
        lead, = self.wait("success")
        self.release_fixture_writer()
        route = self.backend.worker_route(self.cid, "first", write_objective="edit fixture")
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", "other task", reviewed_route=route)
        self.backend.delegate(self.cid, "first", "edit fixture", reviewed_route=route)
        completed = self.wait("success", 2)
        self.release_fixture_writer()
        worker, = [run for run in completed if run["parent"] == lead["id"]]
        self.assertFalse(worker["read_only"])
        self.assertEqual((self.workspace / "worker-note.txt").read_text(), "Edited by worker")
        request, = [call for call in self.requests("first") if call["prompt"] == "edit fixture"]
        self.assertNotIn("thread", request)
        self.assertFalse(request["read_only"])
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", "edit fixture", reviewed_route=route)
        self.assertIn("Updated worker-note.txt", self.backend.preview_summary(self.cid).prompt)

    def test_read_only_lead_cannot_authorize_workspace_edits(self):
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait("success")
        with self.assertRaisesRegex(ValueError, "writable lead"):
            self.backend.worker_route(self.cid, "first", write_objective="edit fixture")
        self.backend.delegate(self.cid, "first", "edit fixture")
        self.wait("success", 2)
        self.assertFalse((self.workspace / "worker-note.txt").exists())

    def test_writable_review_expires_after_another_chat_writes(self):
        self.backend.send(self.cid, "lead")
        self.wait("success")
        self.release_fixture_writer()
        route = self.backend.worker_route(self.cid, "first", write_objective="edit fixture")
        self.backend.send(self.backend.create(), "unrelated")
        self.wait("success", 2)
        self.release_fixture_writer()
        with self.assertRaisesRegex(ValueError, "settings changed"):
            self.backend.delegate(self.cid, "first", "edit fixture", reviewed_route=route)
        self.assertFalse((self.workspace / "worker-note.txt").exists())

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "WNOWAIT"), "Verified writer shutdown required")
    def test_proposed_writable_worker_needs_its_own_decision_and_holds_workspace(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "request edits")
        lead, = self.wait("approval")
        self.assertTrue(lead["worker_route"]["workspace_write"])
        self.assertFalse(self.requests("second"))
        self.backend.decide(lead["id"], lead["approval_id"], True)
        child, = self.wait("approval")
        self.assertEqual(child["parent"], lead["id"])
        self.assertFalse(child["read_only"])
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.backend.send(self.backend.create(), "conflict")
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.backend.worker_route(self.cid, "first", write_objective="edit fixture")
        self.backend.decide(child["id"], child["approval_id"], False)
        self.wait("failure")
        self.assertFalse(self.backend.snapshot()["active_writer"])

    def test_worker_proposal_marker_survives_denial_and_restart(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        messages = self.backend.messages(self.cid)
        marked = [message for message in messages if message.get("worker_proposal")]
        self.assertEqual(len(marked), 1)
        self.assertEqual(marked[0]["role"], "assistant")
        self.assertIn("Inspect only this.", marked[0]["text"])
        self.backend.decide(lead["id"], lead["approval_id"], False)
        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        restored = self.backend.messages(self.cid)
        self.assertEqual([row for row in restored if row.get("worker_proposal")], marked)
        self.assertFalse(self.requests("second"))

    def test_manual_worker_rejects_unreviewed_context_before_scheduling(self):
        self.backend.edit(self.cid, both=True, models={"second": "reviewed-model"})
        self.backend.send(self.cid, "lead")
        self.wait("success")
        build = self.backend._request
        objective = "Inspect the workspace"
        for writable in (False, True):
            field = "write_objective" if writable else "read_objective"
            route = self.backend.worker_route(self.cid, "second", **{field: objective})
            for key, value in (
                ("prompt", "Different objective"),
                ("thread", "lead-thread"),
                ("fork_thread", "other-thread"),
                ("state_dir", str(self.state / "provider-first")),
                ("read_only", writable),
                ("read_only", int(not writable)),
                ("model", "other-model"),
                ("reasoning", "high"),
                ("terminal_output", True),
                ("file_reference", "private.txt"),
                ("skill_id", "extra-skill"),
                ("question_forms", True),
            ):
                def changed_request(*args, **kwargs):
                    request = build(*args, **kwargs)
                    request[key] = value
                    return request

                with self.subTest(writable=writable, key=key, value=value):
                    with (
                        patch.object(self.backend, "_request", side_effect=changed_request),
                        patch.object(self.backend, "_schedule", side_effect=AssertionError("scheduled worker")),
                        self.assertRaisesRegex(ValueError, "worker request changed"),
                    ):
                        self.backend.delegate(self.cid, "second", objective, reviewed_route=route)
                    self.assertEqual(len(self.backend.snapshot()["runs"]), 1)
                    self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertFalse(self.requests("second"))

    def test_proposed_writer_rejects_inherited_thread_and_preserves_decision(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "request edits")
        lead, = self.wait("approval")
        self.assertNotIn("_state_dir", lead["worker_route"])
        self.assertNotIn("_review_session", lead["worker_route"])
        build = self.backend._request

        def inherited_thread(*args, **kwargs):
            return dict(build(*args, **kwargs), thread="lead-thread")

        decision = lead["id"], lead["approval_id"]
        with (
            patch.object(self.backend, "_request", side_effect=inherited_thread),
            patch.object(self.backend, "_schedule", side_effect=AssertionError("scheduled worker")),
            self.assertRaisesRegex(ValueError, "worker request changed"),
        ):
            self.backend.decide(*decision, True)
        pending, = self.wait("approval")
        self.assertEqual(pending["approval_id"], lead["approval_id"])
        self.assertEqual(pending["status_revision"], lead["status_revision"])
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertFalse(self.requests("second"))
        self.backend.decide(*decision, False)
        self.wait("success")
        self.assertFalse(self.requests("second"))

    def test_worker_proposal_binds_the_displayed_model_and_workspace(self):
        self.backend.edit(self.cid, both=True, models={"second": "reviewed-model"})
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        route = lead["worker_route"]
        self.assertEqual(route["workspace"], str(self.workspace.resolve()))
        self.assertEqual(route["provider_name"], "Second")
        self.assertEqual(route["model"], "reviewed-model")
        self.assertEqual(route["parent"], lead["id"])
        self.assertEqual(lead["approval_text"], "Inspect only this.")
        self.assertNotIn("_attempts", route)
        self.assertNotIn("_read_objective", route)
        self.assertNotIn(str(self.workspace), self.backend.run(lead["id"])["approval_text"])
        route["model"] = "mutated-snapshot"
        self.backend.decide(lead["id"], lead["approval_id"], True)
        self.wait("success", 2)
        self.assertEqual(self.requests("second")[0]["model"], "reviewed-model")

    def test_proposal_model_override_cannot_change_capture_or_bypass_saved_route(self):
        self.backend.edit(self.cid, both=True, models={"second": "saved"})
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        decision = lead["id"], lead["approval_id"]
        settings = WorkerSettings("chosen", "")
        with self.assertRaisesRegex(ValueError, "requires approval"):
            self.backend.decide(*decision, False, worker_settings=settings)
        with self.assertRaisesRegex(ValueError, "capture separately"):
            self.backend.decide(*decision, True, worker_settings=replace(settings, capture_output=True))
        with self.assertRaisesRegex(ValueError, "reasoning effort"):
            self.backend.decide(*decision, True, worker_settings=replace(settings, reasoning="high"))
        with self.backend.db:
            self.backend.db.execute(
                "UPDATE conversations SET models=? WHERE id=?", (json.dumps({"second": "changed"}), self.cid),
            )
        with self.assertRaisesRegex(ValueError, "Worker settings changed"):
            self.backend.decide(*decision, True, worker_settings=settings)
        self.assertFalse(self.requests("second"))
        self.assertEqual(self.backend.run(lead["id"])["status"], "approval")
        self.assertEqual(self.backend.proposals[lead["id"]].route["model"], "saved")
        self.backend.decide(*decision, False)

    def test_proposal_capture_rechecks_the_worker_and_does_not_survive_a_failed_approval(self):
        original = self.providers["second"]
        worker = replace(original, capabilities=original.capabilities + ("terminal_output",))
        self.providers["second"] = worker
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        self.assertTrue(lead["worker_route"]["can_capture_output"])
        decision = lead["id"], lead["approval_id"]
        with self.assertRaisesRegex(ValueError, "Capture requires"):
            self.backend.decide(*decision, False, capture_output=True)
        self.providers["second"] = original
        with self.assertRaisesRegex(ValueError, "cannot capture"):
            self.backend.decide(*decision, True, capture_output=True)
        self.assertFalse(self.requests("second"))
        self.providers["second"] = worker
        self.backend.decide(*decision, True)
        self.wait("success", 2)
        self.assertNotIn("terminal_output", self.requests("second")[0])

    def test_manual_review_rejects_worker_replacement_with_the_same_public_name(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "lead")
        self.wait("success")
        route = self.backend.worker_route(self.cid, "second", read_objective="reviewed objective")
        original = self.providers["second"]
        replacement = self.state / "other.py"
        replacement.write_bytes(original.adapter.read_bytes())
        self.providers["second"] = replace(original, adapter=replacement)
        with patch.object(self.backend, "_start") as start:
            with self.assertRaisesRegex(ValueError, "Worker settings changed"):
                self.backend.delegate(self.cid, "second", "reviewed objective", reviewed_route=route)
            start.assert_not_called()
        self.assertEqual(len(self.backend.snapshot()["runs"]), 1)
        self.assertFalse(self.requests("second"))

    def test_proposal_rejects_provider_drift_without_exposing_the_adapter(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        original = self.providers["second"]
        self.assertNotIn(str(original.adapter), json.dumps(lead["worker_route"]))
        self.assertFalse(lead["worker_route"]["can_capture_output"])
        with self.assertRaisesRegex(ValueError, "Capture requires"):
            self.backend.decide(lead["id"], lead["approval_id"], True, capture_output=True)
        self.providers["second"] = replace(original, default_effort="high")
        with patch.object(self.backend, "_start") as start:
            with self.assertRaisesRegex(ValueError, "Worker settings changed"):
                self.backend.decide(lead["id"], lead["approval_id"], True)
            start.assert_not_called()
        self.assertEqual(self.backend.run(lead["id"])["status"], "approval")
        self.backend.decide(lead["id"], lead["approval_id"], False)
        self.assertFalse(self.requests("second"))

    def test_worker_proposal_cannot_run_with_changed_settings(self):
        self.backend.edit(self.cid, both=True, models={"second": "reviewed-model"})
        self.backend.send(self.cid, "split")
        lead = self.wait("approval")[0]
        # Simulate routing drift outside the UI, which ordinarily locks edits.
        with self.backend.db:
            self.backend.db.execute(
                "UPDATE conversations SET models=? WHERE id=?",
                (json.dumps({"second": "changed-model"}), self.cid),
            )
        with self.assertRaisesRegex(ValueError, "Worker settings changed"):
            self.backend.decide(lead["id"], lead["approval_id"], True)
        self.assertFalse(self.requests("second"))
        self.assertEqual(self.backend.run(lead["id"])["status"], "approval")
        self.backend.decide(lead["id"], lead["approval_id"], False)
        self.assertNotIn(lead["id"], self.backend.proposals)

    def test_delegate_requires_confirmation_and_guards_summary(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        run = self.wait("approval")[0]
        self.assertFalse(self.requests("second"))
        self.backend.edit(self.cid, draft="retain")
        self.backend.decide(run["id"], run["approval_id"], True)
        self.wait("success", 2)
        with self.assertRaises(ValueError):
            self.backend.decide(run["id"], run["approval_id"], True)
        request = self.requests("second")[0]
        self.assertEqual(request["prompt"], "Inspect only this.")
        self.assertNotIn("thread", request)
        self.assertTrue(request["read_only"])

        self.release_fixture_writer()
        preview = self.backend.preview_summary(self.cid)
        self.assertIn("answer from provider-second", preview.prompt)
        with self.assertRaises(ValueError):
            self.backend.summarize(self.cid, "stale preview")
        self.backend.summarize(self.cid, preview)
        self.wait("success", 3)
        self.assertEqual(self.backend.snapshot()["conversations"][0]["draft"], "retain")

    def test_stop_tree_after_lead_success_keeps_other_chat_running(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "Finished lead")
        lead = self.wait("success")[0]
        self.backend.delegate(self.cid, "first", "hold")
        self.backend.delegate(self.cid, "second", "hold")
        self.wait("running", 2)
        other = self.backend.create()
        self.backend.send(other, "hold", read_only=True)
        self.wait("running", 3)
        self.backend.cancel(lead["id"])
        stopped = self.wait("cancelled", 2)
        self.assertEqual({item["parent"] for item in stopped}, {lead["id"]})
        self.assertEqual({item["provider"] for item in stopped}, {"first", "second"})
        self.assertEqual(self.backend.run(lead["id"])["status"], "success")
        survivor = self.wait("running")[0]
        self.assertEqual(survivor["conversation"], other)
        self.backend.cancel(survivor["id"])
        self.wait("cancelled", 3)

    def test_stopped_lead_retains_reports_after_workers_finish_without_new_delegation(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "hold", read_only=True)
        lead, = self.wait("running")
        self.backend.delegate(self.cid, "second", "collect results")
        worker, = self.wait("success")
        self.backend.cancel(lead["id"], include_workers=False)
        self.wait("cancelled")
        self.assertFalse(self.backend.can_delegate(self.cid))
        self.assertTrue(self.backend.can_summarize(self.cid))
        review = self.backend.preview_summary(self.cid)
        self.assertEqual(review.workers, (worker["id"],))
        self.assertEqual(review.parent, lead["id"])
        self.assertTrue(review.read_only)
        self.assertIn("lead turn was stopped", review.prompt)
        self.assertIn("answer from provider-second", review.prompt)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (lead["id"],))
        with self.assertRaisesRegex(ValueError, "results changed"):
            self.backend.summarize(self.cid, review)
        self.assertFalse(self.backend.can_delegate(self.cid))
        self.assertIn("lead turn failed", self.backend.preview_summary(self.cid).prompt)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (lead["id"],))
        self.assertFalse(self.backend.can_summarize(self.cid))
        with self.assertRaises(ValueError):
            self.backend.preview_summary(self.cid)

    def test_stopping_only_the_previewed_lead_keeps_its_workers_running(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "hold")
        lead, = self.wait("running")
        self.backend.delegate(self.cid, "second", "hold")
        self.wait("running", 2)
        self.backend.cancel(lead["id"], include_workers=False)
        stopped, = self.wait("cancelled")
        self.assertEqual(stopped["id"], lead["id"])
        worker, = self.wait("running")
        self.assertEqual(worker["parent"], lead["id"])
        self.backend.cancel(worker["id"])
        self.wait("cancelled", 2)

    def test_parallel_cancellation_and_routing_guard(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "hold")
        lead = self.wait("running")[0]
        self.backend.delegate(self.cid, "second", "hold")
        self.backend.delegate(self.cid, "first", "hold")
        self.wait("running", 3)
        with self.assertRaises(ValueError):
            self.backend.edit(self.cid, lead="second")
        with self.assertRaises(ValueError):
            self.backend.delete(self.cid)
        self.backend.cancel(lead["id"])
        self.wait("cancelled", 3)

    def test_reviewed_revision_is_required_even_when_the_same_approval_returns(self):
        self.backend.send(self.cid, "approve")
        run, = self.wait("approval")
        rid = run["id"]
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='running' WHERE id=?", (rid,))
            self.backend.db.execute("UPDATE runs SET status='approval' WHERE id=?", (rid,))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.backend.decide(rid, run["approval_id"], True, run["status_revision"])
        current = self.backend.run(rid)
        self.assertEqual(current["status"], "approval")
        self.backend.decide(rid, run["approval_id"], True, current["status_revision"])
        self.wait("success")

    def test_decision_rejects_a_replaced_approval_between_check_and_consumption(self):
        self.backend.send(self.cid, "approve")
        run, = self.wait("approval")
        rid = run["id"]
        turn = self.backend.turns[rid]

        def replace_approval(run_id):
            with closing(sqlite3.connect(self.state / "history.sqlite3")) as other:
                with other:
                    other.execute("UPDATE runs SET approval_id='replacement' WHERE id=?", (run_id,))

        with patch.object(self.backend, "_flush_control_rejection", side_effect=replace_approval):
            with patch.object(turn, "control") as dispatch:
                with self.assertRaisesRegex(ValueError, "expired"):
                    self.backend.decide(rid, "a", True)
                dispatch.assert_not_called()
        self.assertEqual(self.backend.run(rid)["approval_id"], "replacement")
        self.backend.cancel(rid)

    def test_answer_rejects_a_replaced_question_between_check_and_consumption(self):
        self.backend.send(self.cid, "ask")
        run, = self.wait("question")
        rid = run["id"]
        turn = self.backend.turns[rid]

        def replace_question(run_id):
            with closing(sqlite3.connect(self.state / "history.sqlite3")) as other:
                with other:
                    other.execute("UPDATE runs SET status='running' WHERE id=?", (run_id,))
                    other.execute("UPDATE runs SET status='question' WHERE id=?", (run_id,))

        with patch.object(self.backend, "_flush_control_rejection", side_effect=replace_question):
            with patch.object(turn, "control") as dispatch:
                with self.assertRaisesRegex(ValueError, "expired"):
                    self.backend.answer(rid, "q1", text="Keep private")
                dispatch.assert_not_called()
        self.assertEqual(self.backend.run(rid)["status"], "question")
        with self.assertRaisesRegex(ValueError, "expired"):
            self.backend.answer(rid, "q1", text="Keep private", expected_revision=run["status_revision"])
        self.assertNotIn("Keep private", str(self.backend.messages(self.cid)))
        self.backend.cancel(rid)

    def test_question_answer_is_transient_and_single_use(self):
        self.backend.send(self.cid, "ask")
        run = self.wait("question")[0]
        self.assertEqual(run["question_text"], "Transient question?")
        self.assertTrue(self.backend.live(self.cid))
        self.assertEqual(self.backend.selected_run(self.cid, run["id"]), run)
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        try:
            self.assertNotIn("question_text", observer.snapshot()["runs"][0])
            self.assertNotIn("question_text", observer.selected_run(self.cid, run["id"]))
        finally:
            observer.close()
        for text in ("   ", "é" * 2049, "bad\x00answer"):
            with self.assertRaises(ValueError):
                self.backend.answer(run["id"], "q1", text=text)
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "stale", text="transient response")
        self.backend.answer(run["id"], "q1", text="transient response")
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "q1", text="transient response")
        self.wait("success")
        transcript = str(self.backend.messages(self.cid))
        self.assertIn("Adapter sent the answer", transcript)
        self.assertNotIn("transient response", transcript)
        self.assertNotIn("Transient question?", transcript)
        self.assertFalse(self.backend.questions)

    def test_question_choice_uses_only_original_options_after_commit(self):
        self.backend.send(self.cid, "select one")
        run = self.wait("question")[0]
        run["question_options"][0]["id"] = "forged"
        for choice in ("", "forged", "Second"):
            with self.assertRaises(ValueError):
                self.backend.answer(run["id"], "q1", choice=choice)
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "q1", choice="opt2", text="extra")
        turn = self.backend.turns[run["id"]]
        with patch.object(turn, "control") as dispatch:
            with (
                patch.object(self.backend, "append", side_effect=sqlite3.OperationalError("busy")),
                self.assertRaises(sqlite3.OperationalError),
            ):
                self.backend.answer(run["id"], "q1", choice="opt2")
            dispatch.assert_not_called()
        self.backend.answer(run["id"], "q1", choice="opt2")
        self.wait("success")

    def test_answer_commits_consumption_before_dispatch(self):
        self.backend.send(self.cid, "ask")
        run = self.wait("question")[0]
        turn = self.backend.turns[run["id"]]
        original_control = turn.control
        answer = "transient response"

        def observe_committed_answer(command):
            with closing(sqlite3.connect(self.state / "history.sqlite3")) as observer:
                status = observer.execute(
                    "SELECT status FROM runs WHERE id=?", (run["id"],)
                ).fetchone()[0]
                messages = [row[0] for row in observer.execute(
                    "SELECT text FROM messages WHERE run=? ORDER BY sequence", (run["id"],)
                )]
            self.assertEqual(status, "running")
            self.assertIn("Answer submitted. Delivery unconfirmed.", messages)
            self.assertNotIn(answer, "".join(messages))
            self.assertEqual(command["text"], answer)
            original_control(command)

        with patch.object(turn, "control", side_effect=observe_committed_answer) as dispatch:
            self.backend.answer(run["id"], "q1", text=answer)
            dispatch.assert_called_once()
        self.wait("success")

    def test_stop_invalidates_question(self):
        self.backend.send(self.cid, "ask")
        run = self.wait("question")[0]
        self.backend.cancel(run["id"])
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "q1", text="too late")
        self.wait("cancelled")
        self.assertFalse(self.backend.questions)

    def test_malformed_question_options_fail_closed(self):
        option = {"id": "one", "label": "First"}
        for options in (None, [option, option], [{"label": "no id"}], [option] * 17):
            event = {"type": "question", "text": "Which?", "id": "q1", "options": options}
            with self.assertRaises(ValueError):
                decode((json.dumps(event) + "\n").encode())

    def test_approval_metadata_cannot_claim_a_host_proposal_or_invalid_denial(self):
        base = {"type": "approval", "text": "Request", "id": "a"}
        for fields in (
            {"approval_kind": "delegation"},
            {"approval_kind": None},
            {"approval_kind": []},
            {"denial_ends_turn": "true"},
            {"denial_ends_turn": 1},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                decode((json.dumps({**base, **fields}) + "\n").encode())

    def test_native_approval_and_mismatched_resume(self):
        self.backend.send(self.cid, "approve")
        run = self.wait("approval")[0]
        with self.assertRaises(ValueError):
            self.backend.decide(run["id"], "invalid", True)
        self.backend.decide(run["id"], "a", True)
        self.wait("success")
        self.assertTrue(any("Adapter sent Allow" in row["text"] for row in self.backend.messages(self.cid)))
        self.release_fixture_writer()
        self.backend.send(self.cid, "mismatch")
        self.wait("unknown")
        self.assertEqual(len(self.requests("first")), 2)

    def test_unknown_worker_keeps_its_own_write_reservation_across_restart(self):
        self.backend.send(self.cid, "lead")
        lead, = self.wait("success")
        self.release_fixture_writer()
        route = self.backend.worker_route(self.cid, "first", write_objective="broken")
        self.backend.delegate(self.cid, "first", "broken", reviewed_route=route)
        worker, = self.wait("unknown")
        self.assertEqual(worker["parent"], lead["id"])

        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        snapshot = self.backend.snapshot()
        self.assertEqual(snapshot["uncertain_writer"], worker["id"])
        self.assertEqual(snapshot["writer_details"]["kind"], "worker")
        self.assertEqual(snapshot["writer_details"]["source_run"], worker["id"])
        with self.assertRaises(ValueError):
            self.backend.confirm_writer_stopped(lead["id"])
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.backend.send(self.backend.create(), "another writer")

        self.backend.confirm_writer_stopped(worker["id"])
        self.assertFalse(self.backend.snapshot()["uncertain_writer"])
        self.assertEqual(len(self.requests("first")), 2)

    def test_unknown_writer_blocks_new_writes_across_restart(self):
        self.backend.send(self.cid, "broken")
        run = self.wait("unknown")[0]
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.snapshot()["uncertain_writer"], run["id"])
        other = self.backend.create()
        with self.assertRaisesRegex(ValueError, "workspace"):
            self.backend.send(other, "unsafe")
        with self.assertRaises(ValueError):
            self.backend.confirm_writer_stopped("another-run")
        self.backend.send(other, "safe", read_only=True)
        self.wait("success")
        self.backend.confirm_writer_stopped(run["id"])
        self.backend.send(other, "new turn")
        self.wait("success", 2)

    def test_unverified_writable_worker_approval_sends_only_stop(self):
        self.backend.send(self.cid, "lead")
        lead, = self.wait("success")
        self.release_fixture_writer()
        objective = "expire write request"
        route = self.backend.worker_route(self.cid, "first", write_objective=objective)
        self.backend.delegate(self.cid, "first", objective, reviewed_route=route)
        worker, = self.wait("approval")
        self.assertEqual(worker["parent"], lead["id"])
        turn = self.backend.turns[worker["id"]]
        with patch.object(turn, "installation_current", return_value=False) as check:
            self.backend.decide(worker["id"], worker["approval_id"], True)
            turn.worker.join(timeout=4)
            check.assert_called_once_with()
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(worker["id"])["status"], "cancelled")
        self.assertEqual(self.backend.run(lead["id"])["status"], "success")
        history = self.backend.messages(self.cid, run_id=worker["id"])
        self.assertIn("Approval was not sent", str(history))
        self.assertNotIn("No adapter receipt", str(history))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.backend.decide(worker["id"], worker["approval_id"], True)

    def test_unverified_answer_is_neither_sent_nor_saved(self):
        self.backend.send(self.cid, "ask")
        run, = self.wait("question")
        turn = self.backend.turns[run["id"]]
        with patch.object(turn, "installation_current", return_value=False) as check:
            self.backend.answer(run["id"], "q1", text="transient response")
            turn.worker.join(timeout=4)
            check.assert_called_once_with()
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(run["id"])["status"], "cancelled")
        history = str(self.backend.messages(self.cid))
        self.assertIn("Answer was not sent", history)
        self.assertNotIn("transient response", history)
        self.assertNotIn("No adapter receipt", history)

    def test_stop_wins_while_the_answer_installation_check_is_in_progress(self):
        self.backend.send(self.cid, "ask")
        run, = self.wait("question")
        turn = self.backend.turns[run["id"]]
        checking = threading.Event()
        release = threading.Event()

        def wait_for_stop():
            checking.set()
            return release.wait(timeout=4)

        with patch.object(turn, "installation_current", side_effect=wait_for_stop):
            try:
                self.backend.answer(run["id"], "q1", text="transient response")
                self.assertTrue(checking.wait(timeout=2))
                self.backend.cancel(run["id"])
            finally:
                release.set()
            turn.worker.join(timeout=4)
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(run["id"])["status"], "cancelled")
        self.assertNotIn("Adapter sent the answer", str(self.backend.messages(self.cid)))

    def test_denial_still_reaches_the_original_process_without_a_resolver_lookup(self):
        self.backend.send(self.cid, "approve")
        run, = self.wait("approval")
        turn = self.backend.turns[run["id"]]
        with patch.object(turn, "installation_current", return_value=False) as check:
            self.backend.decide(run["id"], "a", False)
            turn.worker.join(timeout=4)
            check.assert_not_called()
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(run["id"])["status"], "failure")
        self.assertIn("Deny selected for request a", str(self.backend.messages(self.cid)))

    def test_removed_provider_can_still_finish_its_pending_run(self):
        self.backend.send(self.cid, "ask")
        run, = self.wait("question")
        turn = self.backend.turns[run["id"]]
        del self.providers["first"]
        with self.assertRaisesRegex(ValueError, "provider changed"):
            self.backend.answer(run["id"], "q1", text="transient response")
        self.backend.cancel(run["id"])
        turn.worker.join(timeout=4)
        self.assertFalse(turn.worker.is_alive())
        self.assertEqual(self.backend.run(run["id"])["status"], "cancelled")
        self.assertNotIn(run["id"], self.backend.turns)
        self.assertNotIn(run["id"], self.backend.questions)
        self.assertNotIn("transient response", str(self.backend.messages(self.cid)))

    def test_replaced_provider_cannot_receive_a_pending_approval_or_answer(self):
        original = self.providers["first"]
        for prompt, status in (("approve", "approval"), ("ask", "question")):
            with self.subTest(status=status):
                self.backend.send(self.cid, prompt)
                run, = self.wait(status)
                turn = self.backend.turns[run["id"]]
                self.providers["first"] = replace(original, name="Replacement")
                try:
                    with patch.object(turn, "control") as dispatch:
                        with self.assertRaisesRegex(ValueError, "provider changed"):
                            if status == "approval":
                                self.backend.decide(run["id"], "a", True)
                            else:
                                self.backend.answer(run["id"], "q1", text="transient response")
                        dispatch.assert_not_called()
                    self.assertEqual(self.backend.run(run["id"])["status"], status)
                    if status == "approval":
                        self.backend.decide(run["id"], "a", False)
                    else:
                        self.backend.cancel(run["id"])
                    turn.worker.join(timeout=4)
                    self.assertFalse(turn.worker.is_alive())
                finally:
                    self.providers["first"] = original
                self.release_fixture_writer()

    def test_history_failure_cannot_dispatch_approval(self):
        self.backend.send(self.cid, "approve")
        run = self.wait("approval")[0]
        turn = self.backend.turns[run["id"]]
        with patch.object(turn, "control") as dispatch:
            with patch.object(self.backend, "append", side_effect=sqlite3.OperationalError("busy")):
                with self.assertRaises(sqlite3.OperationalError):
                    self.backend.decide(run["id"], "a", True)
            dispatch.assert_not_called()
        self.assertEqual(self.backend.run(run["id"])["status"], "approval")
        self.backend.decide(run["id"], "a", True)
        self.wait("success")

    def test_receipt_commit_failure_retains_observation_for_terminal_record(self):
        self.backend.db.execute("PRAGMA busy_timeout=0")
        for choice, kind, expected in (
            ("Allow", "decision_received", "Adapter sent Allow for request r1."),
            ("Answer", "answer_received", "Adapter sent the answer."),
        ):
            with self.subTest(choice=choice):
                with self.backend.db:
                    rid, turn = self.backend._schedule(
                        self.cid, self.providers["first"], "fixture", {"read_only": True}
                    )
                self.backend.turns[rid] = turn
                self.backend.pending_receipts[rid] = {"r1": PendingReceipt(choice)}
                with closing(sqlite3.connect(self.state / "history.sqlite3")) as reader:
                    reader.execute("BEGIN")
                    reader.execute("SELECT id FROM runs").fetchall()
                    with self.assertRaisesRegex(ValueError, "Could not record"):
                        self.backend._record(rid, {"type": kind, "id": "r1"})
                    self.assertTrue(self.backend.pending_receipts[rid]["r1"].observed)
                self.backend._record(rid, {"type": "done", "status": "unknown"})
                messages = [row["text"] for row in self.backend.messages(self.cid) if row["run"] == rid]
                self.assertIn(expected, messages)
                self.assertNotIn("No adapter receipt", str(messages))
                self.assertNotIn(rid, self.backend.pending_receipts)

    def test_terminal_closes_outstanding_receipts(self):
        self.backend.send(self.cid, "approve")
        run = self.wait("approval")[0]
        self.backend.decide(run["id"], "a", False)
        self.wait("failure")
        self.assertTrue(any("No adapter receipt arrived" in row["text"]
                            for row in self.backend.messages(self.cid)))

    def test_stopping_turn_never_waits_for_history_writer(self):
        with self.backend.db:
            rid, turn = self.backend._schedule(
                self.cid, self.providers["first"], "fixture", {"read_only": True}
            )
        self.backend.turns[rid] = turn
        turn.cancel()
        self.backend.db.execute("PRAGMA busy_timeout=2000")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as writer:
            writer.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            with self.assertRaisesRegex(ValueError, "Could not record"):
                self.backend._record(rid, {"type": "delta", "text": "blocked"})
            self.assertLess(time.monotonic() - started, 1)
        timeout = self.backend.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertEqual(timeout, 2000)
        self.backend._record(rid, {"type": "delta", "text": "available"})
        self.backend._record(rid, {"type": "done", "status": "cancelled"})
        self.assertIn("available", [row["text"] for row in self.backend.messages(self.cid)])

    def test_output_during_cancellation_is_retained(self):
        self.backend.send(self.cid, "hold")
        run = self.wait("running")[0]
        with self.backend.lock:
            self.backend.cancel(run["id"])
            self.backend._event(run["id"], {"type": "delta", "text": "final output"})
        self.wait("cancelled")
        self.assertTrue(any(row["text"] == "final output" for row in self.backend.messages(self.cid)))

    def test_rejected_prompt_does_not_change_codex_model(self):
        self.providers["codex"] = Provider(
            "codex", "Codex", ("model",), Path(__file__).with_name("worker.py"),
        )
        self.backend.edit(self.cid, lead="codex", models={"codex": "old"})
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, " ", model="new")
        self.assertEqual(self.backend.snapshot()["conversations"][0]["models"], {"codex": "old"})

    def test_removed_effort_blocks_dispatch_until_reviewed_reset(self):
        provider = self.backend.providers["first"]
        self.backend.providers["first"] = replace(
            provider, capabilities=provider.capabilities + ("reasoning",), reasoning_efforts=("low", "max"),
        )
        with self.assertRaisesRegex(ValueError, "selected reasoning effort"):
            self.backend.edit(self.cid, reasoning={"first": "ultra"})
        self.backend.edit(self.cid, reasoning={"first": "max"})
        self.backend.providers["first"] = replace(self.backend.providers["first"], reasoning_efforts=("low",))
        with self.assertRaisesRegex(ValueError, "saved reasoning effort"):
            self.backend.send(self.cid, "Do not dispatch")
        self.assertFalse(self.backend.snapshot()["runs"])
        self.backend.reset_unsupported_settings(self.cid, "first", {"reasoning": "max"})
        self.assertEqual(self.backend.snapshot()["conversations"][0]["reasoning"], {})

    def test_claude_model_validation_matches_local_adapter(self):
        validate_model("claude", "provider/model:1.0")
        for model in ("not a model", "--option", "x" * 257):
            with self.assertRaises(ValueError):
                validate_model("claude", model)

    def test_blank_proposal_never_asks_for_approval(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "blank delegation")
        self.wait("success")
        self.assertFalse(self.backend.proposals)

    def test_orphan_decision_is_rejected_before_history_changes(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "approval")
            self.backend.db.execute(
                "UPDATE runs SET status='approval', approval_id='orphan' WHERE id=?", (rid,)
            )
        with self.assertRaisesRegex(ValueError, "expired"):
            self.backend.decide(rid, "orphan", True)
        self.assertEqual(self.backend.run(rid)["status"], "approval")

    @contextmanager
    def reject_control_during_read(self, turn):
        # Allow the initial history commit, then block only the correction.
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as reader:
            def reject(command):
                reader.execute("BEGIN")
                reader.execute("SELECT id FROM runs").fetchall()
                raise ValueError("Turn ended")

            with patch.object(turn, "control", side_effect=reject) as dispatch:
                yield
                dispatch.assert_called_once()

    def test_stop_expires_controls_before_history_can_record_cancellation(self):
        for kind in ("approval", "question"):
            with self.subTest(kind=kind):
                with self.backend.db:
                    rid, turn = self.backend._schedule(
                        self.cid, self.providers["first"], "fixture", {"read_only": False}
                    )
                self.backend.turns[rid] = turn
                self.backend._record(rid, {"type": kind, "id": "request", "text": "Proceed?", "options": []})
                turn.cancel()
                self.assertEqual(self.backend.run(rid)["status"], kind)
                displayed = self.backend.selected_run(self.cid, rid)
                self.assertEqual(displayed["status"], "cancelling")
                self.assertFalse(displayed.get("approval_id"))
                self.assertFalse(displayed.get("question_id"))
                before = self.backend.messages(self.cid)
                with patch.object(turn, "control") as dispatch:
                    with self.assertRaisesRegex(ValueError, "expired"):
                        if kind == "approval":
                            self.backend.decide(rid, "request", False)
                        else:
                            self.backend.answer(rid, "request", text="late answer")
                    dispatch.assert_not_called()
                self.assertEqual(self.backend.messages(self.cid), before)
                self.backend._record(rid, {"type": "done", "status": "cancelled"})

    def test_rejected_interactive_controls_recover_only_the_outcome(self):
        self.backend.db.execute("PRAGMA busy_timeout=0")
        for kind, action in (("approval", "decision"), ("question", "answer")):
            with self.subTest(kind=kind):
                with self.backend.db:
                    rid, turn = self.backend._schedule(
                        self.cid, self.providers["first"], "fixture", {"read_only": False}
                    )
                self.backend.turns[rid] = turn
                self.backend._record(rid, {"type": kind, "id": "request", "text": "Proceed?", "options": []})
                with self.reject_control_during_read(turn):
                    with self.assertRaises(sqlite3.OperationalError):
                        if kind == "approval":
                            self.backend.decide(rid, "request", False)
                        else:
                            self.backend.answer(rid, "request", text="private response")
                self.assertTrue(turn.stopping)
                self.backend._record(rid, {"type": "done", "status": "unknown"})
                messages = [row["text"] for row in self.backend.messages(self.cid) if row["run"] == rid]
                self.assertEqual(messages.count(f"Could not queue the {action}. Requested cancellation."), 1)
                self.assertNotIn("private response", str(messages))
                self.assertNotIn("No adapter receipt", str(messages))

    def image_steer_run(self):
        provider = self.providers["first"]
        self.providers["first"] = replace(provider, capabilities=provider.capabilities + ("image_steer",))
        with self.backend.db:
            rid, turn = self.backend._schedule(
                self.cid, self.providers["first"], "fixture",
                {"read_only": True, "model": "selected", "reasoning": "high"},
            )
        self.backend.turns[rid] = turn
        self.addCleanup(self.backend.turns.pop, rid, None)
        return rid, turn

    def test_steering_expires_if_run_resumes_during_installation_check(self):
        rid, turn = self.image_steer_run()
        text = "Before the next question"

        def interrupt_and_resume():
            with self.backend.db:
                self.backend.db.execute("UPDATE runs SET status='question' WHERE id=?", (rid,))
                self.backend.db.execute("UPDATE runs SET status='running' WHERE id=?", (rid,))
            return True

        with (
            patch.object(turn, "control") as dispatch,
            patch.object(turn, "installation_current", side_effect=interrupt_and_resume),
        ):
            with self.subTest(kind="text"), self.assertRaisesRegex(ValueError, "changed"):
                self.backend.steer(rid, text)
            target = self.backend.image_steer_target(rid, text)
            with self.subTest(kind="image"), self.assertRaisesRegex(ValueError, "changed"):
                self.backend.steer_images(target, ["data:image/png;base64,YQ=="])
            dispatch.assert_not_called()
        self.assertNotIn(text, str(self.backend.messages(self.cid)))

    def test_steering_rechecks_installation_and_completion_before_saving_instructions(self):
        rid, turn = self.image_steer_run()
        text = "New worker instructions"
        target = self.backend.image_steer_target(rid, text)
        image = "data:image/png;base64,YQ=="

        def finish_during_check():
            turn.completion_received = True
            return True

        with patch.object(turn, "control") as dispatch:
            for check in (lambda: False, finish_during_check):
                with patch.object(turn, "installation_current", side_effect=check):
                    turn.completion_received = False
                    with self.assertRaises(ValueError):
                        self.backend.steer(rid, text)
                    turn.completion_received = False
                    with self.assertRaises(ValueError):
                        self.backend.steer_images(target, [image])
            turn.completion_received = False
            turn.stopping = True
            with self.assertRaises(ValueError):
                self.backend.steer(rid, text)
            turn.stopping = False
            self.providers["first"] = replace(self.providers["first"], name="Replacement")
            with self.assertRaises(ValueError):
                self.backend.steer(rid, text)
            dispatch.assert_not_called()
        self.assertNotIn(text, str(self.backend.messages(self.cid)))

    def test_image_steer_binds_reviewed_run_and_keeps_data_out_of_history(self):
        rid, turn = self.image_steer_run()
        text = "  Compare these in order  "
        target = self.backend.image_steer_target(rid, text)
        self.assertTrue(target.read_only)
        self.assertEqual((target.model, target.reasoning), ("selected", "high"))
        urls = ["data:image/png;base64,YQ==", "data:image/jpeg;base64,Yg=="]
        with patch.object(turn, "control") as dispatch:
            self.backend.steer_images(target, urls)
            dispatch.assert_called_once_with({"op": "steer_images", "text": text, "images": urls})
            urls.clear()
            self.assertEqual(len(dispatch.call_args.args[0]["images"]), 2)
        history = str(list(self.backend.db.iterdump()))
        self.assertNotIn("data:image/", history)
        self.assertIn(text, history)
        self.assertIn("Attached images (2)", history)

    def test_image_steer_rejects_invalid_or_stale_inputs_before_queue_or_history(self):
        rid, turn = self.image_steer_run()
        target = self.backend.image_steer_target(rid, "Compare")
        url = "data:image/png;base64,YQ=="
        with patch.object(turn, "control") as dispatch:
            for invalid in ([], [url] * 5, ["file:///image.png"], [url, "invalid"]):
                with self.assertRaises(ValueError):
                    self.backend.steer_images(target, invalid)
            for change in ({"model": "other"}, {"read_only": False}, {"provider": "second"}):
                with self.assertRaises(ValueError):
                    self.backend.steer_images(replace(target, **change), [url])
            turn.completion_received = True
            with self.assertRaises(ValueError):
                self.backend.steer_images(target, [url])
            turn.completion_received = False
            self.providers["first"] = replace(self.providers["first"], capabilities=("steer",))
            with self.assertRaises(ValueError):
                self.backend.steer_images(target, [url])
            dispatch.assert_not_called()
        self.assertNotIn("Compare", str(self.backend.messages(self.cid)))

    def test_image_steer_queue_failure_leaves_only_the_correction_and_text(self):
        rid, turn = self.image_steer_run()
        target = self.backend.image_steer_target(rid, "Compare")
        with patch.object(turn, "control", side_effect=ValueError("busy")) as dispatch:
            with self.assertRaises(ValueError):
                self.backend.steer_images(target, ["data:image/png;base64,YQ=="])
            dispatch.assert_called_once()
        history = str(self.backend.messages(self.cid))
        self.assertIn("Steering could not be queued", history)
        self.assertNotIn("data:image/", history)

    def test_rejected_steer_survives_failed_commit_without_redispatch(self):
        self.backend.db.execute("PRAGMA busy_timeout=0")
        for another_steer in (False, True):
            with self.subTest(another_steer=another_steer):
                with self.backend.db:
                    rid, turn = self.backend._schedule(
                        self.cid, self.providers["first"], "fixture", {"read_only": True}
                    )
                self.backend.turns[rid] = turn
                with self.reject_control_during_read(turn):
                    with self.assertRaises(sqlite3.OperationalError):
                        self.backend.steer(rid, "Rejected instruction")

                with patch.object(turn, "control") as dispatch:
                    if another_steer:
                        self.backend.steer(rid, "New instruction")
                    self.backend._record(rid, {"type": "done", "status": "unknown"})
                    if another_steer:
                        dispatch.assert_called_once_with({"op": "steer", "text": "New instruction"})
                    else:
                        dispatch.assert_not_called()
                messages = [row["text"] for row in self.backend.messages(self.cid) if row["run"] == rid]
                correction = "Steering could not be queued."
                self.assertEqual(messages.count(correction), 1)
                self.assertGreater(messages.index(correction), messages.index("Rejected instruction"))
                if another_steer:
                    self.assertLess(messages.index(correction), messages.index("New instruction"))
                self.assertNotIn(rid, self.backend._rejected_controls)

    def test_steering_is_not_sent_when_storage_rejects_history(self):
        self.backend.send(self.cid, "hold")
        run = self.wait("running")[0]
        with self.backend.lock:
            turn = self.backend.turns[run["id"]]
            with patch.object(turn, "control") as dispatch:
                with patch.object(self.backend, "append", side_effect=sqlite3.OperationalError("busy")):
                    with self.assertRaises(sqlite3.OperationalError):
                        self.backend.steer(run["id"], "instruction")
                dispatch.assert_not_called()
        self.backend.cancel(run["id"])
        self.wait("cancelled")

    def test_partial_broadcast_reports_unstarted_provider_and_consumes_draft(self):
        from turn import Turn
        self.backend.edit(self.cid, both=True, draft="compare")

        def unavailable():
            raise RuntimeError("worker unavailable")

        def create_turn(workspace, provider, request, callback):
            turn = Turn(workspace, provider, request, callback)
            if provider.id == "second":
                turn.worker.start = unavailable
            return turn

        with patch("backend.Turn", side_effect=create_turn):
            with self.assertRaisesRegex(PartialStartError, "second"):
                self.backend.send(self.cid, "compare", broadcast=True)
        self.wait("success")
        self.wait("failure")
        self.assertFalse(self.backend.conversation(self.cid)["draft"])

        draft = "Keep this note private. Compare only this."
        self.backend.edit(self.cid, draft=draft)
        selection = "Compare only this."
        review = self.backend.broadcast_target(self.cid, capture=False, selection=selection)
        with patch("backend.Turn", side_effect=create_turn):
            with self.assertRaisesRegex(PartialStartError, "second"):
                self.backend.send(self.cid, selection, broadcast=True, expected_broadcast=review)
        self.wait("success", 2)
        self.wait("failure", 2)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], draft)
        self.assertCountEqual([request["prompt"] for request in self.requests("first")], ["compare", selection])
        self.assertFalse(self.requests("second"))

    def test_draft_update_failure_prevents_dispatch(self):
        self.backend.edit(self.cid, draft="unsent")
        self.backend.db.execute("""
            CREATE TRIGGER reject_draft BEFORE UPDATE OF draft ON conversations
            BEGIN SELECT RAISE(ABORT, 'cannot save draft'); END
        """)
        staged = []
        schedule = self.backend._schedule

        def capture_worker(*args, **kwargs):
            rid, turn = schedule(*args, **kwargs)
            staged.append(turn.worker)
            return rid, turn

        with patch.object(self.backend, "_schedule", side_effect=capture_worker), patch("turn.subprocess.Popen") as launch:
            with self.assertRaises(sqlite3.IntegrityError):
                self.backend.send(self.cid, "unsent")
            self.assertEqual(len(staged), 1)
            staged[0].join(timeout=2)
            self.assertFalse(staged[0].is_alive())
            launch.assert_not_called()
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "unsent")
        self.assertFalse(self.backend.turns)
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_single_read_only_request_uses_reviewed_prompt(self):
        self.backend.send(self.cid, "review only", read_only=True)
        self.wait("success")
        self.assertEqual(self.requests("first")[0]["prompt"], "review only")

    def test_stateless_provider_cannot_create_a_resume_binding(self):
        fixture = self.providers["first"]
        self.providers["first"] = Provider("first", "First", ("read_only",), fixture.adapter)
        for count in (1, 2):
            self.backend.send(self.cid, "fresh", read_only=True)
            self.wait("success", count)
        self.assertFalse(self.backend.db.execute("SELECT * FROM threads").fetchall())

    def test_failed_proposal_denial_commit_can_be_retried(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        run = self.wait("approval")[0]
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as observer:
            observer.execute("BEGIN")
            observer.execute("SELECT * FROM runs").fetchall()
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.backend.decide(run["id"], run["approval_id"], False)
            self.assertIn(run["id"], self.backend.proposals)
            pending = self.backend.run(run["id"])
            self.assertEqual(pending["status"], "approval")
            self.assertEqual(pending["approval_id"], run["approval_id"])
        self.backend.decide(run["id"], run["approval_id"], False)
        self.assertEqual(self.backend.run(run["id"])["status"], "success")
        self.assertNotIn(run["id"], self.backend.proposals)
        self.assertEqual(str(self.backend.messages(self.cid)).count("Deny worker request"), 1)

    def test_failed_proposal_cancellation_can_be_retried(self):
        self.backend.edit(self.cid, both=True)
        self.backend.send(self.cid, "split")
        run = self.wait("approval")[0]
        self.backend.db.execute("""
            CREATE TRIGGER reject_cancel BEFORE UPDATE OF status ON runs
            BEGIN SELECT RAISE(ABORT, 'cannot cancel'); END
        """)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                self.backend.cancel(run["id"])
            self.assertIn(run["id"], self.backend.proposals)
        finally:
            self.backend.db.execute("DROP TRIGGER reject_cancel")
        self.backend.cancel(run["id"])
        self.wait("cancelled")

    def test_writer_identity_survives_transcript_deletion(self):
        self.backend.send(self.cid, "broken")
        run = self.wait("unknown")[0]
        self.backend.edit(self.cid, archived=True)
        self.backend.delete(self.cid)
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        snapshot = self.backend.snapshot()
        self.assertEqual(snapshot["uncertain_writer"], run["id"])
        self.assertEqual(snapshot["writer_details"]["conversation"], self.cid)
        self.assertEqual(snapshot["writer_details"]["provider"], "first")
        self.assertIn("UTC", snapshot["writer_details"]["started"])
        self.backend.confirm_writer_stopped(run["id"])
        self.assertEqual(self.backend.snapshot()["writer_details"], {})

    def test_recovery_does_not_replay(self):
        with self.backend.db:
            self.backend.add_run(self.cid, "first", "interrupted")
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.wait("unknown")
        self.assertFalse(self.requests("first"))
        self.backend.send(self.cid, "broken")
        self.wait("unknown", 2)

    def test_provider_loss_and_no_fallback(self):
        self.backend.edit(self.cid, both=True)
        del self.providers["second"]
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "both", broadcast=True)
        self.backend.send(self.cid, "lead only")
        self.wait("success")
        self.providers.clear()
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "do not retry")
        self.assertEqual(len(self.requests("first")), 1)

    def test_local_history_removal_and_workspace_isolation(self):
        self.backend.edit(self.cid, title="Title", draft="Draft", archived=True)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "archived")
        self.backend.delete(self.cid)
        self.assertEqual(self.backend.snapshot()["conversations"], [])
        with self.assertRaises(ValueError):
            Backend(self.workspace, self.workspace / "private", self.providers)

    def test_empty_surface_shows_chat_route_without_claiming_a_window(self):
        before = set(self.state.iterdir())
        result = snapshot(self.state)
        self.assertEqual(result["resources"], [{
            "id": "chat-guide",
            "title": "Choose Actions → Open chat",
            "state": "Available",
            "details": {},
            "actions": [],
        }])
        self.assertEqual(snapshot(self.state), result)
        self.assertEqual(set(self.state.iterdir()), before)
        surface = json.loads((ASSETS / "ui/surface.json").read_text(encoding="utf-8"))
        action = surface["actions"][0]
        self.assertEqual(action["id"], "open-on-navigation.chat")
        self.assertEqual(action["scope"], "surface")
        self.assertEqual(action["workflow_id"], "agents.chat")
        self.assertTrue(result["resources"][0]["title"].endswith(action["title"]))

    def test_chat_guide_yields_to_registered_chat_until_close(self):
        with patch("windows.process_token", return_value="boot:42"):
            with register(self.state, "chat", "xcb"):
                resources = snapshot(self.state)["resources"]
                self.assertEqual([row["id"] for row in resources], ["chat"])
                self.assertEqual(resources[0]["display"]["kind"], "native-window")
                self.assertNotIn("dashboard_widget", resources[0])
        self.assertEqual([row["id"] for row in snapshot(self.state)["resources"]], ["chat-guide"])

    def test_chat_signals_only_after_registration(self):
        def check_snapshot(*args, **kwargs):
            resource, = snapshot(self.state)["resources"]
            self.assertEqual(resource["launch_id"], "chat-42")

        with patch("windows.process_token", return_value="boot:42"), patch.dict(
            os.environ, {"DOCKPIPE_SURFACE_LAUNCH_ID": "chat-42"}
        ):
            with patch("builtins.print", side_effect=check_snapshot) as output:
                with register(self.state, "chat", "xcb"):
                    output.assert_called_once_with("::dockpipe-display-ready::chat-42", flush=True)
            with patch("builtins.print", side_effect=BrokenPipeError):
                with register(self.state, "chat", "xcb"):
                    self.assertEqual(snapshot(self.state)["resources"][0]["id"], "chat")

    def test_chat_close_requires_a_valid_launch_even_without_window_registration(self):
        for launch in ("", "invalid\nmarker", "x" * 129):
            with self.subTest(launch=launch), patch.dict(
                os.environ, {"DOCKPIPE_SURFACE_LAUNCH_ID": launch}
            ), patch("builtins.print") as output:
                notify_chat_closed()
                output.assert_not_called()

        with patch.dict(os.environ, {"DOCKPIPE_SURFACE_LAUNCH_ID": "chat-42"}):
            with patch("builtins.print") as output:
                notify_chat_closed()
                output.assert_called_once_with("::dockpipe-display-closed::chat-42", flush=True)
            with patch("builtins.print", side_effect=BrokenPipeError):
                notify_chat_closed()

    def test_readiness_requires_a_registered_chat_and_valid_launch(self):
        for view, platform, launch in (
            ("active", "xcb", "widget"),
            ("chat", "wayland", "chat"),
            ("chat", "xcb", ""),
            ("chat", "xcb", "invalid\nmarker"),
            ("chat", "xcb", "x" * 129),
        ):
            with self.subTest(view=view, platform=platform, launch=launch), patch(
                "windows.process_token", return_value="boot:42"
            ), patch.dict(os.environ, {"DOCKPIPE_SURFACE_LAUNCH_ID": launch}), patch("builtins.print") as output:
                with register(self.state, view, platform):
                    output.assert_not_called()

    def test_only_activity_views_offer_a_reusable_dashboard_slot(self):
        with patch("windows.process_token", return_value="boot:42"):
            for view in ("active", "attention", "recent"):
                with self.subTest(view=view), register(self.state, view, "xcb"):
                    resource, = snapshot(self.state)["resources"]
                    self.assertEqual(resource["id"], view)
                    self.assertIs(resource["dashboard_widget"], True)

    def test_dashboard_registration_validates_process_and_launch_id(self):
        idle = snapshot(self.state)["resources"]
        with patch("windows.process_token", return_value="boot:42"):
            with patch.dict(os.environ, {"DOCKPIPE_SURFACE_LAUNCH_ID": "opaque-12"}):
                with register(self.state, "attention", "xcb"):
                    resources = snapshot(self.state)["resources"]
                    self.assertEqual([row["id"] for row in resources], ["attention"])
                    item = resources[0]
                    self.assertEqual(item["launch_id"], "opaque-12")
                    self.assertEqual(item["details"], {})
                    self.assertEqual(item["actions"], [])
                    self.assertEqual(item["display"]["process_id"], os.getpid())
                    with patch("windows.process_token", return_value="boot:99"):
                        self.assertEqual(snapshot(self.state)["resources"], idle)
        self.assertEqual(snapshot(self.state)["resources"], idle)

    def test_malformed_protocol_and_untrusted_command(self):
        for frame in (b"[]\n", b'{"type":"done"}\n', b'{"type":"usage","input":-1}\n'):
            with self.assertRaises(ValueError):
                decode(frame)
        (self.state / "adapter.py").touch()
        (self.state / "agents-provider.json").write_text(
            json.dumps({"v": 1, "command": ["sh", "other"]})
        )
        with self.assertRaises(ValueError):
            load_provider(self.state)
