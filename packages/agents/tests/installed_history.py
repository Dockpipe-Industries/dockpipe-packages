"""Run one package lifecycle phase in a fresh interpreter using only extracted assets."""

import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

ASSETS = Path(sys.argv.pop(1)).resolve(strict=True)
sys.path.insert(0, str(ASSETS))

from backend import Backend, LocalThreadLink
from providers import discover, package_state


class InstalledHistory(unittest.TestCase):
    local_prompt = "Keep this local until I send it."
    saved_filters = {
        "active": ("claude", "approval"),
        "attention": (None, "question"),
        "recent": ("claude", "waiting"),
    }

    def setUp(self):
        workspace = Path(os.environ["DOCKPIPE_WORKDIR"])
        root = workspace.parent.resolve()
        self.assertTrue(ASSETS.is_relative_to(root))
        state = package_state().resolve()
        self.assertTrue(state.is_relative_to(root))
        self.providers = discover()
        for provider in self.providers.values():
            self.assertTrue(provider.adapter.resolve().is_relative_to(root))
        self.backend = Backend(workspace, state, self.providers)
        self.addCleanup(self.backend.wait_closed)
        self.addCleanup(self.backend.close)
        self.capture = Path(os.environ["FAKE_CLAUDE_CAPTURE"])
        self.assertFalse(self.capture.exists())

    def send(self, cid, prompt):
        self.backend.send(cid, prompt, read_only=True)
        deadline = time.monotonic() + 15
        while self.backend.live(cid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertFalse(self.backend.live(cid))
        history = self.backend.review_history(cid, "claude")
        self.assertEqual(self.backend.run(history.latest_run)["status"], "success")
        self.assertEqual(history.thread, "native-session-123")
        request = json.loads(self.capture.read_text(encoding="utf-8"))
        self.assertEqual(request["prompt"], prompt)
        return request["arguments"]

    def saved_chat(self, draft):
        snapshot = self.backend.snapshot()
        self.assertEqual(snapshot["default_lead"], "claude")
        chat, = snapshot["conversations"]
        self.assertEqual(chat["lead"], "claude")
        self.assertEqual(chat["title"], "Retained conversation")
        self.assertEqual(chat["draft"], draft)
        self.assertEqual(chat["models"], {"claude": "sonnet"})
        self.assertEqual(chat["reasoning"], {"claude": "medium"})
        cid = chat["id"]
        self.assertEqual(self.backend.review_history(cid, "claude").thread, "native-session-123")
        self.assertFalse(self.backend.review_history(cid, "claude", read_only=False).thread)
        for view, choice in self.saved_filters.items():
            self.assertEqual(self.backend.dashboard_filters(view), choice)
        if "claude" in self.providers:
            links = self.backend.local_thread_links("claude", ["native-session-123", "unlinked"])
            self.assertEqual(links, {"native-session-123": LocalThreadLink(cid, True)})
        replies = [row["text"] for row in self.backend.messages(cid) if row["role"] == "assistant"]
        self.assertEqual(replies, ["Hello"])
        for scope in (None, cid):
            reply, = self.backend.search_messages("Hello", conversation=scope).hits
            self.assertEqual(reply.provider, "claude")
            self.assertEqual(reply.role, "assistant")
            self.assertTrue(reply.read_only)
            self.assertIsNone(reply.worker_number)
        self.assertFalse(self.capture.exists())
        return cid

    def open_chat(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PySide6.QtWidgets import QApplication
        from ui_main import create_window

        self.app = QApplication.instance() or QApplication([])
        chat = create_window(self.backend, "chat")
        self.addCleanup(chat.close)
        chat.show()
        self.app.processEvents()
        return chat

    def start_local_draft(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        self.assertFalse(self.providers)
        chat = self.open_chat()
        self.assertTrue(chat.setup_button.isVisible())
        self.assertIn("draft", chat.welcome_title.text())
        self.assertFalse(chat.lead.isVisible())
        QTest.keyClicks(chat.composer, self.local_prompt)
        self.assertEqual(chat.composer.toPlainText(), self.local_prompt)
        self.assertFalse(chat.send.isEnabled())
        QTest.keyClick(chat.composer, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        chat.close()
        saved, = self.backend.snapshot()["conversations"]
        self.assertEqual(saved["draft"], self.local_prompt)
        self.assertFalse(saved["lead"])
        self.assertFalse(self.backend.snapshot()["runs"])

    def choose_first_lead(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        self.assertEqual(set(self.providers), {"claude"})
        chat = self.open_chat()
        self.assertEqual(chat.composer.toPlainText(), self.local_prompt)
        self.assertTrue(chat.setup.isVisible())
        self.assertIn("Choose a lead", chat.setup.text())
        self.assertFalse(chat.lead.currentData())
        self.assertFalse(chat.send.isEnabled())
        self.assertTrue(chat.lead.isEnabled())
        chat.lead.setFocus()
        QTest.keyClick(chat.lead, Qt.Key.Key_Down)
        self.app.processEvents()
        self.assertEqual(chat.lead.currentData(), "claude")
        self.assertFalse(chat.setup.isVisible())
        self.assertTrue(chat.send.isEnabled())
        self.assertEqual(chat.composer.toPlainText(), self.local_prompt)
        chat.close()
        self.assertFalse(self.backend.snapshot()["runs"])

    def send_local_draft(self):
        chat = self.open_chat()
        self.assertEqual(chat.lead.currentData(), "claude")
        self.assertEqual(chat.composer.toPlainText(), self.local_prompt)
        self.assertFalse(self.capture.exists())
        self.assertFalse(self.backend.snapshot()["runs"])
        chat.send.click()
        deadline = time.monotonic() + 15
        while self.backend.live(chat.conversation_id) and time.monotonic() < deadline:
            time.sleep(0.02)
        run, = self.backend.snapshot()["runs"]
        self.assertEqual((run["provider"], run["status"]), ("claude", "success"))
        request = json.loads(self.capture.read_text(encoding="utf-8"))
        self.assertEqual(request["prompt"].splitlines()[0], self.local_prompt)
        self.assertNotIn("--resume", request["arguments"])
        self.assertEqual(self.backend.conversation(chat.conversation_id)["draft"], "")

    def concurrent_settings(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        cid = self.backend.create(draft="Only with reviewed settings")
        chat = self.open_chat()
        self.addCleanup(setattr, chat, "_model_dirty", False)
        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)

        chat.model.setFocus()
        QTest.keyClicks(chat.model, "haiku")
        observer.edit(cid, models={"claude": "sonnet", "codex": "peer-choice"})
        chat.refresh()
        self.assertFalse(chat._save_model())
        self.assertEqual(chat.model.text(), "haiku")
        self.assertEqual(json.loads(observer.conversation(cid)["models"])["claude"], "sonnet")
        chat.send.click()
        self.assertFalse(self.backend.snapshot()["runs"])
        chat.model.setFocus()
        QTest.keyClick(chat.model, Qt.Key.Key_Escape)
        self.assertEqual(chat.model.text(), "sonnet")
        self.assertFalse(chat._model_dirty)

        observer.edit(cid, reasoning={"claude": "medium", "codex": "high"})
        chat.reasoning_actions["low"].trigger()
        self.assertEqual(json.loads(observer.conversation(cid)["reasoning"]), {"claude": "medium", "codex": "high"})
        chat.refresh()
        self.assertTrue(chat.reasoning_actions["medium"].isChecked())
        chat.reasoning_actions["low"].trigger()
        self.assertEqual(json.loads(observer.conversation(cid)["reasoning"]), {"claude": "low", "codex": "high"})

        for change in ({"reasoning": {"claude": "high"}}, {"models": {"claude": "haiku"}}):
            observer.edit(cid, **change)
            self.assertTrue(chat.send.isEnabled())
            chat.send.click()
            self.assertFalse(self.backend.snapshot()["runs"])
            self.assertIn("model or reasoning", chat.flash.text())
            self.assertEqual(observer.conversation(cid)["draft"], "Only with reviewed settings")
            chat.refresh()

    def send_saved_settings(self):
        chat = self.open_chat()
        self.assertEqual(chat.composer.draft_text(), "Only with reviewed settings")
        self.assertEqual(chat.model.text(), "haiku")
        self.assertTrue(chat.reasoning_actions["high"].isChecked())
        self.assertFalse(self.backend.snapshot()["runs"])
        chat.send.click()
        deadline = time.monotonic() + 15
        while self.backend.live(chat.conversation_id) and time.monotonic() < deadline:
            time.sleep(0.02)
        run, = self.backend.snapshot()["runs"]
        self.assertEqual((run["provider"], run["status"]), ("claude", "success"))
        request = json.loads(self.capture.read_text(encoding="utf-8"))
        self.assertEqual(request["prompt"].splitlines()[0], "Only with reviewed settings")
        arguments = request["arguments"]
        for flag, expected in (("--model", "haiku"), ("--effort", "high")):
            self.assertEqual(arguments.count(flag), 1)
            self.assertEqual(arguments[arguments.index(flag) + 1], expected)
        self.assertEqual(self.backend.conversation(chat.conversation_id)["draft"], "")

    def choose_retention(self):
        from PySide6.QtCore import QTimer

        chat = self.open_chat()
        self.assertEqual(self.backend.retention_days(), 30)

        def choose_age():
            dialog = self.app.activeModalWidget()
            dialog.setIntValue(47)
            dialog.accept()

        with patch("ui_main.QMessageBox.information") as notice:
            QTimer.singleShot(0, choose_age)
            chat._review_retention()
            notice.assert_called_once()
        self.assertEqual(self.backend.retention_days(), 47)

    def reopen_retention(self):
        chat = self.open_chat()
        with patch("ui_main.QInputDialog.getInt", return_value=(12, False)) as age:
            chat._review_retention()
        self.assertEqual(age.call_args.kwargs["value"], 47)
        self.assertEqual(self.backend.retention_days(), 47)

    def concurrent_drafts(self):
        from PySide6.QtTest import QTest

        self.assertEqual(self.backend.retention_days(), 30)
        cid = self.backend.create(draft="Starting note")
        chat = self.open_chat()
        self.addCleanup(setattr, chat, "_draft_pending", False)
        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)
        chat.composer.setPlainText("My unsaved text")
        observer.edit(cid, draft="A different saved note")
        chat.refresh()
        QTest.qWait(chat._draft_timer.interval() + 150)
        self.assertTrue(chat.keep_draft.isVisible())
        self.assertEqual(observer.conversation(cid)["draft"], "A different saved note")
        self.assertTrue(chat.send.isEnabled())
        chat.send.click()
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(chat.composer.draft_text(), "My unsaved text")
        self.assertTrue(chat.keep_draft.isVisible())
        with patch.object(self.backend, "create", side_effect=ValueError("Unavailable")):
            chat.keep_draft.click()
        self.assertEqual(chat.conversation_id, cid)
        self.assertEqual(chat.composer.draft_text(), "My unsaved text")
        self.assertTrue(chat.keep_draft.isVisible())
        chat.keep_draft.click()
        self.assertNotEqual(chat.conversation_id, cid)
        self.assertEqual(chat.composer.draft_text(), "My unsaved text")
        self.assertEqual(observer.conversation(chat.conversation_id)["draft"], "My unsaved text")
        self.assertFalse(chat.keep_draft.isVisible())
        self.assertTrue(chat._open_thread(cid))
        self.assertEqual(chat.composer.draft_text(), "A different saved note")
        observer.edit(cid, draft="Changed before send")
        self.assertTrue(chat.send.isEnabled())
        chat.send.click()
        self.assertIn("saved draft changed", chat.flash.text())
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(observer.conversation(cid)["draft"], "Changed before send")
        chat.refresh()
        self.assertEqual(chat.composer.draft_text(), "Changed before send")

    def review_local_rename(self):
        from PySide6.QtCore import QTimer

        original = self.backend.create(draft="First note")
        chat = self.open_chat()
        self.assertEqual(chat.conversation_id, original)
        other = self.backend.create(draft="Second note")
        observer = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)

        def submit_title():
            dialog = self.app.activeModalWidget()
            dialog.setTextValue("First title")
            observer.focus(other, widget="recent")
            chat.refresh()
            dialog.accept()

        QTimer.singleShot(0, submit_title)
        chat.rename.trigger()
        self.assertEqual(chat.conversation_id, other)
        self.assertEqual(self.backend.conversation(original)["title"], "First title")
        self.assertEqual(self.backend.conversation(other)["title"], "New conversation")
        self.assertEqual(chat.composer.toPlainText(), "Second note")

        def concurrent_rename():
            dialog = self.app.activeModalWidget()
            dialog.setTextValue("Stale title")
            observer.edit(other, title="Newer title")
            dialog.accept()

        QTimer.singleShot(0, concurrent_rename)
        chat.rename.trigger()
        self.assertEqual(self.backend.conversation(other)["title"], "Newer title")
        self.assertIn("changed", chat.flash.text())
        chat.refresh()
        observer.edit(other, archived=True)
        observer.edit(other, archived=False)
        chat.archive.trigger()
        self.assertFalse(self.backend.conversation(other)["archived"])
        self.assertIn("changed", chat.flash.text())
        chat.refresh()
        chat.archive.trigger()
        self.assertTrue(self.backend.conversation(other)["archived"])

        def rename_archived():
            dialog = self.app.activeModalWidget()
            dialog.setTextValue("Archived note")
            dialog.accept()

        QTimer.singleShot(0, rename_archived)
        chat.rename.trigger()
        chat.archive.trigger()
        restored = self.backend.conversation(other)
        self.assertFalse(restored["archived"])
        self.assertEqual(restored["title"], "Archived note")
        self.assertEqual(restored["draft"], "Second note")
        self.assertEqual(self.backend.conversation(original)["draft"], "First note")
        self.assertFalse(self.backend.snapshot()["runs"])

    def review_local_delete(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMessageBox

        chat = self.open_chat()
        cid = chat.conversation_id
        title = self.backend.conversation(cid)["title"]
        run, = self.backend.snapshot()["runs"]
        chat.composer.setPlainText("Unsaved local note")
        observations = []

        def respond(action):
            dialog = self.app.activeModalWidget()
            try:
                cancel = dialog.button(QMessageBox.StandardButton.Cancel)
                observations.append((dialog.text(), dialog.defaultButton() == cancel))
                if action == "cancel":
                    cancel.click()
                    return
                if action == "late":
                    with self.backend.db:
                        self.backend.append(run["id"], "system", "Late provider notice")
                confirm = next(button for button in dialog.buttons() if button.text() == "Delete locally")
                confirm.click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, lambda: respond("cancel"))
        chat.delete.trigger()
        self.assertTrue(chat._draft_timer.isActive())
        QTest.qWait(chat._draft_timer.interval() + 150)
        self.assertEqual(self.backend.conversation(cid)["draft"], "Unsaved local note")
        QTimer.singleShot(0, lambda: respond("late"))
        chat.delete.trigger()
        self.assertIn("changed", chat.flash.text())
        self.assertEqual(self.backend.messages(cid)[-1]["text"], "Late provider notice")
        self.assertEqual(chat.composer.toPlainText(), "Unsaved local note")
        chat.refresh()
        QTimer.singleShot(0, lambda: respond("confirm"))
        chat.delete.trigger()
        self.assertEqual(len(observations), 3)
        for description, cancel_default in observations:
            self.assertTrue(cancel_default)
            self.assertIn(title, description)
            self.assertIn("Provider records", description)
        self.assertFalse(self.backend.snapshot()["conversations"])
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertFalse(self.backend.messages(cid))
        self.assertIsNone(self.backend.db.execute("SELECT 1 FROM threads WHERE conversation=?", (cid,)).fetchone())

    def seed(self):
        self.assertEqual(set(self.providers), {"claude"})
        self.backend.set_default_lead("claude")
        cid = self.backend.create()
        self.backend.edit(cid, models={"claude": "sonnet"}, reasoning={"claude": "medium"})
        self.assertNotIn("--resume", self.send(cid, "Initial private request"))
        self.backend.edit(cid, title="Retained conversation", draft="Not sent")
        for view, choice in self.saved_filters.items():
            self.backend.save_dashboard_filters(view, *choice)

    def queue_draft_link(self):
        self.assertFalse(self.providers)
        for title in ("First", "Second", "Third", "Archived"):
            cid = self.backend.create(draft=f"Private draft for {title}")
            self.backend.edit(cid, title=title, archived=title == "Archived")

        dashboard = Backend(self.backend.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(dashboard.wait_closed)
        self.addCleanup(dashboard.close)
        rows = dashboard.dashboard_snapshot(recent=True, show_titles=False)["conversations"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all("draft" not in row and "title" not in row for row in rows))

        startup = self.backend.snapshot(draft_targets=(None, None))
        current, = [row for row in startup["conversations"] if "draft" in row]
        requested = next(row for row in rows if row["id"] != current["id"])
        Path("requested.txt").write_text(requested["id"], encoding="ascii")
        dashboard.focus(requested["id"], widget="recent", recent_revision=requested["routing_revision"])

    def restore_draft_link(self):
        self.assertFalse(self.providers)
        startup = self.backend.snapshot(draft_targets=(None, None))
        self.assertFalse(startup["runs"])
        self.assertEqual(len(startup["conversations"]), 4)
        current, = [row for row in startup["conversations"] if "draft" in row]
        self.assertFalse(current["archived"])
        self.assertEqual(current["draft"], f"Private draft for {current['title']}")

        link = self.backend.take_focus(strict=True)
        self.assertTrue(link)
        self.assertEqual(link.conversation, Path("requested.txt").read_text(encoding="ascii"))
        self.assertTrue(self.backend.matches_recent_link(link.conversation, link.routing_revision))
        self.assertFalse(self.backend.take_focus(strict=True))
        self.assertNotEqual(current["id"], link.conversation)

        requested = self.backend.conversation(link.conversation)
        self.assertEqual(requested["draft"], f"Private draft for {requested['title']}")
        self.backend.edit(link.conversation, draft="Revised before opening")
        self.assertTrue(self.backend.matches_recent_link(link.conversation, link.routing_revision))
        selected = self.backend.snapshot(draft_targets=(current["id"], link.conversation))
        drafts = {row["id"]: row["draft"] for row in selected["conversations"] if "draft" in row}
        self.assertEqual(drafts, {current["id"]: current["draft"], link.conversation: "Revised before opening"})
        self.assertFalse(selected["runs"])

    def isolated_workspace(self):
        self.assertFalse(self.backend.snapshot()["conversations"])
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertFalse(self.backend.preference("default"))
        self.assertEqual(self.backend.local_thread_links("claude", ["native-session-123"]), {})
        for view in self.saved_filters:
            self.assertEqual(self.backend.dashboard_filters(view), (None, None))
        self.assertFalse(self.capture.exists())

    def dashboard_workspace(self, name):
        root = self.backend.workspace.parent
        workspace = root / name / "project"
        workspace.mkdir(parents=True)
        with patch.dict(os.environ, DOCKPIPE_WORKDIR=str(workspace)):
            state = package_state().resolve()
        self.assertTrue(state.is_relative_to(root))
        self.assertNotEqual(state, self.backend.state)
        chat = Backend(workspace, state, {})
        self.addCleanup(chat.wait_closed)
        self.addCleanup(chat.close)
        conversation = chat.create()
        chat.edit(conversation, title=name, draft=f"Private draft for {name}")
        with chat.db:
            chat.db.execute("UPDATE conversations SET id='shared' WHERE id=?", (conversation,))
            chat.db.execute("""
                INSERT INTO runs (id, conversation, provider, status, parent, objective)
                VALUES ('worker', 'shared', 'claude', 'question', 'lead', ?)
            """, (f"Private objective for {name}",))
        return chat

    def dashboard_workspaces(self):
        self.assertFalse(self.providers)
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError as error:
            if error.name != "PySide6":
                raise
            self.skipTest("PySide6 unavailable")
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from history import AlertFocus, RecentFocus
        from ui_main import create_window

        app = QApplication.instance() or QApplication([])
        left = self.dashboard_workspace("Left")
        right = self.dashboard_workspace("Right")
        self.assertNotEqual(left.state, right.state)

        def show(chat, view):
            manifest = self.backend.workspace.parent / f"agents.{view}.yml"
            self.assertTrue(manifest.is_file())
            with patch.dict(
                os.environ,
                DOCKPIPE_WORKDIR=str(chat.workspace),
                DOCKPIPE_PACKAGE_MANIFEST=str(manifest),
            ):
                state = package_state().resolve()
            self.assertEqual(state, chat.state)
            observer = Backend(chat.workspace, state, {}, owner=False)
            self.addCleanup(observer.close)
            widget = create_window(observer, view)
            self.addCleanup(widget.close)
            widget.show()
            app.processEvents()
            self.assertEqual(widget.activity.topLevelItemCount(), 1)
            self.assertIn("Chat shared", widget.activity.currentItem().text(0))
            return widget

        with patch("ui_activity.request_host_focus") as focus:
            alert = show(left, "attention")
            active = show(left, "active")
            recent = show(right, "recent")
            for widget in (alert, active, recent):
                QTest.mousePress(widget.open_button, Qt.MouseButton.LeftButton)
                widget.activity.clearSelection()
                QTest.keyClick(widget.activity, Qt.Key.Key_Space)
                self.assertTrue(widget.open_button.isEnabled())
                QTest.mouseRelease(widget.open_button, Qt.MouseButton.LeftButton)
                self.assertFalse(left.take_focus())
                self.assertFalse(right.take_focus())
                focus.assert_not_called()
            alert.show_titles.setChecked(True)
            self.assertIn("Left", alert.activity.currentItem().text(0))
            self.assertIn("Chat shared", active.activity.currentItem().text(0))
            self.assertIn("Chat shared", recent.activity.currentItem().text(0))
            alert.open_button.click()
            alert.hide()
            recent.show_titles.setChecked(True)
            self.assertIn("Right", recent.activity.currentItem().text(0))
            recent.open_button.click()
            routing_revision = right.conversation("shared")["routing_revision"]
            self.assertEqual(right.take_focus(), RecentFocus("shared", "", routing_revision))
            revision = left.run("worker")["status_revision"]
            self.assertEqual(left.take_focus(), AlertFocus("shared", "worker", revision))
            active.open_button.click()
            self.assertFalse(right.take_focus())
            self.assertEqual(left.take_focus(), AlertFocus("shared", "worker", revision))
            self.assertEqual(focus.call_count, 3)

            alert.show()
            alert.open_button.click()
            right_alert = show(right, "attention")
            right_alert.open_button.click()
            with left.db:
                left.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
                left.db.execute("UPDATE runs SET status='question' WHERE id='worker'")
            self.assertNotEqual(left.run("worker")["status_revision"], revision)
            self.assertFalse(left.take_focus())
            self.assertEqual(right.take_focus(), AlertFocus("shared", "worker", revision))
            self.assertEqual(focus.call_count, 5)

            active.open_button.click()
            self.assertFalse(active.open_button.isEnabled())
            self.assertEqual(focus.call_count, 5)
            active.activity.currentItem().setSelected(True)
            active.open_button.click()
            self.assertEqual(focus.call_count, 6)
            with left.db:
                left.db.execute("UPDATE runs SET status='running' WHERE id='worker'")
                left.db.execute("UPDATE runs SET status='question' WHERE id='worker'")
            self.assertFalse(left.take_focus())

            window = create_window(right, "chat", "shared")
            self.addCleanup(window.close)
            window.resize(420, 600)
            window.show()
            app.processEvents()
            window.show_threads.setChecked(True)
            self.assertFalse(window.chat_scroll.isVisible())
            QTest.keyClick(recent.activity, Qt.Key.Key_Return)
            self.assertEqual(focus.call_count, 7)
            with right.db:
                right.db.execute("UPDATE conversations SET archived=1 WHERE id='shared'")
                right.db.execute("UPDATE conversations SET archived=0 WHERE id='shared'")
            window.refresh()
            self.assertFalse(window.chat_scroll.isVisible())
            self.assertTrue(window.show_threads.isChecked())
            QTest.keyClick(recent.activity, Qt.Key.Key_Return)
            self.assertEqual(focus.call_count, 7)
            self.assertFalse(recent.open_button.isEnabled())
            self.assertFalse(right.take_focus())
            QTest.keyClick(recent.activity, Qt.Key.Key_Space)
            self.assertTrue(recent.open_button.isEnabled())
            QTest.keyClick(recent.activity, Qt.Key.Key_Return)
            self.assertEqual(focus.call_count, 8)
            window.refresh()
            self.assertTrue(window.chat_scroll.isVisible())
            self.assertEqual(window.composer.toPlainText(), "Private draft for Right")
            self.assertFalse(left.take_focus())
            self.assertFalse(right.take_focus())

        for chat in (left, right):
            self.assertEqual(chat.run("worker")["status"], "question")
            name = chat.workspace.parent.name
            self.assertEqual(chat.conversation("shared")["draft"], f"Private draft for {name}")
        self.saved_chat("Edited offline")

    def offline(self):
        self.assertFalse(self.providers)
        cid = self.saved_chat("Not sent")
        with self.assertRaisesRegex(ValueError, "claude is unavailable"):
            self.backend.send(cid, "Not sent", read_only=True)
        self.saved_chat("Not sent")
        self.backend.edit(cid, draft="Edited offline")

    def restored(self):
        self.assertEqual(set(self.providers), {"claude"})
        self.saved_chat("Edited offline")

    def resume(self):
        cid = self.saved_chat("Edited offline")
        arguments = self.send(cid, "Edited offline")
        self.assertEqual(self.backend.local_thread_link("claude", "native-session-123"), LocalThreadLink(cid, True))
        for flag, expected in (("--resume", "native-session-123"), ("--model", "sonnet"), ("--effort", "medium")):
            self.assertEqual(arguments.count(flag), 1)
            self.assertEqual(arguments[arguments.index(flag) + 1], expected)
        self.assertEqual(self.backend.conversation(cid)["draft"], "")
        self.assertEqual(len(self.backend.snapshot()["runs"]), 2)


if __name__ == "__main__":
    # Match the private state creation mode in the desktop entry point.
    os.umask(0o077)
    result = unittest.main(verbosity=2, exit=False).result
    if os.environ.get("AGENTS_REQUIRE_OFFSCREEN") == "1" and (result.skipped or not result.testsRun):
        sys.exit("Installed history qualification requires all tests to run.")
    sys.exit(not result.wasSuccessful())
