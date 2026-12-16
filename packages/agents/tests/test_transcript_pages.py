"""Exercise bounded navigation independently of the live conversation."""

import os
from pathlib import Path
import sqlite3
import sys
import unittest


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("PySide6 is required for Qt surface tests.") from error

from history import MessageSearchHit
from ui_find import TranscriptSearch
from ui_transcript import EarlierMessages, Transcript


def assistant_hit(match, trailing_characters=0):
    return MessageSearchHit(
        conversation="chat",
        title="Chat",
        archived=False,
        run="run",
        sequence=11,
        trailing_characters=trailing_characters,
        match=match,
        excerpt="",
        provider="codex",
        role="assistant",
        source="legacy",
        read_only=True,
        worker_number=None,
    )


class TranscriptPagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_page_cursors_do_not_change_live_transcript(self):
        def load(cid, before=None):
            self.assertEqual(cid, "chat")
            if before == 20:
                return [{"role": "assistant", "text": "middle", "first_sequence": 10, "has_earlier": True}]
            self.assertEqual(before, 10)
            return [{"role": "assistant", "text": "start", "first_sequence": 1}]

        transcript = Transcript()
        self.addCleanup(transcript.close)
        transcript.set_history_loader(load)
        messages = [{"role": "assistant", "text": "end", "first_sequence": 20, "has_earlier": True}]
        transcript.update_messages("chat", messages, {}, set())
        self.assertFalse(transcript.earlier_button.isHidden())
        dialog = EarlierMessages(transcript, load, "chat", 20, {})
        self.addCleanup(dialog.close)
        self.assertIn("middle", dialog.page.toPlainText())
        dialog.older.click()
        self.assertFalse(dialog.older.isEnabled())
        self.assertIn("start", dialog.page.toPlainText())
        dialog.newer.click()
        self.assertFalse(dialog.newer.isEnabled())
        self.assertIn("middle", dialog.page.toPlainText())
        self.assertIn("end", transcript.toPlainText())
        transcript.update_messages("other", [], {}, set())
        self.assertTrue(transcript.earlier_button.isHidden())

    def test_loading_start_of_same_reply_removes_truncation_heading(self):
        def load(cid, before=None):
            message = {
                "role": "assistant",
                "run": "run",
                "provider": "codex",
                "first_sequence": 10,
                "last_sequence": 19,
                "has_earlier": True,
                "text": "Later fragments",
            }
            if before == 10:
                message.update(first_sequence=1, last_sequence=9, has_earlier=False, text="Start of reply")
            return [message]

        dialog = EarlierMessages(None, load, "chat", 20, {})
        self.addCleanup(dialog.close)
        self.assertIn("Earlier text may be on the preceding page", dialog.page.toPlainText())
        dialog.older.click()
        self.assertFalse(dialog.older.isEnabled())
        self.assertIn("Start of reply", dialog.page.toPlainText())
        self.assertNotIn("Earlier text may be on the preceding page", dialog.page.toPlainText())
        dialog.newer.click()
        self.assertIn("Earlier text may be on the preceding page", dialog.page.toPlainText())

    def test_search_match_normalizes_line_breaks_in_both_endpoints(self):
        raw_text = "A\r\n😀a\r\nbXX"
        messages = [{"role": "assistant", "text": raw_text, "last_sequence": 11, "run": "run"}]
        hit = assistant_hit("a\r\nb", trailing_characters=2)
        dialog = EarlierMessages(None, lambda *args, **kwargs: messages, "chat", 12, {}, match=hit)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.open_error, "")
        self.assertEqual(dialog.page.textCursor().selectedText(), "a\u2029b")

    def test_search_match_includes_break_when_starting_with_second_half_of_crlf(self):
        messages = [{"role": "assistant", "text": "A\r\nB", "last_sequence": 11, "run": "run"}]
        hit = assistant_hit("\nB")
        dialog = EarlierMessages(None, lambda *args, **kwargs: messages, "chat", 12, {}, match=hit)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.open_error, "")
        self.assertEqual(dialog.page.textCursor().selectedText(), "\u2029B")

    def test_search_preview_reports_failed_reads_separately_from_stale_results(self):
        hit = assistant_hit("needle")

        def failed_read(cid, before=None):
            raise sqlite3.OperationalError("database is locked")

        failed = EarlierMessages(None, failed_read, "chat", 12, {}, match=hit)
        self.addCleanup(failed.close)
        self.assertEqual(failed.open_error, "Could not load earlier messages · database is locked")
        self.assertEqual(failed.status.text(), failed.open_error)

        messages = [{"role": "assistant", "text": "other message", "last_sequence": 10, "run": "run"}]
        stale = EarlierMessages(None, lambda *args, **kwargs: messages, "chat", 12, {}, match=hit)
        self.addCleanup(stale.close)
        self.assertEqual(stale.open_error, "The matched message is no longer available.")

    def test_find_refresh_keeps_a_manual_transcript_selection(self):
        transcript = Transcript()
        self.addCleanup(transcript.close)
        query = TranscriptSearch(transcript)
        self.addCleanup(query.close)
        transcript.update_messages("chat", [{"role": "assistant", "text": "needle my passage"}], {}, set())
        query.open_search()
        query.query.setText("needle")
        self.assertEqual(transcript.textCursor().selectedText(), "needle")
        selected = transcript.document().find("my passage")
        transcript.setTextCursor(selected)

        transcript.update_messages(
            "chat", [{"role": "assistant", "text": "needle my passage with more streamed text"}], {}, set(),
        )
        query.refresh_matches()
        self.assertEqual(transcript.textCursor().selectedText(), "my passage")
        self.assertEqual(query.status.text(), "")
        query.find_next()
        self.assertEqual(transcript.textCursor().selectedText(), "needle")

    def test_find_selection_ownership_survives_append_until_query_clears(self):
        transcript = Transcript()
        self.addCleanup(transcript.close)
        query = TranscriptSearch(transcript)
        self.addCleanup(query.close)
        transcript.update_messages("chat", [{"role": "assistant", "text": "needle"}], {}, set())
        query.open_search()
        query.query.setText("needle")

        transcript.update_messages("chat", [{"role": "assistant", "text": "needle more"}], {}, set())
        query.refresh_matches()
        self.assertEqual(transcript.textCursor().selectedText(), "needle")
        query.query.clear()
        self.assertFalse(transcript.textCursor().hasSelection())

    def test_find_releases_ownership_after_reader_moves_and_selects_same_text(self):
        transcript = Transcript()
        self.addCleanup(transcript.close)
        query = TranscriptSearch(transcript)
        self.addCleanup(query.close)
        transcript.update_messages("chat", [{"role": "assistant", "text": "needle and more"}], {}, set())
        query.open_search()
        query.query.setText("needle")
        found = transcript.textCursor()
        self.assertEqual(found.selectedText(), "needle")

        manual = transcript.document().find("more")
        manual.clearSelection()
        transcript.setTextCursor(manual)
        transcript.update_messages("chat", [{"role": "assistant", "text": "needle and more text"}], {}, set())
        query.refresh_matches()
        self.assertFalse(transcript.textCursor().hasSelection())

        transcript.setTextCursor(found)
        query.query.clear()
        self.assertEqual(transcript.textCursor().selectedText(), "needle")

    def test_streamed_lf_keeps_existing_break_and_selected_second_match(self):
        transcript = Transcript()
        self.addCleanup(transcript.close)
        query = TranscriptSearch(transcript)
        self.addCleanup(query.close)
        original = "needle one needle\r"
        transcript.update_messages("chat", [{"role": "assistant", "text": original}], {}, set())
        query.open_search()
        query.query.setText("needle")
        first = transcript.textCursor().selectionStart()
        query.find_next()
        second = transcript.textCursor().selectionStart()
        self.assertGreater(second, first)

        transcript.update_messages("chat", [{"role": "assistant", "text": original + "\nmore"}], {}, set())
        query.refresh_matches()
        self.assertTrue(transcript.toPlainText().endswith("needle one needle\nmore"))
        self.assertEqual(transcript.textCursor().selectionStart(), second)
        self.assertEqual(transcript.textCursor().selectedText(), "needle")
