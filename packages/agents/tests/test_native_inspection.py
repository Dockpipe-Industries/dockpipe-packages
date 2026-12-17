"""Browse native provider threads without adopting or persisting their content."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, CombinedThreadPage, ThreadPage
from providers import Provider, load_provider


SECTIONS = ("models", "account", "threads", "archived_threads", "thread_messages")


class CombinedThreadTests(unittest.TestCase):
    @staticmethod
    def row(name, day):
        return {"id": name, "text": f"Private title\n2026-12-{day:02d}T12:00:00Z\nPrivate excerpt"}

    def test_codex_thread_order_across_both_indexes_and_sparse_pages(self):
        for messages in (True, False):
            with self.subTest(messages=messages):
                active = "search_threads" if messages else "threads"
                archived = "search_archived_threads" if messages else "archived_threads"
                pages = {
                    (active, None): ([self.row("a", 9), self.row("b", 3)], "older"),
                    (active, "older"): ([self.row("c", 1)], None),
                    (archived, None): ([], "matches"),
                    (archived, "matches"): ([self.row("d", 10), self.row("e", 9)], "last"),
                    (archived, "last"): ([self.row("f", 6), self.row("g", 2)], None),
                }
                cursor = None
                results = []
                for _ in range(6):
                    page = CombinedThreadPage(cursor, messages=messages, chronological=True)
                    while page.requests:
                        position = page.requests[0]
                        page.accept(*pages[position.section, position.cursor])
                    results.append([(row["id"], row["scope"]) for row in page.rows])
                    if not page.continuations:
                        break
                    cursor = tuple(page.continuations)
                    self.assertNotIn("Private", str([vars(item) for item in cursor]))
                self.assertFalse(page.continuations)
                self.assertEqual(results, [
                    [],
                    [("d", "Archived"), ("a", "Active"), ("e", "Archived")],
                    [("f", "Archived"), ("b", "Active")],
                    [("g", "Archived"), ("c", "Active")],
                ])

    def test_sparse_codex_search_defers_rechecking_other_list_until_it_can_show_matches(self):
        for deferred in ("search_threads", "search_archived_threads"):
            with self.subTest(deferred=deferred):
                cursor = None
                checks = []
                for number in range(5):
                    page = CombinedThreadPage(cursor, messages=True, chronological=True)
                    while page.requests:
                        position = page.requests[0]
                        if position.section == deferred:
                            checks.append(number)
                            page.accept([self.row("early", 9), self.row("late", 1)], None)
                        elif number == 0:
                            page.accept([self.row("first", 8)], "1")
                        elif number < 4:
                            page.accept([], str(number + 1))
                        else:
                            page.accept([self.row("last", 2)], None)
                    cursor = tuple(page.continuations)
                    if number == 0:
                        self.assertEqual([row["id"] for row in page.rows], ["early", "first"])
                    elif number < 4:
                        self.assertFalse(page.rows)
                    else:
                        self.assertEqual([row["id"] for row in page.rows], ["last", "late"])
                self.assertFalse(cursor)
                self.assertEqual(checks, [0, 4])

    def test_combined_codex_page_rejects_moved_rows_or_changed_deferred_content(self):
        first = CombinedThreadPage(None, messages=True, chronological=True)
        active = [self.row("a", 10), self.row("b", 3)]
        first.accept(active, None)
        first.accept([self.row("c", 5)], "older")
        for replacement in ([self.row("a", 10)], [active[0], self.row("changed", 3)]):
            page = CombinedThreadPage(first.continuations, messages=True, chronological=True)
            with self.assertRaises(ValueError):
                while page.requests:
                    rows = replacement if page.requests[0].section == "search_threads" else []
                    page.accept(rows, None)
        for row in (self.row("b", 3), self.row("new", 6), {"id": "bad", "text": "No date"}):
            page = CombinedThreadPage(first.continuations, messages=True, chronological=True)
            with self.assertRaises(ValueError):
                while page.requests:
                    rows = active if page.requests[0].section == "search_threads" else [row]
                    page.accept(rows, None)
            self.assertFalse(page.rows)

    def test_undated_provider_keeps_active_first_and_independent_cursors(self):
        first = CombinedThreadPage(None, messages=False, chronological=False)
        first.accept([{"id": "a", "text": "First"}], None)
        first.accept([{"id": "b", "text": "Second"}], "more")
        self.assertEqual([row["scope"] for row in first.rows], ["Active", "Archived"])
        remaining, = first.continuations
        self.assertEqual((remaining.section, remaining.cursor), ("archived_threads", "more"))


class NativeInspectionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = self.root / "adapter.py"
        self.fixture = self.root / "fixture.json"
        self.adapter.write_text('''import json
from pathlib import Path
import sys

fixture = json.loads(Path(__file__).with_name("fixture.json").read_text(encoding="utf-8"))
request = json.loads(sys.stdin.readline())
if request != fixture["request"]:
    print(json.dumps({"type": "done", "status": "failure"}), flush=True)
else:
    for event in fixture["events"]:
        print(json.dumps(event), flush=True)
    print(json.dumps(fixture.get("done", {"type": "done", "status": "success"})), flush=True)
''', encoding="utf-8")
        self.provider = Provider("fixture", "Fixture", (), self.adapter, inspection=SECTIONS)
        self.backend = Backend(self.workspace, self.state, {"fixture": self.provider})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()

    def prepare(self, section, events, *, done=None, **arguments):
        request = {"v": 1, "op": "inspect", "section": section, **arguments}
        fixture = {"request": request, "events": events}
        if done is not None:
            fixture["done"] = done
        self.fixture.write_text(json.dumps(fixture), encoding="utf-8")

    def enable_paging(self):
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("thread_pages",), self.adapter, inspection=SECTIONS,
        )

    def test_mcp_status_requires_the_reviewed_provider_and_stays_transient(self):
        with self.assertRaisesRegex(ValueError, "MCP status"):
            self.backend.mcp_status_target("fixture")
        self.backend.providers["fixture"] = Provider("fixture", "Fixture", ("mcp_status",), self.adapter)
        target = self.backend.mcp_status_target("fixture")
        with self.assertRaisesRegex(ValueError, "Review"):
            self.backend.inspect("fixture", "mcp_status")
        self.backend.providers["fixture"] = Provider("fixture", "Fixture", ("mcp_status",), self.adapter.parent)
        with self.assertRaisesRegex(ValueError, "Review"):
            self.backend.inspect("fixture", "mcp_status", reviewed_provider=target)
        self.backend.providers["fixture"] = target
        before = list(self.backend.db.iterdump())
        text = "example · OAuth · Tools: 1"
        self.prepare("mcp_status", [{"type": "option", "id": "example", "text": text}])
        future = self.backend.inspect("fixture", "mcp_status", reviewed_provider=target)
        self.assertEqual([row["text"] for row in future.result(timeout=4)], [text])
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_mcp_resources_requires_its_own_review_for_the_current_provider(self):
        with self.assertRaisesRegex(ValueError, "MCP resources"):
            self.backend.mcp_resources_target("fixture")
        capabilities = ("mcp_status", "mcp_resources")
        provider = Provider("fixture", "Fixture", capabilities, self.adapter)
        self.backend.providers["fixture"] = provider
        target = self.backend.mcp_resources_target("fixture")
        for invalid in (None, self.backend.mcp_status_target("fixture")):
            with self.assertRaisesRegex(ValueError, "Review"):
                self.backend.inspect("fixture", "mcp_resources", reviewed_provider=invalid)
        with self.assertRaisesRegex(ValueError, "Review"):
            self.backend.inspect("fixture", "mcp_status", reviewed_provider=target)
        self.backend.providers["fixture"] = Provider("fixture", "Fixture", capabilities, self.adapter.parent)
        with self.assertRaisesRegex(ValueError, "Review"):
            self.backend.inspect("fixture", "mcp_resources", reviewed_provider=target)
        self.backend.providers["fixture"] = provider
        before = list(self.backend.db.iterdump())
        text = "example · Resource · Handbook"
        self.prepare("mcp_resources", [{"type": "option", "id": "resource-1", "text": text}])
        future = self.backend.inspect("fixture", "mcp_resources", reviewed_provider=target)
        self.assertEqual([row["text"] for row in future.result(timeout=4)], [text])
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_hook_inspection_is_workspace_only_and_ephemeral(self):
        with self.assertRaisesRegex(ValueError, "hooks"):
            self.backend.inspect("fixture", "hooks")
        self.backend.providers["fixture"] = Provider("fixture", "Fixture", ("hooks",), self.adapter)
        with self.assertRaisesRegex(ValueError, "thread browsing"):
            self.backend.inspect("fixture", "hooks", thread="private")
        before = list(self.backend.db.iterdump())
        summary = "Hooks: 0 · Warnings: 0 · Errors: 0"
        self.prepare("hooks", [{"type": "option", "id": "hook-summary", "text": summary}])
        result = self.backend.inspect("fixture", "hooks").result(timeout=4)
        self.assertEqual([row["text"] for row in result], [summary])
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_feature_flags_require_opt_in_and_stay_out_of_history(self):
        with self.assertRaisesRegex(ValueError, "feature flags"):
            self.backend.inspect("fixture", "feature_flags")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("feature_flags",), self.adapter,
        )
        with self.assertRaisesRegex(ValueError, "thread browsing"):
            self.backend.inspect("fixture", "feature_flags", thread="private")
        before = list(self.backend.db.iterdump())
        label = "example · Stable · On (default Off)"
        self.prepare("feature_flags", [{"type": "option", "id": "flags-1", "text": label}])
        result = self.backend.inspect("fixture", "feature_flags").result(timeout=4)
        self.assertEqual([row["text"] for row in result], [label])
        self.assertEqual(before, list(self.backend.db.iterdump()))

    def test_permission_profile_names_are_transient_and_require_a_separate_capability(self):
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("config_requirements",), self.adapter,
        )
        with self.assertRaisesRegex(ValueError, "permission profiles"):
            self.backend.inspect("fixture", "permission_profiles")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("permission_profiles",), self.adapter,
        )
        before = list(self.backend.db.iterdump())
        self.prepare("permission_profiles", [
            {"type": "option", "id": "profile-1", "text": "build · Restricted"},
        ])
        result = self.backend.inspect("fixture", "permission_profiles").result(timeout=4)
        self.assertEqual([row["text"] for row in result], ["build · Restricted"])
        self.assertEqual(before, list(self.backend.db.iterdump()))

    def test_windows_readiness_is_an_explicit_transient_inspection(self):
        with self.assertRaisesRegex(ValueError, "Windows sandbox"):
            self.backend.inspect("fixture", "windows_readiness")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("windows_readiness",), self.adapter,
        )
        before = list(self.backend.db.iterdump())
        label = "Windows sandbox · Ready"
        self.prepare("windows_readiness", [{"type": "option", "id": "windows-readiness", "text": label}])
        result = self.backend.inspect("fixture", "windows_readiness").result(timeout=4)
        self.assertEqual([row["text"] for row in result], [label])
        self.assertEqual(before, list(self.backend.db.iterdump()))

    def test_managed_requirements_are_optional_and_transient(self):
        with self.assertRaisesRegex(ValueError, "managed requirements"):
            self.backend.inspect("fixture", "config_requirements")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("config_requirements",), self.adapter,
        )
        before = "\n".join(self.backend.db.iterdump())
        self.prepare("config_requirements", [
            {"type": "option", "id": "allowRemoteControl", "text": "Remote control allowed · No"},
        ])
        result = self.backend.inspect("fixture", "config_requirements").result(timeout=4)
        self.assertEqual([row["text"] for row in result], ["Remote control allowed · No"])
        self.assertEqual(before, "\n".join(self.backend.db.iterdump()))

    def test_model_provider_capabilities_are_separate_from_the_model_catalog(self):
        with self.assertRaisesRegex(ValueError, "model provider capabilities"):
            self.backend.inspect("fixture", "model_provider_capabilities")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("model_provider_capabilities",), self.adapter,
        )
        before = "\n".join(self.backend.db.iterdump())
        self.prepare("model_provider_capabilities", [
            {"type": "option", "id": "webSearch", "text": "Web search · Supported"},
        ])
        result = self.backend.inspect("fixture", "model_provider_capabilities").result(timeout=4)
        self.assertEqual([row["text"] for row in result], ["Web search · Supported"])
        self.assertEqual(before, "\n".join(self.backend.db.iterdump()))

    def test_account_token_history_requires_its_own_capability_and_stays_transient(self):
        before = "\n".join(self.backend.db.iterdump())
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", (), self.adapter, inspection=("usage",),
        )
        with self.assertRaisesRegex(ValueError, "account token history"):
            self.backend.inspect("fixture", "account_tokens")

        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("account_tokens",), self.adapter,
        )
        self.prepare("account_tokens", [{"type": "option", "id": "summary", "text": "Lifetime tokens · 91"}])
        rows = self.backend.inspect("fixture", "account_tokens").result(timeout=4)
        self.assertEqual([row["text"] for row in rows], ["Lifetime tokens · 91"])
        self.assertEqual("\n".join(self.backend.db.iterdump()), before)
        self.assertFalse(self.backend.inspections)
        self.assertFalse(self.backend.turns)

    def test_thread_goal_checks_identity_bounds_and_no_local_adoption(self):
        with self.assertRaisesRegex(ValueError, "preview thread goals"):
            self.backend.inspect("fixture", "thread_goal", thread="t1")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("thread_goal", "thread_pages"), self.adapter, inspection=SECTIONS,
        )
        before = "\n".join(self.backend.db.iterdump())
        for arguments in ({}, {"thread": "../x"}, {"thread": "t1", "cursor": "x"}, {"thread": "t1", "search": "q"}):
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "thread_goal", **arguments)
        row = {"type": "option", "id": "t1", "text": "Paused goal"}
        for events in ([row, row], [dict(row, id="t2")], [dict(row, text="é" * 2049)]):
            self.prepare("thread_goal", events, thread="t1")
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "thread_goal", thread="t1").result(timeout=4)
        self.prepare("thread_goal", [row], thread="t1")
        result = self.backend.inspect("fixture", "thread_goal", thread="t1").result(timeout=4)
        self.assertEqual(result, [{"id": "t1", "text": "Paused goal"}])
        self.assertEqual(before, "\n".join(self.backend.db.iterdump()))

    def test_browsing_queries_are_transient_and_results_have_only_id_and_text(self):
        before = "\n".join(self.backend.db.iterdump())
        rows = [{"type": "option", "id": "native:thread-1", "text": "Private native title", "efforts": ["high"]}]
        for section in ("threads", "archived_threads"):
            with self.subTest(section=section):
                self.prepare(section, rows, search="é" * 128)
                result = self.backend.inspect("fixture", section, search="é" * 128).result(timeout=4)
                self.assertEqual(result, [{"id": "native:thread-1", "text": "Private native title"}])
        self.prepare("thread_messages", [{"type": "option", "id": "user-1", "text": "Private native message"}], thread="native:thread-1")
        self.assertEqual(
            self.backend.inspect("fixture", "thread_messages", thread="native:thread-1").result(timeout=4),
            [{"id": "user-1", "text": "Private native message"}],
        )
        self.assertEqual("\n".join(self.backend.db.iterdump()), before)
        self.assertFalse(self.backend.inspections)
        self.assertFalse(self.backend.turns)
        self.assertFalse((self.state / "provider-fixture").exists())

    def test_empty_search_is_omitted_and_legacy_option_shape_is_unchanged(self):
        self.prepare("threads", [])
        self.assertEqual(self.backend.inspect("fixture", "threads", search="").result(timeout=4), [])
        self.prepare("models", [{"type": "option", "id": "model", "text": "Model", "efforts": ["high"]}])
        self.assertEqual(
            self.backend.inspect("fixture", "models").result(timeout=4),
            [{"type": "option", "id": "model", "text": "Model", "efforts": ["high"]}],
        )

    def test_invalid_inputs_fail_before_launch(self):
        cases = [
            ("threads", {"search": "é" * 129}),
            ("threads", {"search": "bad\0query"}),
            ("threads", {"search": 12}),
            ("threads", {"search": "a\u200eb"}),
            ("archived_threads", {"search": "a\u2067b"}),
            ("threads", {"search": "multiple\nlines"}),
            ("threads", {"search": "multiple\u2028lines"}),
            ("threads", {"search": "\ud800"}),
            ("threads", {"thread": "thread-1"}),
            ("archived_threads", {"thread": ""}),
            ("thread_messages", {}),
            ("thread_messages", {"thread": ""}),
            ("thread_messages", {"thread": "../private"}),
            ("thread_messages", {"thread": "-option"}),
            ("thread_messages", {"thread": "é"}),
            ("thread_messages", {"thread": "x" * 129}),
            ("thread_messages", {"thread": "thread", "search": ""}),
            ("models", {"search": ""}),
            ("account", {"thread": ""}),
        ]
        with patch("backend.Turn") as launch:
            for section, arguments in cases:
                with self.subTest(section=section, arguments=arguments), self.assertRaises(ValueError):
                    self.backend.inspect("fixture", section, **arguments)
            launch.assert_not_called()
        self.assertFalse(self.backend.inspections)

    def test_rows_and_utf8_bytes_have_exact_limits(self):
        for section, count in (("threads", 32), ("archived_threads", 32), ("thread_messages", 64)):
            arguments = {"thread": "native"} if section == "thread_messages" else {}
            prefix = "assistant-" if section == "thread_messages" else "native-"
            events = [{"type": "option", "id": prefix + str(index + 1), "text": "é" * 2048} for index in range(count)]
            with self.subTest(section=section):
                self.prepare(section, events, **arguments)
                self.assertEqual(len(self.backend.inspect("fixture", section, **arguments).result(timeout=4)), count)
                self.prepare(section, events + [{"type": "option", "id": prefix + str(count + 1), "text": "extra"}], **arguments)
                with self.assertRaises(ValueError):
                    self.backend.inspect("fixture", section, **arguments).result(timeout=4)

    def test_malformed_duplicate_and_oversized_rows_fail_closed(self):
        rows = [
            [{"type": "option", "id": "native", "text": "é" * 2049}],
            [{"type": "option", "id": "native", "text": "bad\0text"}],
            [{"type": "option", "id": "native", "text": "   "}],
            [{"type": "option", "id": "native", "text": "first"}, {"type": "option", "id": "native", "text": "duplicate"}],
            [{"type": "option", "id": "../path", "text": "unsafe ID"}],
            [{"type": "option", "id": "x" * 129, "text": "oversized ID"}],
            [{"type": "option", "id": "native", "text": 123}],
        ]
        for events in rows:
            with self.subTest(events=events):
                self.prepare("threads", events)
                with self.assertRaises(ValueError):
                    self.backend.inspect("fixture", "threads").result(timeout=4)
        for identifier in ("system-1", "tool-1", "user-0", "assistant-01", "user-" + "1" * 128):
            with self.subTest(identifier=identifier):
                self.prepare("thread_messages", [{"type": "option", "id": identifier, "text": "message"}], thread="native")
                with self.assertRaises(ValueError):
                    self.backend.inspect("fixture", "thread_messages", thread="native").result(timeout=4)
        self.assertFalse(self.backend.inspections)
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_provider_descriptor_accepts_only_declared_new_sections(self):
        assets = self.root / "assets"
        assets.mkdir()
        (assets / "adapter.py").write_text("# offline fixture\n", encoding="utf-8")
        descriptor = {
            "v": 1,
            "id": "fixture",
            "name": "Fixture",
            "requires": ["python3"],
            "command": ["python3", "adapter.py"],
            "capabilities": [],
            "inspect": list(SECTIONS),
        }
        path = assets / "agents-provider.json"
        path.write_text(json.dumps(descriptor), encoding="utf-8")
        self.assertEqual(load_provider(assets).inspection, SECTIONS)
        descriptor["inspect"] = ["thread_write"]
        path.write_text(json.dumps(descriptor), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_provider(assets)

    def test_paging_preserves_first_page_and_list_compatibility(self):
        self.enable_paging()
        before = "\n".join(self.backend.db.iterdump())
        token = "!" + "~" * 2047
        rows = [{"type": "option", "id": "native", "text": "First page"}]
        for section in ("threads", "archived_threads", "thread_messages"):
            arguments = {"thread": "native"} if section == "thread_messages" else {"search": "title"}
            if section == "thread_messages":
                rows = [{"type": "option", "id": "user-1", "text": "First page"}]
            with self.subTest(section=section):
                self.prepare(section, rows, done={"type": "done", "status": "success", "next_cursor": token}, **arguments)
                result = self.backend.inspect("fixture", section, **arguments).result(timeout=4)
                self.assertIsInstance(result, list)
                self.assertIsInstance(result, ThreadPage)
                self.assertEqual(result, [{"id": rows[0]["id"], "text": "First page"}])
                self.assertEqual(result.next_cursor, token)
                self.prepare(section, [], cursor=token, **arguments)
                exhausted = self.backend.inspect("fixture", section, cursor=token, **arguments).result(timeout=4)
                self.assertEqual(exhausted, [])
                self.assertIsNone(exhausted.next_cursor)
        self.assertEqual("\n".join(self.backend.db.iterdump()), before)

    def test_legacy_thread_results_are_pages_without_cursor_and_models_remain_plain_lists(self):
        for section in ("threads", "models"):
            self.prepare(section, [])
            result = self.backend.inspect("fixture", section).result(timeout=4)
            if section == "threads":
                self.assertIsInstance(result, ThreadPage)
                self.assertIsNone(result.next_cursor)
            else:
                self.assertIs(type(result), list)
                self.assertFalse(hasattr(result, "next_cursor"))

    def test_cursor_inputs_require_capability_section_and_valid_thread_route(self):
        with patch("backend.Turn") as launch:
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "threads", cursor="opaque")
            self.enable_paging()
            for cursor in ("", "space token", "newline\n", "\x7f", "é", "x" * 2049, 1, True, []):
                with self.subTest(cursor=cursor), self.assertRaises(ValueError):
                    self.backend.inspect("fixture", "threads", cursor=cursor)
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "models", cursor="opaque")
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "thread_messages", cursor="opaque")
            launch.assert_not_called()

    def test_malformed_or_repeated_reply_cursors_settle_future_without_exposure(self):
        self.enable_paging()
        for token in (None, "", "secret token", "secret\n", "é", "x" * 2049, 1, True, {}, "requested"):
            with self.subTest(token=token):
                self.prepare("threads", [], cursor="requested", done={"type": "done", "status": "success", "next_cursor": token})
                future = self.backend.inspect("fixture", "threads", cursor="requested")
                with self.assertRaises(ValueError) as error:
                    future.result(timeout=4)
                self.assertTrue(future.done())
                self.assertEqual(str(error.exception), "Invalid provider thread paging information.")
                self.assertFalse(self.backend.inspections)

    def test_unadvertised_or_non_thread_reply_cursor_is_rejected(self):
        for advertised, section in ((False, "threads"), (True, "models")):
            with self.subTest(advertised=advertised, section=section):
                if advertised:
                    self.enable_paging()
                self.prepare(section, [], done={"type": "done", "status": "success", "next_cursor": "private-token"})
                with self.assertRaises(ValueError):
                    self.backend.inspect("fixture", section).result(timeout=4)

    def test_concurrent_message_pages_keep_native_threads_isolated(self):
        self.enable_paging()
        self.adapter.write_text('''import json
from pathlib import Path
import sys
import time

request = json.loads(sys.stdin.readline())
thread = request["thread"]
cursor = request["cursor"]
peers = {"native-A": "native-B", "native-B": "native-A"}
peer = peers[thread]
directory = Path(__file__).parent
pending = directory / (thread + ".pending")
pending.write_text(json.dumps([thread, cursor]), encoding="utf-8")
pending.replace(directory / thread)

deadline = time.monotonic() + 4
while not (directory / peer).exists():
    if time.monotonic() >= deadline:
        raise TimeoutError("Expected two concurrent inspections")
    time.sleep(0.01)

print(json.dumps({"type": "option", "id": "user-1", "text": thread}), flush=True)
print(json.dumps({"type": "done", "status": "success", "next_cursor": "next-" + cursor}), flush=True)
''', encoding="utf-8")
        first = self.backend.inspect("fixture", "thread_messages", thread="native-A", cursor="cursor-A")
        second = self.backend.inspect("fixture", "thread_messages", thread="native-B", cursor="cursor-B")
        first_rows = first.result(timeout=8)
        second_rows = second.result(timeout=8)
        for suffix in ("A", "B"):
            recorded = (self.root / f"native-{suffix}").read_text(encoding="utf-8")
            self.assertEqual(json.loads(recorded), [f"native-{suffix}", f"cursor-{suffix}"])
        self.assertEqual(first_rows, [{"id": "user-1", "text": "native-A"}])
        self.assertEqual(second_rows, [{"id": "user-1", "text": "native-B"}])
        self.assertEqual(first_rows.next_cursor, "next-cursor-A")
        self.assertEqual(second_rows.next_cursor, "next-cursor-B")
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertFalse(self.backend.inspections)

    def test_search_uses_explicit_sections_and_keeps_results_out_of_history(self):
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("thread_pages", "thread_search"), self.adapter, inspection=SECTIONS,
        )
        before = list(self.backend.db.iterdump())
        for section in ("search_threads", "search_archived_threads", "search_messages"):
            arguments = {"search": "é" * 128}
            identifier = "native:thread"
            if section == "search_messages":
                arguments["thread"] = identifier
                identifier = "assistant-12"
            with self.subTest(section=section):
                done = {"type": "done", "status": "success", "next_cursor": "private"}
                self.prepare(section, [], done=done, **arguments)
                page = self.backend.inspect("fixture", section, **arguments).result(timeout=4)
                self.assertEqual(page, [])
                self.assertEqual(page.next_cursor, "private")

                arguments["cursor"] = page.next_cursor
                row = {"id": identifier, "text": "Private matching text"}
                self.prepare(section, [{"type": "option", **row}], **arguments)
                matches = self.backend.inspect("fixture", section, **arguments).result(timeout=4)
                self.assertEqual(matches, [row])
                self.assertIsNone(matches.next_cursor)
        self.assertEqual(list(self.backend.db.iterdump()), before)
        self.assertFalse(self.backend.inspections)

    def test_search_fails_before_launch_without_capabilities_or_valid_query(self):
        with patch("backend.Turn") as launch:
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "search_threads", search="query")
            for sections in [("threads",), ("thread_messages",), ("archived_threads", "thread_messages")]:
                self.backend.providers["fixture"] = Provider(
                    "fixture", "Fixture", ("thread_search",), self.adapter, inspection=sections,
                )
                with self.subTest(sections=sections), self.assertRaises(ValueError):
                    self.backend.inspect("fixture", "search_threads", search="query")
            self.backend.providers["fixture"] = Provider(
                "fixture", "Fixture", ("thread_search",), self.adapter, inspection=SECTIONS,
            )
            for section in ("search_threads", "search_archived_threads", "search_messages"):
                arguments = {"thread": "native"} if section == "search_messages" else {}
                for query in (None, "", "  ", "é" * 129, "a\nb", "a\u2066b", 42):
                    with self.subTest(section=section, query=query), self.assertRaises(ValueError):
                        self.backend.inspect("fixture", section, search=query, **arguments)
                with self.assertRaises(ValueError):
                    self.backend.inspect("fixture", section, search="valid", cursor="unsupported", **arguments)
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "search_messages", search="valid")
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "search_threads", search="valid", thread="wrong")
            launch.assert_not_called()

    def test_combined_browser_search_keeps_both_indexes_out_of_local_history(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_provider_threads import ProviderThreadsDialog

        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            app = QApplication.instance() or QApplication([])
        capabilities = ("thread_pages", "thread_search")
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", capabilities, self.adapter, inspection=SECTIONS,
        )
        provider = {"id": "fixture", "name": "Fixture", "inspect": SECTIONS, "capabilities": capabilities}
        before = list(self.backend.db.iterdump())
        self.prepare("threads", [])
        browser = ProviderThreadsDialog(provider, self.backend.inspect, None)
        self.addCleanup(browser.reject)
        browser.show()
        browser.future.result(timeout=4)
        browser.poll_result()
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("all_messages"))
        browser.query.setText("query")
        active = {"type": "option", "id": "a", "text": "active query"}
        archived = {"type": "option", "id": "b", "text": "archived query"}
        self.prepare("search_threads", [active], search="query")
        browser.search_button.click()
        browser.future.result(timeout=4)
        self.prepare("search_archived_threads", [archived], search="query")
        browser.poll_result()
        browser.future.result(timeout=4)
        browser.poll_result()
        self.assertEqual(browser.threads.count(), 2)
        browser.threads.setCurrentRow(1)
        match = {"type": "option", "id": "assistant-1", "text": "private query result"}
        self.prepare("search_messages", [match], search="query", thread="b")
        browser.match_button.click()
        browser.future.result(timeout=4)
        browser.poll_result()
        self.assertIn("private query result", browser.preview.toPlainText())
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("all_titles"))
        self.assertFalse(browser.preview.toPlainText())
        self.prepare("threads", [active], search="query")
        browser.search_button.click()
        browser.future.result(timeout=4)
        self.prepare("archived_threads", [archived], search="query")
        browser.poll_result()
        browser.future.result(timeout=4)
        browser.poll_result()
        self.assertEqual(browser.threads.item(0).text(), "Active · active query")
        self.assertEqual(browser.threads.item(1).text(), "Archived · archived query")
        browser.reject()
        app.processEvents()
        self.assertEqual(browser.threads.count(), 0)
        self.assertFalse(browser.preview.toPlainText())
        self.assertFalse(self.backend.inspections)
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_search_limits_threads_and_validates_message_ids(self):
        self.backend.providers["fixture"] = Provider(
            "fixture", "Fixture", ("thread_search",), self.adapter, inspection=SECTIONS,
        )
        rows = [{"type": "option", "id": f"native-{i}", "text": "matching"} for i in range(9)]
        self.prepare("search_threads", rows[:8], search="matching")
        self.assertEqual(len(self.backend.inspect("fixture", "search_threads", search="matching").result(timeout=4)), 8)
        self.prepare("search_threads", rows, search="matching")
        with self.assertRaises(ValueError):
            self.backend.inspect("fixture", "search_threads", search="matching").result(timeout=4)
        self.prepare("search_messages", rows[:1], search="matching", thread="native")
        with self.assertRaises(ValueError):
            self.backend.inspect("fixture", "search_messages", search="matching", thread="native").result(timeout=4)
