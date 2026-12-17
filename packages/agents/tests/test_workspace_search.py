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
