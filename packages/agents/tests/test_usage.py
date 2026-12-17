"""Preserve optional provider-reported token subsets without estimating totals."""

import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from turn import decode

try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    QT_AVAILABLE = False
else:
    QT_AVAILABLE = True
    from ui_common import context_window_label, usage_label, usage_subset_label, usage_tooltip
    from ui_run_panel import RunPanel


def usage_event(**counts):
    return decode((json.dumps({"type": "usage", **counts}) + "\n").encode("utf-8"))


class UsageDecodeTests(unittest.TestCase):
    def test_run_totals_must_cover_the_reported_call(self):
        self.assertEqual(usage_event(input=50, output=10, run_tokens=130)["run_tokens"], 130)
        for invalid in (None, True, 59, 2**63, 120.0):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                usage_event(input=50, output=10, run_tokens=invalid)

    def test_context_window_is_an_optional_positive_int64(self):
        for invalid in (None, 0, -1, "100", 1.0, True, 2**63):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                usage_event(input=50, output=10, context_window=invalid)
        event = usage_event(input=50, output=10, context_window=2**63 - 1)
        self.assertEqual(event["context_window"], 2**63 - 1)

    def test_existing_and_optional_counters_are_compatible(self):
        self.assertEqual(usage_event(input=12, output=3), {"type": "usage", "input": 12, "output": 3})
        counters = {"input": 12, "output": 3, "cached_input": 0, "reasoning_output": 2}
        self.assertEqual(usage_event(**counters), {"type": "usage", **counters})
        for field in ("cached_input", "reasoning_output", "cost_usd_micros"):
            self.assertEqual(usage_event(input=0, output=0, **{field: 2**63 - 1})[field], 2**63 - 1)

    def test_optional_counters_must_be_nonnegative_int64_when_present(self):
        for field in ("cached_input", "reasoning_output", "cost_usd_micros"):
            for value in (None, True, False, -1, 1.0, "1", [], {}, 2**63):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    usage_event(input=20, output=10, **{field: value})


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.providers = {
            name: Provider(name, name.title(), (), Path(__file__).resolve())
            for name in ("first", "second")
        }
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(lambda: self.backend.close())
        self.cid = self.backend.create()

    def test_chat_usage_reads_only_committed_counters_during_an_event(self):
        with self.backend.db:
            run = self.backend.add_run(self.cid, "first", "Private prompt")
        self.backend._event(run, usage_event(input=1, output=1, run_tokens=3))
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET run_tokens=9 WHERE id=?", (run,))
            self.assertEqual(self.backend.chat_usage(self.cid)["first"].tokens, 3)
        self.assertEqual(self.backend.chat_usage(self.cid)["first"].tokens, 9)

    def test_chat_usage_reports_contention_without_changing_writer_timeout(self):
        writer = sqlite3.connect(self.state / "history.sqlite3")
        self.addCleanup(writer.close)
        self.backend.db.execute("PRAGMA busy_timeout=100")
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with self.assertRaisesRegex(ValueError, "History is busy"):
                self.backend.chat_usage(self.cid)
        finally:
            writer.rollback()
        self.assertEqual(self.backend.db.execute("PRAGMA busy_timeout").fetchone()[0], 100)
        self.assertEqual(self.backend.chat_usage(self.cid), {})

    def test_chat_usage_includes_older_workers_and_keeps_reporting_counts_separate(self):
        other = self.backend.create()
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "first", "Private prompt")
            worker = self.backend.add_run(self.cid, "second", "Private objective", parent, source="worker")
            summary = self.backend.add_run(self.cid, "first", "Private summary", source="summary")
            self.backend.add_run(self.cid, "second", "Never sent", source="unsent_prompt")
            self.backend.add_run(other, "second", "Other conversation")
            for _ in range(101):
                self.backend.add_run(self.cid, "first", "Older call")
            self.backend.db.execute("UPDATE runs SET status='success'")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))
            self.backend.db.execute("UPDATE runs SET run_tokens=? WHERE id=?", (2**63 - 1, parent))
            self.backend.db.execute("UPDATE runs SET input=50, output=12, cost_usd_micros=0 WHERE id=?", (worker,))
            self.backend.db.execute("UPDATE runs SET run_tokens=2, cost_usd_micros=320 WHERE id=?", (summary,))

        self.backend.edit(self.cid, archived=True)
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, {})
        totals = self.backend.chat_usage(self.cid)
        self.assertEqual(set(totals), {"first", "second"})
        first = totals["first"]
        self.assertEqual((first.runs, first.workers), (103, 0))
        self.assertEqual((first.tokens, first.token_reports), (2**63 + 1, 2))
        self.assertEqual((first.cost_micros, first.cost_reports), (320, 1))
        second = totals["second"]
        self.assertEqual((second.runs, second.workers), (1, 1))
        self.assertEqual(second.token_reports, 0)
        self.assertEqual((second.cost_micros, second.cost_reports), (0, 1))
        self.assertNotIn("Private", repr(totals))
        self.assertEqual(self.backend.chat_usage(self.backend.create()), {})

    def test_all_providers_replace_counters_and_clear_omitted_subsets(self):
        for provider in self.providers:
            with self.subTest(provider=provider), self.backend.lock, self.backend.db:
                rid = self.backend.add_run(self.cid, provider, "usage fixture")
                self.backend._event(rid, usage_event(input=100, output=40, cached_input=60, reasoning_output=15))
                run = self.backend.run(rid)
                self.assertEqual((run["input"], run["output"], run["cached_input"], run["reasoning_output"]), (100, 40, 60, 15))
                self.backend._event(rid, usage_event(input=30, output=12, reasoning_output=0))
                run = self.backend.run(rid)
                self.assertEqual((run["input"], run["output"], run["cached_input"], run["reasoning_output"]), (30, 12, None, 0))
                self.backend._event(rid, usage_event(input=5, output=2))
                run = self.backend.run(rid)
                self.assertEqual((run["input"], run["output"], run["cached_input"], run["reasoning_output"]), (5, 2, None, None))

    def test_last_call_only_update_invalidates_previous_run_total(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "usage fixture")
        self.backend._event(rid, usage_event(input=12, output=3, run_tokens=15))
        self.assertEqual(self.backend.run(rid)["run_tokens"], 15)
        self.backend._event(rid, usage_event(input=7, output=2))
        self.assertIsNone(self.backend.run(rid)["run_tokens"])

    def test_cost_is_per_run_after_reopening_history(self):
        with self.backend.db:
            first = self.backend.add_run(self.cid, "first", "comparison")
            second = self.backend.add_run(self.cid, "second", "comparison")
        self.backend._event(first, usage_event(input=12, output=3, cost_usd_micros=105))
        self.backend._event(second, usage_event(input=7, output=2))
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.run(first)["cost_usd_micros"], 105)
        self.assertIsNone(self.backend.run(second)["cost_usd_micros"])

    def test_replacing_usage_does_not_retain_a_stale_cost(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "usage fixture")
        self.backend._event(rid, usage_event(input=12, output=3, cost_usd_micros=0))
        self.assertEqual(self.backend.run(rid)["cost_usd_micros"], 0)
        self.backend._event(rid, usage_event(input=20, output=5))
        self.assertIsNone(self.backend.run(rid)["cost_usd_micros"])

    def test_window_survives_restart_and_is_cleared_by_a_partial_update(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "usage fixture")
        self.backend._event(rid, usage_event(input=40, output=4, context_window=80, run_tokens=110))
        self.assertEqual(self.backend.run(rid)["run_tokens"], 110)
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(self.backend.snapshot()["runs"][0]["context_window"], 80)
        self.backend._event(rid, usage_event(input=2, output=1))
        self.assertIsNone(self.backend.run(rid)["context_window"])

    def test_subset_counts_survive_reopening_history(self):
        with self.backend.db:
            rid = self.backend.add_run(self.cid, "first", "usage fixture")
        self.backend._event(rid, usage_event(input=100, output=40, cached_input=60, reasoning_output=15))
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        run = self.backend.run(rid)
        self.assertEqual((run["cached_input"], run["reasoning_output"]), (60, 15))

    def test_existing_history_migrates_with_unknown_subsets(self):
        legacy = self.root / "legacy"
        legacy.mkdir()
        # The pre-subset schema already has source/read_only. Its existing
        # token counts must survive the additive nullable-column migration.
        connection = sqlite3.connect(legacy / "history.sqlite3")
        try:
            connection.executescript("""
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY, conversation TEXT, provider TEXT,
                    status TEXT, parent TEXT, objective TEXT,
                    approval_id TEXT DEFAULT '', approval_text TEXT DEFAULT '',
                    input INTEGER, output INTEGER,
                    source TEXT DEFAULT 'prompt', read_only INTEGER DEFAULT 1
                );
                INSERT INTO runs (id,conversation,provider,status,parent,objective,input,output)
                VALUES ('old-run','old-chat','first','success','','old prompt',120,45);
            """)
        finally:
            connection.close()
        migrated = Backend(self.workspace, legacy, self.providers, owner=False)
        try:
            run = migrated.run("old-run")
            self.assertEqual((run["input"], run["output"]), (120, 45))
            self.assertIsNone(run["cached_input"])
            self.assertIsNone(run["reasoning_output"])
            self.assertIsNone(run["context_window"])
            self.assertIsNone(run["cost_usd_micros"])
        finally:
            migrated.close()


@unittest.skipUnless(QT_AVAILABLE, "PySide6 is required for token presentation tests.")
class UsagePresentationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_labels_preserve_main_counts_and_identify_included_subsets(self):
        run = {"input": 1000, "output": 40, "cached_input": 600, "reasoning_output": 0}
        self.assertEqual(usage_label(run), "1,000 in · 40 out")
        self.assertEqual(usage_subset_label(run), "600 cached included in input · 0 reasoning included in output")
        self.assertIn("not additional tokens", usage_tooltip(run))
        self.assertEqual(usage_label({"input": None, "output": 0}), "— in · 0 out")
        self.assertEqual(usage_subset_label({}), "")
        self.assertNotIn("cost", usage_tooltip(run).lower())

    def test_context_window_uses_only_latest_input_and_preserves_unknown(self):
        for count, share in ((0, "0%"), (11, "<1%"), (64000, "50%"), (127999, "99%"), (128000, "100%")):
            run = {"input": count, "output": 140, "context_window": 128000, "run_tokens": 800000}
            self.assertEqual(context_window_label(run), f"Last input · {share} of 128,000-token context window")
        self.assertIn("exceeded", context_window_label({"input": 101, "context_window": 100}))
        self.assertEqual(context_window_label({"input": 30}), "")
        self.assertEqual(context_window_label({"context_window": 123}), "")

    def test_run_cost_distinguishes_unknown_zero_and_precise_values(self):
        panel = RunPanel()
        self.addCleanup(panel.close)
        run = {"id": "run", "provider": "first", "status": "success", "parent": ""}
        for micros, label in (
            (0, "$0.000000"),
            (105, "$0.000105"),
            (2**63 - 1, "$9,223,372,036,854.775807"),
            (None, "—"),
        ):
            with self.subTest(micros=micros):
                run["cost_usd_micros"] = micros
                panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
                item = panel.runs.topLevelItem(0)
                self.assertEqual(item.text(3), label)
                self.assertIn("No cost" if micros is None else "Provider estimate", item.toolTip(3))

    def test_run_panel_refreshes_the_selected_total_without_replacing_the_row(self):
        panel = RunPanel()
        self.addCleanup(panel.close)
        run = {"id": "run", "provider": "first", "status": "running", "input": 0, "output": 0}
        panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
        self.assertTrue(panel.select_run("run"))
        item = panel.runs.currentItem()
        for total, expected in ((0, "0"), (1234, "1,234"), (None, "—")):
            run["run_tokens"] = total
            panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
            self.assertIs(panel.runs.currentItem(), item)
            self.assertEqual(item.text(2), "0 in · 0 out")
            self.assertIn("Run total · " + expected, panel.token_details.text())
            self.assertEqual(panel.token_details.accessibleDescription(), panel.token_details.text())
            self.assertEqual(item.toolTip(2).count("Run total"), 1)
            self.assertIn("Run total · " + expected, item.toolTip(2))
        self.assertNotIn("1,234", panel.token_details.text())

    def test_run_panel_keeps_rows_compact_and_clears_missing_details(self):
        panel = RunPanel()
        self.addCleanup(panel.close)
        run = {
            "id": "run", "provider": "first", "status": "success", "parent": "",
            "input": 100, "output": 40, "cached_input": 60, "reasoning_output": 15,
        }
        panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
        self.assertTrue(panel.select_run("run"))
        item = panel.runs.currentItem()
        self.assertEqual(item.text(2), "100 in · 40 out")
        self.assertIn("60 cached included in input", item.toolTip(2))
        self.assertIn("15 reasoning included in output", panel.token_details.text())
        self.assertFalse(panel.token_details.isHidden())
        run["context_window"] = 400
        panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
        self.assertIn("25% of 400-token context window", panel.token_details.text())
        self.assertIn("Compaction", panel.runs.currentItem().toolTip(2))
        run.pop("context_window")
        run.pop("cached_input")
        run.pop("reasoning_output")
        panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
        self.assertIn("Run total · —", panel.token_details.text())
        run.pop("input")
        run.pop("output")
        panel.update_runs({"id": "chat"}, [run], {}, False, [], False)
        self.assertEqual(panel.token_details.text(), "")
        self.assertEqual(panel.token_details.accessibleDescription(), "")
        self.assertTrue(panel.token_details.isHidden())
