"""Check terminal wire limits, isolation and the read-only desktop surface."""

from contextlib import closing
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"))

from backend import Backend
from providers import Provider
from terminal_output import MAX_TERMINAL_BYTES, MAX_TERMINAL_RUNS, TerminalOutput, TRUNCATED
from turn import decode


class TerminalTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.state = root / "history"
        adapter = root / "provider.py"
        adapter.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
assert request["terminal_output"] is True
print(json.dumps({"type": "terminal", "text": "<b>private output</b>"}))
print(json.dumps({"type": "terminal", "text": " line two"}))
print(json.dumps({"type": "done", "status": "success"}))
''', encoding="utf-8")
        self.providers = {"fixture": Provider("fixture", "Fixture", ("terminal_output", "read_only"), adapter)}
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()

    def send(self):
        self.backend.send(self.cid, "run fixture", read_only=True, capture_output_from="fixture")
        deadline = time.monotonic() + 5
        while self.backend.live(self.cid) and time.monotonic() < deadline:
            time.sleep(0.01)
        run = self.backend.snapshot()["runs"][0]
        self.assertEqual(run["status"], "success")
        return run["id"]

    def test_only_reviewed_lead_gets_output_on_broadcast(self):
        adapter = self.workspace.parent / "provider.py"
        self.providers["other"] = Provider("other", "Other", ("read_only", "terminal_output"), adapter)
        self.backend.edit(self.cid, both=True)
        with self.assertRaisesRegex(ValueError, "current lead"):
            self.backend.send(self.cid, "stale", capture_output_from="other")
        with patch.object(self.backend, "_start") as start:
            self.backend.send(self.cid, "compare", broadcast=True, capture_output_from="fixture")
            scheduled = start.call_args.args[0]
            self.assertEqual(len(scheduled), 2)
            self.assertTrue(scheduled[0][1].request["terminal_output"])
            self.assertNotIn("terminal_output", scheduled[1][1].request)
        child = self.backend._request(
            self.backend.conversation(self.cid), self.providers["fixture"], "worker", "", child=True, read_only=True
        )
        self.assertNotIn("terminal_output", child)

    def test_clear_discards_later_output_for_an_active_turn(self):
        with self.backend.lock, self.backend.db:
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", request)
            self.backend.turns[rid] = turn
            try:
                self.backend._event(rid, {"type": "terminal", "text": "first"})
                self.assertEqual(self.backend.terminal_output(self.cid)[2], "first")
                self.backend.clear_terminal_output(self.cid)
                self.backend._event(rid, {"type": "terminal", "text": "late"})
                self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
            finally:
                self.backend.turns.pop(rid)

    def test_send_rejects_unseen_lead_changes_and_expires_output_capture(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        adapter = self.workspace.parent / "provider.py"
        self.providers["other"] = Provider("other", "Other", ("terminal_output", "read_only"), adapter)
        self.backend.edit(self.cid, draft="For the displayed lead")
        app = QApplication.instance() or QApplication([])
        chat = create_window(self.backend, "chat", self.cid)
        try:
            chat.show()
            app.processEvents()
            with patch.object(self.backend, "_start") as start:
                self.backend.edit(self.cid, lead="other")
                self.assertEqual(chat.lead.currentData(), "fixture")
                chat.send.click()
                start.assert_not_called()
                self.assertIn("changed", chat.flash.text())
                self.assertEqual(chat.composer.toPlainText(), "For the displayed lead")

                chat.refresh()
                chat.capture_action.trigger()
                self.assertTrue(chat.capture_output.isChecked())
                self.backend.edit(self.cid, lead="fixture")
                self.backend.edit(self.cid, lead="other")
                chat.send.click()
                start.assert_not_called()
                chat.refresh()
                self.assertFalse(chat.capture_output.isChecked())
                self.assertFalse(chat.capture_action.isChecked())
                self.assertEqual(chat.composer.toPlainText(), "For the displayed lead")
                self.assertFalse(self.backend.snapshot()["runs"])
        finally:
            chat.close()
            chat.deleteLater()
            app.processEvents()

    def test_comparison_cannot_outlive_access_revocation_in_the_dialog(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        adapter = self.workspace.parent / "provider.py"
        self.providers["other"] = Provider("other", "Other", ("read_only",), adapter)
        self.backend.edit(self.cid, both=True, draft="Compare privately")
        app = QApplication.instance() or QApplication([])
        chat = create_window(self.backend, "chat", self.cid)

        def change_access(*_):
            self.backend.edit(self.cid, both=False)
            self.backend.edit(self.cid, both=True)
            return True

        try:
            chat.show()
            app.processEvents()
            with (
                patch("ui_main.confirm_text", side_effect=change_access) as confirm,
                patch.object(self.backend, "_start") as start,
            ):
                chat._broadcast()
                confirm.assert_called_once()
                start.assert_not_called()
            self.assertIn("changed", chat.flash.text())
            self.assertEqual(chat.composer.toPlainText(), "Compare privately")
            self.assertEqual(self.backend.conversation(self.cid)["draft"], "Compare privately")
            self.assertFalse(self.backend.snapshot()["runs"])
        finally:
            chat.close()
            chat.deleteLater()
            app.processEvents()

    def test_chat_requires_a_new_choice_for_each_send(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        chat = create_window(self.backend, "chat", self.cid)
        try:
            chat.show()
            app.processEvents()
            self.assertTrue(chat.capture_action.isVisible())
            self.assertTrue(chat.capture_output.isHidden())
            self.assertFalse(chat.capture_output.isChecked())
            with patch.object(self.backend, "send") as send:
                for capture in (False, True, False):
                    chat.composer.setPlainText("prompt")
                    if capture:
                        chat.capture_action.trigger()
                        self.assertTrue(chat.capture_output.isVisible())
                        self.assertIn("may contain sensitive text", chat.capture_output.text())
                    chat.send.click()
                    self.assertEqual(send.call_args.kwargs.get("capture_output_from"), "fixture" if capture else None)
                    self.assertFalse(chat.capture_output.isChecked())
                    self.assertFalse(chat.capture_action.isChecked())
                    self.assertTrue(chat.capture_output.isHidden())
                self.assertEqual(send.call_count, 3)
        finally:
            chat.close()
            chat.deleteLater()
            app.processEvents()

    def test_tool_heading_opens_only_the_originating_runs_output(self):
        try:
            from PySide6.QtCore import QUrl
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        with self.backend.lock, self.backend.db:
            self.backend.append(first, "tool", "Command · Requested")
            self.backend.append(first, "tool", "Command · Completed")
        second = self.send()
        self.assertNotEqual(first, second)
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        app.processEvents()
        title = chat.transcript.document().find("Fixture · Tool")
        self.assertTrue(title.charFormat().isAnchor())
        chat.transcript.anchorClicked.emit(QUrl(title.charFormat().anchorHref()))
        transcript = chat._run_transcript
        self.assertEqual(transcript.run_id, first)
        self.assertIsNone(chat._command_output)
        self.assertNotIn("private output", transcript.transcript.toPlainText())
        self.assertFalse(transcript.transcript.document().find("Fixture · Tool").charFormat().isAnchor())
        transcript.command_output.click()
        self.assertEqual(chat._command_output.runs.currentData(), first)
        self.assertIn("private output", chat._command_output.output.toPlainText())
        self.assertNotIn("private output", chat.transcript.toPlainText())

    def test_run_output_stays_bound_during_streaming_eviction_and_chat_switch(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        run = self.backend.selected_run(self.cid, first)
        with self.backend.lock:
            self.backend._terminal.append(run, "\n" + "line\n" * 80 + "Selected 🌱")
            self.backend._terminal.append(dict(run, id="other"), "Different task")
        self.backend.edit(self.cid, draft="Keep this draft")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(first)
        app.processEvents()
        transcript = chat._run_transcript
        self.assertTrue(transcript.command_output.isVisible())
        transcript.command_output.click()
        app.processEvents()
        dialog = chat._command_output
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.runs.currentData(), first)
        self.assertTrue(dialog.output.isReadOnly())
        self.assertTrue(dialog.output.toPlainText().endswith("Selected 🌱"))
        self.assertNotIn("private output", transcript.transcript.toPlainText())

        cursor = dialog.output.document().find("Selected 🌱")
        dialog.output.setTextCursor(cursor)
        scroll = dialog.output.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        position = scroll.value()
        with self.backend.lock:
            self.backend._terminal.append(run, "\n" + "later\n" * 40)
        dialog.refresh()
        self.assertEqual(dialog.output.textCursor().selectedText(), "Selected 🌱")
        self.assertEqual(scroll.value(), position)
        self.assertLess(position, scroll.maximum())

        with self.backend.lock:
            for index in range(MAX_TERMINAL_RUNS):
                self.backend._terminal.append(dict(run, id=f"replacement-{index}"), "Other output")
        dialog.refresh()
        dialog.refresh()
        self.assertEqual(dialog.runs.currentIndex(), -1)
        self.assertEqual(dialog.output.toPlainText(), "")
        self.assertIn("no longer available", dialog.output.placeholderText())
        chat.refresh()
        self.assertFalse(transcript.command_output.isVisible())
        dialog.runs.setCurrentIndex(0)
        self.assertEqual(dialog.output.toPlainText(), "Other output")
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

        chat._open_thread(self.backend.create())
        self.assertIsNone(chat._command_output)
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.timer.isActive())
        transcript.command_output.click()
        self.assertIsNone(chat._command_output)

    def test_private_output_is_scoped_to_one_chat_and_never_saved(self):
        rid = self.send()
        options, selected, text = self.backend.terminal_output(self.cid)
        self.assertEqual(options, [(rid, "fixture", False)])
        self.assertEqual(selected, rid)
        self.assertEqual(text, "<b>private output</b> line two")
        self.assertNotIn("private output", str(self.backend.snapshot()))
        self.assertNotIn("private output", str(self.backend.messages(self.cid)))
        self.assertNotIn(b"private output", (self.state / "history.sqlite3").read_bytes())
        self.assertEqual(self.backend.terminal_output(self.backend.create(), rid), ([], None, ""))
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        try:
            with self.assertRaises(ValueError):
                observer.terminal_output(self.cid)
        finally:
            observer.close()
        self.backend.delete(self.cid)
        self.assertNotIn(rid, self.backend._terminal.runs)

    def test_failed_delete_or_purge_retains_output_until_commit(self):
        rid = self.send()
        self.backend.edit(self.cid, archived=True)
        with self.backend.db:
            self.backend.db.execute("UPDATE conversations SET updated=0")
        preview = self.backend.preview_retention(1)
        self.assertEqual([item["id"] for item in preview], [self.cid])
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT id FROM conversations").fetchall()
            with self.assertRaises(sqlite3.OperationalError):
                self.backend.delete(self.cid)
            self.assertEqual(self.backend.terminal_output(self.cid)[1], rid)
            with self.assertRaises(sqlite3.OperationalError):
                self.backend.purge_archived(1, preview)
            self.assertEqual(self.backend.terminal_output(self.cid)[1], rid)
        self.backend.purge_archived(1, preview)
        self.assertNotIn(rid, self.backend._terminal.runs)

    def test_plain_text_and_limits(self):
        cache = TerminalOutput()
        run = {"id": "original", "conversation": "cid", "provider": "fixture", "parent": "lead"}
        cache.append(run, "a\x00\x1b\u202e")
        self.assertEqual(cache.read("cid", None)[2], "a���")
        cache.append(run, "🙂" * MAX_TERMINAL_BYTES)
        cache.append(run, "late")
        text = cache.read("cid", None)[2]
        self.assertTrue(text.endswith(TRUNCATED))
        self.assertLessEqual(len(text.removesuffix(TRUNCATED).encode()), MAX_TERMINAL_BYTES)
        for index in range(MAX_TERMINAL_RUNS):
            cache.append(dict(run, id=str(index)), "result")
        self.assertNotIn("original", cache.runs)
        options, selected, text = cache.read("cid", "original")
        self.assertTrue(options)
        self.assertIsNone(selected)
        self.assertEqual(text, "")
        self.assertEqual(len(cache.runs), MAX_TERMINAL_RUNS)

    def test_reject_empty_output_and_unrequested_events(self):
        with self.assertRaises(ValueError):
            decode(b'{"type":"terminal","text":""}\\n')
        with self.backend.lock, self.backend.db:
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", {"read_only": True})
            self.backend.turns[rid] = turn
            try:
                with self.assertRaisesRegex(ValueError, "Unexpected terminal"):
                    self.backend._event(rid, {"type": "terminal", "text": "unrequested"})
            finally:
                self.backend.turns.pop(rid)
        self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))

    def test_lead_without_capture_can_only_view_existing_output_for_this_chat(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        adapter = self.workspace.parent / "provider.py"
        self.providers["other"] = Provider("other", "Other", ("read_only",), adapter)
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        viewer = chat._command_output
        self.assertIn("Capture lead command output", viewer.output.placeholderText())

        self.backend.edit(self.cid, lead="other")
        chat.refresh()
        self.assertFalse(chat.capture_action.isVisible())
        self.assertFalse(chat.view_terminal.isVisible())
        self.assertNotIn("Capture lead command output", viewer.output.placeholderText())
        viewer.close()

        self.backend.edit(self.cid, lead="fixture")
        rid = self.send()
        self.backend.edit(self.cid, lead="other")
        chat.refresh()
        self.assertTrue(chat.view_terminal.isVisible())
        chat.view_terminal.trigger()
        viewer = chat._command_output
        self.assertEqual(viewer.runs.currentData(), rid)
        self.assertIn("private output", viewer.output.toPlainText())

        other_chat = self.backend.create()
        self.backend.edit(other_chat, lead="other")
        other = create_window(self.backend, "chat", other_chat)
        self.addCleanup(other.close)
        other.show()
        self.assertFalse(other.view_terminal.isVisible())
        viewer.clear_output.click()
        chat.refresh()
        self.assertFalse(chat.view_terminal.isVisible())

    def test_command_output_view_is_read_only_and_clearable(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        self.send()
        chat = create_window(self.backend, "chat", self.cid)
        try:
            chat.show()
            app.processEvents()
            self.assertTrue(chat.view_terminal.isVisible())
            chat.view_terminal.trigger()
            dialog = chat.findChild(TerminalDialog)
            self.assertTrue(dialog.output.isReadOnly())
            self.assertEqual(dialog.output.toPlainText(), "<b>private output</b> line two")
            dialog.clear_output.click()
            self.assertEqual(dialog.output.toPlainText(), "")
            self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
            dialog.close()
        finally:
            chat.close()
            chat.deleteLater()
            app.processEvents()
