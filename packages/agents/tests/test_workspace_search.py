"""Exercise local search across archived, open, and paginated chats."""

import os
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

from backend import Backend
from history import SEARCH_LIMIT, MessageSearchResult

try:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    QApplication = None
else:
    from ui_main import ConversationWindow
    from ui_search import WorkspaceSearch
    from ui_transcript import EarlierMessages


class SearchFixture(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.history = Backend(Path(workspace.name), Path(state.name), {})
        self.addCleanup(self.history.close)

    def add_chat(self, title="Test chat"):
        cid = self.history.create()
        self.history.edit(cid, title=title)
        with self.history.lock, self.history.db:
            run = self.history.add_run(cid, "codex", "A user message.")
            self.history.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
        return cid, run

    def append(self, run, role, text):
        with self.history.lock, self.history.db:
            self.history.append(run, role, text)


class LocalHistorySearchTests(SearchFixture):
    def test_review_filters_match_only_linkable_updates_and_keep_worker_identity(self):
        cid, lead = self.add_chat()
        with self.history.db:
            worker = self.history.add_run(cid, "codex", "Review", parent=lead)
            other = self.history.add_run(cid, "claude", "Compare", parent=lead)
        self.append(lead, "tool", "Plan update\nneedle")
        self.append(worker, "tool", "Plan update v1\n- [pending] needle")
        self.append(lead, "tool", "Diff update\nlead needle")
        self.append(worker, "tool", "Diff update\nworker needle")
        self.append(other, "tool", "Diff update\nother needle")
        self.append(worker, "assistant", "Diff update\nquoted needle")
        self.append(worker, "tool", "Command output\nDiff update\nneedle")
        self.append(worker, "tool", "Diff update\n")
        with self.history.db as db:
            db.execute("UPDATE runs SET status='success' WHERE conversation=?", (cid,))
        self.history.edit(cid, archived=True)

        for scope in (None, cid):
            with self.subTest(scope=scope):
                plans = self.history.search_messages("needle", conversation=scope, kind="plan")
                self.assertEqual([hit.run for hit in plans.hits], [worker, lead])
                diffs = self.history.search_messages("Diff update", conversation=scope, kind="diff")
                self.assertEqual([hit.run for hit in diffs.hits], [worker, lead])
                changes = self.history.search_messages("needle", conversation=scope, kind="worker_diff")
                hit, = changes.hits
                self.assertEqual((hit.run, hit.worker_number, hit.role), (worker, 1, "tool"))
                self.assertTrue(hit.archived)
                self.assertEqual(hit.sequence, diffs.hits[0].sequence)

    def test_diff_filter_pages_only_review_updates_but_charges_other_tools_to_scan(self):
        cid, lead = self.add_chat()
        with self.history.db:
            for number in range(SEARCH_LIMIT + 1):
                self.history.append(lead, "tool", f"Diff update\nneedle {number}")
                self.history.append(lead, "tool", "Other needle")
        first = self.history.search_messages("needle", kind="diff")
        self.assertTrue(first.has_older)
        self.assertEqual(len(first.hits), SEARCH_LIMIT)
        older = self.history.search_messages("needle", kind="diff", before=first.hits[-1].sequence)
        self.assertEqual(len(older.hits), 1)
        self.assertIn("needle 0", older.hits[0].excerpt)
        with patch("history.SEARCH_ROWS", 1):
            limited = self.history.search_messages("needle", kind="diff")
        self.assertTrue(limited.scan_limited)
        self.assertFalse(limited.hits)

    def test_worker_filters_preserve_transcript_boundaries_and_scan_limits(self):
        cid, lead = self.add_chat()
        with self.history.lock, self.history.db:
            worker = self.history.add_run(cid, "claude", "Review", parent=lead)
            self.history.append(worker, "assistant", "split")
            self.history.append(lead, "tool", "intervening activity")
            self.history.append(worker, "assistant", "word")
            self.history.append(worker, "assistant", "needle")
            for index in range(SEARCH_LIMIT + 1):
                self.history.append(lead, "tool", f"needle {index}")

        self.assertFalse(self.history.search_messages("splitword", kind="worker").hits)
        result = self.history.search_messages("wordneedle", kind="writer")
        self.assertEqual([hit.run for hit in result.hits], [worker])
        self.assertFalse(result.limited)
        with patch("history.SEARCH_ROWS", 5):
            limited = self.history.search_messages("needle", kind="worker")
        self.assertTrue(limited.scan_limited)
        self.assertFalse(limited.hits)
        with self.assertRaises(ValueError):
            self.history.search_messages("needle", kind="unknown")

    def test_filtered_pages_count_only_matching_roles_and_respect_the_cursor(self):
        cid, lead = self.add_chat()
        with self.history.lock, self.history.db:
            for index in range(SEARCH_LIMIT + 1):
                self.history.append(lead, "assistant", f"match {index}")
                self.history.append(lead, "system", "match status")
        first = self.history.search_messages("match", conversation=cid, kind="assistant")
        self.assertTrue(first.has_older)
        self.assertEqual(len(first.hits), SEARCH_LIMIT)
        self.assertTrue(all(hit.role == "assistant" for hit in first.hits))
        older = self.history.search_messages("match", conversation=cid, kind="assistant", before=first.hits[-1].sequence)
        self.assertFalse(older.has_older)
        self.assertEqual([hit.excerpt for hit in older.hits], ["match 0"])

    def test_scoped_search_applies_limits_after_selecting_the_chat(self):
        selected, run = self.add_chat("Selected")
        self.append(run, "assistant", "Earlier nee")
        self.append(run, "assistant", "dle")
        self.history.edit(selected, archived=True)
        _, other = self.add_chat("Other")
        for index in range(SEARCH_LIMIT + 2):
            self.append(other, "tool", f"needle {index}")

        with patch("history.SEARCH_ROWS", 5):
            result = self.history.search_messages("needle", conversation=selected)
        self.assertFalse(result.limited)
        hit, = result.hits
        self.assertEqual(hit.conversation, selected)
        self.assertTrue(hit.archived)
        self.assertIn("Earlier needle", hit.excerpt)
        self.assertEqual(self.history.search_messages("needle", conversation="").hits, ())
        self.assertEqual(self.history.search_messages("needle", conversation="deleted").hits, ())

    def test_search_matches_literal_text_across_fragments_but_excludes_drafts_and_titles(self):
        archived, run = self.add_chat("<b>Archived chat</b>")
        other, other_run = self.add_chat("A [CAFÉ] result")
        self.history.edit(archived, archived=True)
        self.history.edit(other, draft="Draft says [café].")
        self.append(run, "assistant", "First line\r\n😀 [ca")
        self.append(other_run, "assistant", "Separate reply.")
        self.append(run, "assistant", "fé] follows.")
        self.append(run, "tool", "This fragment ends with [ca")
        self.append(run, "tool", "fé] still separate.")

        result = self.history.search_messages("[CAFÉ]")
        self.assertFalse(result.limited)
        self.assertEqual(len(result.hits), 1)
        hit = result.hits[0]
        self.assertEqual(hit.conversation, archived)
        self.assertEqual(hit.title, "<b>Archived chat</b>")
        self.assertTrue(hit.archived)
        self.assertEqual(hit.match, "[café]")
        self.assertEqual(hit.trailing_characters, len(" follows."))
        page = self.history.messages(archived, before=hit.sequence + 1)
        self.assertEqual(page[-1]["last_sequence"], hit.sequence)
        self.assertIn("[café]", page[-1]["text"])
        self.assertEqual(self.history.search_messages("Draft says").hits, ())

    def test_search_reports_bounds_and_cancellation(self):
        _, run = self.add_chat()
        with self.history.lock, self.history.db:
            for index in range(SEARCH_LIMIT + 3):
                self.history.append(run, "user", f"Findable {index}")

        result = self.history.search_messages("Findable")
        self.assertEqual(len(result.hits), SEARCH_LIMIT)
        self.assertTrue(result.limited)
        self.assertIn(f"Findable {SEARCH_LIMIT + 2}", result.hits[0].excerpt)
        with patch("history.SEARCH_ROWS", 1):
            self.assertTrue(self.history.search_messages("absent").limited)
        cancelled = Event()
        cancelled.set()
        interrupted = self.history.search_messages("Findable", cancelled)
        self.assertEqual(interrupted, MessageSearchResult((), scan_limited=True))
        with self.assertRaisesRegex(ValueError, "up to 200"):
            self.history.search_messages("a" * 201)

    def test_complete_page_stops_before_unrelated_history_exhausts_the_scan(self):
        cid, run = self.add_chat()
        self.append(run, "tool", "Older activity")
        with self.history.lock, self.history.db:
            for index in range(SEARCH_LIMIT + 1):
                self.history.append(run, "tool", f"needle {index}")

        for scope in (None, cid):
            with self.subTest(scope=scope), patch("history.SEARCH_ROWS", SEARCH_LIMIT + 1):
                page = self.history.search_messages("needle", conversation=scope, kind="tool")
                self.assertTrue(page.has_older)
                self.assertFalse(page.scan_limited)
                self.assertEqual(len(page.hits), SEARCH_LIMIT)
                self.assertEqual(page.hits[-1].excerpt, "needle 1")

    def test_full_page_waits_for_each_newer_split_reply_and_respects_the_budget(self):
        first, left = self.add_chat("First")
        second, right = self.add_chat("Second")
        _, other = self.add_chat("Other")
        self.append(other, "tool", "Older activity")
        self.append(left, "assistant", "nee")
        self.append(right, "assistant", "ne")
        self.append(left, "assistant", "d")
        for index in range(SEARCH_LIMIT + 1):
            self.append(other, "tool", f"needle {index}")
        self.append(right, "assistant", "edle")
        self.append(left, "assistant", "le")

        with patch("history.SEARCH_ROWS", SEARCH_LIMIT + 5):
            partial = self.history.search_messages("needle")
        self.assertTrue(partial.scan_limited)
        self.assertEqual(partial.hits[0].conversation, second)
        self.assertNotIn(first, {hit.conversation for hit in partial.hits})

        with patch("history.SEARCH_ROWS", SEARCH_LIMIT + 6):
            complete = self.history.search_messages("needle")
        self.assertFalse(complete.scan_limited)
        self.assertTrue(complete.has_older)
        self.assertEqual([hit.conversation for hit in complete.hits[:2]], [first, second])
        self.assertEqual(complete.hits[-1].excerpt, "needle 3")
    def test_new_messages_do_not_consume_the_older_search_window(self):
        cid, run = self.add_chat()
        for text in ("old needle", "middle needle", "new needle"):
            self.append(run, "tool", text)
        with patch("history.SEARCH_LIMIT", 2), patch("history.SEARCH_ROWS", 3):
            first = self.history.search_messages("needle")
            self.assertTrue(first.has_older)
            self.append(run, "tool", "new unrelated activity")
            for scope in (None, cid):
                with self.subTest(scope=scope):
                    page = self.history.search_messages("needle", before=first.hits[-1].sequence, conversation=scope)
                    self.assertEqual([hit.excerpt for hit in page.hits], ["old needle"])

    def test_split_hit_is_ranked_by_ending_sequence_before_result_limit(self):
        split, split_run = self.add_chat("Split reply")
        other, other_run = self.add_chat("Other chat")
        self.append(split_run, "assistant", "needle nee")
        for index in range(SEARCH_LIMIT + 1):
            self.append(other_run, "tool", f"needle {index}")
        self.append(split_run, "assistant", "dle")

        result = self.history.search_messages("needle")
        self.assertTrue(result.limited)
        self.assertEqual(len(result.hits), SEARCH_LIMIT)
        self.assertEqual(result.hits[0].conversation, split)
        self.assertEqual(result.hits[0].trailing_characters, 0)
        self.assertEqual(result.hits[1].conversation, other)
        self.assertIn(f"needle {SEARCH_LIMIT}", result.hits[1].excerpt)
        sequences = [hit.sequence for hit in result.hits]
        self.assertEqual(sequences, sorted(sequences, reverse=True))
        self.assertTrue(result.has_older)
        self.assertFalse(result.scan_limited)
        older = self.history.search_messages("needle", before=sequences[-1])
        self.assertEqual([hit.excerpt for hit in older.hits], ["needle 1", "needle 0"])
        self.assertFalse(older.limited)
        self.assertNotIn(split, {hit.conversation for hit in older.hits})


@unittest.skipIf(QApplication is None, "PySide6 is required for Qt surface tests.")
class WorkspaceSearchTests(SearchFixture):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_review_filters_open_the_matching_update_in_chat_and_workspace(self):
        cid, lead = self.add_chat()
        with self.history.db:
            worker = self.history.add_run(cid, "codex", "Review", parent=lead)
        self.append(lead, "tool", "Plan update\nnotes.txt")
        self.append(worker, "tool", "Diff update\nnotes.txt")
        self.append(lead, "tool", "Diff update\nnotes.txt")

        for scope in (None, cid):
            with self.subTest(scope=scope):
                opened = []
                dialog = WorkspaceSearch(None, self.history.search_messages, opened.append, conversation=scope)
                self.addCleanup(dialog.reject)
                dialog.show()
                dialog.query.setText("notes.txt")
                for label, expected in (
                    ("Plan updates", [lead]),
                    ("Diff updates", [lead, worker]),
                    ("Worker diffs", [worker]),
                ):
                    dialog.kind.setCurrentText(label)
                    self.assertEqual(dialog.results.count(), 0)
                    self.assertIsNone(dialog._pending)
                    dialog.search_button.click()
                    dialog._pending.result(timeout=5)
                    dialog._collect_results()
                    self.assertEqual([hit.run for hit in dialog._hits], expected)
                dialog.results.setCurrentRow(0)
                dialog.open_button.click()
                self.assertEqual(opened[0].run, worker)

    def test_compact_search_keeps_the_query_and_worker_filter_visible(self):
        dialog = WorkspaceSearch(None, self.history.search_messages, self.fail)
        self.addCleanup(dialog.reject)
        dialog.resize(320, 460)
        dialog.show()
        dialog.query.setText("query")
        dialog.kind.setCurrentIndex(dialog.kind.findData("writer"))
        self.app.processEvents()
        self.assertEqual(dialog.width(), 320)
        self.assertGreater(dialog.query.width(), 250)
        self.assertGreater(dialog.kind.y(), dialog.query.geometry().bottom())
        self.assertGreaterEqual(dialog.kind.width(), dialog.kind.sizeHint().width())
        self.assertGreater(dialog.open_button.y(), dialog.older.geometry().bottom())
        dialog.resize(710, 460)
        self.app.processEvents()
        self.assertGreater(dialog.kind.x(), dialog.query.geometry().right())
        self.assertEqual(dialog.kind.currentData(), "writer")
        self.assertEqual(dialog.query.text(), "query")
        self.assertIsNone(dialog._pending)

    def test_changing_message_type_cancels_inflight_search_and_held_open(self):
        _, lead = self.add_chat()
        self.append(lead, "assistant", "Find me")
        self.append(lead, "tool", "Find me")
        started = Event()
        stopped = Event()

        def search(query, token, *, kind=None):
            if kind is None:
                started.set()
                if token.wait(2):
                    stopped.set()
                return MessageSearchResult((), False)
            return self.history.search_messages(query, token, kind=kind)

        opened = []
        dialog = WorkspaceSearch(None, search, opened.append)
        self.addCleanup(dialog.reject)
        dialog.show()
        dialog.query.setText("Find me")
        dialog.search_button.click()
        self.assertTrue(started.wait(2))
        dialog.kind.setCurrentIndex(dialog.kind.findData("assistant"))
        self.assertTrue(stopped.wait(2))
        self.assertIsNone(dialog._pending)
        dialog.search_button.click()
        dialog._pending.result(timeout=5)
        dialog._collect_results()
        self.assertEqual(dialog._hits[0].role, "assistant")
        QTest.keyPress(dialog.open_button, Qt.Key.Key_Space)
        self.assertTrue(dialog.open_button.isDown())
        dialog.kind.setCurrentIndex(dialog.kind.findData("tool"))
        dialog.search_button.click()
        dialog._pending.result(timeout=5)
        dialog._collect_results()
        QTest.keyRelease(dialog.open_button, Qt.Key.Key_Space)
        self.assertFalse(opened)
        dialog.open_button.click()
        self.assertEqual(opened[0].role, "tool")

    def test_identical_matches_distinguish_workers_synthesis_and_unsent_prompts(self):
        cid, lead = self.add_chat("Review")
        with self.history.lock, self.history.db:
            first = self.history.add_run(cid, "claude", "Inspect", parent=lead, read_only=True)
            second = self.history.add_run(cid, "claude", "Edit", parent=lead)
            summary = self.history.add_run(cid, "codex", "Report", source="summary")
            unsent = self.history.add_run(cid, "codex", "Same answer", source="unsent_prompt")
            self.history.db.execute("UPDATE runs SET status='success' WHERE conversation=?", (cid,))
            self.history.db.execute("UPDATE runs SET status='failure' WHERE id=?", (unsent,))
        self.append(first, "assistant", "Same ")
        self.append(first, "assistant", "answer")
        self.append(second, "assistant", "Same answer")
        self.append(summary, "assistant", "Same answer")
        self.history.edit(cid, archived=True)

        for scope in (None, cid):
            with self.subTest(scope=scope):
                opened = []
                dialog = WorkspaceSearch(None, self.history.search_messages, opened.append, conversation=scope)
                self.addCleanup(dialog.reject)
                dialog.show()
                dialog.query.setText("Same answer")
                dialog.search_button.click()
                for _ in range(100):
                    if dialog.results.count():
                        break
                    QTest.qWait(20)
                self.assertEqual(dialog.results.count(), 4, dialog.status.text())
                for index, label in enumerate((
                    "codex · Synthesis",
                    "claude · Worker 2 · Reply",
                    "claude · Worker 1 · Reply · Read-only",
                    "codex · Prompt · Not sent",
                )):
                    row = dialog.results.item(index).text()
                    self.assertIn("Review · Archived", row)
                    self.assertIn(label, row)
                for kind, expected in (
                    ("unsent", [unsent]),
                    ("summary", [summary]),
                    ("writer", [second]),
                    ("worker", [second, first]),
                ):
                    dialog.kind.setCurrentIndex(dialog.kind.findData(kind))
                    self.assertFalse(dialog.open_button.isEnabled())
                    self.assertEqual(dialog.results.count(), 0)
                    self.assertIsNone(dialog._pending)
                    QTest.keyClick(dialog.query, Qt.Key.Key_Return)
                    dialog._pending.result(timeout=5)
                    dialog._collect_results()
                    self.assertEqual([hit.run for hit in dialog._hits], expected)
                previous = dialog.results.currentItem()
                QTest.keyPress(dialog.open_button, Qt.Key.Key_Space)
                self.assertTrue(dialog.open_button.isDown())
                dialog.results.setCurrentRow(1)
                QTest.keyRelease(dialog.open_button, Qt.Key.Key_Space)
                dialog.results.itemActivated.emit(previous)
                self.assertFalse(opened)
                dialog.open_button.click()
                self.assertEqual(len(opened), 1)
                self.assertEqual(opened[0].run, first)
                self.assertEqual(opened[0].match, "Same answer")

    def test_same_worker_number_across_lead_turns_and_repeated_tool_text(self):
        cid, lead = self.add_chat()
        with self.history.db:
            first = self.history.add_run(cid, "codex", "First task", parent=lead)
            next_lead = self.history.add_run(cid, "codex", "Next turn")
            second = self.history.add_run(cid, "codex", "Second task", parent=next_lead)
        for run in (first, first, second):
            self.append(run, "tool", "Diff update\nidentical patch")

        dialog = WorkspaceSearch(None, self.history.search_messages, self.fail, conversation=cid)
        self.addCleanup(dialog.reject)
        dialog.query.setText("identical patch")
        dialog.search_button.click()
        dialog._pending.result(timeout=5)
        dialog._collect_results()
        self.assertEqual([hit.run for hit in dialog._hits], [second, first, first])
        for index, hit in enumerate(dialog._hits):
            text = dialog.results.item(index).text()
            self.assertIn(f"Worker 1 · {hit.run[:8]} · Tool", text)
            self.assertIn(f"#{hit.sequence}", text)

    def test_review_search_result_tracks_one_worker_diff_even_after_replacement(self):
        cid, lead = self.add_chat()
        with self.history.db as db:
            worker = self.history.add_run(cid, "codex", "Review", parent=lead)
            db.execute("UPDATE runs SET status='success', read_only=0 WHERE id=?", (worker,))
        update = "Diff update\n--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n"
        self.append(worker, "tool", update)
        hit, = self.history.search_messages("+new", kind="worker_diff").hits
        window = ConversationWindow(self.history, cid)
        self.addCleanup(window.close)
        window.composer.setPlainText("Private draft")

        def review(dialog):
            self.assertFalse(dialog.review_diff.isHidden())
            self.assertIn(f"#{hit.sequence}", dialog.windowTitle())
            self.assertEqual(dialog.page.textCursor().selectedText(), "+new")
            dialog.review_diff.click()
            return dialog.result()

        with patch.object(EarlierMessages, "exec", review), patch.object(window, "_open_activity_previews") as opened:
            self.assertEqual(window._open_message_match(hit), "")
            current = opened.call_args.kwargs["worker_patch"]
            preview, = current()
            self.assertIn(f"#{hit.sequence}", preview.title)
            self.assertEqual((preview.sequence, preview.writable_run), (hit.sequence, worker))
            self.append(worker, "tool", update)
            earlier, = current()
            self.assertEqual(earlier.sequence, hit.sequence)
            self.assertFalse(earlier.writable_run)
            self.assertIn("newer diff", earlier.edit_notice)
            self.assertEqual(window.composer.draft_text(), "Private draft")

    def test_open_older_message_selects_exact_text_and_saves_current_draft(self):
        old, run = self.add_chat("Held conversation")
        self.append(run, "assistant", "Earlier line\r\n😀 A [ca")
        self.append(run, "assistant", "fé] before another [café].")
        with self.history.lock, self.history.db:
            for index in range(4000):
                self.history.append(run, "tool", f"Later activity {index}")
        current, _ = self.add_chat("Current chat")
        self.history.edit(old, archived=True)
        hit, = self.history.search_messages("[CAFÉ]").hits
        self.assertTrue(self.history.messages(old)[0]["has_earlier"])

        window = ConversationWindow(self.history, current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Private unsent work")
        previews = []

        def check_preview(dialog):
            previews.append(dialog)
            self.assertIsInstance(dialog, EarlierMessages)
            self.assertEqual(dialog.page.textCursor().selectedText(), "[café]")
            self.assertIn("Earlier line", dialog.page.toPlainText())
            self.assertNotIn("Later activity", dialog.page.toPlainText())
            return 0

        with patch.object(EarlierMessages, "exec", check_preview):
            self.assertEqual(window._open_message_match(hit), "")
        self.assertEqual(len(previews), 1)
        self.assertEqual(window.conversation_id, old)
        self.assertEqual(self.history.conversation(current)["draft"], "Private unsent work")
        self.assertNotIn("Earlier line", window.transcript.toPlainText())

    def test_all_pages_reuses_find_query_and_rejects_a_changed_chat(self):
        selected, run = self.add_chat("Selected")
        self.append(run, "assistant", "Earlier needle")
        other, other_run = self.add_chat("Other")
        self.append(other_run, "assistant", "Unrelated needle")
        window = ConversationWindow(self.history, selected)
        self.addCleanup(window.close)
        window.show()
        window.transcript_search.open_search()
        window.transcript_search.query.setText("needle")
        observed = []

        def inspect_search(dialog):
            observed.append(dialog.query.text())
            self.assertEqual(dialog.windowTitle(), "Search this chat")
            self.assertIsNone(dialog._pending)
            dialog.search_button.click()
            for _ in range(100):
                if dialog.results.count():
                    break
                QTest.qWait(20)
            self.assertEqual(dialog.results.count(), 1)
            self.assertIn("Earlier needle", dialog.results.item(0).text())
            self.assertTrue(window._open_thread(other))
            dialog.open_button.click()
            self.assertIn("chat changed", dialog.status.text())
            dialog.reject()
            return 0

        with patch.object(WorkspaceSearch, "exec", inspect_search):
            window.transcript_search.all_pages.click()
        self.assertEqual(observed, ["needle"])
        self.assertEqual(window.conversation_id, other)

    def test_failed_draft_save_blocks_navigation(self):
        current, _ = self.add_chat()
        target, run = self.add_chat()
        self.append(run, "assistant", "A search target")
        hit, = self.history.search_messages("target").hits
        window = ConversationWindow(self.history, current)
        self.addCleanup(window.close)
        window.composer.setPlainText("Unsent work")
        with patch.object(self.history, "edit", side_effect=ValueError("busy")):
            self.assertIn("could not be opened", window._open_message_match(hit))
        self.assertEqual(window.conversation_id, current)
        self.assertNotEqual(window.conversation_id, target)
        self.assertEqual(window.composer.toPlainText(), "Unsent work")

    def test_scope_and_cursor_survive_new_replies_until_query_changes(self):
        target, run = self.add_chat()
        _, sibling = self.add_chat()
        for index in range(SEARCH_LIMIT + 1):
            self.append(run, "tool", f"match {index}")
        self.append(sibling, "tool", "match elsewhere")
        dialog = WorkspaceSearch(None, self.history.search_messages, self.fail, conversation=target)
        self.addCleanup(dialog.reject)
        dialog.show()

        def load(button):
            self.assertTrue(button.isEnabled())
            button.click()
            self.assertFalse(dialog.open_button.isEnabled())
            dialog._pending.result(timeout=5)
            dialog._collect_results()
            self.assertTrue(dialog.search_button.isEnabled())

        dialog.query.setText("match")
        load(dialog.search_button)
        self.assertEqual(dialog.results.count(), SEARCH_LIMIT)
        self.assertIn("Page 1", dialog.status.text())
        self.assertNotIn("scan limit", dialog.status.text())
        self.append(run, "tool", "match new")
        load(dialog.older)
        self.assertEqual(dialog.results.count(), 1)
        self.assertIn("match 0", dialog.results.item(0).text())
        self.assertFalse(dialog.older.isEnabled())
        self.assertIn("Page 2", dialog.status.text())
        load(dialog.newer)
        self.assertIn("match new", dialog.results.item(0).text())
        self.assertFalse(dialog.newer.isEnabled())
        load(dialog.older)
        dialog.query.setText("elsewhere")
        self.assertFalse(dialog.newer.isEnabled())
        self.assertFalse(dialog.older.isEnabled())
        load(dialog.search_button)
        self.assertEqual(dialog.results.count(), 0)

    def test_dialog_cancels_stale_query_and_opens_explicit_result(self):
        target, run = self.add_chat("<b>Match title</b>")
        self.append(run, "assistant", "Literal <b>content</b>")
        started = Event()
        cancelled = Event()
        opened = []

        def search(query, token):
            if query == "first":
                started.set()
                if token.wait(2):
                    cancelled.set()
                return MessageSearchResult((), False)
            return self.history.search_messages(query, token)

        def open_hit(hit):
            opened.append(hit)
            if len(opened) == 1:
                return "Could not load earlier messages · database is locked"
            return ""

        dialog = WorkspaceSearch(None, search, open_hit)
        self.addCleanup(dialog.reject)
        dialog.show()
        dialog.query.setText("first")
        self.assertFalse(started.is_set())
        dialog.search_button.click()
        self.assertTrue(started.wait(2))
        dialog.query.setText("<b>content</b>")
        dialog.search_button.click()
        self.assertTrue(cancelled.wait(2))
        for _ in range(100):
            if dialog.results.count():
                break
            QTest.qWait(20)

        self.assertEqual(dialog.results.count(), 1)
        self.assertIn("<b>content</b>", dialog.results.item(0).text())
        self.assertEqual(opened, [])
        dialog.open_button.click()
        self.assertIn("database is locked", dialog.status.text())
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.results.count(), 1)
        self.assertTrue(dialog.open_button.isEnabled())
        dialog.open_button.click()
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        self.assertEqual(opened[0].conversation, target)
        self.assertEqual(opened[1], opened[0])

    def test_search_validates_the_full_unicode_query(self):
        checked = []
        searched = Event()

        def search(query, token):
            checked.append(query)
            searched.set()
            return MessageSearchResult((), False)

        dialog = WorkspaceSearch(None, search, lambda hit: "")
        self.addCleanup(dialog.reject)
        long_query = "😀" * 201
        dialog.query.setText(long_query)
        self.assertEqual(dialog.query.text(), long_query)
        dialog.search_button.click()
        self.assertIn("up to 200 characters", dialog.status.text())
        self.assertFalse(searched.is_set())

        valid_query = "😀" * 200
        dialog.query.setText(valid_query)
        dialog.search_button.click()
        self.assertTrue(searched.wait(2))
        self.assertEqual(checked, [valid_query])
