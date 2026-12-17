"""Check terminal wire limits, isolation and the read-only desktop surface."""

from contextlib import closing
from dataclasses import replace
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

    def test_reviewed_dispatch_excludes_draft_writers_until_scheduling(self):
        adapter = self.workspace.parent / "provider.py"
        self.providers["other"] = Provider("other", "Other", ("read_only",), adapter)
        self.backend.edit(self.cid, both=True, draft="Reviewed")
        observer = Backend(self.workspace, self.state, {}, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)
        observer.db.execute("PRAGMA busy_timeout=0")

        def competing_save(*args, **kwargs):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                observer.edit(self.cid, draft="Later edit")
            raise ValueError("Stop before scheduling")

        options = [
            {"expected_draft": "Reviewed"},
            {"read_only": True, "expected_read_only": self.backend.read_only_target(self.cid)},
            {"broadcast": True, "expected_broadcast": self.backend.broadcast_target(self.cid, capture=False)},
        ]
        with patch.object(self.backend, "_request", side_effect=competing_save):
            for send_options in options:
                with self.subTest(mode=next(iter(send_options))):
                    self.backend.edit(self.cid, draft="Reviewed")
                    with self.assertRaisesRegex(ValueError, "Stop before scheduling"):
                        self.backend.send(self.cid, "Reviewed", **send_options)
                    self.assertEqual(observer.conversation(self.cid)["draft"], "Reviewed")
        observer.edit(self.cid, draft="After rollback")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "After rollback")
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_read_only_review_binds_capture_before_request_creation(self):
        self.backend.edit(self.cid, draft="Review this")
        plain = self.backend.read_only_target(self.cid)
        capture = self.backend.read_only_target(self.cid, capture=True)
        for target, provider in ((plain, "fixture"), (capture, None)):
            with self.assertRaisesRegex(ValueError, "read-only draft"):
                self.backend.send(
                    self.cid, "Review this", read_only=True, expected_read_only=target, capture_output_from=provider,
                )
        self.assertFalse(self.backend.snapshot()["runs"])
        with patch.object(self.backend, "_start") as start:
            self.backend.send(
                self.cid, "Review this", read_only=True, expected_read_only=capture, capture_output_from="fixture",
            )
            scheduled, = start.call_args.args[0]
            self.assertTrue(scheduled[1].request["terminal_output"])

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

    def test_codex_wire_limit_survives_crlf_normalization_and_eviction(self):
        with self.backend.lock, self.backend.db:
            provider = replace(self.providers["fixture"], id="codex")
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, provider, "prompt", request)
            self.backend.turns[rid] = turn
            self.addCleanup(self.backend.turns.pop, rid)

            def emit(text):
                self.backend._event(rid, {"type": "terminal", "text": text})

            prefix = "abc\r\n" * 1000 + TRUNCATED
            emit(prefix)
            self.assertFalse(self.backend.terminal_preview(self.cid, rid)[3])
            run = self.backend.run(rid)
            for index in range(MAX_TERMINAL_RUNS):
                self.backend._terminal.append(dict(run, id=str(index), conversation="other"), "worker")
            self.assertNotIn(rid, self.backend._terminal.runs)

            # The next four-byte character did not fit the bridge's last three bytes.
            tail = "x" * (MAX_TERMINAL_BYTES - len(prefix.encode()) - 3)
            for start in range(0, len(tail), 8000):
                emit(tail[start:start + 8000])
            emit(TRUNCATED)
            notice = self.backend.terminal_preview(self.cid, rid)[3]
            self.assertIn("Earlier output", notice)
            self.assertIn("64 KiB", notice)
            self.assertEqual(turn.terminal_bytes_remaining, 0)
            self.assertEqual(self.backend.terminal_output(self.cid)[2], tail + TRUNCATED)

    def test_preview_eviction_does_not_reset_the_turn_capture_limit(self):
        with self.backend.lock, self.backend.db:
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", request)
            self.backend.turns[rid] = turn
            self.addCleanup(self.backend.turns.pop, rid)
            run = self.backend.run(rid)

            def evict():
                for index in range(MAX_TERMINAL_RUNS):
                    other = dict(run, id=str(index), conversation="other")
                    self.backend._terminal.append(other, "worker")
                self.assertNotIn(rid, self.backend._terminal.runs)

            def emit(text):
                self.backend._event(rid, {"type": "terminal", "text": text})

            # The control character becomes a three-byte replacement character.
            emit("x" * (MAX_TERMINAL_BYTES - 11) + "\x1b")
            self.assertFalse(self.backend.terminal_preview(self.cid, rid)[3])
            evict()
            emit("ab")
            self.assertEqual(self.backend.terminal_output(self.cid)[2], "ab")
            notice = self.backend.terminal_preview(self.cid, rid)[3]
            self.assertIn("Earlier output", notice)
            self.assertNotIn("64 KiB", notice)
            evict()
            emit("🌱🌱")
            self.assertEqual(self.backend.terminal_output(self.cid)[2], "🌱" + TRUNCATED)
            notice = self.backend.terminal_preview(self.cid, rid)[3]
            self.assertIn("Earlier output", notice)
            self.assertIn("64 KiB", notice)
            evict()
            emit("late")
            self.assertFalse(self.backend.terminal_preview(self.cid, rid)[3])
            self.assertFalse(self.backend.terminal_preview(self.cid, rid)[4])
            self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
            self.assertEqual(len(self.backend._terminal.runs), MAX_TERMINAL_RUNS)

    def test_split_crlf_after_eviction_preserves_other_previews_and_the_capture_budget(self):
        with self.backend.lock, self.backend.db:
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", request)
            self.backend.turns[rid] = turn
            self.addCleanup(self.backend.turns.pop, rid)
            run = self.backend.run(rid)

            def emit(text):
                self.backend._event(rid, {"type": "terminal", "text": text})

            def evict():
                for index in range(MAX_TERMINAL_RUNS):
                    other = dict(run, id=str(index), conversation="other")
                    self.backend._terminal.append(other, "other output")
                self.assertNotIn(rid, self.backend._terminal.runs)

            emit("first\r")
            evict()
            previews = list(self.backend._terminal.runs)
            emit("\n")
            self.assertEqual(list(self.backend._terminal.runs), previews)
            self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
            self.assertEqual(turn.terminal_bytes_remaining, MAX_TERMINAL_BYTES - len(b"first\n"))

            emit("\nsecond\r")
            self.assertEqual(self.backend.terminal_output(self.cid)[2], "\nsecond\n")
            evict()
            emit("\nthird")
            self.assertEqual(self.backend.terminal_output(self.cid)[2], "third")
            self.assertEqual(turn.terminal_bytes_remaining, MAX_TERMINAL_BYTES - len(b"first\n\nsecond\nthird"))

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

    def test_compact_output_keeps_paused_run_and_actions_in_view(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        run = self.backend.selected_run(self.cid, rid)
        conversation = {"id": self.cid, "title": "project-" + "x" * 140}
        dialog = TerminalDialog(None, self.backend, conversation, {})
        self.addCleanup(dialog.close)
        dialog.set_run_statuses([dict(run, status="running")])
        dialog.open_output()
        dialog.pause_display.click()
        initial = dialog.output.toPlainText()
        with self.backend.lock:
            self.backend._terminal.append(run, "\nlater")
        dialog.refresh()
        for width in (420, 960, 420):
            dialog.resize(width, 520)
            app.processEvents()
            self.assertEqual(dialog.width(), width)
            self.assertEqual(dialog.title.accessibleName(), conversation["title"])
            self.assertTrue(dialog.title.text().startswith("project-"))
            self.assertTrue(dialog.title.text().endswith("xxx"))
            self.assertLessEqual(dialog.title.fontMetrics().horizontalAdvance(dialog.title.text()), dialog.title.width())
            self.assertEqual(dialog.runs.currentData(), rid)
            self.assertEqual(dialog.output.toPlainText(), initial)
            self.assertEqual(dialog.pending.text(), "New output")
            self.assertTrue(dialog.pause_display.isChecked())
            for control in (
                dialog.runs, dialog.show_transcript, dialog.run_status, dialog.stop_run, dialog.show_activity,
                dialog.pause_display, dialog.pending, dialog.clear_run, dialog.clear_output,
            ):
                self.assertTrue(control.isVisible())
                self.assertTrue(dialog.rect().contains(control.geometry()))
                self.assertGreaterEqual(control.width(), control.minimumSizeHint().width())
            if width == 420:
                self.assertLess(dialog.runs.geometry().bottom(), dialog.stop_run.y())
                self.assertLess(dialog.pending.geometry().bottom(), dialog.clear_output.y())
            else:
                self.assertEqual(dialog.runs.y(), dialog.stop_run.y())
                self.assertEqual(dialog.pending.y(), dialog.clear_output.y())
        dialog.pause_display.click()
        self.assertTrue(dialog.output.toPlainText().endswith("later"))

    def test_paused_output_expires_replaced_requests_and_ignores_other_chats(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        viewer = chat._command_output
        viewer.resize(420, 520)
        viewer.pause_display.click()
        initial = viewer.output.toPlainText()
        run = self.backend.selected_run(self.cid, rid)
        worker = dict(run, id="waiting", parent=rid, worker_number=2, status="question", status_revision=5)
        other = dict(worker, conversation="other", id="unrelated", worker_number=3)
        viewer.set_run_statuses([other, dict(run, status="approval")])
        self.assertFalse(viewer.show_request.isVisible())
        viewer.set_run_statuses([other, run, worker])
        app.processEvents()
        self.assertEqual(viewer.width(), 420)
        self.assertTrue(viewer.show_request.isVisible())
        self.assertIn("Worker 2", viewer.alert_label.text())
        self.assertIn("Answer needed", viewer.alert_label.text())
        self.assertTrue(viewer.rect().contains(viewer.show_request.geometry()))

        with patch.object(self.backend, "matches_alert", return_value=False) as check:
            viewer.show_request.pressed.emit()
            viewer.set_run_statuses([run, dict(worker, status_revision=7)])
            viewer.show_request.clicked.emit()
            check.assert_not_called()
            viewer.show_request.click()
            check.assert_called_once_with(self.cid, "waiting", 7)
        self.assertIs(chat._command_output, viewer)
        self.assertFalse(viewer.show_request.isVisible())
        self.assertTrue(viewer.pause_display.isChecked())
        self.assertEqual(viewer.output.toPlainText(), initial)
        self.assertEqual(viewer.runs.currentData(), rid)

    def test_cycle_waiting_requests_pins_revision_and_expires_held_clicks(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        viewer = chat._command_output
        viewer.resize(420, 520)
        viewer.pause_display.click()
        initial = viewer.output.toPlainText()
        run = self.backend.selected_run(self.cid, rid)
        selected = dict(run, status="question", status_revision=2)
        first = dict(run, id="first", parent=rid, worker_number=1, status="approval", status_revision=3)
        second = dict(first, id="second", worker_number=2, status="question", status_revision=4)
        other = dict(first, id="other", conversation="another")
        viewer.set_run_statuses([other, selected, first, second])
        app.processEvents()
        self.assertEqual(viewer.width(), 420)
        self.assertTrue(viewer.next_run.isVisible())
        self.assertTrue(viewer.rect().contains(viewer.show_request.geometry()))
        self.assertIn("1 of 2", viewer.alert_label.text())
        self.assertIn("first", viewer.alert_label.text())
        with patch.object(self.backend, "matches_alert", return_value=False) as check:
            viewer.show_request.pressed.emit()
            viewer.next_run.click()
            self.assertIn("2 of 2", viewer.alert_label.text())
            self.assertIn("second", viewer.alert_label.text())
            viewer.next_run.click()
            viewer.show_request.clicked.emit()
            check.assert_not_called()
            self.assertIn("first", viewer.alert_label.text())
            viewer.next_run.click()
            viewer.set_run_statuses([second, selected, first])
            viewer.refresh()
            self.assertIn("1 of 2", viewer.alert_label.text())
            self.assertIn("second", viewer.alert_label.text())
            viewer.show_request.pressed.emit()
            viewer.set_run_statuses([selected, dict(second, status_revision=6)])
            self.assertFalse(viewer.next_run.isVisible())
            viewer.show_request.clicked.emit()
            check.assert_not_called()
            viewer.show_request.click()
            check.assert_called_once_with(self.cid, "second", 6)
        self.assertTrue(viewer.pause_display.isChecked())
        self.assertEqual(viewer.output.toPlainText(), initial)
        self.assertEqual(viewer.runs.currentData(), rid)

    def test_running_link_cannot_redirect_to_a_new_decision(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        viewer = chat._command_output
        app.processEvents()
        run = self.backend.selected_run(self.cid, rid)
        reader = dict(run, id="reader", parent=rid, worker_number=2, status="running", status_revision=1)
        writer = dict(reader, id="writer", worker_number=1, status="approval", status_revision=2)
        viewer.set_run_statuses([run, reader])
        self.assertEqual(viewer.show_request.text(), "View run")
        viewer.show_request.pressed.emit()
        viewer.set_run_statuses([run, reader, writer])
        self.assertEqual(viewer.show_request.text(), "View request")
        self.assertIn("Worker 1", viewer.alert_label.text())
        with patch.object(self.backend, "matches_alert") as check:
            viewer.show_request.clicked.emit()
            check.assert_not_called()
            viewer.next_run.click()
            with patch.object(self.backend, "matches_active_link", return_value=False) as active:
                viewer.show_request.click()
                active.assert_called_once_with(self.cid, "reader")
            check.assert_not_called()
        self.assertIs(chat._command_output, viewer)
        self.assertEqual(viewer.runs.currentData(), rid)

    def test_output_stop_expires_on_selection_change_completion_and_eviction(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        stopped = []
        dialog.stop_requested.connect(stopped.append)
        dialog.open_output()
        app.processEvents()
        self.assertTrue(dialog.stop_run.isHidden())
        runs = [{"id": rid, "conversation": self.cid, "status": "running"} for rid in (first, second)]
        dialog.set_run_statuses(runs)
        self.assertTrue(dialog.stop_run.isVisible())
        self.assertEqual(dialog.runs.currentData(), second)
        dialog.stop_run.pressed.emit()
        dialog.runs.setCurrentIndex(dialog.runs.findData(first))
        dialog.stop_run.clicked.emit()
        self.assertEqual(stopped, [])

        dialog.stop_run.pressed.emit()
        runs[0]["status"] = "success"
        dialog.set_run_statuses(runs)
        dialog.stop_run.clicked.emit()
        self.assertTrue(dialog.stop_run.isHidden())
        self.assertEqual(dialog.run_status.text(), "Completed")
        self.assertEqual(stopped, [])

        dialog.runs.setCurrentIndex(dialog.runs.findData(second))
        dialog.stop_run.pressed.emit()
        self.backend.clear_terminal_output(self.cid)
        dialog.stop_run.clicked.emit()
        self.assertEqual(stopped, [])
        self.assertTrue(dialog.stop_run.isHidden())

    def test_output_picker_holds_streaming_rows_and_closes_on_eviction(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        run = self.backend.selected_run(self.cid, first)
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        dialog.runs.showPopup()
        app.processEvents()
        self.assertTrue(dialog.runs.view().isVisible())
        self.assertEqual(dialog.runs.itemData(0), second)
        with self.backend.lock:
            self.backend._terminal.append(run, "more output")
        dialog.refresh()
        self.assertTrue(dialog.runs.view().isVisible())
        self.assertEqual(dialog.runs.itemData(0), second)
        self.assertEqual(dialog.runs.itemData(1), first)

        dialog.runs.hidePopup()
        dialog.refresh()
        self.assertEqual(dialog.runs.itemData(0), first)
        self.assertEqual(dialog.runs.currentData(), second)
        dialog.runs.showPopup()
        app.processEvents()
        with self.backend.lock:
            for index in range(MAX_TERMINAL_RUNS - 1):
                self.backend._terminal.append(dict(run, id=f"replacement-{index}"), "Other output")
        dialog.refresh()
        self.assertFalse(dialog.runs.view().isVisible())
        self.assertIsNone(dialog.runs.currentData())
        self.assertEqual(dialog.output.toPlainText(), "")

    def test_output_shortcuts_cycle_in_displayed_order_while_workers_stream(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        third = self.send()
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        self.assertEqual(dialog.runs.currentData(), third)
        dialog.query.setFocus()
        dialog.query.setText("private")
        dialog.next_match.click()
        self.assertTrue(dialog.pause_display.isChecked())
        QTest.keyClick(dialog.query, Qt.Key.Key_PageDown, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(dialog.runs.currentData(), second)
        self.assertFalse(dialog.pause_display.isChecked())
        self.assertEqual(dialog.query.text(), "")
        dialog.output.setFocus()
        with self.backend.lock:
            self.backend._terminal.append(self.backend.selected_run(self.cid, first), "first continued")
        dialog.refresh()
        for key, expected in (
            (Qt.Key.Key_PageDown, first),
            (Qt.Key.Key_PageDown, third),
            (Qt.Key.Key_PageUp, first),
        ):
            QTest.keyClick(dialog.output, key, Qt.KeyboardModifier.ControlModifier)
            self.assertEqual(dialog.runs.currentData(), expected)
            self.assertTrue(dialog.output.hasFocus())
        self.assertIn("first continued", dialog.output.toPlainText())
        with self.backend.lock:
            self.backend._terminal.append(self.backend.selected_run(self.cid, second), "second continued")
            self.backend._terminal.append(self.backend.selected_run(self.cid, first), "last")
        dialog.refresh()
        self.assertEqual(dialog.runs.itemData(0), first)
        dialog.runs.setCurrentIndex(dialog.runs.findData(second))
        dialog.runs.activated.emit(dialog.runs.currentIndex())
        QTest.keyClick(dialog.output, Qt.Key.Key_PageUp, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(dialog.runs.currentData(), first)
        with self.backend.lock:
            self.backend._terminal.append(dict(self.backend.selected_run(self.cid, first), id="new"), "new preview")
        dialog.refresh()
        QTest.keyClick(dialog.output, Qt.Key.Key_PageUp, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(dialog.runs.currentData(), "new")
        self.assertEqual(dialog.output.toPlainText(), "new preview")

    def test_unselected_recreated_capture_cannot_replace_a_displayed_picker_target(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        run = self.backend.selected_run(self.cid, first)
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        self.assertEqual(dialog.runs.currentData(), second)
        with self.backend.lock:
            for index in range(MAX_TERMINAL_RUNS - 2):
                self.backend._terminal.append(dict(run, id=str(index), conversation="other"), "unrelated")
            self.backend._terminal.append(dict(run, id="evict", conversation="other"), "evict first")
            self.backend._terminal.append(dict(run, id=second), "still here")
            self.backend._terminal.append(run, "replacement")
        dialog.runs.setCurrentIndex(dialog.runs.findData(first))
        self.assertEqual(dialog.runs.currentIndex(), -1)
        self.assertEqual(dialog.output.toPlainText(), "")
        dialog.runs.setCurrentIndex(dialog.runs.findData(first))
        self.assertEqual(dialog.output.toPlainText(), "replacement")
        dialog.runs.showPopup()
        app.processEvents()
        self.assertTrue(dialog.runs.view().isVisible())
        with self.backend.lock:
            for index in range(MAX_TERMINAL_RUNS - 1):
                self.backend._terminal.append(dict(run, id=f"extra-{index}", conversation="other"), "other")
            self.assertNotIn(second, self.backend._terminal.runs)
            self.backend._terminal.append(run, " still here")
            self.backend._terminal.append(dict(run, id=second), "second replacement")
        dialog.refresh()
        self.assertFalse(dialog.runs.view().isVisible())
        self.assertEqual(dialog.runs.currentData(), first)
        self.assertEqual(dialog.output.toPlainText(), "replacement still here")

    def test_capture_limit_is_visible_while_paused_and_bound_to_the_selected_run(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        run = self.backend.selected_run(self.cid, rid)
        with self.backend.lock:
            self.backend._terminal.append(run, TRUNCATED)
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        self.assertTrue(dialog.limit_notice.isHidden())
        dialog.pause_display.click()
        frozen = dialog.output.toPlainText()
        with self.backend.lock:
            self.backend._terminal.append(run, "🌱" * (MAX_TERMINAL_BYTES // 4))
            self.backend._terminal.append(dict(run, id="newer"), "Other output")
            self.backend._terminal.append(run, "Ignored")
        dialog.refresh()
        self.assertEqual(dialog.output.toPlainText(), frozen)
        self.assertTrue(dialog.limit_notice.isVisible())
        self.assertIn("64 KiB", dialog.limit_notice.text())
        self.assertEqual(dialog.runs.itemData(0), "newer")
        dialog.pause_display.click()
        self.assertTrue(dialog.limit_notice.isVisible())
        self.assertNotIn("Ignored", dialog.output.toPlainText())
        dialog.runs.setCurrentIndex(dialog.runs.findData("newer"))
        self.assertTrue(dialog.limit_notice.isHidden())
        dialog.runs.setCurrentIndex(dialog.runs.findData(rid))
        self.assertTrue(dialog.limit_notice.isVisible())
        dialog.clear_run.click()
        self.assertTrue(dialog.limit_notice.isHidden())

    def test_recreated_preview_requires_reselection_even_if_the_same_run_repeats_text(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        run = self.backend.selected_run(self.cid, rid)
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        actions = []
        dialog.stop_requested.connect(actions.append)
        dialog.activity_requested.connect(actions.append)
        dialog.open_output()
        app.processEvents()
        dialog.set_run_statuses([dict(run, status="running")])
        for button in (dialog.stop_run, dialog.show_activity):
            with self.subTest(action=button.text()):
                dialog.query.setText("private")
                dialog.next_match.click()
                self.assertTrue(dialog.pause_display.isChecked())
                previous = dialog.output.toPlainText()
                button.pressed.emit()
                with self.backend.lock:
                    for index in range(MAX_TERMINAL_RUNS):
                        other = dict(run, id=str(index), conversation="other")
                        self.backend._terminal.append(other, "unrelated")
                    remaining = MAX_TERMINAL_BYTES - len(previous.encode("utf-8"))
                    self.backend._terminal.append(run, previous, remaining=remaining)
                button.clicked.emit()
                dialog.refresh()
                self.assertEqual(actions, [])
                self.assertEqual(dialog.runs.currentIndex(), -1)
                self.assertTrue(dialog.limit_notice.isHidden())
                self.assertFalse(dialog.pause_display.isChecked())
                self.assertEqual(dialog.query.text(), "")
                self.assertEqual(dialog.output.toPlainText(), "")
                dialog.runs.setCurrentIndex(dialog.runs.findData(rid))
                self.assertEqual(dialog.output.toPlainText(), previous)
                self.assertTrue(dialog.limit_notice.isVisible())
                self.assertIn("Earlier output", dialog.limit_notice.text())
        dialog.show_activity.click()
        self.assertEqual(actions, [rid])

    def test_output_actions_expire_even_when_selection_or_status_returns(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        stopped = []
        opened = []
        dialog.stop_requested.connect(stopped.append)
        dialog.activity_requested.connect(opened.append)
        dialog.transcript_requested.connect(opened.append)
        dialog.open_output()
        app.processEvents()
        runs = [{"id": rid, "conversation": self.cid, "status": "running"} for rid in (first, second)]
        dialog.set_run_statuses(runs)
        for button in (dialog.stop_run, dialog.show_activity, dialog.show_transcript):
            button.pressed.emit()
            dialog.runs.setCurrentIndex(dialog.runs.findData(first))
            dialog.runs.setCurrentIndex(dialog.runs.findData(second))
            button.clicked.emit()
        self.assertEqual(stopped, [])
        self.assertEqual(opened, [])

        dialog.stop_run.pressed.emit()
        for status in ("approval", "running"):
            runs[1]["status"] = status
            dialog.set_run_statuses(runs)
        dialog.stop_run.clicked.emit()
        self.assertEqual(stopped, [])

        dialog.stop_run.pressed.emit()
        runs[0]["status"] = "question"
        dialog.set_run_statuses(runs)
        dialog.refresh()
        dialog.stop_run.clicked.emit()
        self.assertEqual(stopped, [second])
        dialog.show_activity.click()
        self.assertEqual(opened, [second])

    def test_output_actions_expire_when_a_worker_returns_to_the_same_status_between_polls(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        viewer = chat._command_output
        app.processEvents()
        viewer.pause_display.click()
        original = viewer.output.toPlainText()
        worker = dict(self.backend.selected_run(self.cid, rid), parent="lead", status="question", status_revision=1)
        viewer.set_run_statuses([worker])
        stopped = []
        opened = []
        viewer.stop_requested.connect(stopped.append)
        viewer.activity_requested.connect(opened.append)
        viewer.transcript_requested.connect(opened.append)
        with patch.object(self.backend, "matches_alert", return_value=False) as check:
            for button in (viewer.stop_run, viewer.show_activity, viewer.show_transcript):
                button.pressed.emit()
                worker["status_revision"] += 2
                viewer.set_run_statuses([worker])
                button.clicked.emit()
            self.assertEqual(stopped, [])
            self.assertEqual(opened, [])
            check.assert_not_called()
            viewer.show_activity.click()
            check.assert_called_once_with(self.cid, rid, worker["status_revision"])
        self.assertIs(chat._command_output, viewer)
        self.assertTrue(viewer.pause_display.isChecked())
        self.assertEqual(viewer.output.toPlainText(), original)

    def test_show_activity_rechecks_output_selection_and_opens_only_the_reviewed_run(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        self.backend.edit(self.cid, draft="Unsent")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(second)
        chat._run_transcript.command_output.click()
        app.processEvents()
        dialog = chat._command_output
        self.assertEqual(dialog.runs.currentData(), second)
        dialog.show_activity.pressed.emit()
        dialog.runs.setCurrentIndex(dialog.runs.findData(first))
        dialog.show_activity.clicked.emit()
        self.assertTrue(dialog.isVisible())
        dialog.pause_display.click()
        dialog.show_activity.click()
        self.assertIsNone(chat._command_output)
        self.assertIsNone(chat._run_transcript)
        self.assertTrue(chat.show_activity.isChecked())
        self.assertEqual(chat.run_panel.selected_run_id(), first)
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertNotIn("private output", chat.transcript.toPlainText())

        button = chat.run_panel.command_output
        self.assertTrue(button.isVisible())
        button.pressed.emit()
        self.assertTrue(chat.run_panel.select_run(second))
        button.clicked.emit()
        self.assertIsNone(chat._command_output)
        self.assertTrue(chat.run_panel.select_run(first))
        button.click()
        self.assertEqual(chat._command_output.runs.currentData(), first)
        chat._command_output.close()
        self.assertEqual(chat.composer.toPlainText(), "Unsent")

        chat.view_terminal.trigger()
        preview = chat._command_output
        self.assertEqual(preview.runs.currentData(), second)
        self.backend.clear_terminal_output(self.cid)
        preview.show_activity.click()
        self.assertTrue(preview.isVisible())
        self.assertFalse(preview.show_activity.isEnabled())
        self.assertEqual(chat.run_panel.selected_run_id(), first)
        chat.refresh()
        self.assertFalse(button.isVisible())

    def test_output_opens_selected_transcript_and_f6_returns_to_chat_without_host_request(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        self.backend.edit(self.cid, draft="Keep this draft")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(first)
        original = chat._run_transcript
        original.command_output.click()
        viewer = chat._command_output
        viewer.show_transcript.pressed.emit()
        viewer.runs.setCurrentIndex(viewer.runs.findData(second))
        viewer.runs.setCurrentIndex(viewer.runs.findData(first))
        viewer.show_transcript.clicked.emit()
        self.assertIs(chat._command_output, viewer)
        viewer.show_transcript.click()
        self.assertIsNone(chat._command_output)
        self.assertIs(chat._run_transcript, original)

        original.command_output.click()
        viewer = chat._command_output
        viewer.runs.setCurrentIndex(viewer.runs.findData(second))
        QTest.keyClick(viewer.show_transcript, Qt.Key.Key_Space)
        self.assertIsNone(chat._command_output)
        self.assertEqual(chat._run_transcript.run_id, second)
        self.assertNotIn("private output", chat._run_transcript.transcript.toPlainText())
        chat._run_transcript.command_output.click()
        viewer = chat._command_output
        viewer.query.setText("private")
        viewer.query.setFocus()
        app.processEvents()
        with patch("builtins.print") as output:
            QTest.keyClick(viewer.query, Qt.Key.Key_F6)
            output.assert_not_called()
        self.assertIsNone(chat._command_output)
        self.assertIsNone(chat._run_transcript)
        self.assertEqual(viewer.query.text(), "")
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

    def test_keyboard_round_trip_keeps_the_same_transcript_and_returns_to_chat(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        self.backend.edit(self.cid, draft="Unsent from chat")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(rid)
        original = chat._run_transcript
        app.processEvents()
        original.transcript.selectAll()
        selection = original.transcript.textCursor().selectedText()
        self.assertTrue(selection)
        original.command_output.click()
        viewer = chat._command_output
        viewer.show_transcript.setFocus()
        app.processEvents()
        self.assertTrue(viewer.show_transcript.hasFocus())
        with patch("ui_main.request_host_focus") as host:
            QTest.keyClick(viewer.show_transcript, Qt.Key.Key_Space)
            app.processEvents()
            self.assertIsNone(chat._command_output)
            self.assertIs(chat._run_transcript, original)
            self.assertEqual(original.transcript.textCursor().selectedText(), selection)
            self.assertTrue(original.transcript.hasFocus(), str(app.activeWindow()))
            QTest.keyClick(original.transcript, Qt.Key.Key_F6)
            app.processEvents()
            self.assertIsNone(chat._run_transcript)
            self.assertTrue(chat.isActiveWindow())
            self.assertEqual(chat.composer.toPlainText(), "Unsent from chat")
            host.assert_not_called()
            self.assertIsNotNone(app.focusWidget())
            QTest.keyClick(app.focusWidget(), Qt.Key.Key_F6)
            host.assert_called_once_with()

    def test_background_previews_do_not_reactivate_chat_or_transcript(self):
        try:
            from PySide6.QtWidgets import QApplication, QDialog
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(rid)
        transcript = chat._run_transcript
        transcript.command_output.click()
        viewer = chat._command_output
        other = QDialog()
        self.addCleanup(other.close)
        other.show()
        app.processEvents()
        self.assertIs(app.activeWindow(), other)
        with patch.object(transcript, "activateWindow") as focus_run, patch.object(chat, "activateWindow") as focus_chat:
            viewer.show_transcript.click()
            app.processEvents()
            self.assertIs(chat._run_transcript, transcript)
            transcript.back_to_chat.click()
            app.processEvents()
            self.assertIsNone(chat._run_transcript)
            focus_run.assert_not_called()
            focus_chat.assert_not_called()
        self.assertIs(app.activeWindow(), other)

    def test_captured_run_transcript_f6_returns_to_compact_chat(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        self.backend.edit(self.cid, draft="Unsent from chat")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.resize(500, 720)
        chat.show()
        app.processEvents()
        chat.show_threads.click()
        self.assertTrue(chat.sidebar.isVisible())
        for key in (Qt.Key.Key_Escape, Qt.Key.Key_F6):
            chat.view_terminal.trigger()
            chat._command_output.show_transcript.click()
            dialog = chat._run_transcript
            self.assertEqual(dialog.run_id, rid)
            dialog.command_output.setFocus()
            app.processEvents()
            with patch("ui_main.request_host_focus") as host:
                QTest.keyClick(dialog.command_output, key)
                app.processEvents()
                host.assert_not_called()
            self.assertIsNone(chat._run_transcript)
            self.assertIsNone(chat._command_output)
            self.assertEqual(chat.chat_scroll.isVisible(), key == Qt.Key.Key_F6)
            self.assertEqual(chat.sidebar.isVisible(), key == Qt.Key.Key_Escape)
            self.assertEqual(chat.composer.toPlainText(), "Unsent from chat")

    def test_output_f6_restores_compact_chat_while_escape_preserves_history(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        self.send()
        self.backend.edit(self.cid, draft="Keep this draft")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.resize(500, 720)
        chat.show()
        app.processEvents()
        chat.show_threads.click()
        self.assertTrue(chat.sidebar.isVisible())
        self.assertFalse(chat.chat_scroll.isVisible())

        for key in (Qt.Key.Key_Escape, Qt.Key.Key_F6):
            with self.subTest(key=key):
                self.assertTrue(chat.view_terminal.isVisible())
                chat.view_terminal.trigger()
                viewer = chat._command_output
                viewer.output.setFocus()
                app.processEvents()
                QTest.keyClick(viewer.output, key)
                app.processEvents()
                self.assertIsNone(chat._command_output)
                self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
                if key == Qt.Key.Key_F6:
                    self.assertTrue(chat.isActiveWindow())
                self.assertEqual(chat.chat_scroll.isVisible(), key == Qt.Key.Key_F6)
                self.assertEqual(chat.sidebar.isVisible(), key == Qt.Key.Key_Escape)

        chat.resize(1050, 720)
        app.processEvents()
        self.assertTrue(chat.sidebar.isVisible())
        chat.view_terminal.trigger()
        viewer = chat._command_output
        viewer.output.setFocus()
        app.processEvents()
        QTest.keyClick(viewer.output, Qt.Key.Key_F6)
        app.processEvents()
        self.assertIsNone(chat._command_output)
        self.assertTrue(chat.chat_scroll.isVisible())
        self.assertTrue(chat.sidebar.isVisible())
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

    def test_output_f6_closes_search_without_forwarding_or_answering_the_worker(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        rid = self.send()
        self.backend.edit(self.cid, draft="Only for the composer")
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "fixture", "inspect", parent=rid)
            self.backend.db.execute("UPDATE runs SET status='approval', approval_id='wait' WHERE id=?", (worker,))
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        for control in ("output", "query", "show_request"):
            with self.subTest(control=control):
                chat.view_terminal.trigger()
                viewer = chat._command_output
                viewer.query.setText("private")
                viewer.query.setFocus()
                app.processEvents()
                QTest.keyClick(viewer.query, Qt.Key.Key_Return)
                self.assertTrue(viewer.show_request.isVisible())
                self.assertTrue(viewer.pause_display.isChecked())
                self.assertEqual(viewer.output.textCursor().selectedText(), "private")
                self.assertEqual(viewer.runs.currentData(), rid)
                target = getattr(viewer, control)
                target.setFocus()
                app.processEvents()
                with patch.dict(os.environ, DOCKPIPE_SURFACE_LAUNCH_ID="test-chat"), patch("builtins.print") as output:
                    QTest.keyClick(target, Qt.Key.Key_F6)
                    output.assert_not_called()
                self.assertIsNone(chat._command_output)
                self.assertEqual(viewer.query.text(), "")
                self.assertEqual(viewer.output.toPlainText(), "")
                self.assertEqual(self.backend.run(worker)["approval_id"], "wait")
                self.assertEqual(chat.composer.toPlainText(), "Only for the composer")

    def test_activity_keeps_selected_output_across_host_shortcut_and_never_substitutes_evicted_run(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        self.send()
        self.backend.edit(self.cid, draft="Only for the composer")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        self.assertTrue(panel.select_run(first))
        panel.runs.setFocus()
        app.processEvents()
        with patch.dict(os.environ, DOCKPIPE_SURFACE_LAUNCH_ID="test-chat"), patch("builtins.print") as output:
            QTest.keyClick(panel.runs, Qt.Key.Key_F6)
            output.assert_called_once_with("::dockpipe-focus::test-chat", flush=True)
        chat.resize(500, 720)
        app.processEvents()
        self.assertEqual(panel.selected_run_id(), first)
        self.assertEqual(chat.composer.toPlainText(), "Only for the composer")
        self.assertTrue(panel.command_output.isVisible())
        QTest.keyClick(panel.command_output, Qt.Key.Key_Space)
        self.assertEqual(chat._command_output.runs.currentData(), first)
        chat._command_output.close()

        panel.command_output.pressed.emit()
        with self.backend.lock:
            run = self.backend.selected_run(self.cid, first)
            for index in range(MAX_TERMINAL_RUNS):
                self.backend._terminal.append(dict(run, id=f"later-{index}"), "Different worker")
        panel.command_output.clicked.emit()
        viewer = chat._command_output
        self.assertEqual(viewer.runs.currentIndex(), -1)
        self.assertEqual(viewer.output.toPlainText(), "")
        self.assertIn("no longer available", viewer.output.placeholderText())
        chat.refresh()
        self.assertFalse(panel.command_output.isVisible())

    def test_literal_output_search_distinguishes_spaces_and_uses_single_line_selection(self):
        try:
            from PySide6.QtGui import QKeySequence, QTextCursor
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        run = self.backend.selected_run(self.cid, self.send())
        with self.backend.lock:
            self.backend._terminal.append(run, "\n🌱 20\u00a0MiB\n20 MiB\n" + "x" * 513)
        dialog = TerminalDialog(None, self.backend, {"id": self.cid, "title": "Build output"}, {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        dialog.query.setText("20 MiB")
        dialog.next_match.click()
        self.assertEqual(dialog.find_status.text(), "1/1")
        self.assertEqual(dialog.output.textCursor().selectedText(), "20 MiB")

        find = QKeySequence(QKeySequence.StandardKey.Find)
        cursor = dialog.output.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.PreviousBlock)
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        dialog.output.setTextCursor(cursor)
        dialog.output.setFocus()
        QTest.keySequence(dialog.output, find)
        self.assertTrue(dialog.query.hasFocus())
        self.assertEqual(dialog.query.selectedText(), "🌱 20\u00a0MiB")
        dialog.next_match.click()
        self.assertEqual(dialog.find_status.text(), "Wrapped · 1/1")
        self.assertEqual(dialog.output.textCursor().selectedText(), "🌱 20\u00a0MiB")

        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
        self.assertEqual(cursor.selectedText(), "x" * 513)
        for select_all in (False, True):
            if select_all:
                cursor.select(QTextCursor.SelectionType.Document)
            dialog.output.setTextCursor(cursor)
            dialog.output.setFocus()
            QTest.keySequence(dialog.output, find)
            self.assertEqual(dialog.query.selectedText(), "🌱 20\u00a0MiB")

    def test_dense_output_search_keeps_counts_and_controls_inside_compact_preview(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        run = self.backend.selected_run(self.cid, self.send())
        with self.backend.lock:
            self.backend._terminal.append(run, "\n" + "🌱X\n" * 10000)
        dialog = TerminalDialog(None, self.backend, {"id": self.cid, "title": "Build output"}, {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        dialog.resize(420, 520)
        app.processEvents()
        dialog.query.setText("🌱X")
        dialog.previous_match.click()
        index = dialog._match_starts
        self.assertEqual(dialog.find_status.text(), "Wrapped · 10000/10000")
        self.assertEqual(dialog.output.textCursor().selectedText(), "🌱X")
        for width in (420, 900, 420):
            dialog.resize(width, 520)
            app.processEvents()
            self.assertEqual(dialog.width(), width)
            for control in (dialog.query, dialog.match_case, dialog.find_status, dialog.previous_match, dialog.next_match):
                self.assertTrue(control.isVisible())
                self.assertTrue(dialog.rect().contains(control.geometry()))
                self.assertGreaterEqual(control.width(), control.minimumSizeHint().width())
            if width == 420:
                self.assertLess(dialog.query.geometry().bottom(), dialog.find_status.y())
        dialog.next_match.click()
        self.assertIs(dialog._match_starts, index)
        self.assertEqual(dialog.find_status.text(), "Wrapped · 1/10000")
        dialog.close()
        self.assertIsNone(dialog._match_starts)

    def test_find_holds_the_run_wraps_and_drops_sensitive_searches(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtGui import QKeySequence
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        run = self.backend.selected_run(self.cid, first)
        with self.backend.lock:
            self.backend._terminal.append(run, "\n🌱 First [OK]\nSecond [ok]")
        self.backend.edit(self.cid, draft="Unsent")
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        app.processEvents()
        dialog = chat._command_output
        dialog.output.setFocus()
        QTest.keySequence(dialog.output, QKeySequence(QKeySequence.StandardKey.Find))
        self.assertTrue(dialog.query.hasFocus())
        QTest.keyClicks(dialog.query, "[ok]")
        QTest.keyClick(dialog.query, Qt.Key.Key_Return)
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.pause_display.isChecked())
        self.assertEqual(dialog.output.textCursor().selectedText(), "[OK]")
        self.assertEqual(dialog.find_status.text(), "1/2")
        dialog.next_match.click()
        self.assertEqual(dialog.output.textCursor().selectedText(), "[ok]")
        self.assertEqual(dialog.find_status.text(), "2/2")
        dialog.next_match.click()
        self.assertEqual(dialog.find_status.text(), "Wrapped · 1/2")
        self.assertEqual(dialog.output.textCursor().selectedText(), "[OK]")
        dialog.previous_match.click()
        self.assertEqual(dialog.output.textCursor().selectedText(), "[ok]")
        self.assertEqual(dialog.find_status.text(), "Wrapped · 2/2")
        dialog.output.setFocus()
        QTest.keyClick(dialog.output, Qt.Key.Key_F3)
        self.assertEqual(dialog.output.textCursor().selectedText(), "[OK]")
        self.assertTrue(dialog.output.hasFocus())
        dialog.query.setFocus()
        QTest.keyClick(dialog.query, Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(dialog.output.textCursor().selectedText(), "[ok]")
        self.assertTrue(dialog.query.hasFocus())
        with self.backend.lock:
            self.backend._terminal.append(run, "\nLater [ok]")
        dialog.match_case.click()
        self.assertEqual(dialog.find_status.text(), "")
        dialog.next_match.click()
        self.assertEqual(dialog.find_status.text(), "Wrapped · 1/1")
        self.assertEqual(dialog.output.textCursor().selectedText(), "[ok]")
        dialog.query.setText("Later")
        dialog.next_match.click()
        self.assertEqual(dialog.find_status.text(), "No match")
        self.assertFalse(dialog.output.textCursor().hasSelection())
        self.assertEqual(dialog.pending.text(), "New output")
        dialog.pause_display.click()
        self.assertTrue(dialog.output.toPlainText().endswith("Later [ok]"))
        self.assertFalse(dialog.match_case.isChecked())
        self.assertIsNone(dialog._match_starts)
        self.assertEqual(dialog.query.text(), "")
        self.assertEqual(dialog.find_status.text(), "")

        with self.backend.lock:
            self.backend._terminal.append(dict(run, id="other"), "Other run")
        dialog.refresh()
        QTest.keyClicks(dialog.query, "private")
        dialog.match_case.click()
        dialog.next_match.click()
        dialog.runs.setCurrentIndex(dialog.runs.findData("other"))
        self.assertFalse(dialog.match_case.isChecked())
        self.assertIsNone(dialog._match_starts)
        dialog.query.undo()
        self.assertEqual(dialog.query.text(), "")
        self.assertFalse(dialog.next_match.isEnabled())
        self.assertFalse(dialog.pause_display.isChecked())
        QTest.keyClick(dialog.query, Qt.Key.Key_F3)
        self.assertFalse(dialog.pause_display.isChecked())
        self.assertFalse(dialog.output.textCursor().hasSelection())
        dialog.query.setText("Other")
        self.backend.clear_terminal_output(self.cid)
        QTest.keyClick(dialog.query, Qt.Key.Key_F3)
        self.assertEqual(dialog.query.text(), "")
        self.assertFalse(dialog.query.isEnabled())
        self.assertEqual(dialog.output.toPlainText(), "")
        self.assertEqual(chat.composer.toPlainText(), "Unsent")

    def test_show_latest_tracks_unseen_output_only_for_the_selected_live_preview(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        run = self.backend.selected_run(self.cid, first)
        with self.backend.lock:
            self.backend._terminal.append(run, "\n" + "earlier line\n" * 100)
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        app.processEvents()
        dialog = chat._command_output
        dialog.resize(400, 620)
        app.processEvents()
        scroll = dialog.output.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        scroll.setValue(0)
        self.assertFalse(dialog.show_latest.isVisible())

        with self.backend.lock:
            self.backend._terminal.append(run, "new line\n")
        dialog.refresh()
        app.processEvents()
        self.assertEqual(scroll.value(), 0)
        self.assertTrue(dialog.show_latest.isVisible())
        self.assertTrue(dialog.rect().contains(dialog.show_latest.geometry()))
        self.assertGreaterEqual(dialog.show_latest.width(), dialog.show_latest.minimumSizeHint().width())
        scroll.setValue(scroll.maximum())
        self.assertFalse(dialog.show_latest.isVisible())

        scroll.setValue(0)
        with self.backend.lock:
            self.backend._terminal.append(run, "another line\n")
        dialog.refresh()
        self.assertTrue(dialog.show_latest.isVisible())
        dialog.show_latest.click()
        self.assertEqual(scroll.value(), scroll.maximum())
        with self.backend.lock:
            self.backend._terminal.append(run, "following\n")
        dialog.refresh()
        self.assertEqual(scroll.value(), scroll.maximum())
        self.assertFalse(dialog.show_latest.isVisible())

        dialog.output.selectAll()
        selection = dialog.output.textCursor().selectedText()
        with self.backend.lock:
            self.backend._terminal.append(run, "more text\n")
        dialog.refresh()
        self.assertEqual(dialog.output.textCursor().selectedText(), selection)
        self.assertTrue(dialog.show_latest.isVisible())
        dialog.pause_display.click()
        self.assertFalse(dialog.show_latest.isVisible())
        dialog.pause_display.click()
        self.assertFalse(dialog.output.textCursor().hasSelection())

        scroll.setValue(0)
        with self.backend.lock:
            self.backend._terminal.append(run, "latest\n")
            self.backend._terminal.append(dict(run, id="other"), "Other task")
        dialog.refresh()
        self.assertTrue(dialog.show_latest.isVisible())
        dialog.runs.setCurrentIndex(dialog.runs.findData("other"))
        self.assertFalse(dialog.show_latest.isVisible())
        self.assertEqual(dialog.output.toPlainText(), "Other task")

    def test_paused_preview_catches_up_and_never_hides_a_run_change_or_clear(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        first = self.send()
        run = self.backend.selected_run(self.cid, first)
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        app.processEvents()
        dialog = chat._command_output
        initial = dialog.output.toPlainText()
        self.assertIn("private output", initial)

        dialog.pause_display.click()
        with self.backend.lock:
            self.backend._terminal.append(run, "\n" + "later 🌱\n" * 80)
        dialog.refresh()
        self.assertEqual(dialog.output.toPlainText(), initial)
        self.assertEqual(dialog.pending.text(), "New output")
        self.assertEqual(dialog.pause_display.text(), "Resume display")

        dialog.pause_display.click()
        self.assertEqual(dialog.pending.text(), "")
        self.assertEqual(dialog.output.toPlainText(), self.backend.terminal_output(self.cid, first)[2])
        scroll = dialog.output.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        self.assertEqual(scroll.value(), scroll.maximum())

        dialog.pause_display.click()
        with self.backend.lock:
            self.backend._terminal.append(dict(run, id="other"), "Other run")
        dialog.refresh()
        self.assertTrue(dialog.pause_display.isChecked())
        self.assertEqual(dialog.pending.text(), "")
        dialog.runs.setCurrentIndex(dialog.runs.findData("other"))
        self.assertFalse(dialog.pause_display.isChecked())
        self.assertEqual(dialog.output.toPlainText(), "Other run")

        dialog.pause_display.click()
        dialog.clear_output.click()
        self.assertEqual(dialog.output.toPlainText(), "")
        self.assertFalse(dialog.pause_display.isChecked())
        self.assertFalse(dialog.pause_display.isEnabled())
        self.assertEqual(dialog.pending.text(), "")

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

        dialog.pause_display.click()
        with self.backend.lock:
            for index in range(MAX_TERMINAL_RUNS):
                self.backend._terminal.append(dict(run, id=f"replacement-{index}"), "Other output")
        dialog.refresh()
        dialog.refresh()
        self.assertEqual(dialog.runs.currentIndex(), -1)
        self.assertFalse(dialog.pause_display.isEnabled())
        self.assertFalse(dialog.pause_display.isChecked())
        self.assertEqual(dialog.output.toPlainText(), "")
        self.assertIn("no longer available", dialog.output.placeholderText())
        chat.refresh()
        self.assertFalse(transcript.command_output.isVisible())
        dialog.runs.setCurrentIndex(0)
        self.assertEqual(dialog.output.toPlainText(), "Other output")
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

        dialog.query.setText("Other")
        dialog.next_match.click()
        chat._open_thread(self.backend.create())
        self.assertIsNone(chat._command_output)
        self.assertEqual(dialog.query.text(), "")
        self.assertFalse(dialog.query.isEnabled())
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog.timer.isActive())
        transcript.command_output.click()
        self.assertIsNone(chat._command_output)
        previous = self.backend.terminal_output(self.cid)
        self.assertFalse(dialog.clear_output.isEnabled())
        self.assertEqual(dialog.output.toPlainText(), "")
        dialog.clear_output.clicked.emit()
        self.assertEqual(self.backend.terminal_output(self.cid), previous)

    def test_clear_one_output_binds_the_chat_selection_and_capture_identity(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        second = self.send()
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        original = self.backend.terminal_preview(self.cid, second)
        self.backend.clear_run_output(self.backend.create(), second, original[-1][second])
        self.assertEqual(self.backend.terminal_preview(self.cid, second), original)
        dialog.clear_run.pressed.emit()
        dialog.runs.setCurrentIndex(dialog.runs.findData(first))
        dialog.runs.setCurrentIndex(dialog.runs.findData(second))
        dialog.clear_run.clicked.emit()
        self.assertEqual(dialog.runs.count(), 2)
        dialog.clear_run.pressed.emit()
        with self.backend.lock:
            self.backend._terminal.discard({self.cid})
            self.backend._terminal.append(self.backend.run(second), original[2])
        dialog.clear_run.clicked.emit()
        self.assertEqual(dialog.runs.currentIndex(), -1)
        self.assertEqual(self.backend.terminal_output(self.cid)[1], second)
        dialog.runs.setCurrentIndex(0)
        dialog.clear_run.setFocus()
        QTest.keyClick(dialog.clear_run, Qt.Key.Key_Return)
        self.assertEqual(self.backend.terminal_output(self.cid)[1], second)
        QTest.keyClick(dialog.clear_run, Qt.Key.Key_Space)
        self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))

    def test_pending_worker_capture_can_be_cleared_before_first_output(self):
        other = self.backend.create()
        with self.backend.lock, self.backend.db:
            lead = self.backend.add_run(self.cid, "fixture", "lead")
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "task", request, lead, "worker")
            self.backend.turns[rid] = turn
            self.addCleanup(self.backend.turns.pop, rid)
            sibling, peer = self.backend._schedule(other, self.providers["fixture"], "other", request.copy())
            self.backend.turns[sibling] = peer
            self.addCleanup(self.backend.turns.pop, sibling)

        snapshot = self.backend.snapshot()
        self.assertTrue(all(chat.get("has_pending_capture") for chat in snapshot["conversations"]))
        self.assertFalse(any(run.get("has_command_output") for run in snapshot["runs"]))
        options, selected, text, notice, targets = self.backend.terminal_preview(self.cid, None)
        self.assertEqual((options, selected, text, notice, targets), ([], None, "", "", {rid: None}))
        self.assertTrue(self.backend.clear_terminal_output(self.cid, expected=targets))
        self.assertIs(self.backend.turns[rid], turn)
        self.backend._event(rid, {"type": "terminal", "text": "discarded"})
        self.backend._event(sibling, {"type": "terminal", "text": "preserved"})
        self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
        self.assertEqual(self.backend.terminal_output(other)[2], "preserved")
        self.assertFalse(any(chat.get("has_pending_capture") for chat in self.backend.snapshot()["conversations"]))

    def test_pending_clear_requires_another_click_if_output_arrives(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        with self.backend.lock, self.backend.db:
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", request)
            self.backend.turns[rid] = turn
            self.addCleanup(self.backend.turns.pop, rid)
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()
        self.assertTrue(dialog.pending_capture.isVisible())
        self.assertTrue(dialog.clear_output.isEnabled())
        self.assertFalse(dialog.clear_run.isEnabled())
        dialog.clear_output.pressed.emit()
        self.backend._event(rid, {"type": "terminal", "text": "first"})
        dialog.clear_output.clicked.emit()
        self.assertEqual(dialog.output.toPlainText(), "first")
        self.assertFalse(dialog.pending_capture.isVisible())
        self.assertTrue(dialog.clear_notice.isVisible())
        dialog.clear_output.click()
        self.assertFalse(dialog.clear_output.isEnabled())
        self.assertIn(rid, self.backend.turns)

    def test_clear_all_preserves_a_new_capture_waiting_for_its_first_chunk(self):
        self.send()
        targets = self.backend.terminal_preview(self.cid, None)[-1]
        with self.backend.lock, self.backend.db:
            request = {"read_only": True, "terminal_output": True}
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", request)
            self.backend.turns[rid] = turn
            try:
                self.assertFalse(self.backend.clear_terminal_output(self.cid, expected=targets))
                self.backend._event(rid, {"type": "terminal", "text": "first"})
                self.assertEqual(self.backend.terminal_output(self.cid, rid)[2], "first")
                self.assertEqual(len(self.backend.terminal_output(self.cid)[0]), 2)
            finally:
                self.backend.turns.pop(rid)

    def test_clear_all_requires_the_same_captures_on_release(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        first = self.send()
        run = self.backend.run(first)
        dialog = TerminalDialog(None, self.backend, self.backend.conversation(self.cid), {})
        self.addCleanup(dialog.close)
        dialog.open_output()
        app.processEvents()

        dialog.clear_output.pressed.emit()
        second = self.send()
        dialog.refresh()
        dialog.clear_output.clicked.emit()
        self.assertEqual(dialog.runs.count(), 2)
        self.assertEqual(self.backend.terminal_output(self.cid, second)[1], second)
        self.assertTrue(dialog.clear_notice.isVisible())

        # An unselected preview can expire and return under the same run ID.
        dialog.clear_output.pressed.emit()
        with self.backend.lock:
            del self.backend._terminal.runs[second]
            self.backend._terminal.append(self.backend.run(second), "replacement")
        dialog.clear_output.clicked.emit()
        self.assertEqual(self.backend.terminal_output(self.cid, second)[2], "replacement")

        # More output and a different sort order do not change the targets.
        dialog.clear_output.pressed.emit()
        with self.backend.lock:
            self.backend._terminal.append(run, "more")
        dialog.refresh()
        dialog.clear_output.clicked.emit()
        self.assertFalse(dialog.clear_notice.isVisible())
        self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))

    def test_clear_output_requires_an_explicit_action_in_the_open_viewer(self):
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtTest import QTest
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        run = self.send()
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.view_terminal.trigger()
        app.processEvents()
        dialog = chat._command_output
        dialog.clear_output.setFocus()
        app.processEvents()
        QTest.keyClick(dialog.clear_output, Qt.Key.Key_Return)
        self.assertEqual(self.backend.terminal_output(self.cid)[1], run)
        self.assertTrue(dialog.isVisible())
        QTest.keyClick(dialog.clear_output, Qt.Key.Key_Space)
        self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
        self.assertEqual(dialog.output.toPlainText(), "")
        self.assertFalse(dialog.clear_output.isEnabled())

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

    def test_bridge_truncation_notice_stays_whole_at_utf8_boundary(self):
        run = {"id": "command", "conversation": "cid", "provider": "codex", "parent": ""}
        for unused in range(4):
            for final_chunk in ("", "done 🌱"):
                with self.subTest(unused=unused, final_chunk=final_chunk):
                    cache = TerminalOutput()
                    prefix = "x" * (MAX_TERMINAL_BYTES - unused - len(final_chunk.encode()))
                    cache.append(run, prefix)
                    # The bridge stops before a four-byte character that cannot fit.
                    remaining = cache.append(run, final_chunk + TRUNCATED)
                    self.assertEqual(remaining, 0)
                    self.assertTrue(cache.runs["command"].truncated)
                    cache.append(run, "discarded")
                    self.assertEqual(cache.read("cid", None)[2], prefix + final_chunk + TRUNCATED)

    def test_literal_truncation_notice_within_budget_does_not_end_capture(self):
        cache = TerminalOutput()
        run = {"id": "command", "conversation": "cid", "provider": "fixture", "parent": ""}
        cache.append(run, "example" + TRUNCATED)
        cache.append(run, "more")
        self.assertFalse(cache.runs["command"].truncated)
        self.assertEqual(cache.read("cid", None)[2], "example" + TRUNCATED + "more")

    def test_discarded_output_cannot_displace_a_more_recent_preview(self):
        cache = TerminalOutput()
        run = {"id": "full", "conversation": "cid", "provider": "fixture", "parent": ""}
        cache.append(run, "x" * MAX_TERMINAL_BYTES)
        self.assertFalse(cache.runs["full"].truncated)
        cache.append(run, "overflow")
        for index in range(MAX_TERMINAL_RUNS - 1):
            cache.append(dict(run, id=str(index)), "result")
        cache.append(run, "discarded")
        self.assertEqual(cache.read("cid", None)[1], str(MAX_TERMINAL_RUNS - 2))
        cache.append(dict(run, id="latest"), "result")
        self.assertNotIn("full", cache.runs)

    def test_terminal_line_endings_are_independent_of_chunk_boundaries(self):
        run = {"id": "worker", "conversation": "cid", "provider": "fixture", "parent": "lead"}
        raw = "🌱\r\n10%\r20%\r\r\nFinished\n\x1b\u202e\r"
        expected = "🌱\n10%\n20%\n\nFinished\n��\n"
        for split in range(1, len(raw)):
            with self.subTest(split=split):
                cache = TerminalOutput()
                cache.append(run, raw[:split])
                first = cache.read("cid", None)[2]
                remaining = cache.append(run, raw[split:])
                self.assertTrue(expected.startswith(first))
                self.assertEqual(cache.read("cid", None)[2], expected)
                self.assertEqual(remaining, MAX_TERMINAL_BYTES - len(expected.encode()))

    def test_split_line_ending_cannot_reorder_workers_or_exceed_limit(self):
        cache = TerminalOutput()
        worker = {"id": "worker", "conversation": "cid", "provider": "fixture", "parent": "lead"}
        lead = dict(worker, id="lead", parent="")
        self.assertEqual(cache.append(worker, "ok\r", remaining=3), 0)
        cache.append(lead, "\nlead")
        self.assertEqual(cache.append(worker, "\n"), 0)
        self.assertEqual(cache.read("cid", None)[1:], ("lead", "\nlead"))
        self.assertEqual(cache.read("cid", "worker")[2], "ok\n")
        cache.append(worker, "\n")
        self.assertEqual(cache.read("cid", "worker")[2], "ok\n" + TRUNCATED)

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
