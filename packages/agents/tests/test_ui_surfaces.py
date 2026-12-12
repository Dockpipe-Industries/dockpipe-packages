"""Offscreen checks for the desktop controls and dashboard links."""

import copy
import os
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest
from pathlib import Path
from textwrap import dedent

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QPlainTextEdit, QPushButton
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("PySide6 is required for Qt surface tests.") from error

from backend import Backend
from providers import Provider
from ui_main import create_window


class FakeBackend:
    def __init__(self):
        self.focused = None
        self.calls = []
        self.state = {
            "workspace": "/workspaces/sample",
            "providers": [
                {"id": "fake", "name": "Fake provider", "capabilities": ["cancel", "model", "steer"]},
                {"id": "peer", "name": "Peer provider", "capabilities": ["cancel", "read_only"]},
            ],
            "conversations": [],
            "default_lead": "fake",
            "runs": [],
        }
        self.history = {}

    def snapshot(self):
        return copy.deepcopy(self.state)

    def take_focus(self):
        focused = self.focused
        self.focused = None
        return focused

    def focus(self, conversation_id, run_id=""):
        self.focused = (conversation_id, run_id)

    def messages(self, conversation_id):
        return copy.deepcopy(self.history.get(conversation_id, []))

    def create(self):
        conversation_id = "chat-" + str(len(self.state["conversations"]) + 1)
        self.state["conversations"].append({
            "id": conversation_id,
            "title": "New conversation",
            "lead": self.state["default_lead"],
            "models": {},
            "reasoning": {},
            "archived": False,
            "both": False,
            "draft": "",
            "updated": 0,
        })
        return conversation_id

    def edit(self, conversation_id, **kwargs):
        conversation = next(item for item in self.state["conversations"] if item["id"] == conversation_id)
        conversation.update(kwargs)

    def send(self, conversation_id, prompt, model="", broadcast=False):
        self.calls.append((conversation_id, prompt, model, broadcast))
        self.history.setdefault(conversation_id, []).append({"role": "user", "text": prompt})
        self.edit(conversation_id, draft="")

    def delete(self, conversation_id):
        self.state["conversations"] = [
            item for item in self.state["conversations"] if item["id"] != conversation_id
        ]

    def preview_retention(self, days):
        return [
            {"id": chat["id"], "title": chat["title"]}
            for chat in self.state["conversations"] if chat["archived"]
        ]

    def purge_archived(self, days, expected):
        if self.preview_retention(days) != expected:
            raise ValueError("The archived chats changed. Review them again.")

        self.calls.append(("purge", days, expected))
        for chat in expected:
            self.delete(chat["id"])

    def set_default_lead(self, provider):
        self.state["default_lead"] = provider

    def cancel(self, run_id):
        self.calls.append(("cancel", run_id))

    def decide(self, run_id, approval_id, allow):
        self.calls.append(("decide", run_id, approval_id, allow))

    def steer(self, run_id, text):
        self.calls.append(("steer", run_id, text))

    def add_run(self, conversation_id, **overrides):
        run = {
            "id": f"run-{len(self.state['runs'])}",
            "conversation": conversation_id,
            "provider": "fake",
            "status": "running",
            "parent": "",
            "input": None,
            "output": 0,
        }
        run.update(overrides)
        self.state["runs"].append(run)
        return run


class AgentsSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.widgets = []

    def tearDown(self):
        for widget in self.widgets:
            widget.close()
            widget.deleteLater()
        self.app.processEvents()

    def show_view(self, view, conversation_id=None):
        widget = create_window(self.backend, view, conversation_id)
        self.widgets.append(widget)
        widget.show()
        self.app.processEvents()
        return widget

    def test_keyboard_send_and_scoped_draft_restore(self):
        chat = self.show_view("chat")
        QTest.keyClick(chat, Qt.Key.Key_N, Qt.KeyboardModifier.ControlModifier)
        conversation_id = chat.conversation_id
        self.assertEqual(conversation_id, "chat-1")
        chat.composer.setPlainText("First message")
        chat.model.setText("example-model")
        QTest.keyClick(chat.composer, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.backend.calls, [(conversation_id, "First message", "example-model", False)])
        self.assertIn("First message", chat.transcript.toPlainText())

        chat.composer.setPlainText("Save my next draft")
        chat.close()
        reopened = self.show_view("chat", conversation_id)
        self.assertEqual(reopened.composer.toPlainText(), "Save my next draft")

    def test_stream_updates_preserve_scrolled_position(self):
        conversation_id = self.backend.create()
        history = self.backend.history.setdefault(conversation_id, [])
        for number in range(250):
            history.append({"role": "user", "text": f"Message {number}"})
        history.append({"role": "assistant", "provider": "fake", "text": "Streaming"})
        chat = self.show_view("chat", conversation_id)
        chat.resize(640, 440)
        self.app.processEvents()
        scroll = chat.transcript.verticalScrollBar()
        scroll.setValue(15)
        history[-1]["text"] += " incremental reply"
        chat.refresh()
        self.assertEqual(scroll.value(), 15)
        self.assertTrue(chat.transcript.toPlainText().endswith("Streaming incremental reply"))

    def test_transcript_keyboard_search_navigates_and_wraps(self):
        conversation_id = self.backend.create()
        self.backend.history[conversation_id] = [
            {"role": "user", "text": "Check first"},
            {"role": "assistant", "text": "Checked"},
        ]
        chat = self.show_view("chat", conversation_id)

        QTest.keyClick(chat, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        search = chat.transcript_search
        self.assertTrue(search.isVisible())
        self.assertTrue(search.query.hasFocus())
        QTest.keyClicks(search.query, "check")

        cursor = chat.transcript.textCursor()
        self.assertEqual(cursor.selectedText(), "Check")
        first = cursor.selectionStart()
        QTest.keyClick(search.query, Qt.Key.Key_Return)
        second = chat.transcript.textCursor().selectionStart()
        self.assertGreater(second, first)
        QTest.mouseClick(search.next, Qt.MouseButton.LeftButton)
        self.assertEqual(chat.transcript.textCursor().selectionStart(), first)
        QTest.mouseClick(search.previous, Qt.MouseButton.LeftButton)
        self.assertEqual(chat.transcript.textCursor().selectionStart(), second)

        search.query.setText("absent")
        self.assertEqual(search.status.text(), "No matches")
        self.assertFalse(chat.transcript.textCursor().hasSelection())
        QTest.keyClick(search.query, Qt.Key.Key_Escape)
        self.assertFalse(search.isVisible())

    def test_fork_copies_only_reviewed_selection_to_unsent_draft(self):
        source = self.backend.create()
        self.backend.edit(source, draft="Original draft")
        self.backend.history[source] = [
            {"role": "user", "text": "Unselected private text"},
            {"role": "assistant", "text": "Share this excerpt only."},
        ]
        chat = self.show_view("chat", source)
        self.assertFalse(chat.fork.isEnabled())
        selected = chat.transcript.document().find("this excerpt")
        self.assertNotEqual(selected.position(), -1)
        chat.transcript.setTextCursor(selected)
        self.assertTrue(chat.fork.isEnabled())

        with patch("ui_main.confirm_text", return_value=False):
            chat.fork.trigger()
        self.assertEqual(len(self.backend.state["conversations"]), 1)

        with patch("ui_main.confirm_text", return_value=True) as reviewed:
            chat.fork.trigger()
        self.assertEqual(reviewed.call_args.args[3], "this excerpt")
        self.assertNotEqual(chat.conversation_id, source)
        self.assertEqual(chat.composer.toPlainText(), "this excerpt")
        self.assertEqual(self.backend.messages(chat.conversation_id), [])
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Original draft")
        self.assertEqual(self.backend.calls, [])

    def test_retention_requires_confirmation_and_exact_preview(self):
        self.backend.create()
        archived = self.backend.create()
        self.backend.edit(archived, archived=True, title="Archived chat")
        chat = self.show_view("chat")

        with patch("ui_main.QInputDialog.getInt", return_value=(21, True)):
            with patch("ui_main.confirm_text", return_value=False) as reviewed:
                chat._review_retention()
                self.assertIn("Archived chat", reviewed.call_args.args[3])
                self.assertEqual(self.backend.calls, [])

            with patch("ui_main.confirm_text", return_value=True):
                chat._review_retention()
        expected = [{"id": archived, "title": "Archived chat"}]
        self.assertEqual(self.backend.calls, [("purge", 21, expected)])
        self.assertEqual(len(self.backend.state["conversations"]), 1)

    def test_reasoning_is_capability_gated_and_scoped_to_provider(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        self.assertFalse(chat.reasoning_menu.menuAction().isVisible())

        self.backend.state["providers"][0]["capabilities"].append("reasoning")
        self.backend.edit(conversation_id, reasoning={"peer": "low"})
        chat.refresh()
        self.assertTrue(chat.reasoning_menu.menuAction().isVisible())
        self.assertTrue(chat.reasoning_actions[""].isChecked())

        chat.reasoning_actions["high"].trigger()
        saved = self.backend.state["conversations"][0]["reasoning"]
        self.assertEqual(saved, {"fake": "high", "peer": "low"})
        self.assertTrue(chat.reasoning_actions["high"].isChecked())

        chat.reasoning_actions[""].trigger()
        self.assertEqual(self.backend.state["conversations"][0]["reasoning"], {"peer": "low"})

    def test_widgets_open_exact_worker_and_preserve_usage_states(self):
        conversation_id = self.backend.create()
        parent = self.backend.add_run(conversation_id)
        worker = self.backend.add_run(
            conversation_id,
            parent=parent["id"],
            status="approval",
            approval_id="request-1",
            approval_text="Review this request",
        )
        active = self.show_view("active")
        attention = self.show_view("attention")
        recent = self.show_view("recent")
        chat = self.show_view("chat", conversation_id)

        self.assertEqual(active.activity.topLevelItemCount(), 2)
        self.assertEqual(active.activity.topLevelItem(0).text(3), "— in · 0 out")
        self.assertEqual(attention.activity.topLevelItemCount(), 1)
        self.assertEqual(recent.activity.topLevelItemCount(), 1)
        self.assertNotIn("New conversation", recent.activity.topLevelItem(0).text(0))
        recent.show_titles.setChecked(True)
        self.assertEqual(recent.activity.topLevelItem(0).text(0), "New conversation")
        QTest.mouseClick(attention.open_button, Qt.MouseButton.LeftButton)
        self.assertEqual(self.backend.focused, (conversation_id, worker["id"]))
        chat.refresh()
        self.assertTrue(chat.show_activity.isChecked())
        self.assertTrue(chat.run_panel.review.isVisible())
        self.assertEqual(self.backend.calls, [])

        worker["status"] = "success"
        chat.refresh()
        attention.refresh()
        self.assertFalse(chat.run_panel.review.isVisible())
        self.assertEqual(attention.activity.topLevelItemCount(), 0)

    def test_provider_removal_keeps_lead_and_draft(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Keep this draft")
        self.backend.state["providers"] = self.backend.state["providers"][1:]
        chat.refresh()
        self.assertIn("saved lead is unavailable", chat.setup.text())
        self.assertEqual(chat.lead.currentData(), "fake")
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(chat.send.isEnabled())
        self.assertEqual(self.backend.calls, [])


    def test_broadcast_uses_reviewed_prompt_and_aborts_if_it_changes(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("  Review this exact context.  ")

        def change_draft(*_):
            chat.composer.setPlainText("Something else")
            return True

        with patch("ui_main.confirm_text", side_effect=change_draft):
            chat._broadcast()
        self.assertEqual(self.backend.calls, [])
        self.assertIn("changed", chat.flash.text())

        with patch("ui_main.confirm_text", return_value=True) as review:
            chat._broadcast()
        self.assertEqual(review.call_args.args[3], "Something else")
        self.assertEqual(self.backend.calls, [(conversation_id, "Something else", "", True)])

    def test_real_backend_stream_and_dashboard_approval(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "workspace"
        workspace.mkdir()
        adapter = root / "fake-provider.py"
        adapter.write_text(dedent("""
            import json
            import sys

            def emit(**event):
                print(json.dumps(event), flush=True)

            start = json.loads(sys.stdin.readline())
            emit(type="thread", thread="fake-thread")
            emit(type="delta", text="Received: " + start["prompt"])
            emit(type="approval", id="decision-one", text="Inspect the selected text file.")
            decision = json.loads(sys.stdin.readline())
            emit(type="delta", text=" Approved." if decision["allow"] else " Denied.")
            emit(type="usage", input=0, output=24)
            emit(type="done", status="success")
        """), encoding="utf-8")
        provider = Provider("fake", "Fake provider", ("approval", "cancel", "resume"), adapter)
        self.backend = Backend(workspace, root / "state", {"fake": provider})
        self.addCleanup(self.backend.close)
        observer = Backend(workspace, root / "state", {"fake": provider}, owner=False)
        self.addCleanup(observer.close)
        conversation_id = self.backend.create()

        chat = self.show_view("chat", conversation_id)
        attention = create_window(observer, "attention")
        self.widgets.append(attention)
        attention.show()
        chat.composer.setPlainText("Test through the real backend")
        QTest.mouseClick(chat.send, Qt.MouseButton.LeftButton)

        run = self._wait_for_status("approval")
        attention.refresh()
        self.assertEqual(attention.activity.topLevelItemCount(), 1)
        QTest.mouseClick(attention.open_button, Qt.MouseButton.LeftButton)
        chat.refresh()
        self.assertTrue(chat.run_panel.review.isVisible())
        self.assertIn("Received: Test through the real backend", chat.transcript.toPlainText())

        reviewed = []

        def deny_from_dialog():
            dialog = QApplication.activeModalWidget()
            editor = dialog.findChild(QPlainTextEdit)
            if editor:
                reviewed.append(editor.toPlainText())
            for button in dialog.findChildren(QPushButton):
                if button.text() == "Deny":
                    button.click()
                    return
            dialog.reject()

        QTimer.singleShot(0, deny_from_dialog)
        QTest.mouseClick(chat.run_panel.review, Qt.MouseButton.LeftButton)
        self.assertEqual(reviewed, ["Inspect the selected text file."])
        result = self._wait_for_status("success")
        self.assertEqual(result["input"], 0)
        self.assertEqual(result["output"], 24)
        chat.refresh()
        self.assertFalse(chat.run_panel.review.isVisible())
        self.assertIn("Denied.", chat.transcript.toPlainText())
        chat.run_panel.execute.emit("decide", (run["id"], run["approval_id"], True))
        self.assertIn("expired", chat.flash.text())

    def _wait_for_status(self, status):
        for _ in range(200):
            runs = self.backend.snapshot()["runs"]
            if runs and runs[0]["status"] == status:
                return runs[0]
            QTest.qWait(10)
        self.fail(f"No run reached {status}: {runs}")


if __name__ == "__main__":
    unittest.main()
