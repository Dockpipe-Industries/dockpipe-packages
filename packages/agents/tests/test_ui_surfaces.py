"""Offscreen checks for the desktop controls and dashboard links."""

import copy
import os
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import call, patch
import unittest
from concurrent.futures import Future
from contextlib import nullcontext
from pathlib import Path
from textwrap import dedent

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

try:
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QLabel, QLineEdit, QPlainTextEdit, QPushButton
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("PySide6 is required for Qt surface tests.") from error

from backend import Backend, DuplicateWorkerError, PartialStartError, ReviewHistory, SummaryAvailability, WorkerSettings
from worker_budget import WorkerBudget
from providers import Provider
from ui_activity import ITEM_DATA
from ui_common import LIVE_STATUSES
from ui_main import create_window
from ui_question import QuestionDialog


class FakeBackend:
    def __init__(self):
        self.focused = None
        self.calls = []
        self.inspections = []
        self.answers = []
        self.exhausted_worker_budgets = set()
        self.read_only_calls = []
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
        self.history_root = Path("/history")
        self.saved_filters = {}

    def provider_state_dir(self, provider_id):
        return self.history_root / ("provider-" + provider_id)

    def dashboard_filters(self, view):
        return self.saved_filters.get(view, (None, None))

    def save_dashboard_filters(self, view, provider, activity):
        self.saved_filters[view] = provider, activity

    def dashboard_snapshot(self, *, recent, show_titles, unchanged_since=None):
        snapshot = self.snapshot()
        if recent:
            for chat in snapshot["conversations"]:
                chat.setdefault("routing_revision", 0)
        return snapshot

    def snapshot(self, *, draft_targets=None):
        return copy.deepcopy(self.state)

    def take_focus(self, *, strict=False):
        focused = self.focused
        self.focused = None
        return focused

    def focus(self, conversation_id, run_id="", *, alert_revision=None, widget=None, recent_revision=None):
        self.focused = (conversation_id, run_id)

    def messages(self, conversation_id, *, before=None, run_id=None):
        rows = self.history.get(conversation_id, [])
        if run_id is not None:
            rows = [row for row in rows if row["run"] == run_id]
        return copy.deepcopy(rows)

    def latest_plan(self, conversation_id):
        return None

    def latest_run_plan(self, conversation_id, run_id):
        return None

    def latest_chat_diff(self, conversation_id):
        return None

    def last_prompt(self, conversation_id):
        return next(
            (row["text"] for row in reversed(self.history.get(conversation_id, []))
             if row.get("role") == "user" and row.get("source", "prompt") == "prompt"),
            "",
        )

    def can_delegate(self, conversation_id):
        conversation = next(item for item in self.state["conversations"] if item["id"] == conversation_id)
        runs = [run for run in self.state["runs"] if run["conversation"] == conversation_id]
        if any(run.get("source") == "review" and run["status"] in LIVE_STATUSES for run in runs):
            return False
        matching = [
            run for run in runs
            if run.get("source") != "review" and run["provider"] == conversation["lead"] and not run["parent"]
        ]
        return (
            bool(matching and matching[-1]["status"] in {"running", "success", "approval"})
            and bool(self.worker_options(conversation_id))
            and not self.worker_budget_reached(conversation_id)
        )

    def worker_options(self, conversation_id):
        conversation = next(item for item in self.state["conversations"] if item["id"] == conversation_id)
        return [
            provider["id"] for provider in self.state["providers"]
            if "read_only" in provider.get("capabilities", ()) and not provider.get("error")
            and (provider["id"] == conversation["lead"] or conversation["both"])
        ]

    def worker_budget_reached(self, conversation_id):
        return conversation_id in self.exhausted_worker_budgets

    def delegation_budget(self, conversation_id):
        if self.worker_budget_reached(conversation_id):
            return WorkerBudget(blocked_reason="Worker budget reached. Start a new lead turn to delegate again.")
        return WorkerBudget()

    def can_summarize(self, conversation_id):
        return any(
            run["conversation"] == conversation_id and run.get("parent") and run["status"] == "success"
            for run in self.state["runs"]
        )

    def summary_availability(self, conversation_id):
        if self.can_summarize(conversation_id):
            return SummaryAvailability(read_only=False)
        return None

    def selected_run(self, conversation_id, run_id):
        for run in self.state["runs"]:
            if run["id"] == run_id and run["conversation"] == conversation_id:
                return copy.deepcopy(run)
        raise ValueError("Run was deleted.")

    def create(self, *, draft="", lead=None, displayed_default=None, comparison_pair=None):
        if displayed_default is None:
            displayed_default = self.state["default_lead"]
        conversation_id = "chat-" + str(len(self.state["conversations"]) + 1)
        self.state["conversations"].append({
            "id": conversation_id,
            "title": "New conversation",
            "lead": displayed_default if lead is None else lead,
            "models": {},
            "reasoning": {},
            "archived": False,
            "both": comparison_pair is not None,
            "draft": draft,
            "updated": 0,
        })
        return conversation_id

    def edit(
        self, conversation_id, *, expected_route=None, expected_thread=None, expected_draft=None,
        expected_settings=None, expected_lead_histories=None, **kwargs,
    ):
        conversation = next(item for item in self.state["conversations"] if item["id"] == conversation_id)
        if expected_settings is not None and expected_settings != (conversation["models"], conversation["reasoning"]):
            raise ValueError("The saved model or reasoning changed.")
        if expected_thread is not None:
            current = (conversation_id, conversation["title"], conversation.get("routing_revision", 0))
            if expected_thread != current:
                raise ValueError("The conversation changed.")
        if expected_route is not None:
            actual = (conversation_id, conversation["lead"], conversation.get("routing_revision", 0))
            if expected_route != actual or conversation["archived"]:
                raise ValueError("The chat or routing settings changed.")
        if expected_lead_histories is not None:
            current = tuple(
                self.review_history(conversation_id, kwargs["lead"], read_only=mode)
                for mode in (False, True)
            )
            if current != expected_lead_histories:
                raise ValueError("The incoming lead’s history changed.")
        conversation.update(kwargs)

    def review_history(self, cid, provider, *, read_only=True):
        chat = next(item for item in self.state["conversations"] if item["id"] == cid)
        thread = getattr(self, "read_thread", "") if read_only else ""
        return ReviewHistory(cid, provider, thread, "", chat.get("routing_revision", 0))

    def read_only_target(self, cid, *, capture=False):
        chat = next(item for item in self.state["conversations"] if item["id"] == cid)
        lead = chat["lead"]
        provider = next(item for item in self.state["providers"] if item["id"] == lead)
        return SimpleNamespace(
            provider=SimpleNamespace(id=lead, name=provider["name"], read_only_tools=""),
            workspace=self.state["workspace"],
            history=SimpleNamespace(thread=getattr(self, "read_thread", ""), latest_run=""),
            draft=chat["draft"], capture=capture,
            model=chat["models"].get(lead, ""), reasoning=chat["reasoning"].get(lead, ""),
        )

    def broadcast_target(self, cid, *, capture):
        lead = self.read_only_target(cid, capture=capture)
        peer = next(item for item in self.state["providers"] if item["id"] != lead.provider.id)
        other = SimpleNamespace(
            provider=SimpleNamespace(id=peer["id"], name=peer["name"], read_only_tools=""),
            history=SimpleNamespace(thread=getattr(self, "peer_thread", ""), latest_run=""), model="", reasoning="",
        )
        return SimpleNamespace(lead=lead, peer=other, capture=capture)

    def send(
        self, conversation_id, prompt, model="", broadcast=False, read_only=False,
        expected_read_only=None, expected_broadcast=None, expected_lead_route=None, capture_output_from=None,
        expected_draft=None, expected_lead_settings=None, expected_writable_history=None,
    ):
        capture = capture_output_from is not None
        if expected_broadcast is not None and expected_broadcast != self.broadcast_target(conversation_id, capture=capture):
            raise ValueError("Comparison changed.")
        if expected_read_only is not None and expected_read_only != self.read_only_target(conversation_id, capture=capture):
            raise ValueError("Read-only target changed.")
        self.calls.append((conversation_id, prompt, model, broadcast))
        if read_only:
            self.read_only_calls.append(conversation_id)
        self.history.setdefault(conversation_id, []).append({"role": "user", "text": prompt})
        self.edit(conversation_id, draft="")

    def preview_delete(self, conversation_id):
        return next(chat.copy() for chat in self.state["conversations"] if chat["id"] == conversation_id)

    def delete(self, conversation_id, *, expected=None):
        if expected is not None and expected != self.preview_delete(conversation_id):
            raise ValueError("The conversation changed. Review the deletion again.")
        self.state["conversations"] = [
            item for item in self.state["conversations"] if item["id"] != conversation_id
        ]

    def retention_days(self):
        return self.state.get("retention_days", 30)

    def review_retention(self, days, *, expected_days):
        if self.retention_days() != expected_days:
            raise ValueError("The age filter changed.")
        self.state["retention_days"] = days
        return self.preview_retention(days)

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

    def confirm_writer_stopped(self, run_id):
        if self.state.get("uncertain_writer") != run_id:
            raise ValueError("The blocked run changed.")
        self.calls.append(("confirm writer stopped", run_id))
        self.state["uncertain_writer"] = ""

    def inspect(self, provider, section):
        future = Future()
        self.inspections.append((provider, section, future))
        return future

    def set_default_lead(self, provider):
        self.state["default_lead"] = provider

    def cancel(self, run_id, *, include_workers=True):
        self.calls.append(("cancel", run_id))

    def decide(self, run_id, approval_id, allow, expected_revision=None):
        self.calls.append(("decide", run_id, approval_id, allow))

    def steer(self, run_id, text, expected_revision):
        self.calls.append(("steer", run_id, text, expected_revision))

    def answer(self, run_id, question_id, *, choice="", text="", expected_revision=None):
        run = next(item for item in self.state["runs"] if item["id"] == run_id)
        if run["status"] != "question" or run.get("question_id") != question_id:
            raise ValueError("This question has expired.")
        if bool(choice) == bool(text):
            raise ValueError("Choose exactly one answer format.")
        self.answers.append((run_id, question_id, choice, text))
        run["question_id"] = ""
        run["status"] = "running"

    def add_run(self, conversation_id, **overrides):
        overrides.setdefault("status_revision", 0)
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

    def test_composer_recovers_unsent_text_after_adapter_launch_failure(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "workspace"
        workspace.mkdir()
        adapter = Path(__file__).with_name("worker.py").resolve()
        provider = Provider("fake", "Fake provider", (), adapter)
        self.backend = Backend(workspace, root / "state", {"fake": provider})
        self.addCleanup(self.backend.close)
        cid = self.backend.create()
        with self.backend.db:
            previous = self.backend.add_run(cid, "fake", "Already sent")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (previous,))

        chat = self.show_view("chat", cid)
        chat.composer.setPlainText("Unsent work")
        with patch("turn.subprocess.Popen", side_effect=OSError("unavailable")):
            QTest.mouseClick(chat.send, Qt.MouseButton.LeftButton)
            self._wait_for_status("failure")
        chat.refresh()
        self.assertEqual(chat.composer.toPlainText(), "Unsent work")
        self.assertEqual(self.backend.last_prompt(cid), "Already sent")
        self.assertTrue(chat.send.isEnabled())

    def test_keyboard_search_cannot_send_the_current_draft(self):
        origin = self.backend.create(draft="Private draft")
        chat = self.show_view("chat", origin)
        modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        QTest.keyClick(chat, Qt.Key.Key_F, modifiers)
        search = chat.sidebar.search
        self.assertTrue(search.hasFocus())
        search.setText("No such chat")
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            QTest.keyClick(search, key, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(chat.composer.toPlainText(), "Private draft")
        self.assertTrue(search.hasFocus())
        QTest.keyClick(search, Qt.Key.Key_Escape)
        self.assertFalse(search.text())
        self.assertTrue(chat.composer.hasFocus())

    def test_draft_search_filters_titles_and_archives_without_showing_private_text(self):
        origin = self.backend.create()
        saved = self.backend.create(draft="Private body")
        archived = self.backend.create(draft="Hidden body")
        self.backend.edit(origin, title="Orchard without notes")
        self.backend.edit(saved, title="Orchard")
        self.backend.edit(archived, title="Orchard archive", archived=True)
        chat = self.show_view("chat", origin)
        chat._focus_search()
        sidebar = chat.sidebar
        sidebar.search.setText("IS:DRAFT orchard")
        self.assertEqual(sidebar.list.count(), 1)
        item = sidebar.list.item(0)
        self.assertEqual(item.data(ITEM_DATA), saved)
        self.assertIn("Draft · ", item.text())
        self.assertNotIn("Private body", item.toolTip())
        sidebar.search.setText("is:draft Private body")
        self.assertEqual(sidebar.list.count(), 0)
        self.assertEqual(sidebar.empty.text(), "No matching drafts.")
        sidebar.search.setText("is:draft")
        sidebar.archived.setChecked(True)
        self.assertEqual(sidebar.list.count(), 2)
        sidebar.archived.setChecked(False)
        QTest.keyClick(sidebar.search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, saved)
        self.assertEqual(chat.composer.toPlainText(), "Private body")
        self.assertEqual(self.backend.calls, [])

    def test_keyboard_search_opens_first_match_and_preserves_unsaved_input(self):
        origin = self.backend.create()
        destination = self.backend.create(draft="Destination draft")
        self.backend.edit(destination, title="Orchard notes")
        chat = self.show_view("chat", origin)
        chat.composer.setPlainText("Keep this draft")
        chat._focus_search()
        search = chat.sidebar.search
        search.setText("orchard")
        QTest.keyClick(search, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(chat.conversation_id, origin)
        self.assertEqual(self.backend.calls, [])
        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("busy")):
            QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, origin)
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertTrue(search.hasFocus())
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, destination)
        self.assertEqual(chat.composer.toPlainText(), "Destination draft")
        self.assertTrue(chat.composer.hasFocus())
        self.assertEqual(self.backend.calls, [])
        self.assertTrue(chat._open_thread(origin))
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

    def test_keyboard_search_browses_without_a_filter_from_the_active_chat(self):
        for title in ("First", "Second", "Third"):
            self.backend.edit(self.backend.create(draft=title), title=title)
        chat = self.show_view("chat")
        results = chat.sidebar.list
        origin = results.item(1).data(ITEM_DATA)
        self.assertTrue(chat._open_thread(origin))
        chat.composer.setPlainText("Unsent edit")
        chat._focus_search()
        search = chat.sidebar.search
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, origin)
        self.assertTrue(search.hasFocus())

        active = results.currentRow()
        previous = (active - 1) % results.count()
        QTest.keyClick(search, Qt.Key.Key_Up)
        self.assertEqual(chat.sidebar.search_match(), results.item(previous).data(ITEM_DATA))
        QTest.keyClick(search, Qt.Key.Key_Escape)
        self.assertIsNone(chat.sidebar.search_match())
        self.assertEqual(chat.composer.toPlainText(), "Unsent edit")

        chat._focus_search()
        following = (active + 1) % results.count()
        destination = results.item(following).data(ITEM_DATA)
        QTest.keyClick(search, Qt.Key.Key_Down)
        self.assertEqual(chat.sidebar.search_match(), destination)
        self.assertEqual(chat.conversation_id, origin)
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, destination)
        self.assertTrue(chat.composer.hasFocus())
        self.assertTrue(chat._open_thread(origin))
        self.assertEqual(chat.composer.toPlainText(), "Unsent edit")
        self.assertEqual(self.backend.calls, [])

    def test_keyboard_search_tracks_choice_across_refresh_without_opening_it(self):
        origin = self.backend.create(draft="Keep this")
        first = self.backend.create(draft="Apples")
        second = self.backend.create(draft="Pears")
        self.backend.edit(first, title="Orchard apples")
        self.backend.edit(second, title="Orchard pears")
        chat = self.show_view("chat", origin)
        chat._focus_search()
        search = chat.sidebar.search
        search.setText("orchard")
        results = chat.sidebar.list
        target = results.item(1).data(ITEM_DATA)
        QTest.keyClick(search, Qt.Key.Key_Up)
        self.assertTrue(results.item(1).text().startswith("→ "))
        QTest.keyClick(search, Qt.Key.Key_Down)
        self.assertTrue(results.item(0).text().startswith("→ "))
        QTest.keyClick(search, Qt.Key.Key_Down)
        self.assertEqual(chat.conversation_id, origin)
        self.assertEqual(chat.composer.toPlainText(), "Keep this")
        self.backend.edit(target, title="Orchard fruit")
        chat.refresh()
        self.assertEqual(chat.sidebar.search_match(), target)
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, target)
        self.assertEqual(chat.composer.toPlainText(), "Apples" if target == first else "Pears")
        self.assertTrue(chat.composer.hasFocus())
        self.assertEqual(self.backend.calls, [])

    def test_keyboard_search_does_not_redirect_a_disappearing_choice(self):
        origin = self.backend.create(draft="Private")
        for title in ("Orchard apples", "Orchard pears"):
            self.backend.edit(self.backend.create(), title=title)
        chat = self.show_view("chat", origin)
        chat._focus_search()
        search = chat.sidebar.search
        search.setText("orchard")
        QTest.keyClick(search, Qt.Key.Key_Down)
        self.backend.edit(chat.sidebar.search_match(), title="Other")
        chat.refresh()
        self.assertEqual(chat.sidebar.list.count(), 1)
        self.assertTrue(chat.sidebar.empty.isVisible())
        QTest.keyClick(search, Qt.Key.Key_Return)
        self.assertEqual(chat.conversation_id, origin)
        self.assertTrue(search.hasFocus())
        QTest.keyClick(search, Qt.Key.Key_Down)
        self.assertTrue(chat.sidebar.list.item(0).text().startswith("→ "))
        QTest.keyClick(search, Qt.Key.Key_Escape)
        self.assertEqual(chat.conversation_id, origin)
        self.assertEqual(chat.composer.toPlainText(), "Private")
        self.assertEqual(self.backend.calls, [])

    def test_new_chat_reveals_destination_hidden_by_search(self):
        origin = self.backend.create(draft="Original draft")
        self.backend.edit(origin, title="Orchard notes")
        chat = self.show_view("chat", origin)
        chat._focus_search()
        search = chat.sidebar.search
        search.setText("orchard")
        chat.refresh()
        self.assertEqual(search.text(), "orchard")
        QTest.keyClick(search, Qt.Key.Key_N, Qt.KeyboardModifier.ControlModifier)
        self.assertNotEqual(chat.conversation_id, origin)
        self.assertFalse(search.text())
        self.assertEqual(chat.sidebar.list.currentItem().data(ITEM_DATA), chat.conversation_id)
        self.assertTrue(chat.composer.hasFocus())
        self.assertFalse(chat.composer.toPlainText())
        self.assertEqual(self.backend.calls, [])

    def test_dashboard_link_preserves_matching_filter_and_reveals_hidden_target(self):
        origin = self.backend.create()
        destination = self.backend.create()
        self.backend.edit(destination, title="Orchard notes")
        chat = self.show_view("chat", origin)
        search = chat.sidebar.search
        search.setText("orchard")
        self.backend.focus(destination)
        chat.refresh()
        self.assertEqual(search.text(), "orchard")
        self.assertEqual(chat.sidebar.list.currentItem().data(ITEM_DATA), destination)
        self.backend.focus(origin)
        chat.refresh()
        self.assertFalse(search.text())
        self.assertEqual(chat.sidebar.list.currentItem().data(ITEM_DATA), origin)

    def test_new_chat_snapshot_failure_keeps_search_focus_and_original_draft(self):
        origin = self.backend.create(draft="Original draft")
        chat = self.show_view("chat", origin)
        chat._focus_search()
        search = chat.sidebar.search
        search.setText("orchard")
        with patch.object(self.backend, "snapshot", side_effect=sqlite3.OperationalError("busy")):
            chat._create_draft("Separate draft")
        self.assertEqual(chat.conversation_id, origin)
        self.assertEqual(chat.composer.toPlainText(), "Original draft")
        self.assertEqual(search.text(), "orchard")
        self.assertTrue(search.hasFocus())
        self.assertIn("created", chat.flash.text())
        self.assertEqual(self.backend.state["conversations"][-1]["draft"], "Separate draft")
        self.assertEqual(self.backend.calls, [])

    def test_welcome_starts_one_unsent_draft_with_hidden_sidebar(self):
        chat = self.show_view("chat")
        chat.show_threads.setChecked(False)
        chat.refresh()
        self.assertTrue(chat.new_chat.isVisible())
        self.assertTrue(chat.composer.isVisible())
        self.assertTrue(chat.composer.isReadOnly())
        self.assertFalse(chat.send.isVisible())
        self.assertFalse(chat.context.isVisible())
        self.assertFalse(chat.browse_archived.isVisible())
        self.assertIn("Fake provider", chat.welcome_hint.text())
        self.assertIn("Peer provider", chat.welcome_hint.text())
        self.assertEqual(self.backend.state["conversations"], [])
        QTest.mouseClick(chat.new_chat, Qt.MouseButton.LeftButton)
        self.assertEqual(len(self.backend.state["conversations"]), 1)
        self.assertFalse(chat.welcome.isVisible())
        self.assertTrue(chat.composer.hasFocus())
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.backend.inspections, [])

    def test_first_typing_keeps_displayed_lead_when_workspace_default_changes(self):
        chat = self.show_view("chat")
        self.assertEqual(chat.lead.currentData(), "fake")
        self.backend.set_default_lead("peer")
        QTest.keyClicks(chat.composer, "For fake only")
        self.assertEqual(chat._conversation()["lead"], "fake")
        self.assertEqual(chat.composer.toPlainText(), "For fake only")
        chat._create_thread()
        self.assertEqual(chat._conversation()["lead"], "peer")
        self.assertEqual(self.backend.calls, [])

    def test_first_typing_with_missing_lead_stays_local_after_default_change(self):
        self.backend.state["default_lead"] = "missing"
        chat = self.show_view("chat")
        self.backend.set_default_lead("peer")
        QTest.keyClicks(chat.composer, "Keep local")
        self.assertEqual(chat._conversation()["lead"], "missing")
        self.assertFalse(chat.send.isEnabled())
        self.assertEqual(chat.composer.toPlainText(), "Keep local")
        self.assertEqual(self.backend.calls, [])

    def test_welcome_lead_choice_creates_one_unsent_chat_without_changing_default(self):
        chat = self.show_view("chat")
        selector = chat.lead
        for width, height in ((1024, 660), (390, 490)):
            chat.resize(width, height)
            QTest.qWait(20)
            self.assertTrue(selector.isVisible())
            self.assertTrue(selector.isEnabled())
            self.assertEqual(selector.currentData(), "fake")
            self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
            self.assertLess(chat.composer_actions.geometry().center().y(), height * 0.7)
            self.assertEqual(self.backend.state["conversations"], [])
        selector.setCurrentIndex(selector.findData("peer"))
        selector.activated.emit(selector.currentIndex())
        self.app.processEvents()
        saved, = self.backend.state["conversations"]
        self.assertEqual(saved["lead"], "peer")
        self.assertEqual(self.backend.state["default_lead"], "fake")
        self.assertIs(chat.lead, selector)
        self.assertEqual(selector.currentData(), "peer")
        self.assertTrue(chat.composer.hasFocus())
        self.assertFalse(chat.send.isEnabled())
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.backend.inspections, [])

    def test_welcome_comparison_creates_only_the_confirmed_draft(self):
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat")
        for width in (1000, 320):
            chat.resize(width, 510)
            QTest.qWait(20)
            self.assertTrue(chat.enable_both.isVisible())
            self.assertFalse(chat.broadcast.isVisible())
            self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
        with patch.object(chat, "_confirm", return_value=False):
            chat.enable_both.click()
        self.assertEqual(self.backend.state["conversations"], [])

        def switch_default(*args):
            self.backend.state["default_lead"] = "peer"
            return True

        with patch.object(chat, "_confirm", side_effect=switch_default):
            chat.enable_both.click()
        self.assertEqual(self.backend.state["conversations"], [])
        self.assertEqual(chat.lead.currentData(), "peer")
        with patch.object(chat, "_confirm", return_value=True) as confirm:
            chat.enable_both.click()
        self.assertIn("Peer provider stays the lead", confirm.call_args.args[1])
        self.assertEqual(len(self.backend.state["conversations"]), 1)
        self.assertTrue(chat._conversation()["both"])
        self.assertEqual(chat._conversation()["lead"], "peer")
        self.assertTrue(chat.composer.hasFocus())
        self.assertTrue(chat.broadcast.isVisible())
        self.assertFalse(chat.send.isEnabled())
        self.assertFalse(self.backend.calls)

    def test_welcome_comparison_expires_when_a_chat_link_arrives(self):
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat")

        def open_incoming_chat(*args):
            identity = self.backend.create(draft="Keep this draft")
            self.backend.focus(identity)
            return True

        with patch.object(chat, "_confirm", side_effect=open_incoming_chat):
            chat.enable_both.click()
        self.assertEqual(len(self.backend.state["conversations"]), 1)
        self.assertFalse(chat._conversation()["both"])
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(self.backend.calls)

    def test_first_draft_offers_comparison_only_with_two_compatible_providers(self):
        chat = self.show_view("chat")
        self.assertFalse(chat.enable_both.isVisible())
        QTest.keyClicks(chat.composer, "Compare these ideas")
        self.assertFalse(chat.enable_both.isVisible())
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat.refresh()
        for width in (1024, 390):
            chat.resize(width, 510)
            QTest.qWait(20)
            self.assertTrue(chat.enable_both.isVisible())
            self.assertFalse(chat.broadcast.isVisible())
            self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
        with patch.object(chat, "_confirm", return_value=False) as confirm:
            chat.enable_both.click()
        description = confirm.call_args.args[1]
        self.assertIn("Fake provider", description)
        self.assertIn("Peer provider", description)
        self.assertFalse(chat._conversation()["both"])
        self.assertEqual(chat.composer.toPlainText(), "Compare these ideas")

        def disconnect_peer(*args):
            self.backend.state["providers"][1]["error"] = "Missing tool"
            return True

        with patch.object(chat, "_confirm", side_effect=disconnect_peer):
            chat.enable_both.click()
        self.assertIn("available providers changed", chat.flash.text())
        self.assertFalse(chat._conversation()["both"])
        self.assertFalse(chat.enable_both.isVisible())
        self.assertFalse(self.backend.calls)

    def test_held_enable_both_cannot_change_a_replacement_chat(self):
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        first = self.backend.create()
        other = self.backend.create()
        chat = self.show_view("chat", first)
        QTest.mousePress(chat.enable_both, Qt.MouseButton.LeftButton)
        self.assertTrue(chat._open_thread(other))
        with patch.object(chat, "_confirm", return_value=True) as confirm:
            QTest.mouseRelease(chat.enable_both, Qt.MouseButton.LeftButton)
        confirm.assert_not_called()
        self.assertFalse(chat._conversation()["both"])
        self.assertFalse(self.backend.calls)

    def test_welcome_and_setup_identify_providers_with_matching_names(self):
        first, second = self.backend.state["providers"]
        first["name"] = "Review"
        second["name"] = "review"
        chat = self.show_view("chat")
        self.assertEqual(chat.welcome_hint.text(), "Choose Review (fake) or review (peer) to lead your chat.")

        second["error"] = "Missing tool"
        chat.refresh()
        self.assertIn("Chat with Review (fake)", chat.welcome_hint.text())
        first["error"] = "Update required"
        chat.refresh()
        self.assertIn("Review (fake) · Update required", chat.setup.text())
        self.assertIn("review (peer) · Missing tool", chat.setup.text())
        self.assertFalse(self.backend.state["conversations"])
        self.assertFalse(self.backend.calls)

    def test_lead_keys_skip_unavailable_choices_without_changing_the_default(self):
        broken = {"id": "broken", "name": "Offline", "capabilities": [], "error": "Missing tool"}
        self.backend.state["providers"].insert(1, broken)
        chat = self.show_view("chat")
        model = chat.lead.model()
        self.assertFalse(model.item(chat.lead.findData("")).isEnabled())
        self.assertFalse(model.item(chat.lead.findData("broken")).isEnabled())
        self.assertEqual(chat.lead.currentData(), "fake")
        QTest.keyClick(chat.lead, Qt.Key.Key_Down)
        self.assertEqual(chat._conversation()["lead"], "peer")
        self.assertEqual(self.backend.state["default_lead"], "fake")
        self.assertEqual(len(self.backend.state["conversations"]), 1)

        with patch.object(chat, "_confirm", return_value=False) as confirm:
            QTest.keyClick(chat.lead, Qt.Key.Key_Up)
        confirm.assert_called_once()
        self.assertEqual(chat.lead.currentData(), "peer")
        self.assertEqual(chat._conversation()["lead"], "peer")
        del broken["error"]
        chat.refresh()
        self.assertTrue(model.item(chat.lead.findData("broken")).isEnabled())
        self.assertEqual(chat.lead.currentData(), "peer")
        self.assertFalse(self.backend.calls)

    def test_welcome_keeps_missing_default_until_an_available_lead_is_chosen(self):
        self.backend.state["default_lead"] = "missing"
        self.backend.state["providers"] = self.backend.state["providers"][:1]
        chat = self.show_view("chat")
        self.assertEqual(chat.lead.currentData(), "missing")
        self.assertFalse(chat.lead.model().item(chat.lead.currentIndex()).isEnabled())
        self.assertIn("unavailable", chat.welcome_hint.text())
        self.assertTrue(chat.setup_button.isVisible())
        self.assertTrue(chat.lead.isEnabled())
        self.assertFalse(self.backend.state["conversations"])
        QTest.keyClick(chat.lead, Qt.Key.Key_Up)
        self.assertEqual(chat._conversation()["lead"], "fake")
        self.assertEqual(self.backend.state["default_lead"], "missing")
        self.assertFalse(chat.setup_button.isVisible())
        self.assertFalse(self.backend.calls)

    def test_first_click_uses_the_existing_editor_without_creating_a_chat_on_open(self):
        chat = self.show_view("chat")
        self.assertTrue(chat.composer.isVisible())
        self.assertTrue(chat.new_chat.isVisible())
        self.assertFalse(chat.sidebar.isVisible())
        self.assertTrue(chat.composer.hasFocus())
        self.assertFalse(self.backend.state["conversations"])
        QTest.mouseClick(chat.composer.viewport(), Qt.MouseButton.LeftButton)
        self.assertTrue(chat.composer.hasFocus())
        self.assertEqual(len(self.backend.state["conversations"]), 1)
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.backend.inspections)

    def test_first_prompt_is_centered_until_the_first_message(self):
        chat = self.show_view("chat")
        chat.resize(1200, 700)
        self.app.processEvents()
        box = chat.composer_actions
        self.assertLessEqual(box.width(), 760)
        self.assertLess(abs(box.geometry().center().x() - chat.chat_panel.width() / 2), 12)
        self.assertLess(abs(box.geometry().center().y() - chat.height() / 2), 95)
        chat.show_threads.click()
        self.assertTrue(chat.sidebar.isVisible())
        self.assertFalse(chat.new_chat.isVisible())
        chat.show_threads.click()
        chat.composer.setFocus()
        QTest.keyClicks(chat.composer, "First message")
        self.app.processEvents()
        self.assertLess(box.geometry().bottom(), chat.height() - 100)
        greeting = chat.transcript.greeting
        bottom = greeting.mapTo(chat.chat_panel, greeting.rect().bottomLeft()).y()
        self.assertGreater(box.y(), bottom)
        self.assertLess(box.y() - bottom, 50)
        QTest.keyClick(chat.composer, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        self.app.processEvents()
        self.assertIn("First message", chat.transcript.toPlainText())
        self.assertGreater(chat.transcript.height(), chat.height() * 0.6)
        self.assertGreater(box.width(), 760)
        self.assertLess(chat.height() - box.geometry().bottom(), 24)

    def test_narrow_first_draft_stays_centered_until_send_and_gives_way_to_activity(self):
        chat = self.show_view("chat")
        chat.resize(420, 600)
        QTest.qWait(30)
        composer = chat.composer
        before = composer.mapTo(chat, composer.rect().topLeft()).y()
        composer.setFocus()
        QTest.keyClicks(composer, "Review this")
        QTest.qWait(30)
        after = composer.mapTo(chat, composer.rect().topLeft()).y()
        self.assertLess(abs(after - before), 65)
        self.assertTrue(chat.transcript.greeting.isVisible())
        self.assertTrue(composer.hasFocus())
        self.assertTrue(chat.send.isEnabled())
        self.assertEqual(chat.chat_scroll.verticalScrollBar().maximum(), 0)
        self.assertFalse(self.backend.calls)
        chat.show_activity.click()
        self.assertFalse(chat.transcript.greeting.isVisible())
        chat.show_activity.click()
        self.assertTrue(chat.transcript.greeting.isVisible())
        self.assertEqual(composer.draft_text(), "Review this")
        QTest.keyClick(composer, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        QTest.qWait(30)
        self.assertFalse(chat.transcript.greeting.isVisible())
        self.assertIn("Review this", chat.transcript.toPlainText())
        self.assertLess(chat.height() - chat.composer_actions.geometry().bottom(), 24)

    def test_unconnected_workspace_keeps_the_draft_and_setup_visible_together(self):
        self.backend.state["providers"] = []
        self.backend.state["default_lead"] = ""
        chat = self.show_view("chat")
        chat.resize(420, 600)
        QTest.qWait(30)
        self.assertLess(chat.composer_actions.geometry().center().y(), 420)
        self.assertIn("draft", chat.composer.placeholderText().lower())
        chat.composer.setFocus()
        QTest.keyClicks(chat.composer, "Keep local")
        QTest.qWait(30)
        self.assertLess(chat.composer_actions.geometry().center().y(), 420)
        self.assertTrue(chat.setup_button.isVisible())
        self.assertFalse(chat.send.isEnabled())
        self.assertEqual(chat.composer.draft_text(), "Keep local")
        self.assertFalse(self.backend.calls)

    def test_first_keystroke_starts_one_local_draft_without_sending(self):
        chat = self.show_view("chat")
        chat.composer.setFocus()
        chat.refresh()
        self.assertFalse(self.backend.state["conversations"])
        QTest.keyClicks(chat.composer, "Retain the first letter")
        self.assertEqual(chat.composer.toPlainText(), "Retain the first letter")
        self.assertEqual(len(self.backend.state["conversations"]), 1)
        self.assertFalse(chat.composer.isReadOnly())
        self.assertTrue(chat.send.isEnabled())
        self.assertFalse(self.backend.calls)

    def test_reopened_wrapped_draft_shows_two_full_lines_after_resize(self):
        from PySide6.QtGui import QTextCursor

        cid = self.backend.create()
        draft = "Compare two offline notes. Check the same two threads. Keep this private."
        self.backend.edit(cid, draft=draft)
        chat = self.show_view("chat", cid)
        composer = chat.composer
        for width in (460, 940, 460):
            with self.subTest(width=width):
                chat.resize(width, 650)
                # Allow the responsive controls and viewport to finish reflowing.
                QTest.qWait(30)
                self.assertEqual(composer.draft_text(), draft)
                cursor = composer.textCursor()
                cursor.movePosition(QTextCursor.MoveOperation.End)
                self.assertTrue(composer.viewport().rect().contains(composer.cursorRect(cursor)))
                self.assertEqual(composer.verticalScrollBar().maximum(), 0)
        self.assertFalse(self.backend.calls)

    def test_message_box_grows_with_draft_and_returns_space_to_the_conversation(self):
        chat = self.show_view("chat", self.backend.create())
        chat.resize(966, 516)
        self.app.processEvents()
        self.assertTrue(chat.transcript.greeting.isVisible())
        self.assertLess(chat.composer_actions.geometry().center().y(), chat.height() * 0.7)
        initial = chat.composer.height()
        chat.composer.setPlainText("one\ntwo\nthree")
        self.app.processEvents()
        self.assertGreater(chat.composer.height(), initial)
        chat.composer.setPlainText("long draft\n" * 80)
        self.app.processEvents()
        self.assertLess(chat.composer.height(), chat.transcript.height())
        chat.composer.clear()
        self.app.processEvents()
        self.assertEqual(chat.composer.height(), initial)

    def test_welcome_offers_provider_setup_and_a_local_draft_without_tools(self):
        self.backend.state["providers"] = []
        self.backend.state["default_lead"] = ""
        chat = self.show_view("chat")
        self.assertFalse(chat.lead.isVisible())
        self.assertTrue(chat.setup_button.isVisible())
        self.assertIn("draft", chat.welcome_title.text())
        chat.show_threads.setChecked(False)
        chat.new_chat.setFocus()
        QTest.keyClick(chat.new_chat, Qt.Key.Key_Space)
        self.assertTrue(chat.composer.hasFocus())
        self.assertFalse(chat.send.isEnabled())
        chat.composer.setPlainText("Draft for later")
        self.assertFalse(chat.lead.isVisible())
        self.assertFalse(chat.route_controls.isVisible())
        self.assertTrue(chat.setup_button.isVisible())
        chat.close()
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Draft for later")
        self.assertEqual(self.backend.calls, [])

    def test_local_draft_shows_lead_only_for_a_choice_or_saved_destination(self):
        providers = self.backend.state["providers"]
        self.backend.state["providers"] = []
        self.backend.state["default_lead"] = ""
        cid = self.backend.create(draft="Unsent local draft")
        chat = self.show_view("chat", cid)
        chat.resize(460, 650)
        self.app.processEvents()
        self.assertFalse(chat.route_controls.isVisible())
        self.assertTrue(chat.setup_button.isVisible())

        self.backend.state["providers"] = [dict(providers[0], error="Missing tool")]
        chat.refresh()
        self.assertFalse(chat.route_controls.isVisible())
        self.backend.state["providers"] = providers
        chat.refresh()
        self.assertTrue(chat.lead.isVisible())
        self.assertTrue(chat.lead.isEnabled())
        self.assertEqual(chat.lead.currentData(), "")
        self.assertFalse(chat.send.isEnabled())

        self.backend.edit(cid, lead="fake")
        self.backend.state["providers"] = []
        chat.refresh()
        self.assertTrue(chat.lead.isVisible())
        self.assertIn("unavailable", chat.lead.currentText())
        self.assertFalse(chat.lead.isEnabled())
        self.assertFalse(chat.send.isEnabled())
        self.assertEqual(chat.composer.toPlainText(), "Unsent local draft")
        self.assertEqual(self.backend.calls, [])

    def test_welcome_reveals_archived_chats_without_opening_or_restoring_them(self):
        archived = self.backend.create(draft="Keep private")
        self.backend.edit(archived, title="Archived work", archived=True)
        chat = self.show_view("chat")
        self.assertEqual(chat.sidebar.empty.text(), "All chats are archived.")
        chat.sidebar.search.setText("Other")
        chat.show_threads.setChecked(False)
        self.assertTrue(chat.browse_archived.isVisible())
        chat.browse_archived.click()
        self.assertTrue(chat.sidebar.search.hasFocus())
        self.assertEqual(chat.sidebar.search.text(), "")
        self.assertTrue(chat.sidebar.archived.isChecked())
        self.assertEqual(chat.sidebar.list.count(), 1)
        self.assertEqual(chat.sidebar.list.item(0).data(ITEM_DATA), archived)
        self.assertIsNone(chat.conversation_id)
        self.assertTrue(self.backend.state["conversations"][0]["archived"])
        self.assertEqual(self.backend.calls, [])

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

    def test_primary_send_stops_if_writable_history_or_pending_draft_cannot_be_checked(self):
        cid = self.backend.create()
        chat = self.show_view("chat", cid)
        chat.composer.setPlainText("Keep this unsaved draft")
        with patch.object(self.backend, "review_history", side_effect=ValueError("History unavailable")):
            chat.send.click()
            self.assertIn("History unavailable", chat.flash.text())
            QTest.keyClick(chat.composer, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
            self.assertIn("History unavailable", chat.flash.text())
        self.assertFalse(self.backend.calls)
        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            chat.send.click()
        self.assertIn("Draft could not be saved", chat.flash.text())
        self.assertEqual(chat.composer.draft_text(), "Keep this unsaved draft")
        self.assertFalse(self.backend.calls)
        chat.send.click()
        self.assertEqual(self.backend.calls, [(cid, "Keep this unsaved draft", "", False)])

    def test_close_keeps_unsaved_draft_until_retried(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Keep until saved")

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            with patch.object(chat, "_confirm", return_value=False) as confirm:
                self.assertFalse(chat.close())
            confirm.assert_called_once()
            self.assertTrue(chat.isVisible())
            self.assertEqual(chat.composer.toPlainText(), "Keep until saved")
            self.assertIn("Draft could not be saved", chat.flash.text())

        self.assertTrue(chat.close())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep until saved")

    def test_close_can_explicitly_discard_a_failed_draft(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, draft="Previously saved")
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Discard only after confirmation")

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")) as save:
            with patch.object(chat, "_confirm", return_value=True):
                self.assertTrue(chat.close())
            self.assertEqual(save.call_count, 1)

        self.assertFalse(chat.isVisible())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Previously saved")

    def test_message_preview_error_returns_to_search_without_opening_empty_page(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        hit = SimpleNamespace(conversation=conversation_id, sequence=42)

        with patch("ui_main.EarlierMessages") as preview:
            preview.return_value.open_error = "History is busy"
            self.assertEqual(chat._open_message_match(hit), "History is busy")
            preview.return_value.exec.assert_not_called()
            preview.return_value.deleteLater.assert_called_once()

    def test_failed_model_save_requires_explicit_discard_on_close(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        chat.model.setText("unsaved-model")
        chat._mark_model_dirty("unsaved-model")

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("busy")) as save:
            with patch.object(chat, "_confirm", side_effect=[False, True]):
                self.assertFalse(chat.close())
                self.assertTrue(chat.isVisible())
                self.assertEqual(chat.model.text(), "unsaved-model")
                self.assertTrue(chat.close())
            self.assertEqual(save.call_count, 2)
        self.assertFalse(chat.isVisible())

    def test_model_save_failure_blocks_send_with_previously_saved_model(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, models={"fake": "old-model"})
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Only send with the provider default")
        chat.model.setText("")
        chat._mark_model_dirty("")

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            chat._send()
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(chat.composer.toPlainText(), "Only send with the provider default")
        self.assertEqual(chat.model.text(), "")
        self.assertIn("Model could not be saved", chat.flash.text())

        chat._send()
        self.assertEqual(self.backend.state["conversations"][0]["models"], {})
        self.assertEqual(self.backend.calls, [(conversation_id, "Only send with the provider default", "", False)])

    def test_inspect_previous_worker_preserves_draft_and_keeps_writes_paused(self):
        original = self.backend.create()
        other = self.backend.create()
        lead = self.backend.add_run(original, status="success")
        worker = self.backend.add_run(original, parent=lead["id"], status="unknown", worker_number=1)
        self.backend.history[original] = [
            dict(worker, role="user", run=worker["id"], text="Update the fixture"),
        ]
        self.backend.state["uncertain_writer"] = worker["id"]
        self.backend.state["writer_details"] = {
            "kind": "worker", "conversation": original, "source_run": worker["id"],
        }
        chat = self.show_view("chat", other)
        chat.composer.setPlainText("Keep my draft")
        self.assertTrue(chat.inspect_writer.isVisible())
        self.assertTrue(chat.writer_run.isVisible())
        chat.writer_run.setFocus()
        QTest.keyClick(chat.writer_run, Qt.Key.Key_Space)
        self.assertEqual(chat.conversation_id, original)
        self.assertEqual(chat._run_transcript.run_id, worker["id"])
        self.assertIn("Update the fixture", chat._run_transcript.transcript.toPlainText())
        self.assertTrue(chat.confirm_writer.isEnabled())
        self.assertEqual(self.backend.calls, [])

        chat._open_thread(other)
        self.assertEqual(chat.composer.toPlainText(), "Keep my draft")
        self.backend.state["runs"].remove(worker)
        chat.inspect_writer.trigger()
        self.assertEqual(chat.conversation_id, other)
        self.assertIsNone(chat._run_transcript)
        self.assertTrue(chat.confirm_writer.isEnabled())

    def test_previous_writer_changed_before_opening_the_transcript(self):
        cid = self.backend.create()
        run = self.backend.add_run(cid, status="unknown")
        self.backend.state["uncertain_writer"] = run["id"]
        self.backend.state["writer_details"] = {"conversation": cid}
        chat = self.show_view("chat", cid)
        self.assertTrue(chat.run_panel.select_run(run["id"]))
        self.assertIn("before retrying", chat.run_panel.details.text())
        self.backend.state["uncertain_writer"] = "replacement"
        chat.inspect_writer.trigger()
        self.assertIsNone(chat._run_transcript)
        self.assertIn("previous writer changed", chat.flash.text())
        self.assertEqual(self.backend.calls, [])

    def test_narrow_pause_notice_keeps_setup_and_run_review_accessible_without_providers(self):
        cid = self.backend.create()
        run = self.backend.add_run(cid, status="unknown")
        self.backend.state["uncertain_writer"] = run["id"]
        self.backend.state["writer_details"] = {"conversation": cid}
        self.backend.state["providers"] = []
        chat = self.show_view("chat", cid)
        chat.resize(320, 650)
        self.app.processEvents()
        self.assertTrue(chat.writer_run.isVisible())
        self.assertTrue(chat.setup_button.isVisible())
        self.assertGreater(chat.setup.width(), chat.writer_run.width())
        self.assertLess(chat.writer_run.geometry().bottom(), chat.setup_button.geometry().top())
        chat.writer_run.click()
        self.assertEqual(chat._run_transcript.run_id, run["id"])
        self.assertEqual(self.backend.calls, [])

    def test_pause_notice_cannot_follow_a_replacement_writer_during_click(self):
        original = self.backend.create()
        other = self.backend.create()
        first = self.backend.add_run(original, status="unknown")
        second = self.backend.add_run(other, status="unknown")
        self.backend.state["uncertain_writer"] = first["id"]
        self.backend.state["writer_details"] = {"conversation": original}
        chat = self.show_view("chat", original)
        chat.composer.setPlainText("Still editing")
        chat.writer_run.pressed.emit()
        self.backend.state["uncertain_writer"] = second["id"]
        self.backend.state["writer_details"] = {"conversation": other}
        chat.refresh()
        chat.writer_run.clicked.emit()
        self.assertIsNone(chat._run_transcript)
        self.assertEqual(chat.conversation_id, original)
        self.assertEqual(chat.composer.toPlainText(), "Still editing")
        self.assertIn("previous writer changed", chat.flash.text())
        self.assertEqual(self.backend.calls, [])
        chat.writer_run.click()
        self.assertEqual(chat._run_transcript.run_id, second["id"])
        self.assertTrue(chat.confirm_writer.isEnabled())

    def test_interrupted_file_edit_inspects_source_but_confirms_only_the_operation(self):
        cid = self.backend.create()
        run = self.backend.add_run(cid, status="success")
        self.backend.state["uncertain_writer"] = "file-operation"
        self.backend.state["writer_details"] = {
            "kind": "file_edit", "conversation": cid, "source_run": run["id"],
        }
        chat = self.show_view("chat", cid)
        self.assertIn("interrupted file edit", chat.setup.text())
        chat.writer_run.click()
        self.assertEqual(chat._run_transcript.run_id, run["id"])
        chat._run_transcript.close()
        with patch.object(chat, "_confirm", return_value=True) as confirm:
            chat.confirm_writer.trigger()
        description = confirm.call_args.args[1]
        self.assertIn("Dockpipe Files", description)
        self.assertIn(f"Source run: {run['id']}", description)
        self.assertNotIn("provider process", description)
        self.assertEqual(self.backend.calls, [("confirm writer stopped", "file-operation")])
        self.assertFalse(chat.inspect_writer.isVisible())
        self.assertFalse(chat.writer_run.isVisible())

    def test_releasing_uncertain_writer_requires_explicit_review(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Write when safe")
        self.assertFalse(chat.confirm_writer.isEnabled())

        self.backend.state["uncertain_writer"] = "previous-run-id"
        chat.refresh()
        self.assertTrue(chat.confirm_writer.isEnabled())
        self.assertFalse(chat.send.isEnabled())
        self.assertIn("Workspace writes are paused", chat.setup.text())

        with patch.object(chat, "_confirm", return_value=False) as confirm:
            chat.confirm_writer.trigger()
            self.assertIn("previous-run-id", confirm.call_args.args[1])
            self.assertIn("have stopped", confirm.call_args.args[1])
            self.assertIn("Provider ID: Unavailable", confirm.call_args.args[1])
            self.assertIn("unable to resume", confirm.call_args.args[1])
            self.assertIn("does not resend", confirm.call_args.args[1])
        self.assertFalse(chat.writer_run.isVisible())
        self.assertEqual(self.backend.calls, [])

        self.backend.state["writer_details"] = {
            "provider": "claude",
            "conversation": conversation_id,
            "started": "2026-12-12T08:00:00Z",
        }
        chat.refresh()
        with patch.object(chat, "_confirm", return_value=True) as confirm:
            chat.confirm_writer.trigger()
        description = confirm.call_args.args[1]
        self.assertIn("Provider ID: claude", description)
        self.assertIn(f"Conversation ID: {conversation_id}", description)
        self.assertIn("Started (UTC): 2026-12-12T08:00:00Z", description)
        self.assertEqual(self.backend.calls, [("confirm writer stopped", "previous-run-id")])
        self.assertFalse(chat.confirm_writer.isEnabled())
        self.assertTrue(chat.send.isEnabled())

    def test_dashboard_switch_during_routing_review_cannot_edit_another_chat(self):
        def switch_chat(*args):
            self.backend.focus(other)
            chat.refresh()
            return True

        for action in ("lead", "dual"):
            with self.subTest(action=action):
                original = self.backend.create(draft="Original")
                other = self.backend.create(draft="Other")
                chat = self.show_view("chat", original)
                with patch.object(chat, "_confirm", side_effect=switch_chat):
                    if action == "lead":
                        chat._change_lead(chat.lead.findData("peer"))
                    else:
                        chat.dual.trigger()
                self.assertEqual(chat.conversation_id, other)
                self.assertEqual(chat.composer.toPlainText(), "Other")
                for saved in self.backend.state["conversations"][-2:]:
                    self.assertEqual(saved["lead"], "fake")
                    self.assertFalse(saved["both"])
                self.assertIn("changed", chat.flash.text())
                self.assertEqual(self.backend.calls, [])

    def test_handoff_rechecks_incoming_lead_settings_and_availability(self):
        cid = self.backend.create(draft="Keep my draft")
        self.backend.edit(cid, models={"peer": "target-model"}, reasoning={"peer": "medium"})
        self.backend.read_thread = "private-thread"
        chat = self.show_view("chat", cid)

        def change_model(title, description, action):
            self.assertIn("target-model", description)
            self.assertIn("medium", description)
            self.assertIn("Read-only · Saved thread", description)
            self.assertIn("Writable · No saved thread", description)
            self.assertNotIn("private-thread", description)
            self.assertNotIn("Keep my draft", description)
            self.backend.edit(cid, models={"peer": "replacement"})
            return True

        def remove_provider(*args):
            self.backend.state["providers"][1]["error"] = "Tool unavailable"
            return True

        for change in (change_model, remove_provider):
            with patch.object(chat, "_confirm", side_effect=change):
                chat._change_lead(chat.lead.findData("peer"))
            self.assertEqual(chat._conversation()["lead"], "fake")
            self.assertIn("changed", chat.flash.text())
            self.assertEqual(chat.composer.draft_text(), "Keep my draft")
            self.assertFalse(self.backend.calls)

    def test_lead_handoff_keeps_pending_text_without_prior_selection_or_history(self):
        cid = self.backend.create(draft="Original lead only")
        chat = self.show_view("chat", cid)
        chat.composer.selectAll()
        chat.composer.insertPlainText("Current unsaved text")
        chat.composer.selectAll()
        chat.composer.insertPlainText("Discarded version")
        chat.composer.undo()
        chat.composer.selectAll()
        document = chat.composer.document()
        with patch.object(chat, "_confirm", return_value=False):
            chat._change_lead(chat.lead.findData("peer"))
        self.assertTrue(document.isUndoAvailable())
        self.assertTrue(document.isRedoAvailable())
        self.assertTrue(chat.composer.textCursor().hasSelection())
        self.assertTrue(chat._draft_pending)

        with patch.object(chat, "_confirm", return_value=True):
            chat._change_lead(chat.lead.findData("peer"))
        self.assertEqual(chat.lead.currentData(), "peer")
        self.assertFalse(chat.composer.textCursor().hasSelection())
        self.assertFalse(document.isUndoAvailable())
        self.assertFalse(document.isRedoAvailable())
        self.assertEqual(chat.composer.draft_text(), "Current unsaved text")
        self.assertTrue(chat._save_draft())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Current unsaved text")
        self.assertFalse(self.backend.calls)

    def test_failed_model_save_blocks_thread_switch_and_lead_handoff(self):
        original = self.backend.create()
        other = self.backend.create()
        chat = self.show_view("chat", original)
        chat.composer.insertPlainText("Current task")
        chat.composer.selectAll()
        self.assertTrue(chat._save_draft())
        chat.model.setText("unsaved-model")
        chat._mark_model_dirty("unsaved-model")
        next_lead = chat.lead.findData("peer")

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            chat._open_thread(other)
            self.assertEqual(chat.conversation_id, original)
            self.assertEqual(chat.model.text(), "unsaved-model")
            with patch.object(chat, "_confirm", return_value=True):
                chat._change_lead(next_lead)
            self.assertEqual(chat.lead.currentData(), "fake")
            self.assertEqual(chat.model.text(), "unsaved-model")
            self.assertTrue(chat.composer.document().isUndoAvailable())
            self.assertTrue(chat.composer.textCursor().hasSelection())
            self.assertIn("Model could not be saved", chat.flash.text())

        with patch.object(chat, "_confirm", return_value=True):
            chat._change_lead(next_lead)
        self.assertEqual(chat.lead.currentData(), "peer")
        self.assertEqual(self.backend.state["conversations"][0]["models"], {"fake": "unsaved-model"})

    def test_read_only_prompt_and_reply_are_distinct_from_writable_history(self):
        cid = self.backend.create()
        self.backend.history[cid] = [
            {"role": "user", "text": "Inspect", "provider": "fake", "source": "prompt", "read_only": True},
            {"role": "assistant", "text": "Found", "provider": "fake", "source": "prompt", "read_only": True},
            {"role": "user", "text": "Change", "provider": "fake", "source": "prompt", "read_only": False},
        ]
        chat = self.show_view("chat", cid)
        text = chat.transcript.toPlainText()
        self.assertIn("You · To Fake provider · Read-only", text)
        self.assertIn("Fake provider · Read-only\nFound", text)
        self.assertIn("You · To Fake provider\nChange", text)

    def test_only_confirmed_unsent_prompts_lose_the_recipient_heading(self):
        cid = self.backend.create()
        messages = [
            {"role": "user", "text": "Edit", "provider": "fake", "source": "prompt", "read_only": False},
            {"role": "user", "text": "Inspect", "provider": "fake", "source": "prompt", "read_only": True},
        ]
        self.backend.history[cid] = messages
        chat = self.show_view("chat", cid)
        self.assertNotIn("Not sent", chat.transcript.toPlainText())

        self.backend.history[cid] = [dict(messages[0], source="unsent_prompt"), messages[1]]
        chat.refresh()
        text = chat.transcript.toPlainText()
        self.assertIn("Not sent · Fake provider\nEdit", text)
        self.assertIn("You · To Fake provider · Read-only\nInspect", text)
        self.assertEqual(text.count("Not sent"), 1)
        self.assertFalse(self.backend.calls)

    def test_read_only_recovery_tracks_provider_availability_and_selected_run(self):
        cid = self.backend.create(draft="Leave this here")
        failed = self.backend.add_run(cid, provider="peer", status="failure", source="prompt", read_only=True)
        success = self.backend.add_run(cid, status="success", source="prompt", read_only=True)
        chat = self.show_view("chat", cid)
        panel = chat.run_panel
        panel.select_run(failed["id"])
        self.assertIn("make it the lead", panel.details.text())
        peer = self.backend.state["providers"][1]
        peer["capabilities"].remove("read_only")
        chat.refresh()
        self.assertIn("no longer offers read-only", panel.details.text())
        self.backend.state["providers"].remove(peer)
        chat.refresh()
        self.assertIn("Provider setup", panel.details.text())
        self.assertNotIn("Send read-only", panel.details.text())
        panel.select_run(success["id"])
        self.assertFalse(panel.details.text())
        self.assertEqual(chat.composer.draft_text(), "Leave this here")
        self.assertEqual(self.backend.calls, [])

    def test_failed_prompt_retry_cannot_follow_a_changed_activity_selection(self):
        cid = self.backend.create(draft="Keep private")
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        failed = self.backend.add_run(cid, status="failure", source="prompt", read_only=True)
        other = self.backend.add_run(cid, status="success", source="prompt", read_only=False)
        chat = self.show_view("chat", cid)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        panel.select_run(failed["id"])
        self.assertTrue(panel.retry_text.isVisible())
        with patch("ui_main.confirm_text") as confirm:
            QTest.mousePress(panel.retry_text, Qt.MouseButton.LeftButton)
            self.assertTrue(panel.retry_text.isDown())
            panel.select_run(other["id"])
            self.assertFalse(panel.retry_text.isVisible())
            panel.select_run(failed["id"])
            QTest.mouseRelease(panel.retry_text, Qt.MouseButton.LeftButton)
            confirm.assert_not_called()

        target = self.backend.read_only_target(cid)
        target.source_draft = target.draft
        target.draft = "Only this text"

        def change_selection(*args):
            panel.select_run(other["id"])
            return True

        with (
            patch.object(self.backend, "read_only_target", return_value=target),
            patch("ui_main.confirm_text", side_effect=change_selection) as confirm,
        ):
            panel.retry_text.setFocus()
            QTest.keyClick(panel.retry_text, Qt.Key.Key_Space)
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[3], "Only this text")
        self.assertFalse(self.backend.calls)
        self.assertEqual(chat.composer.draft_text(), "Keep private")

    def test_ordinary_read_only_send_reviews_history_and_rechecks_output_choice(self):
        cid = self.backend.create(draft="Inspect only")
        chat = self.show_view("chat", cid)
        self.assertFalse(chat.read_only_action.isVisible())
        self.backend.state["providers"][0]["capabilities"].extend(["read_only", "terminal_output"])
        self.backend.edit(cid, both=True)
        chat.refresh()
        self.assertTrue(chat.read_only_action.isVisible())
        self.assertTrue(chat.read_only_action.isEnabled())
        self.assertFalse(chat.send_read_only.isVisible())

        def change_capture(*args):
            chat.capture_output.setChecked(True)
            return True

        with patch("ui_main.confirm_text", side_effect=change_capture):
            chat.read_only_action.trigger()
        self.assertFalse(self.backend.calls)
        chat.capture_output.setChecked(False)
        with patch("ui_main.confirm_text", return_value=False) as confirm:
            chat.read_only_action.trigger()
        self.assertIn("New read-only thread", confirm.call_args.args[2])
        self.assertIn("Workspace · /workspaces/sample", confirm.call_args.args[2])
        self.assertEqual(confirm.call_args.args[3], "Inspect only")
        self.assertFalse(self.backend.calls)
        self.backend.read_thread = "existing-thread"
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            chat.read_only_action.trigger()
        self.assertIn("existing-thread", confirm.call_args.args[2])
        self.assertEqual(self.backend.read_only_calls, [cid])
        self.assertEqual(self.backend.calls, [(cid, "Inspect only", "", False)])

    def test_held_read_only_and_comparison_buttons_recheck_message_before_review(self):
        cid = self.backend.create(draft="First draft")
        self.backend.edit(cid, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.state["uncertain_writer"] = "previous-run-id"
        chat = self.show_view("chat", cid)
        for button in (chat.send_read_only, chat.broadcast):
            with self.subTest(button=button.text()), patch("ui_main.confirm_text", return_value=False) as review:
                self.assertTrue(button.isEnabled())
                QTest.mousePress(button, Qt.MouseButton.LeftButton)
                self.assertTrue(button.isDown())
                chat.composer.insertPlainText("New text ")
                QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
                review.assert_not_called()
                self.assertIn("Review the message", chat.flash.text())
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
                review.assert_called_once()
        self.assertFalse(self.backend.calls)

    def test_single_ready_lead_can_send_read_only_while_writes_are_paused(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"] = self.backend.state["providers"][:1]
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.state["uncertain_writer"] = "previous-run-id"
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Review the workspace")

        self.assertFalse(chat.send.isEnabled())
        self.assertFalse(chat.broadcast.isEnabled())
        self.assertTrue(chat.send_read_only.isEnabled())
        with patch("ui_main.confirm_text", return_value=False):
            chat.send_read_only.click()
        self.assertEqual(self.backend.calls, [])

        with patch("ui_main.confirm_text", return_value=True) as confirm:
            chat.send_read_only.click()
        self.assertEqual(confirm.call_args.args[3], "Review the workspace")
        self.assertEqual(self.backend.read_only_calls, [conversation_id])
        self.assertEqual(chat.composer.toPlainText(), "")

    def test_active_writer_in_another_chat_enables_read_only_send(self):
        writer_chat = self.backend.create()
        read_chat = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        writer = self.backend.add_run(writer_chat)
        self.backend.state["active_writer"] = writer["id"]
        chat = self.show_view("chat", read_chat)
        chat.composer.setPlainText("Inspect without writes")

        self.assertFalse(chat.send.isEnabled())
        self.assertTrue(chat.send_read_only.isEnabled())
        self.assertIn("Workspace writes are in use", chat.setup.text())
        self.assertFalse(chat.confirm_writer.isEnabled())

        def finish_writer(*args):
            writer["status"] = "success"
            self.backend.state["active_writer"] = ""
            chat.refresh()
            self.assertFalse(chat.send_read_only.isEnabled())
            return True

        with patch("ui_main.confirm_text", side_effect=finish_writer):
            chat.send_read_only.click()
        self.assertEqual(self.backend.read_only_calls, [read_chat])

    def test_fully_rejected_broadcast_preserves_unsent_draft(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Unsent prompt")

        with patch.object(self.backend, "send", side_effect=ValueError("Neither provider started.")):
            with patch("ui_main.confirm_text", return_value=True):
                chat._broadcast()

        self.assertEqual(chat.composer.toPlainText(), "Unsent prompt")
        self.assertFalse(chat._draft_pending)
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Unsent prompt")
        self.assertIn("Neither provider started", chat.flash.text())
        self.assertTrue(chat._save_draft())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Unsent prompt")

    def test_partial_broadcast_clears_dispatched_draft_and_shows_activity(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Shared prompt pending draft save")

        def partial_start(identity, *_args, **_kwargs):
            self.backend.edit(identity, draft="")
            self.backend.add_run(identity)
            raise PartialStartError("Fake provider started. Peer provider did not start.")

        with patch.object(self.backend, "send", side_effect=partial_start):
            with patch("ui_main.confirm_text", return_value=True):
                chat._broadcast()

        self.assertEqual(chat.composer.toPlainText(), "")
        self.assertFalse(chat._draft_timer.isActive())
        self.assertFalse(chat._draft_pending)
        self.assertTrue(chat.show_activity.isChecked())
        self.assertIn("Peer provider did not start", chat.flash.text())
        self.assertTrue(chat._save_draft())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "")

    def test_side_view_keeps_routing_visible_and_restores_wide_chat_list(self):
        origin = self.backend.create(draft="Keep this")
        other = self.backend.create()
        chat = self.show_view("chat", origin)
        chat.resize(566, 489)
        self.app.processEvents()
        self.assertFalse(chat.sidebar.isVisible())
        self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
        self.assertTrue(chat.model.isVisible())
        self.assertEqual(chat.composer.toPlainText(), "Keep this")

        chat._focus_search()
        chat.resize(580, 489)
        self.app.processEvents()
        self.assertTrue(chat.sidebar.search.hasFocus())
        chat.sidebar.opened.emit(other)
        self.assertEqual(chat.conversation_id, other)
        self.assertFalse(chat.sidebar.isVisible())
        chat.resize(966, 489)
        self.app.processEvents()
        self.assertTrue(chat.sidebar.isVisible())

    def test_narrow_tool_split_keeps_model_and_output_consent_visible(self):
        provider = self.backend.state["providers"][0]
        provider["capabilities"].extend(["read_only", "terminal_output"])
        provider["inspect"] = ["models"]
        chat = self.show_view("chat", self.backend.create(draft="Keep this"))
        self.assertFalse(chat.capture_output.isChecked())
        self.assertFalse(chat.capture_output.isVisible())
        chat.capture_action.trigger()
        for width in (566, 460, 380, 600):
            with self.subTest(width=width):
                chat.resize(width, 489)
                self.app.processEvents()
                self.app.processEvents()
                self.assertTrue(chat.capture_output.isVisible())
                self.assertTrue(chat.capture_output.isChecked())
                self.assertIn("may contain sensitive text", chat.capture_output.text())
                self.assertGreaterEqual(chat.capture_output.width(), chat.capture_output.minimumSizeHint().width())
                self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
                self.assertEqual(chat.chat_scroll.verticalScrollBar().maximum(), 0)
                self.assertTrue(chat.browse_models.isVisible())
                self.assertGreater(chat.model.width(), 150)
                self.assertEqual(chat.lead.y() < chat.model.y(), width < 510)
                self.assertEqual(chat.composer.toPlainText(), "Keep this")
                self.assertLess(chat.send.mapTo(chat, chat.send.rect().bottomRight()).y(), chat.height())

    def test_split_fork_shows_full_send_choices_and_capture_notice_at_large_sizes(self):
        original = self.app.font()
        self.addCleanup(self.app.setFont, original)
        for provider, name in zip(self.backend.state["providers"], ("Codex", "Claude")):
            provider["name"] = name
            provider["capabilities"].extend(["read_only", "terminal_output"])
            provider["inspect"] = ["models"]
        cid = self.backend.create(draft="Keep my fork draft")
        self.backend.edit(cid, both=True, native_fork_provider="fake", native_fork_mode="read_only")
        for size in (14, 18, 10):
            font = self.app.font()
            font.setPointSize(size)
            self.app.setFont(font)
            chat = self.show_view("chat", cid)
            chat.capture_action.trigger()
            for width in (380, 540, 810, 420):
                with self.subTest(size=size, width=width):
                    chat.resize(width, 620)
                    QTest.qWait(30)
                    self.assertEqual(chat.width(), width)
                    for button in (chat.send, chat.send_read_only, chat.broadcast, chat.capture_output):
                        self.assertTrue(button.isVisible())
                        self.assertGreaterEqual(button.width(), button.minimumSizeHint().width(), button.text())
                        self.assertGreaterEqual(button.height(), button.minimumSizeHint().height(), button.text())
                        self.assertTrue(chat.rect().contains(button.mapTo(chat, button.rect().bottomRight())))
                    self.assertEqual(" ".join(chat.send.text().split()), "Send (separate history)…")
                    self.assertIn("may contain sensitive text", " ".join(chat.capture_output.text().split()))
                    self.assertTrue(chat.capture_output.isChecked())
                    self.assertEqual(chat.composer.toPlainText(), "Keep my fork draft")
                    self.assertEqual(chat.lead.currentData(), "fake")
            chat.close()
        self.assertFalse(self.backend.calls)

    def test_short_split_preserves_full_send_choices_and_draft_when_browsing_history(self):
        provider = self.backend.state["providers"][0]
        provider["capabilities"].extend(["read_only", "terminal_output"])
        provider["inspect"] = ["models"]
        draft = "Review a long draft\n" * 25
        cid = self.backend.create(draft=draft)
        self.backend.edit(cid, both=True, native_fork_provider="fake", native_fork_mode="read_only")
        chat = self.show_view("chat", cid)
        chat.capture_action.trigger()
        for width, height in ((380, 580), (380, 380), (966, 516), (380, 380)):
            with self.subTest(width=width, height=height):
                chat.resize(width, height)
                QTest.qWait(20)
                self.assertEqual((chat.width(), chat.height()), (width, height))
                for control in (chat.capture_output, chat.model, chat.broadcast, chat.send_read_only, chat.send):
                    self.assertTrue(control.isVisible())
                    self.assertTrue(chat.rect().contains(control.mapTo(chat, control.rect().topLeft())))
                    self.assertTrue(chat.rect().contains(control.mapTo(chat, control.rect().bottomRight())))
                self.assertIn("separate history", chat.send.text())
                self.assertEqual(chat.composer.toPlainText(), draft)
        chat._focus_search()
        QTest.qWait(20)
        self.assertTrue(chat.sidebar.search.hasFocus())
        self.assertGreater(chat.sidebar.width(), 320)
        self.assertFalse(chat.send.isVisible())
        QTest.keyClick(chat.sidebar.search, Qt.Key.Key_Escape)
        self.assertFalse(chat.sidebar.isVisible())
        self.assertTrue(chat.composer.hasFocus())
        self.assertTrue(chat.capture_output.isChecked())
        self.assertEqual(chat.composer.toPlainText(), draft)
        self.assertFalse(self.backend.calls)

    def test_narrow_history_keeps_stop_available_and_yields_to_a_new_request(self):
        cid = self.backend.create(draft="Pending")
        run = self.backend.add_run(cid)
        chat = self.show_view("chat", cid)
        chat.resize(380, 380)
        chat._focus_search()
        QTest.qWait(20)
        self.assertTrue(chat.sidebar.isVisible())
        self.assertTrue(chat.stop.isVisible())
        self.assertTrue(chat.rect().contains(chat.stop.mapTo(chat, chat.stop.rect().bottomRight())))
        run.update(status="approval", approval_id="review")
        chat.refresh()
        QTest.qWait(30)
        self.assertFalse(chat.sidebar.isVisible())
        self.assertTrue(chat.run_panel.review.isVisible())
        self.assertTrue(chat.stop.isVisible())
        self.assertEqual(chat.composer.toPlainText(), "Pending")
        self.assertFalse(self.backend.answers)
        self.assertFalse(self.backend.calls)

    def test_side_view_preserves_hidden_list_and_closes_after_new_chat(self):
        chat = self.show_view("chat", self.backend.create())
        chat.show_threads.setChecked(False)
        chat.resize(566, 489)
        chat.show_threads.click()
        self.assertTrue(chat.sidebar.isVisible())
        chat.sidebar.create.emit()
        self.assertTrue(chat.composer.hasFocus())
        self.assertFalse(chat.sidebar.isVisible())
        chat.resize(966, 489)
        self.app.processEvents()
        self.assertFalse(chat.show_threads.isChecked())
        self.assertFalse(chat.sidebar.isVisible())

    def test_setup_text_does_not_push_the_composer_out_of_a_compact_chat(self):
        identity = self.backend.create()
        chat = self.show_view("chat", identity)
        chat.resize(966, 489)
        chat.setup.setText("This conversation keeps the selected model and effort.")
        chat.setup.show()
        self.app.processEvents()
        self.assertEqual(chat.chat_scroll.verticalScrollBar().maximum(), 0)
        composer_bottom = chat.composer.mapTo(chat, chat.composer.rect().bottomRight()).y()
        self.assertLess(composer_bottom, chat.send.mapTo(chat, chat.send.rect().topLeft()).y())

    def test_new_worker_request_scrolls_into_view_once_without_answering(self):
        identity = self.backend.create(draft="Keep this")
        self.backend.edit(identity, both=True)
        self.backend.state["providers"][0]["inspect"] = ["models"]
        parent = self.backend.add_run(identity)
        chat = self.show_view("chat", identity)
        chat.resize(380, 380)
        chat.show_activity.setChecked(True)
        chat.show_activity.setFocus()
        self.app.processEvents()
        panel = chat.run_panel
        viewport = chat.chat_scroll.viewport()
        scroll = chat.chat_scroll.verticalScrollBar()

        for status, action in (("approval", panel.review), ("question", panel.answer_button)):
            with self.subTest(status=status):
                worker = self.backend.add_run(
                    identity, provider="peer", parent=parent["id"], status=status,
                    approval_id="request" if status == "approval" else "",
                    question_id="question" if status == "question" else "",
                    rate_limit_reached=True,
                )
                chat.refresh()
                QTest.qWait(30)
                self.assertEqual(panel._selected_run()["id"], worker["id"])
                self.assertIn("account limit", panel.details.text())
                self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
                self.assertGreater(scroll.value(), 0)
                for button in (panel.delegate_button, action, panel.stop, panel.stop_tree):
                    self.assertTrue(button.isVisible())
                    self.assertTrue(viewport.rect().contains(button.mapTo(viewport, button.rect().topLeft())))
                    self.assertTrue(viewport.rect().contains(button.mapTo(viewport, button.rect().bottomRight())))
                self.assertTrue(chat.show_activity.hasFocus())
                self.assertTrue(chat.stop.isVisible())
                self.assertEqual(chat.composer.toPlainText(), "Keep this")
                scroll.setValue(0)
                chat.refresh()
                QTest.qWait(30)
                self.assertEqual(scroll.value(), 0)
                self.assertFalse(self.backend.answers)
                self.assertFalse(self.backend.calls)
                chat.resize(650, 620)
                QTest.qWait(20)
                chat.resize(380, 380)
                QTest.qWait(30)
                self.assertTrue(viewport.rect().contains(action.mapTo(viewport, action.rect().bottomRight())))
                scroll.setValue(0)

    def test_large_text_worker_decision_keeps_stop_controls_and_wrapped_usage_reachable(self):
        original = self.app.font()
        enlarged = self.app.font()
        if original.pixelSize() > 0:
            enlarged.setPixelSize(round(original.pixelSize() * 1.25))
        else:
            enlarged.setPointSizeF(original.pointSizeF() * 1.25)
        self.app.setFont(enlarged)
        self.addCleanup(self.app.setFont, original)
        identity = self.backend.create(draft="Keep this")
        self.backend.edit(identity, both=True)
        parent = self.backend.add_run(identity)
        chat = self.show_view("chat", identity)
        chat.resize(380, 380)
        chat.show_activity.setChecked(True)
        self.app.processEvents()
        self.backend.add_run(
            identity, provider="peer", parent=parent["id"], status="question",
            question_id="question", worker_number=8, rate_limit_reached=True,
            input=110000, output=12345, run_tokens=1234567, cached_input=84256,
            reasoning_output=5555, context_window=128000, has_command_output=True,
        )
        chat.refresh()
        QTest.qWait(30)
        panel = chat.run_panel
        viewport = chat.chat_scroll.viewport()
        self.assertEqual(chat.chat_scroll.horizontalScrollBar().maximum(), 0)
        for button in (panel.answer_button, panel.stop, panel.stop_tree):
            self.assertTrue(button.isVisible())
            self.assertTrue(viewport.rect().contains(button.mapTo(viewport, button.rect().bottomRight())))
        scroll = chat.chat_scroll.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        label = panel.token_details
        self.assertIn("1,234,567", label.text())
        self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))
        output = panel.command_output
        self.assertTrue(output.isVisible())
        self.assertTrue(viewport.rect().contains(output.mapTo(viewport, output.rect().topLeft())))
        self.assertEqual(chat.composer.toPlainText(), "Keep this")
        self.assertFalse(self.backend.answers)

    def test_run_transcript_answers_its_worker_without_moving_activity(self):
        identity = self.backend.create(draft="Unsent")
        worker = self.backend.add_run(
            identity, parent="lead", worker_number=1, status="question",
            question_id="same", question_text="Which example?", question_options=[],
        )
        chat = self.show_view("chat", identity)
        chat._open_run_transcript(worker["id"])
        transcript = chat._run_transcript
        self.assertTrue(transcript.request_button.isVisible())
        self.assertEqual(transcript.request_button.text(), "Answer question…")
        sibling = self.backend.add_run(
            identity, parent="lead", worker_number=2, status="question",
            question_id="same", question_text="Which directory?", question_options=[],
        )
        chat.refresh()
        self.assertEqual(chat.run_panel.selected_run_id(), sibling["id"])
        before_send = []

        def answer():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.editor.setPlainText("The first example.")
                dialog.review_button.click()
                before_send.append(list(self.backend.answers))
                dialog.send_button.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, answer)
        transcript.request_button.click()
        self.assertEqual(before_send, [[]])
        self.assertEqual(self.backend.answers, [(worker["id"], "same", "", "The first example.")])
        self.assertEqual(chat.run_panel.selected_run_id(), sibling["id"])
        self.assertTrue(transcript.isVisible())
        self.assertEqual(chat.composer.toPlainText(), "Unsent")

    def test_run_transcript_rejects_a_held_click_on_a_replaced_request(self):
        identity = self.backend.create()
        run = self.backend.add_run(identity, status="approval", approval_id="first")
        chat = self.show_view("chat", identity)
        chat._open_run_transcript(run["id"])
        button = chat._run_transcript.request_button
        self.assertEqual(button.text(), "Review decision…")
        self.assertFalse(button.autoDefault())
        with patch.object(chat.run_panel, "_review") as review:
            button.pressed.emit()
            run["approval_id"] = "second"
            chat.refresh()
            button.clicked.emit()
            review.assert_not_called()
            button.click()
            review.assert_called_once()
        run.update(status="running", approval_id=None)
        chat.refresh()
        self.assertFalse(button.isVisible())
        self.assertFalse(self.backend.calls)

    def test_run_transcript_stays_with_one_worker_across_another_request(self):
        identity = self.backend.create(draft="Unsent")
        other = self.backend.create()
        parent = self.backend.add_run(identity)
        worker = self.backend.add_run(
            identity, parent=parent["id"], provider="peer", worker_number=1, read_only=True,
            requested_model="task-model", requested_reasoning="high",
        )
        rows = self.backend.history[identity] = [
            dict(worker, role="user", run=worker["id"], text="Inspect the layout"),
            dict(parent, role="assistant", run=parent["id"], text="Private lead text"),
        ]
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        panel.select_run(worker["id"])
        panel.runs.itemActivated.emit(panel.runs.currentItem(), 0)
        dialog = chat._run_transcript
        self.assertTrue(dialog.isVisible())
        self.assertIn("Worker 1", dialog.heading.text())
        self.assertIn("Read-only", dialog.scope.text())
        self.assertIn("Requested model · task-model", dialog.scope.text())
        self.assertIn("Requested reasoning · high", dialog.scope.text())
        self.assertIn("Inspect the layout", dialog.transcript.toPlainText())
        self.assertNotIn("Private lead text", dialog.transcript.toPlainText())

        QTest.mousePress(dialog.stop_worker, Qt.MouseButton.LeftButton)
        sibling = self.backend.add_run(
            identity, parent=parent["id"], status="question", question_id="request", worker_number=2,
        )
        rows.append(dict(sibling, role="assistant", run=sibling["id"], text="Sibling output"))
        rows.append(dict(worker, role="assistant", run=worker["id"], text="Partial update"))
        chat.refresh()
        self.assertEqual(panel.selected_run_id(), sibling["id"])
        self.assertEqual(dialog.run_id, worker["id"])
        self.assertIn("Partial update", dialog.transcript.toPlainText())
        self.assertNotIn("Sibling output", dialog.transcript.toPlainText())
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertFalse(self.backend.calls)
        QTest.mouseRelease(dialog.stop_worker, Qt.MouseButton.LeftButton)
        self.assertEqual(self.backend.calls, [("cancel", worker["id"])])
        chat._open_thread(other)
        dialog.stop_worker.click()
        self.assertEqual(self.backend.calls, [("cancel", worker["id"])])
        self.assertIsNone(chat._run_transcript)
        self.assertFalse(dialog.isVisible())

    def test_run_transcript_returns_to_the_worker_in_activity(self):
        identity = self.backend.create(draft="Unsent")
        lead = self.backend.add_run(identity)
        worker = self.backend.add_run(identity, parent=lead["id"], read_only=0)
        chat = self.show_view("chat", identity)
        chat._open_run_transcript(worker["id"])
        dialog = chat._run_transcript
        self.assertIn("Workspace write", dialog.scope.text())
        self.assertFalse(dialog.stop_worker.autoDefault())
        for status in ("running", "question", "approval", "cancelling", "success", "cancelled", "failure"):
            worker["status"] = status
            chat.refresh()
            self.assertEqual(dialog.stop_worker.isVisible(), status in ("running", "question", "approval"))
        dialog.stop_worker.click()
        chat.run_panel.select_run(lead["id"])
        chat.show_activity.setChecked(False)
        dialog.show_activity.click()
        self.assertIsNone(chat._run_transcript)
        self.assertTrue(chat.show_activity.isChecked())
        self.assertEqual(chat.run_panel.selected_run_id(), worker["id"])
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertFalse(self.backend.calls)

    def test_run_transcript_closes_when_its_run_disappears(self):
        identity = self.backend.create()
        self.backend.add_run(identity)
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        chat.view_run.trigger()
        self.assertTrue(chat._run_transcript.isVisible())
        self.assertTrue(chat._run_transcript.stop_worker.isHidden())
        chat._run_transcript.stop_worker.click()
        self.assertFalse(self.backend.calls)
        self.backend.state["runs"].clear()
        chat.refresh()
        self.assertIsNone(chat._run_transcript)
        self.assertIn("deleted", chat.flash.text())

    def test_next_request_cycles_only_current_pending_runs_without_deciding(self):
        identity = self.backend.create(draft="Unsent")
        self.backend.edit(identity, both=True)
        lead = self.backend.add_run(identity)
        first = self.backend.add_run(identity, parent=lead["id"], status="approval", approval_id="same")
        self.backend.add_run(identity, status="success")
        second = self.backend.add_run(
            identity, parent=lead["id"], provider="peer", status="question", question_id="same",
        )
        other = self.backend.create()
        self.backend.add_run(other, status="approval", approval_id="same")
        chat = self.show_view("chat", identity)
        panel = chat.run_panel
        self.assertEqual(panel.next_request.text(), "Next request")
        self.assertEqual(panel._selected_run()["id"], first["id"])
        for target in (second, first, second):
            panel.next_request.click()
            chat.refresh()
            self.assertEqual(panel._selected_run()["id"], target["id"])
        second["status"] = "success"
        chat.refresh()
        self.assertEqual(panel.next_request.text(), "Find request")
        panel.select_run(lead["id"])
        panel.next_request.click()
        self.assertEqual(panel._selected_run()["id"], first["id"])
        panel.suspend_requests()
        self.assertFalse(panel.next_request.isEnabled())
        first["status"] = "running"
        chat.refresh()
        self.assertFalse(panel.next_request.isVisible())
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.backend.answers)
        self.assertEqual(chat.composer.toPlainText(), "Unsent")

    def test_held_request_button_cannot_open_a_replacement_request(self):
        identity = self.backend.create()
        first = self.backend.add_run(identity, status="approval", approval_id="same")
        chat = self.show_view("chat", identity)
        panel = chat.run_panel
        with patch.object(panel, "_review") as review:
            panel.review.pressed.emit()
            second = self.backend.add_run(identity, status="approval", approval_id="same")
            chat.refresh()
            self.assertEqual(panel._selected_run()["id"], second["id"])
            panel.review.clicked.emit()
            review.assert_not_called()
            panel.review.click()
            review.assert_called_once()
        first.update(status="question", question_id="old")
        chat.refresh()
        with patch.object(panel, "_answer_question") as answer:
            panel.answer_button.pressed.emit()
            first["question_id"] = "new"
            chat.refresh()
            panel.answer_button.clicked.emit()
            answer.assert_not_called()
            panel.answer_button.click()
            answer.assert_called_once()
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.backend.answers)

    def test_compact_worker_rows_retain_identity_usage_and_selection(self):
        identity = self.backend.create()
        self.backend.edit(identity, both=True)
        lead = self.backend.add_run(identity)
        worker = self.backend.add_run(
            identity, parent=lead["id"], provider="peer", worker_number=2,
            input=123, output=456, cost_usd_micros=1234, status="approval", approval_id="pending",
        )
        chat = self.show_view("chat", identity)
        panel = chat.run_panel
        for width in (380, 1000, 380):
            # First let the host collapse the wide conversation list.
            chat.resize(566, 480)
            QTest.qWait(30)
            chat.resize(width, 480)
            QTest.qWait(30)
            self.assertEqual(chat.width(), width)
            self.assertEqual(panel._selected_run()["id"], worker["id"])
            self.assertEqual(panel.runs.horizontalScrollBar().maximum(), 0)
            row = panel.runs.currentItem()
            self.assertIn("Peer provider · Worker 2", row.text(0))
            if width == 380:
                self.assertTrue(panel.runs.isHeaderHidden())
                self.assertIn("Decision needed", row.text(0))
                self.assertIn("123", row.text(0))
                self.assertIn("456", row.text(0))
                self.assertIn("Cost (USD) · $0.001234", row.text(0))
            else:
                self.assertFalse(panel.runs.isHeaderHidden())
                self.assertNotIn("\n", row.text(0))
                self.assertEqual(row.text(3), "$0.001234")

    def test_embedded_approval_keeps_actions_separate_and_stop_visible(self):
        identity = self.backend.create()
        self.backend.add_run(identity, status="approval", approval_id="request")
        chat = self.show_view("chat", identity)
        panel = chat.run_panel
        for height in (489, 380):
            chat.resize(966, height)
            self.app.processEvents()
            self.assertEqual(chat.height(), height)
            self.assertTrue(panel.review.isVisible())
            self.assertLess(panel.runs.geometry().bottom(), panel.details.geometry().top())
            self.assertLess(panel.details.geometry().bottom(), panel.review.geometry().top())
            self.assertTrue(chat.stop.isVisible())
            self.assertLess(chat.stop.mapTo(chat, chat.stop.rect().bottomRight()).y(), height)

        scroll = chat.chat_scroll.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        stop_position = chat.stop.mapTo(chat, chat.stop.rect().topLeft())
        scroll.setValue(scroll.maximum())
        self.app.processEvents()
        self.assertEqual(chat.stop.mapTo(chat, chat.stop.rect().topLeft()), stop_position)
        self.assertLess(chat.composer.mapTo(chat, chat.composer.rect().bottomRight()).y(), stop_position.y())

    def test_question_preserves_long_internal_spaces_and_reveals_line_edges(self):
        from ui_question import _inspectable_text

        answer = "left" + " " * 50000 + "right"
        self.assertEqual(_inspectable_text(answer), "")
        self.assertEqual(_inspectable_text(" " + answer + " "), r"\u0020" + answer + r"\u0020")

    def test_streamed_inline_delimiter_clears_previous_fence_state(self):
        cid = self.backend.create()
        marker = "`" * 3
        self.backend.history[cid] = [{"role": "assistant", "provider": "fake", "text": marker + "example"}]
        transcript = self.show_view("chat", cid).transcript
        document = transcript.document()
        cursor = document.find("example")
        transcript._replies.rehighlight()
        self.assertEqual(cursor.block().userState(), 3)
        cursor.insertText("example" + marker + "\nProse")
        transcript._replies.rehighlight()
        self.assertEqual(document.find("example").block().userState(), -1)
        self.assertEqual(document.find("Prose").block().userState(), -1)

    def test_reply_code_follows_streaming_without_changing_text_or_selection(self):
        cid = self.backend.create()
        sample = "    print('🌊')\n\n```\n<b>literal</b>\n    return 42"
        reply = {"role": "assistant", "provider": "fake", "text": "## Example\n````python\n" + sample}
        rows = self.backend.history[cid] = [reply]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript
        document = transcript.document()
        passage = document.find("🌊")
        transcript.setTextCursor(passage)
        self.assertIsNone(transcript._replies.code_at(passage.block()))
        reply["text"] += "\n````\nDone"
        chat.refresh()
        self.app.processEvents()

        self.assertTrue(transcript.toPlainText().endswith(reply["text"]))
        self.assertEqual(transcript.textCursor().selectedText(), "🌊")
        self.assertTrue(document.find("## Example").block().layout().formats())
        self.assertTrue(passage.block().layout().formats())
        for word in ("python", "🌊", "literal", "return"):
            self.assertEqual(transcript._replies.code_at(document.find(word).block()), sample)
        self.assertEqual(transcript._replies.code_at(document.find("Done").block().previous()), sample)
        self.assertIsNone(transcript._replies.code_at(document.find("Done").block()))

        reply["text"] = "Ordinary text"
        chat.refresh()
        self.app.processEvents()
        self.assertIsNone(transcript._replies.code_at(document.lastBlock()))
        self.assertFalse(document.lastBlock().layout().formats())

    def test_reply_code_menu_copies_only_the_sample_without_changing_the_selection(self):
        from PySide6.QtGui import QContextMenuEvent

        cid = self.backend.create()
        self.backend.history[cid] = [{"role": "assistant", "text": "Intro\n```py\n  x = 1\n```"}]
        transcript = self.show_view("chat", cid).transcript
        passage = transcript.document().find("x = 1")
        transcript.setTextCursor(passage)
        point = transcript.cursorRect(passage).center()
        for reason in (QContextMenuEvent.Reason.Mouse, QContextMenuEvent.Reason.Keyboard):
            event = QContextMenuEvent(reason, point, transcript.viewport().mapToGlobal(point))
            menu = transcript.createStandardContextMenu()
            with (
                patch.object(transcript, "createStandardContextMenu", return_value=menu),
                patch.object(menu, "exec", side_effect=lambda pos: menu.actions()[0]),
                patch("ui_transcript.QApplication") as application,
            ):
                transcript.contextMenuEvent(event)
                self.assertEqual(menu.actions()[0].text(), "Copy code")
                application.clipboard().setText.assert_called_once_with("  x = 1")
                self.assertEqual(transcript.textCursor().selectedText(), "x = 1")

    def test_reply_code_never_spans_messages_or_formats_user_and_tool_text(self):
        cid = self.backend.create()
        self.backend.history[cid] = [
            {"role": "assistant", "text": "```\npartial page\n```", "has_earlier": True, "first_sequence": 2},
            {"role": "assistant", "text": "```py\nunfinished"},
            {"role": "assistant", "text": "next reply\n```"},
            {"role": "tool", "text": "```\ncommand\n```"},
            {"role": "user", "text": "```\nprompt\n```"},
        ]
        transcript = self.show_view("chat", cid).transcript
        for word in ("partial page", "unfinished", "next reply", "command", "prompt"):
            block = transcript.document().find(word).block()
            self.assertTrue(block.isValid())
            self.assertIsNone(transcript._replies.code_at(block))
        self.assertFalse(transcript.document().find("next reply").block().layout().formats())

    def test_chat_prompt_layout_preserves_multiline_selection_across_resize_and_streaming(self):
        cid = self.backend.create()
        prompt = "Check both changes:\n  1. Keep café ☕\n  2. Preserve <b>literal</b> text."
        rows = self.backend.history[cid] = [
            {"role": "user", "provider": "fake", "text": "Ready?"},
            {"role": "assistant", "provider": "fake", "text": "Ready."},
            {"role": "user", "provider": "fake", "text": prompt},
        ]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript
        document = transcript.document()
        self.assertIn(prompt, transcript.toPlainText())
        short = document.find("Ready?")
        self.assertTrue(short.blockFormat().alignment() & Qt.AlignmentFlag.AlignRight)
        passage = document.find("Keep café ☕")
        self.assertFalse(passage.blockFormat().alignment() & Qt.AlignmentFlag.AlignRight)
        self.assertGreater(passage.blockFormat().leftMargin(), document.find("Ready.").blockFormat().leftMargin())
        transcript.setTextCursor(passage)

        rows.append({"role": "assistant", "provider": "fake", "text": "First"})
        for width in (380, 1100, 420):
            chat.resize(width, 650)
            rows[-1]["text"] += " more"
            chat.refresh()
            self.app.processEvents()
            self.assertEqual(transcript.textCursor().selectedText(), "Keep café ☕")
            self.assertTrue(transcript.toPlainText().endswith(rows[-1]["text"]))
            self.assertEqual(transcript.horizontalScrollBar().maximum(), 0)

    def test_prompt_background_tracks_scrolled_text_and_clears_when_switching_chats(self):
        from ui_transcript import Transcript

        transcript = Transcript(open_run=lambda run: None)
        self.addCleanup(transcript.close)
        transcript.resize(400, 160)
        transcript.show()
        message = {"role": "user", "text": "A long prompt\n" * 2500}
        transcript.update_messages("first", [message], {}, set())
        self.app.processEvents()
        scroll = transcript.verticalScrollBar()
        self.assertGreater(scroll.maximum(), transcript.height())
        scroll.setValue(scroll.maximum() // 2)
        self.app.processEvents()
        viewport = transcript.viewport()

        def background(x):
            image = viewport.grab().toImage()
            scale = image.devicePixelRatio()
            return image.pixelColor(round(x * scale), round(viewport.height() * scale / 2))

        self.assertNotEqual(background(8), background(260))
        transcript.update_messages("second", [{"role": "assistant", "text": "Short reply"}], {}, set())
        self.app.processEvents()
        self.assertEqual(background(8), background(260))
        self.assertNotIn("long prompt", transcript.toPlainText())

    def test_compact_transcript_follows_replies_across_composer_resizes(self):
        from ui_transcript import Transcript

        transcript = Transcript()
        self.addCleanup(transcript.close)
        transcript.resize(600, 400)
        transcript.show()
        history = [
            {"role": "user", "text": "Question"},
            {"role": "assistant", "text": "First answer"},
        ]
        transcript.update_messages("chat", history, {}, set())
        self.app.processEvents()
        scroll = transcript.verticalScrollBar()
        self.assertEqual(scroll.maximum(), 0)

        transcript.resize(600, 65)
        self.app.processEvents()
        self.assertGreater(scroll.maximum(), 12)
        self.assertEqual(scroll.value(), scroll.maximum())

        history.append({"role": "user", "text": "Follow up"})
        transcript.update_messages("chat", history, {}, set())
        self.app.processEvents()
        self.assertEqual(scroll.value(), scroll.maximum())

        scroll.setValue(5)
        transcript.resize(600, 55)
        self.app.processEvents()
        history.append({"role": "assistant", "text": "New reply"})
        transcript.update_messages("chat", history, {}, set())
        self.app.processEvents()
        self.assertEqual(scroll.value(), 5)

    def test_stream_pauses_for_selection_until_jump_to_latest(self):
        conversation_id = self.backend.create()
        message = {"role": "assistant", "text": "First line\n" * 40 + "Keep reading"}
        self.backend.history[conversation_id] = [message]
        chat = self.show_view("chat", conversation_id)
        transcript = chat.transcript
        chat.transcript_search.open_search()
        chat.transcript_search.query.setText("Keep reading")
        self.app.processEvents()
        scroll = transcript.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        start = scroll.value()

        message["text"] += "\nNew line" * 40
        chat.refresh()
        self.app.processEvents()
        self.assertGreater(scroll.maximum(), start)
        self.assertEqual(scroll.value(), start)
        self.assertEqual(transcript.textCursor().selectedText(), "Keep reading")
        self.assertTrue(chat.latest_button.isVisible())

        modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        QTest.keyClick(chat.transcript_search.query, Qt.Key.Key_End, modifiers)
        self.app.processEvents()
        self.assertFalse(transcript.textCursor().hasSelection())
        self.assertEqual(scroll.value(), scroll.maximum())
        self.assertEqual(chat.transcript_search.query.text(), "Keep reading")

        message["text"] += "\nMore" * 40
        chat.refresh()
        self.app.processEvents()
        self.assertEqual(scroll.value(), scroll.maximum())
        chat.transcript_search.find_next()
        self.assertEqual(transcript.textCursor().selectedText(), "Keep reading")
        self.assertLess(scroll.value(), scroll.maximum())

    def test_chat_header_identifies_the_workspace_before_and_after_starting_a_draft(self):
        root = Path("/projects") / ("project-" * 12) / "team" / "sample"
        self.backend.state["workspace"] = str(root)
        chat = self.show_view("chat")
        label = chat.workspace_path
        self.assertTrue(label.isVisible())
        self.assertEqual(label.text(), str(Path("team") / "sample"))
        self.assertEqual(label.toolTip(), str(root))
        self.assertIn(str(root), label.accessibleName())
        self.assertFalse(chat.conversation_id)
        self.assertFalse(self.backend.state["runs"])

        QTest.keyClicks(chat.composer, "Keep this draft")
        self.app.processEvents()
        self.assertTrue(chat.title.isVisible())
        self.assertTrue(label.isVisible())
        self.assertEqual(label.text(), str(Path("team") / "sample"))
        self.assertEqual(chat.composer.draft_text(), "Keep this draft")
        self.assertFalse(self.backend.state["runs"])

    def test_workspace_header_keeps_unusual_folder_names_literal_and_on_one_line(self):
        root = Path("/projects") / "design" / "北極\nsample"
        self.backend.state["workspace"] = str(root)
        chat = self.show_view("chat")
        label = chat.workspace_path
        self.assertEqual(label.text(), str(Path("design") / "北極\\nsample"))
        self.assertTrue(label.text().endswith("北極\\nsample"))
        self.assertEqual(label.toolTip(), str(root).replace("\n", "\\n"))
        self.assertEqual(label.textFormat(), Qt.TextFormat.PlainText)

    def test_workspace_path_keeps_the_folder_end_in_a_narrow_chat(self):
        root = Path("/projects") / ("team-" * 40) / "sample"
        self.backend.state["workspace"] = str(root)
        cid = self.backend.create(draft="Keep this draft")
        chat = self.show_view("chat", cid)
        label = chat.workspace_path
        for width in (460, 1000, 460):
            chat.resize(width, 600)
            self.app.processEvents()
            self.assertEqual(chat.width(), width)
            self.assertTrue(label.text().endswith("sample"), label.text())
            self.assertLessEqual(label.fontMetrics().horizontalAdvance(label.text()), label.width())
            self.assertEqual(label.toolTip(), str(root))
            self.assertEqual(chat.composer.draft_text(), "Keep this draft")

    def test_chat_header_fits_the_conversation_pane_and_reuses_settings_menu(self):
        cid = self.backend.create(draft="Keep this draft")
        chat = self.show_view("chat", cid)
        settings = chat.workspace_options
        menu = settings.menu()
        compact_label = "⚙" if settings.fontMetrics().inFontUcs4(ord("⚙")) else "Settings"
        chat.resize(920, 600)
        self.app.processEvents()
        self.assertEqual(settings.text(), "Settings")
        chat.splitter.setSizes([510, 410])
        self.app.processEvents()
        self.assertLess(chat.chat_panel.width(), 520)
        self.assertEqual(settings.text(), compact_label)
        self.assertEqual(chat.latest_button.text(), "↓")
        self.assertEqual(settings.accessibleName(), "Workspace settings")
        self.assertIn(chat.provider_setup, menu.actions())
        self.assertIs(settings.menu(), menu)

        chat.splitter.setSizes([220, 700])
        self.app.processEvents()
        self.assertEqual(settings.text(), "Settings")
        self.assertEqual(chat.latest_button.text(), "↓ Latest")
        self.assertIs(settings.menu(), menu)
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

    def test_latest_button_tracks_scrolling_and_returns_to_live_replies(self):
        cid = self.backend.create(draft="Do not send")
        message = {"role": "assistant", "text": "First response\n" * 95}
        self.backend.history[cid] = [message]
        chat = self.show_view("chat", cid)
        scroll = chat.transcript.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        self.assertFalse(chat.latest_button.isVisible())
        scroll.setValue(0)
        self.assertTrue(chat.latest_button.isVisible())
        self.assertEqual(chat.latest_button.accessibleName(), chat.jump_latest.text())

        chat.resize(380, 480)
        QTest.qWait(20)
        self.assertTrue(chat.rect().contains(chat.latest_button.mapTo(chat, chat.latest_button.rect().bottomRight())))
        chat.show_threads.click()
        self.assertFalse(chat.latest_button.isVisible())
        chat.show_threads.click()
        self.assertTrue(chat.latest_button.isVisible())
        self.assertEqual(scroll.value(), 0)

        message["text"] += "Another response\n" * 40
        chat.refresh()
        self.app.processEvents()
        self.assertEqual(scroll.value(), 0)
        chat.latest_button.click()
        self.app.processEvents()
        self.assertEqual(scroll.value(), scroll.maximum())
        self.assertFalse(chat.latest_button.isVisible())
        self.assertTrue(chat.transcript.hasFocus())
        self.assertEqual(chat.composer.toPlainText(), "Do not send")
        self.assertFalse(self.backend.calls)

    def test_jump_to_latest_from_composer_preserves_draft(self):
        conversation_id = self.backend.create()
        message = {"role": "assistant", "text": "Read this"}
        self.backend.history[conversation_id] = [message]
        chat = self.show_view("chat", conversation_id)
        transcript = chat.transcript
        transcript.selectAll()
        selected = transcript.textCursor().selectedText()
        message["text"] += "\nMore" * 100
        chat.refresh()
        self.app.processEvents()
        scroll = transcript.verticalScrollBar()
        self.assertEqual(scroll.value(), 0)
        self.assertGreater(scroll.maximum(), 0)
        self.assertEqual(transcript.textCursor().selectedText(), selected)

        chat.composer.setPlainText("Unsent reply")
        chat.composer.setFocus()
        modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        QTest.keyClick(chat.composer, Qt.Key.Key_End, modifiers)
        self.app.processEvents()
        self.assertEqual(scroll.value(), scroll.maximum())
        self.assertTrue(transcript.hasFocus())
        self.assertEqual(chat.composer.toPlainText(), "Unsent reply")
        self.assertEqual(self.backend.calls, [])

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

    def test_transcript_read_failure_preserves_current_content_and_selection(self):
        conversation_id = self.backend.create()
        messages = [{"role": "assistant", "text": "Keep this selection."}]
        self.backend.history[conversation_id] = messages
        chat = self.show_view("chat", conversation_id)
        chat.transcript.setTextCursor(chat.transcript.document().find("this selection"))
        before = chat.transcript.toPlainText()
        selection = chat.transcript.textCursor().selectionStart()
        self.assertTrue(chat.fork.isEnabled())

        with patch.object(self.backend, "messages", side_effect=sqlite3.OperationalError("database is busy")):
            chat.refresh()
            self.assertIn("database is busy", chat.flash.text())
            self.assertEqual(chat.transcript.toPlainText(), before)
            self.assertEqual(chat.transcript.textCursor().selectedText(), "this selection")
            self.assertEqual(chat.transcript.textCursor().selectionStart(), selection)
            self.assertTrue(chat.fork.isEnabled())

        messages[-1]["text"] += " A later update."
        chat.refresh()
        self.assertFalse(chat.flash.isVisible())
        self.assertIn("A later update.", chat.transcript.toPlainText())
        self.assertEqual(chat.transcript.textCursor().selectedText(), "this selection")
        self.assertEqual(chat.transcript.textCursor().selectionStart(), selection)

    def test_transcript_recovery_does_not_hide_a_pending_draft_save_error(self):
        identity = self.backend.create()
        chat = self.show_view("chat", identity)
        with patch.object(self.backend, "messages", side_effect=sqlite3.OperationalError("database is busy")):
            chat.refresh()
        self.assertIn("database is busy", chat.flash.text())

        chat.composer.setPlainText("Keep this unsent draft")
        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            self.assertFalse(chat._save_draft())
        self.assertIn("Draft could not be saved", chat.flash.text())
        chat.refresh()
        self.assertTrue(chat.flash.isVisible())
        self.assertIn("Draft could not be saved", chat.flash.text())
        self.assertEqual(chat.composer.draft_text(), "Keep this unsent draft")

    def test_switch_clears_old_transcript_when_new_history_read_fails(self):
        original = self.backend.create()
        target = self.backend.create()
        self.backend.history[original] = [{"role": "assistant", "text": "Private first chat"}]
        self.backend.history[target] = [{"role": "assistant", "text": "Second chat transcript"}]
        chat = self.show_view("chat", original)
        chat.transcript.setTextCursor(chat.transcript.document().find("Private first chat"))
        self.assertTrue(chat.fork.isEnabled())

        with patch.object(self.backend, "messages", side_effect=sqlite3.OperationalError("database is busy")):
            self.assertTrue(chat._open_thread(target))
            self.assertEqual(chat.conversation_id, target)
            self.assertNotIn("Private first chat", chat.transcript.toPlainText())
            self.assertFalse(chat.transcript.textCursor().hasSelection())
            self.assertFalse(chat.fork.isEnabled())

        chat.refresh()
        self.assertIn("Second chat transcript", chat.transcript.toPlainText())
        self.assertNotIn("Private first chat", chat.transcript.toPlainText())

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
            {"role": "assistant", "text": "Share notes\u00a0file.txt only."},
        ]
        chat = self.show_view("chat", source)
        self.assertFalse(chat.fork.isEnabled())
        selected = chat.transcript.document().find("notes file.txt")
        self.assertNotEqual(selected.position(), -1)
        chat.transcript.setTextCursor(selected)
        self.assertTrue(chat.fork.isEnabled())

        with patch("ui_main.confirm_text", return_value=False):
            chat.fork.trigger()
        self.assertEqual(len(self.backend.state["conversations"]), 1)

        with patch("ui_main.confirm_text", return_value=True) as reviewed:
            chat.fork.trigger()
        self.assertEqual(reviewed.call_args.args[3], "notes\u00a0file.txt")
        self.assertNotEqual(chat.conversation_id, source)
        self.assertEqual(chat.composer.draft_text(), "notes\u00a0file.txt")
        self.assertEqual(self.backend.messages(chat.conversation_id), [])
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Original draft")
        self.assertEqual(self.backend.calls, [])

    def test_retention_requires_confirmation_and_exact_preview(self):
        self.backend.create()
        archived = self.backend.create()
        self.backend.edit(archived, archived=True, title="Archived chat")
        chat = self.show_view("chat")

        with patch("ui_main.QInputDialog.getInt", return_value=(21, True)) as age:
            with patch("ui_main.confirm_text", return_value=False) as reviewed:
                chat._review_retention()
                self.assertEqual(age.call_args.kwargs["value"], 30)
                self.assertEqual(self.backend.retention_days(), 21)
                self.assertIn("Archived chat", reviewed.call_args.args[3])
                self.assertEqual(self.backend.calls, [])

            with patch("ui_main.confirm_text", return_value=True):
                chat._review_retention()
                self.assertEqual(age.call_args.kwargs["value"], 21)
        expected = [{"id": archived, "title": "Archived chat"}]
        self.assertEqual(self.backend.calls, [("purge", 21, expected)])
        self.assertEqual(len(self.backend.state["conversations"]), 1)

    def test_reasoning_menu_tracks_the_current_resolver_choices(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["capabilities"].append("reasoning")
        provider["reasoning_efforts"] = ["low", "max"]
        chat = self.show_view("chat", identity)
        self.assertEqual(list(chat.reasoning_actions), ["", "low", "max"])
        chat.reasoning_actions["max"].trigger()
        self.assertEqual(self.backend.state["conversations"][0]["reasoning"], {"fake": "max"})
        provider["reasoning_efforts"] = ["low"]
        chat.refresh()
        self.assertEqual(list(chat.reasoning_actions), ["", "low"])
        self.assertTrue(chat.reset_unsupported.isVisible())
        provider["reasoning_efforts"] = []
        chat.refresh()
        self.assertTrue(chat.reasoning_actions["high"].isVisible())
        self.assertFalse(chat.reset_unsupported.isVisible())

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

    def test_model_catalog_loads_only_on_explicit_action_and_applies_listed_options(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models", "skills"]
        provider["capabilities"].append("reasoning")
        self.backend.edit(conversation_id, models={"peer": "peer-model"}, reasoning={"peer": "low"})
        chat = self.show_view("chat", conversation_id)

        chat.refresh()
        self.assertEqual(self.backend.inspections, [])
        self.assertTrue(chat.catalog_actions["models"].isVisible())
        self.assertTrue(chat.catalog_actions["skills"].isVisible())
        self.assertFalse(chat.catalog_actions["mcp"].isVisible())
        QTest.mouseClick(chat.browse_models, Qt.MouseButton.LeftButton)
        provider_id, section, future = self.backend.inspections[0]
        self.assertEqual((provider_id, section), ("fake", "models"))
        catalog = chat._catalog
        self.assertFalse(catalog.apply.isEnabled())
        catalog.poll_result()
        self.assertFalse(future.done())

        future.set_result([
            {
                "id": "new-model",
                "text": "A listed model",
                "efforts": ["none", "minimal", "medium", "high", "high", "max", "ultra", "unknown-effort"],
            },
        ])
        catalog.poll_result()
        catalog.entries.setCurrentRow(1)
        self.assertEqual(catalog.details.toPlainText(), "A listed model")
        efforts = [catalog.effort.itemData(i) for i in range(catalog.effort.count())]
        self.assertEqual(efforts, ["", "none", "minimal", "medium", "high", "max", "ultra"])
        self.assertNotIn("none", chat.reasoning_actions)
        self.assertNotIn("minimal", chat.reasoning_actions)
        self.assertEqual(self.backend.state["conversations"][0]["models"], {"peer": "peer-model"})
        catalog.effort.setCurrentIndex(catalog.effort.findData("high"))
        QTest.mouseClick(catalog.apply, Qt.MouseButton.LeftButton)
        chat.refresh()

        current = self.backend.state["conversations"][0]
        self.assertEqual(current["models"], {"peer": "peer-model", "fake": "new-model"})
        self.assertEqual(current["reasoning"], {"peer": "low", "fake": "high"})
        self.assertEqual(chat.model.text(), "new-model")
        self.assertIsNone(chat._catalog)

    def test_filter_models_locally_without_applying_hidden_selection(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["models"]
        self.backend.edit(identity, models={"fake": "First"})
        chat = self.show_view("chat", identity)
        chat.browse_models.click()
        picker = chat._catalog
        self.assertFalse(picker.model_filter.isEnabled())
        self.backend.inspections[-1][2].set_result([
            {"id": "First", "text": "First · Provider default"},
            {"id": "second", "text": "second\nInputs · Text and images"},
        ])
        picker.poll_result()
        self.assertEqual(picker.entries.currentRow(), 1)
        picker.model_filter.setText(" SEC ")
        self.assertTrue(picker.entries.item(0).isHidden())
        self.assertTrue(picker.entries.item(1).isHidden())
        self.assertFalse(picker.entries.item(2).isHidden())
        self.assertFalse(picker.apply.isEnabled())
        self.assertEqual(picker.details.toPlainText(), "")
        picker.entries.setCurrentRow(2)
        self.assertIn("Text and images", picker.details.toPlainText())
        picker.model_filter.setText("missing")
        self.assertTrue(picker.no_matches.isVisible())
        self.assertFalse(picker.apply.isEnabled())
        picker.model_filter.clear()
        self.assertTrue(picker.no_matches.isHidden())
        self.assertFalse(picker.entries.item(0).isHidden())
        self.assertFalse(picker.apply.isEnabled())
        self.assertEqual(len(self.backend.inspections), 1)
        self.assertEqual(self.backend.state["conversations"][0]["models"]["fake"], "First")
        picker.entries.setCurrentRow(2)
        picker.model_filter.setText("second")
        self.assertTrue(picker.apply.isEnabled())
        picker.apply.click()
        self.assertEqual(self.backend.state["conversations"][0]["models"]["fake"], "second")

    def test_skill_settings_confirmation_requires_same_chat_and_selected_row(self):
        identity = self.backend.create(draft="Keep this draft")
        other = self.backend.create()
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["skill_settings"]
        self.assertFalse(action.isVisible())
        self.backend.state["providers"][0]["capabilities"].append("skill_settings")
        target = Provider("fake", "Fake", ("skill_settings",), Path("fixture"))
        self.backend.skill_settings_target = lambda lead: target
        chat.refresh()
        self.assertTrue(action.isVisible())
        choices = Future()
        identifier = "setting-" + "b" * 64
        expected = "Example · user · Disabled"
        choices.set_result([{"id": identifier, "text": expected}])
        with patch.object(self.backend, "inspect", return_value=choices) as inspect:
            action.trigger()
            inspect.assert_called_once_with("fake", "skill_settings", reviewed_provider=target)
        dialog = chat._catalog
        dialog._finish_request()
        dialog.skills.setCurrentRow(0)
        with patch.object(self.backend, "change_skill_setting", create=True) as change:
            with patch.object(dialog, "_confirm", return_value=False) as confirm:
                dialog.review_button.click()
                self.assertIn("all workspaces", confirm.call_args.args[1])
                self.assertIn(expected, confirm.call_args.args[1])
                self.assertEqual(confirm.call_args.args[2], "Enable for profile")
            change.assert_not_called()
            with patch.object(dialog, "_confirm", side_effect=lambda *args: chat._open_thread(other)):
                dialog.review_button.click()
            change.assert_not_called()
            self.assertIsNone(chat._catalog)
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep this draft")

    def test_skill_settings_sends_once_and_closing_does_not_cancel_an_accepted_write(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("skill_settings")
        target = Provider("fake", "Fake", ("skill_settings",), Path("fixture"))
        self.backend.skill_settings_target = lambda lead: target
        chat = self.show_view("chat", identity)
        choices = Future()
        identifier = "setting-" + "a" * 64
        expected = "Sample · repo · Enabled"
        choices.set_result([{"id": identifier, "text": expected}])
        pending = Future()
        with patch.object(self.backend, "inspect", return_value=choices), patch.object(
            self.backend, "change_skill_setting", create=True, return_value=pending,
        ) as change, patch.object(chat, "_confirm", return_value=True):
            chat.catalog_actions["skill_settings"].trigger()
            dialog = chat._catalog
            dialog._finish_request()
            dialog.skills.setCurrentRow(0)
            dialog.review_button.click()
            dialog.review_button.click()
            change.assert_called_once_with(
                "fake", identifier, expected, enabled=False, reviewed_provider=target, confirm_profile=True,
            )
            self.assertFalse(dialog.refresh_button.isEnabled())
            dialog.close()
            self.assertFalse(pending.cancelled())
            pending.set_result(None)

    def test_mcp_status_needs_explicit_consent_and_a_stable_chat(self):
        identity = self.backend.create()
        other = self.backend.create()
        provider = self.backend.state["providers"][0]
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["mcp_status"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("mcp_status")
        target = Provider("fake", "Fake", ("mcp_status",), Path("fixture"))
        self.backend.mcp_status_target = lambda lead: target
        chat.refresh()
        self.assertTrue(action.isVisible())
        with patch("ui_main.confirm_text", return_value=False) as confirm:
            action.trigger()
            self.assertIn("contact", confirm.call_args.kwargs["opt_in"])
        self.assertFalse(self.backend.inspections)

        def switch_before_confirming(*args, **kwargs):
            chat._open_thread(other)
            return True

        with patch("ui_main.confirm_text", side_effect=switch_before_confirming), patch.object(
            chat, "_show_error",
        ) as show_error:
            action.trigger()
            show_error.assert_called_once_with("The selected workspace or provider changed.")
        self.assertFalse(self.backend.inspections)
        pending = Future()
        with patch("ui_main.confirm_text", return_value=True), patch.object(
            self.backend, "inspect", return_value=pending,
        ) as inspect:
            action.trigger()
            inspect.assert_called_once_with("fake", "mcp_status", reviewed_provider=target)
        text = "example · OAuth · Tools: 2"
        pending.set_result([{"id": "example", "text": text}])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertEqual(dialog.details.toPlainText(), text)
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)
        provider["capabilities"].remove("mcp_status")
        chat.refresh()
        self.assertIsNone(chat._catalog)

    def test_mcp_resource_list_reviews_metadata_and_displays_names_as_plain_text(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["mcp_resources"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("mcp_resources")
        target = Provider("fake", "Fake", ("mcp_resources",), Path("fixture")), "mcp_resources"
        self.backend.mcp_resources_target = lambda lead: target
        chat.refresh()
        self.assertTrue(action.isVisible())
        with patch("ui_main.confirm_text", return_value=False) as confirm:
            action.trigger()
            self.assertIn("resource and template metadata", confirm.call_args.args[3])
            self.assertIn("contact", confirm.call_args.kwargs["opt_in"])
        self.assertFalse(self.backend.inspections)
        pending = Future()
        with patch("ui_main.confirm_text", return_value=True), patch.object(
            self.backend, "inspect", return_value=pending,
        ) as inspect:
            action.trigger()
            inspect.assert_called_once_with("fake", "mcp_resources", reviewed_provider=target)
        text = "example · Template · <b>Chapter</b>"
        pending.set_result([{"id": "resource-1", "text": text}])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertEqual(dialog.details.toPlainText(), text)
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)

    def test_hook_snapshot_requires_a_capable_lead_and_cannot_edit_settings(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["hooks"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("hooks")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        before = self.backend.snapshot()
        action.trigger()
        lead, section, pending = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "hooks"))
        summary = "Hooks: 0 · Warnings: 1 · Errors: 1"
        pending.set_result([{"id": "hook-summary", "text": summary}])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertEqual(dialog.details.toPlainText(), summary)
        self.assertEqual(dialog.details.accessibleName(), "Workspace hooks")
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)
        self.assertEqual(self.backend.snapshot(), before)
        provider["capabilities"].remove("hooks")
        chat.refresh()
        self.assertIsNone(chat._catalog)

    def test_extension_filters_keep_readable_rows_without_opaque_ids_or_extra_reads(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["plugins", "skills"]
        chat = self.show_view("chat", identity)
        before = self.backend.snapshot()
        for section in ("plugins", "skills"):
            with self.subTest(section=section):
                chat.catalog_actions[section].trigger()
                lead, requested, future = self.backend.inspections[-1]
                self.assertEqual((lead, requested), ("fake", section))
                first = "sample · Enabled · Marketplace 1"
                second = "sample · Disabled · Marketplace 2"
                if section == "skills":
                    first = "sample · Enabled"
                    second = "another · Disabled"
                future.set_result([
                    {"id": "opaque-a", "text": first},
                    {"id": "opaque-b", "text": second},
                ])
                dialog = chat._catalog
                dialog.poll_result()
                self.assertTrue(dialog.entries.isHidden())
                self.assertTrue(dialog.details.isReadOnly())
                self.assertIsNone(dialog.apply)
                self.assertEqual(dialog.details.toPlainText(), first + "\n" + second)
                dialog.snapshot_filter.setText(" DisABLED ")
                self.assertEqual(dialog.details.toPlainText(), second)
                dialog.snapshot_filter.setText("opaque")
                self.assertEqual(dialog.details.toPlainText(), "")
                self.assertFalse(dialog.status.isHidden())
                dialog.snapshot_filter.clear()
                self.assertEqual(dialog.details.toPlainText(), first + "\n" + second)
                dialog.close()
        self.assertEqual(len(self.backend.inspections), 2)
        self.assertEqual(self.backend.snapshot(), before)

    def test_feature_flags_are_explicit_read_only_and_close_on_capability_loss(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["feature_flags"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("feature_flags")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        before = self.backend.snapshot()
        action.trigger()
        lead, section, future = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "feature_flags"))
        label = "alpha · Beta · On (default Off)\nbeta · Stable · On (default On)"
        future.set_result([{"id": "flags-1", "text": label}])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertEqual(dialog.details.accessibleName(), "Feature flags")
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)
        self.assertEqual(dialog.details.toPlainText(), label)
        dialog.snapshot_filter.setText(" STABLE ")
        self.assertEqual(dialog.details.toPlainText(), label.splitlines()[1])
        dialog.snapshot_filter.setText("missing")
        self.assertFalse(dialog.status.isHidden())
        self.assertEqual(dialog.details.toPlainText(), "")
        dialog.snapshot_filter.clear()
        self.assertTrue(dialog.status.isHidden())
        self.assertEqual(dialog.details.toPlainText(), label)
        self.assertEqual(len(self.backend.inspections), 1)
        self.assertEqual(self.backend.snapshot(), before)
        provider["capabilities"].remove("feature_flags")
        chat.refresh()
        self.assertIsNone(chat._catalog)

    def test_windows_readiness_requires_windows_and_explicit_provider_support(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["capabilities"].append("windows_readiness")
        with patch("ui_main.platform", "linux"):
            chat = self.show_view("chat", identity)
            action = chat.catalog_actions["windows_readiness"]
            self.assertFalse(action.isVisible())
        with patch("ui_main.platform", "win32"):
            chat.refresh()
            self.assertTrue(action.isVisible())
            self.assertFalse(self.backend.inspections)
            before = self.backend.snapshot()
            action.trigger()
            lead, section, future = self.backend.inspections[-1]
            self.assertEqual((lead, section), ("fake", "windows_readiness"))
            label = "Windows sandbox · Update required"
            future.set_result([{"id": "windows-readiness", "text": label}])
            dialog = chat._catalog
            dialog.poll_result()
            self.assertEqual(dialog.details.toPlainText(), label)
            self.assertTrue(dialog.details.isReadOnly())
            self.assertIsNone(dialog.apply)
            self.assertEqual(self.backend.snapshot(), before)
            provider["capabilities"].remove("windows_readiness")
            chat.refresh()
            self.assertFalse(action.isVisible())
            self.assertIsNone(chat._catalog)

    def test_permission_profiles_show_eligibility_without_changing_chat_access(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["capabilities"].append("config_requirements")
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["permission_profiles"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("permission_profiles")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        before = self.backend.snapshot()
        action.trigger()
        lead, section, future = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "permission_profiles"))
        future.set_result([
            {"id": "profile-1", "text": ":read-only · Selectable"},
            {"id": "profile-2", "text": "build · Restricted"},
        ])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertTrue(dialog.entries.isHidden())
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)
        self.assertEqual(dialog.details.toPlainText(), ":read-only · Selectable\n\nbuild · Restricted")
        self.assertEqual(self.backend.snapshot(), before)
        provider["capabilities"].remove("permission_profiles")
        chat.refresh()
        self.assertIsNone(chat._catalog)

    def test_managed_requirements_are_read_only_and_follow_provider_capabilities(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["config_requirements"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("config_requirements")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        before = self.backend.snapshot()
        action.trigger()
        lead, section, future = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "config_requirements"))
        future.set_result([
            {"id": "allowedSandboxModes", "text": "Sandbox modes · read-only"},
            {"id": "allowRemoteControl", "text": "Remote control allowed · No"},
        ])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertTrue(dialog.entries.isHidden())
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)
        self.assertEqual(dialog.details.toPlainText(), "Sandbox modes · read-only\n\nRemote control allowed · No")
        self.assertEqual(self.backend.snapshot(), before)
        provider["capabilities"].remove("config_requirements")
        chat.refresh()
        self.assertIsNone(chat._catalog)

    def test_model_provider_capabilities_do_not_enable_chat_tools(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        chat = self.show_view("chat", identity)
        action = chat.catalog_actions["model_provider_capabilities"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("model_provider_capabilities")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        before = self.backend.snapshot()
        action.trigger()
        lead, section, future = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "model_provider_capabilities"))
        future.set_result([
            {"id": "imageGeneration", "text": "Image generation · Supported"},
            {"id": "webSearch", "text": "Web search · Not supported"},
        ])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertTrue(dialog.entries.isHidden())
        self.assertTrue(dialog.details.isReadOnly())
        self.assertIsNone(dialog.apply)
        self.assertEqual(dialog.details.toPlainText(), "Image generation · Supported\n\nWeb search · Not supported")
        self.assertEqual(self.backend.snapshot(), before)
        provider["capabilities"].remove("model_provider_capabilities")
        chat.refresh()
        self.assertIsNone(chat._catalog)

    def test_model_picker_shows_default_and_requires_review_before_resetting_saved_effort(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("reasoning")
        provider["default_effort"] = "high"
        chat = self.show_view("chat", identity)
        records = [{"id": "new-model", "text": "New model", "efforts": ["medium", "high"]}]
        chat.browse_models.click()
        self.backend.inspections[-1][2].set_result(records)
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(1)
        self.assertEqual(picker.effort.currentText(), "Provider default (High)")
        self.assertEqual(picker.effort.currentData(), "")
        self.assertTrue(picker.apply.isEnabled())
        picker.close()

        self.backend.edit(identity, reasoning={"fake": "low"})
        chat.refresh()
        chat.browse_models.click()
        self.backend.inspections[-1][2].set_result(records)
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(1)
        self.assertEqual(picker.effort.currentIndex(), -1)
        self.assertFalse(picker.apply.isEnabled())
        self.assertIn("saved setting", picker.reasoning_notice.text())
        picker.effort.setCurrentIndex(picker.effort.findData(""))
        self.assertTrue(picker.apply.isEnabled())
        picker.apply.click()
        conversation = self.backend.state["conversations"][0]
        self.assertEqual(conversation["models"], {"fake": "new-model"})
        self.assertEqual(conversation["reasoning"], {})

    def test_model_picker_requires_an_explicit_effort_when_provider_default_is_unavailable(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("reasoning")
        provider["default_effort"] = "high"
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([{"id": "medium-model", "text": "A model", "efforts": ["medium"]}])
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(1)

        self.assertTrue(picker.effort.isVisible())
        self.assertEqual(picker.effort.count(), 1)
        self.assertEqual(picker.effort.itemData(0), "medium")
        self.assertEqual(picker.effort.currentIndex(), -1)
        self.assertFalse(picker.apply.isEnabled())
        picker.effort.setCurrentIndex(0)
        picker.apply.click()

        conversation = self.backend.state["conversations"][0]
        self.assertEqual(conversation["models"], {"fake": "medium-model"})
        self.assertEqual(conversation["reasoning"], {"fake": "medium"})

    def test_switch_to_unknown_default_model_requires_a_listed_pair(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("reasoning")
        provider["default_effort"] = "high"
        self.backend.edit(conversation_id, models={"fake": "saved-model"}, reasoning={"fake": "medium"})
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([
            {"id": "saved-model", "text": "A model", "efforts": ["medium"]},
            {"id": "another-model", "text": "Another model", "efforts": ["medium"]},
        ])
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(0)

        self.assertFalse(picker.apply.isEnabled())
        self.assertFalse(picker.effort.isVisible())
        self.assertIn("Choose a listed model", picker.reasoning_notice.text())
        picker.apply.click()
        conversation = self.backend.state["conversations"][0]
        self.assertEqual(conversation["models"], {"fake": "saved-model"})
        self.assertEqual(conversation["reasoning"], {"fake": "medium"})

        picker.entries.setCurrentRow(2)
        self.assertFalse(picker.apply.isEnabled())
        picker.effort.setCurrentIndex(picker.effort.findData("medium"))
        picker.apply.click()
        self.assertEqual(conversation["models"], {"fake": "another-model"})
        self.assertEqual(conversation["reasoning"], {"fake": "medium"})

    def test_provider_default_model_keeps_reasoning_until_explicit_reset(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("reasoning")
        self.backend.edit(conversation_id, reasoning={"fake": "medium"})
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([{"id": "saved-model", "text": "A model", "efforts": ["medium"]}])
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(0)

        self.assertFalse(picker.effort.isVisible())
        self.assertIn("will be kept", picker.reasoning_notice.text())
        picker.apply.click()
        conversation = self.backend.state["conversations"][0]
        self.assertEqual(conversation["models"], {})
        self.assertEqual(conversation["reasoning"], {"fake": "medium"})
        chat.reasoning_actions[""].trigger()
        self.assertEqual(conversation["reasoning"], {})

    def test_model_picker_rechecks_the_saved_model_before_applying(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["models"]
        self.backend.edit(conversation_id, models={"fake": "model-a"})
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([
            {"id": "model-a", "text": "Original"},
            {"id": "model-b", "text": "Edited"},
        ])
        picker = chat._catalog
        picker.poll_result()
        self.backend.edit(conversation_id, models={"fake": "model-b"})
        picker.apply.click()

        self.assertIn("Model changed", picker.status.text())
        self.assertIs(chat._catalog, picker)
        self.assertEqual(self.backend.state["conversations"][0]["models"], {"fake": "model-b"})
        picker.entries.setCurrentRow(2)
        picker.apply.click()
        self.assertIsNone(chat._catalog)

    def test_model_picker_does_not_replace_reasoning_changed_while_open(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("reasoning")
        self.backend.edit(conversation_id, reasoning={"fake": "low"})
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([
            {"id": "new-model", "text": "A model", "efforts": ["medium", "high"]},
        ])
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(1)
        picker.effort.setCurrentIndex(picker.effort.findData("high"))
        chat.reasoning_actions["medium"].trigger()

        picker.apply.click()
        conversation = self.backend.state["conversations"][0]
        self.assertEqual(conversation["models"], {})
        self.assertEqual(conversation["reasoning"], {"fake": "medium"})
        self.assertIn("Reasoning changed", picker.status.text())
        self.assertIs(chat._catalog, picker)

    def test_catalog_reasoning_change_cannot_erase_a_failed_model_edit(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("reasoning")
        self.backend.edit(conversation_id, models={"fake": "model-a"}, reasoning={"fake": "low"})
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([
            {"id": "model-a", "text": "Current model", "efforts": ["low", "high"]},
        ])
        picker = chat._catalog
        picker.poll_result()
        picker.entries.setCurrentRow(1)
        picker.effort.setCurrentIndex(picker.effort.findData("high"))

        chat.model.setText("bad model")
        chat._mark_model_dirty("bad model")
        with patch.object(self.backend, "edit", side_effect=ValueError("Invalid model ID")):
            self.assertFalse(chat._save_model())
        picker.apply.click()
        self.assertIs(chat._catalog, picker)
        self.assertIn("Save or correct the model edit", picker.status.text())
        self.assertIn("Model could not be saved", chat.flash.text())
        self.assertEqual(chat.model.text(), "bad model")
        self.assertTrue(chat._model_dirty)
        self.assertEqual(self.backend.state["conversations"][0]["reasoning"], {"fake": "low"})

        chat.model.setText("model-a")
        self.assertTrue(chat._save_model())
        picker.apply.click()
        self.assertIsNone(chat._catalog)
        self.assertEqual(self.backend.state["conversations"][0]["reasoning"], {"fake": "high"})

    def test_live_run_disables_model_settings_without_blocking_navigation(self):
        conversation_id = self.backend.create()
        other = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["models", "account"]
        provider["capabilities"].append("reasoning")
        self.backend.edit(conversation_id, models={"fake": "saved-model"})
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        inspection = self.backend.inspections[-1][2]
        chat.model.setText("unsaved-model")
        chat._mark_model_dirty("unsaved-model")
        self.backend.add_run(conversation_id, status="question")

        with patch.object(self.backend, "edit", wraps=self.backend.edit) as edit:
            chat.refresh()
            self.assertEqual(chat.model.text(), "saved-model")
            self.assertFalse(chat.model.isEnabled())
            self.assertFalse(chat.reasoning_menu.menuAction().isEnabled())
            self.assertFalse(chat.browse_models.isEnabled())
            self.assertTrue(chat.catalog_actions["account"].isEnabled())
            self.assertTrue(inspection.cancelled())
            chat._open_thread(other)
        edit.assert_not_called()
        self.assertEqual(chat.conversation_id, other)
        self.assertTrue(chat.model.isEnabled())

    def test_catalog_close_and_switch_cancel_pending_work_and_ignore_late_results(self):
        first = self.backend.create()
        second = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["account", "plugins"]
        chat = self.show_view("chat", first)

        chat.catalog_actions["account"].trigger()
        pending = self.backend.inspections[-1][2]
        chat._catalog.close()
        self.assertTrue(pending.cancelled())
        self.assertIsNone(chat._catalog)

        chat.catalog_actions["plugins"].trigger()
        running = self.backend.inspections[-1][2]
        self.assertTrue(running.set_running_or_notify_cancel())
        old_dialog = chat._catalog
        with patch.object(running, "cancel", wraps=running.cancel) as cancel:
            chat._open_thread(second)
        cancel.assert_called_once()
        running.set_result([{"id": "late-plugin", "text": "Late result"}])
        old_dialog.poll_result()
        self.assertIsNone(chat._catalog)
        self.assertEqual(old_dialog.entries.count(), 0)
        self.assertEqual(chat.conversation_id, second)

    def test_catalog_uses_fresh_lead_before_applying_model(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["models"]
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([{"id": "model", "text": "New model"}])
        catalog = chat._catalog
        catalog.poll_result()
        catalog.entries.setCurrentRow(1)

        self.backend.edit(conversation_id, lead="peer")
        QTest.mouseClick(catalog.apply, Qt.MouseButton.LeftButton)
        self.assertIsNone(chat._catalog)
        self.assertEqual(self.backend.state["conversations"][0]["models"], {})

    def test_bound_codex_thread_locks_model_choices_and_explains_new_chat(self):
        self.backend.state["providers"].append({
            "id": "codex",
            "name": "Codex",
            "capabilities": ["model", "reasoning"],
            "inspect": ["models", "account"],
        })
        self.backend.state["default_lead"] = "codex"
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, bound_models=["codex"], models={"codex": "pinned-model"})
        chat = self.show_view("chat", conversation_id)

        self.assertEqual(chat.model.text(), "pinned-model")
        self.assertFalse(chat.model.isEnabled())
        self.assertFalse(chat.browse_models.isEnabled())
        self.assertFalse(chat.reasoning_menu.menuAction().isEnabled())
        self.assertFalse(chat.catalog_actions["models"].isEnabled())
        self.assertTrue(chat.catalog_actions["account"].isEnabled())
        self.assertIn("Start a new chat", chat.setup.text())
        chat._open_catalog("models")
        self.assertEqual(self.backend.inspections, [])

        chat._create_thread()
        self.assertNotEqual(chat.conversation_id, conversation_id)
        self.assertTrue(chat.model.isEnabled())
        self.assertTrue(chat.browse_models.isEnabled())
        self.assertTrue(chat.reasoning_menu.menuAction().isEnabled())

    def test_catalog_rejects_model_apply_when_codex_thread_binds_during_load(self):
        self.backend.state["providers"].append({
            "id": "codex",
            "name": "Codex",
            "capabilities": ["model", "reasoning"],
            "inspect": ["models"],
        })
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, lead="codex")
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["models"].trigger()
        self.backend.inspections[-1][2].set_result([{"id": "next-model", "text": "A new model"}])
        catalog = chat._catalog
        catalog.poll_result()
        catalog.entries.setCurrentRow(1)

        self.backend.edit(conversation_id, bound_models=["codex"])
        QTest.mouseClick(catalog.apply, Qt.MouseButton.LeftButton)
        self.assertIsNone(chat._catalog)
        self.assertEqual(self.backend.state["conversations"][0]["models"], {})

    def test_workspace_messages_require_explicit_lookup_and_close_on_capability_loss(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        chat = self.show_view("chat", conversation_id)
        action = chat.catalog_actions["workspace_messages"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("workspace_messages")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        action.trigger()
        lead, section, future = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "workspace_messages"))
        future.set_result([{"id": "private", "text": "<b>Notice</b>"}])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertTrue(dialog.details.isReadOnly())
        self.assertEqual(dialog.details.toPlainText(), "<b>Notice</b>")
        provider["capabilities"].remove("workspace_messages")
        chat.refresh()
        self.assertIsNone(chat._catalog)
        self.assertFalse(action.isVisible())

    def test_account_history_is_opt_in_and_closes_when_capability_disappears(self):
        conversation_id = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["usage"]
        chat = self.show_view("chat", conversation_id)
        action = chat.catalog_actions["account_tokens"]
        self.assertFalse(action.isVisible())
        provider["capabilities"].append("account_tokens")
        chat.refresh()
        self.assertTrue(action.isVisible())
        self.assertFalse(self.backend.inspections)
        action.trigger()
        lead, section, future = self.backend.inspections[-1]
        self.assertEqual((lead, section), ("fake", "account_tokens"))
        future.set_result([
            {"id": "summary", "text": "Lifetime tokens · 234"},
            {"id": "daily-2026-01-02", "text": "2026-01-02 · 0 tokens\n2026-01-01 · 234 tokens"},
        ])
        dialog = chat._catalog
        dialog.poll_result()
        self.assertTrue(dialog.details.isReadOnly())
        self.assertEqual(
            dialog.details.toPlainText(),
            "Lifetime tokens · 234\n\n2026-01-02 · 0 tokens\n2026-01-01 · 234 tokens",
        )
        provider["capabilities"].remove("account_tokens")
        chat.refresh()
        self.assertIsNone(chat._catalog)
        self.assertFalse(action.isVisible())

    def test_usage_shows_all_reported_windows_and_limit_notice_together(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["usage"]
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["usage"].trigger()
        records = [
            {"id": "limit", "text": "Rate limit reached"},
            {"id": "primary", "text": "Primary window · 0% remaining · Reset 2030-01-01 00:00:00 UTC"},
            {"id": "secondary", "text": "Secondary window · 9% remaining"},
            {"id": "individual", "text": "Individual spending limit · 37% remaining · Reset 2030-01-01 00:00:00 UTC"},
        ]
        self.backend.inspections[-1][2].set_result(records)
        usage = chat._catalog
        usage.poll_result()
        self.assertTrue(usage.entries.isHidden())
        self.assertTrue(usage.details.isReadOnly())
        self.assertEqual(usage.details.toPlainText(), "\n\n".join(row["text"] for row in records))
        self.assertIsNone(usage.apply)
        self.assertEqual(len(self.backend.inspections), 1)

    def test_chat_usage_is_local_and_keeps_the_draft(self):
        from history import ChatUsage

        identity = self.backend.create(draft="Keep this draft")
        reads = []
        reports = []

        def usage(cid):
            reads.append(cid)
            return {"first": ChatUsage(runs=3, workers=1, tokens=1200, token_reports=2, cost_reports=1)}

        def inspect(dialog):
            editor = dialog.findChild(QPlainTextEdit)
            reports.append((editor.isReadOnly(), editor.toPlainText()))

        self.backend.chat_usage = usage
        chat = self.show_view("chat", identity)
        self.assertEqual(reads, [])
        with patch("ui_main.QDialog.exec", new=inspect):
            chat.chat_usage.trigger()
        self.assertEqual(reads, [identity])
        (read_only, text), = reports
        self.assertTrue(read_only)
        self.assertIn("Workers included · 1", text)
        self.assertIn("1,200 (2 of 3 reported)", text)
        self.assertIn("$0.000000 (1 of 3 reported)", text)
        self.assertNotIn("Keep this draft", text)
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(self.backend.inspections)

    def test_usage_refresh_replaces_snapshot_once_and_cancels_on_close(self):
        identity = self.backend.create(draft="Keep this draft")
        self.backend.state["providers"][0]["inspect"] = ["usage"]
        chat = self.show_view("chat", identity)
        chat.catalog_actions["usage"].trigger()
        usage = chat._catalog
        self.assertFalse(usage.refresh_usage.isEnabled())
        self.backend.inspections[0][2].set_result([{"id": "quota-1-primary", "text": "10% remaining"}])
        usage.poll_result()
        self.assertIn("10% remaining", usage.details.toPlainText())
        self.assertTrue(usage.refresh_usage.isEnabled())
        usage.refresh_usage.setFocus()
        QTest.keyClick(usage.refresh_usage, Qt.Key.Key_Space)
        usage.refresh_usage.click()
        self.assertEqual(len(self.backend.inspections), 2)
        self.assertEqual(self.backend.inspections[-1][:2], ("fake", "usage"))
        self.assertFalse(usage.refresh_usage.isEnabled())
        self.assertEqual(usage.details.toPlainText(), "")
        self.backend.inspections[-1][2].set_exception(ValueError("private diagnostics"))
        usage.poll_result()
        self.assertNotIn("private", usage.status.text())
        self.assertTrue(usage.refresh_usage.isEnabled())
        usage.refresh_usage.click()
        self.backend.inspections[-1][2].set_result([{"id": "primary", "text": "80% remaining"}])
        usage.poll_result()
        self.assertEqual(usage.details.toPlainText(), "80% remaining")
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        usage.refresh_usage.click()
        pending = self.backend.inspections[-1][2]
        usage.reject()
        self.assertTrue(pending.cancelled())
        self.assertEqual(len(self.backend.inspections), 4)
        self.assertFalse(self.backend.calls)

    def test_usage_refresh_rechecks_lead_before_requesting_account_data(self):
        identity = self.backend.create()
        for provider in self.backend.state["providers"]:
            provider["inspect"] = ["usage"]
        chat = self.show_view("chat", identity)
        chat.catalog_actions["usage"].trigger()
        usage = chat._catalog
        self.backend.inspections[0][2].set_result([])
        usage.poll_result()
        self.backend.edit(identity, lead="peer")
        usage.refresh_usage.click()
        self.assertIsNone(chat._catalog)
        self.assertEqual(len(self.backend.inspections), 1)

    def test_usage_refresh_cancelled_when_provider_changes_during_lookup(self):
        identity = self.backend.create()
        provider = self.backend.state["providers"][0]
        provider["inspect"] = ["usage"]
        chat = self.show_view("chat", identity)
        chat.catalog_actions["usage"].trigger()
        usage = chat._catalog
        self.backend.inspections[0][2].set_result([])
        usage.poll_result()
        with patch.object(self.backend, "inspect", side_effect=ValueError("private details")):
            usage.refresh_usage.click()
        self.assertTrue(usage.refresh_usage.isEnabled())
        self.assertIn("Could not refresh", usage.status.text())
        self.assertNotIn("private", usage.status.text())
        usage.refresh_usage.click()
        pending = self.backend.inspections[-1][2]
        provider["name"] = "Replacement"
        chat.refresh()
        self.assertTrue(pending.cancelled())
        self.assertIsNone(chat._catalog)
        self.assertEqual(len(self.backend.inspections), 2)

    def test_catalog_read_only_and_errors_do_not_print_raw_diagnostics(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"][0]["inspect"] = ["account", "usage"]
        chat = self.show_view("chat", conversation_id)
        chat.catalog_actions["account"].trigger()
        self.backend.inspections[-1][2].set_result([{"id": "Account", "text": "Signed in <literal>"}])
        account = chat._catalog
        account.poll_result()
        self.assertIsNone(account.apply)
        self.assertTrue(account.details.isReadOnly())
        self.assertEqual(account.details.toPlainText(), "Signed in <literal>")

        chat.catalog_actions["usage"].trigger()
        self.backend.inspections[-1][2].set_exception(ValueError("potentially sensitive backend diagnostics"))
        usage = chat._catalog
        usage.poll_result()
        self.assertIn("Could not load", usage.status.text())
        self.assertNotIn("sensitive", usage.status.text())

    def test_tool_activity_groups_only_adjacent_updates_from_the_same_run(self):
        from PySide6.QtCore import QUrl

        cid = self.backend.create(draft="Unsent")
        lead = self.backend.add_run(cid, status="success")
        first = self.backend.add_run(cid, parent=lead["id"], worker_number=1)
        second = self.backend.add_run(cid, parent=lead["id"], worker_number=2)

        def event(run, text):
            return dict(run, run=run["id"], role="tool", text=text)

        rows = self.backend.history[cid] = [event(first, "Command · Requested")]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript
        document = transcript.document()
        first_link = document.find("Worker 1").charFormat().anchorHref()
        selected = document.find("Requested")
        transcript.setTextCursor(selected)
        rows.append(event(first, "Command · Completed"))
        chat.refresh()
        self.assertEqual(transcript.textCursor().selectedText(), "Requested")
        self.assertIn("Command · Requested\nCommand · Completed", transcript.toPlainText())
        self.assertEqual(document.find("Worker 1").charFormat().anchorHref(), first_link)
        rows.extend([
            event(second, "File change · Requested"),
            event(second, "File change · Failed"),
            event(first, "Another command"),
            dict(first, run=first["id"], role="assistant", text="Report"),
            event(first, "After the reply"),
            event(lead, "Lead only"),
        ])
        chat.refresh()
        text = transcript.toPlainText()
        self.assertEqual(text.count("Worker 1 · Tool"), 3)
        self.assertEqual(text.count("Worker 2 · Tool"), 1)
        self.assertIn("File change · Requested\nFile change · Failed", text)
        self.assertFalse(document.find("File change · Failed").charFormat().isAnchor())
        transcript.anchorClicked.emit(QUrl(first_link))
        self.assertEqual(chat._run_transcript.run_id, first["id"])
        self.assertNotIn("File change · Failed", chat._run_transcript.transcript.toPlainText())
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertFalse(self.backend.calls)

    def test_tool_updates_keep_plan_and_patch_links_separate_during_streaming(self):
        from PySide6.QtCore import QUrl

        cid = self.backend.create()
        run = self.backend.add_run(cid, provider="codex")
        event = dict(run, run=run["id"], role="tool")
        rows = self.backend.history[cid] = [
            dict(event, text="First"),
            dict(event, text="Second"),
            dict(event, text="Plan update\nRead docs"),
            dict(event, text="Third"),
            dict(event, text="Diff update\n" + "+line\n" * 12),
            dict(event, text="Fourth"),
        ]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript
        self.assertIn("First\nSecond", transcript.toPlainText())
        self.assertIn("Review patch", transcript.toPlainText())
        for searching in (True, False):
            transcript.set_searching(searching)
            rows.append(dict(event, text="More"))
            chat.refresh()
            self.assertIn("Fourth\nMore", transcript.toPlainText())
            with patch.object(chat, "_open_activity_previews") as open_preview:
                for label, index in (("Plan update", 1), ("Diff update", 0)):
                    link = transcript.document().find(label).charFormat().anchorHref()
                    transcript.anchorClicked.emit(QUrl(link))
                    open_preview.assert_called_with(selected=index, run_dialog=None)

    def test_worker_headings_open_the_exact_run_without_linking_message_text(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QTextCursor

        cid = self.backend.create(draft="Keep this")
        parent = self.backend.add_run(cid, status="success")
        first = self.backend.add_run(cid, parent=parent["id"], worker_number=1)
        second = self.backend.add_run(cid, parent=parent["id"], worker_number=2)
        rows = self.backend.history[cid] = [
            dict(parent, run=parent["id"], role="user", text="Lead task"),
            dict(first, run=first["id"], role="user", text="First objective"),
            dict(second, run=second["id"], role="tool", text="Worker 1 objective · Fake provider"),
            dict(second, run=second["id"], role="assistant", text="Second result"),
            dict(first, run=first["id"], role="assistant", text="First"),
        ]
        chat = self.show_view("chat", cid)
        chat.run_panel.select_run(second["id"])
        transcript = chat.transcript
        document = transcript.document()
        self.assertFalse(document.find("You · To").charFormat().isAnchor())
        objective = document.find("Worker 1 objective")
        self.assertTrue(objective.charFormat().isAnchor())
        self.assertFalse(document.find("Worker 1 objective", objective).charFormat().isAnchor())
        transcript.setFocus()
        transcript.setTextCursor(objective)
        QTest.keyClick(transcript, Qt.Key.Key_Return)
        self.assertEqual(chat._run_transcript.run_id, first["id"])
        chat._close_run_transcript()
        tool = document.find("Worker 2 · Tool")
        self.assertTrue(tool.charFormat().isAnchor())
        self.assertFalse(tool.charFormat().fontUnderline())
        self.assertTrue(document.find("Worker 2").charFormat().fontUnderline())
        transcript.anchorClicked.emit(QUrl(tool.charFormat().anchorHref()))
        self.assertEqual(chat._run_transcript.run_id, second["id"])
        chat._close_run_transcript()

        rows[-1]["text"] += " result"
        chat.refresh()
        self.assertFalse(document.find("First result").charFormat().isAnchor())
        label = document.find("Fake provider · Worker 1")
        link = label.charFormat().anchorHref()
        self.assertTrue(link)
        label.setPosition(label.selectionStart() + 2, QTextCursor.MoveMode.MoveAnchor)
        transcript.setTextCursor(label)
        transcript.ensureCursorVisible()
        self.app.processEvents()
        QTest.mouseClick(transcript.viewport(), Qt.MouseButton.LeftButton, pos=transcript.cursorRect(label).center())
        dialog = chat._run_transcript
        self.assertEqual(dialog.run_id, first["id"])
        self.assertIn("First result", dialog.transcript.toPlainText())
        self.assertNotIn("Second result", dialog.transcript.toPlainText())
        self.assertFalse(dialog.transcript.document().find("Worker 1 objective").charFormat().isAnchor())
        self.assertEqual(chat.run_panel.selected_run_id(), second["id"])
        chat._close_run_transcript()
        self.assertEqual(chat.composer.toPlainText(), "Keep this")
        self.backend.history[cid] = rows[:1]
        chat.refresh()
        transcript.anchorClicked.emit(QUrl(link))
        self.assertIsNone(chat._run_transcript)
        self.assertFalse(self.backend.calls)

    def test_worker_links_on_earlier_pages_and_search_hits_keep_the_original_run(self):
        from PySide6.QtCore import QUrl

        cid = self.backend.create(draft="Unsent")
        worker = self.backend.add_run(cid, parent="lead", worker_number=3, status="success")
        previous = dict(worker, role="assistant", run=worker["id"], text="Earlier reply", last_sequence=21)
        current = dict(worker, role="tool", run=worker["id"], text="Done", first_sequence=22, has_earlier=True)

        def page(conversation, *, before=None, run_id=None):
            if run_id:
                return [previous, current]
            return [previous] if before else [current]

        self.backend.messages = page
        chat = self.show_view("chat", cid)
        selections = []

        def open_worker():
            dialog = QApplication.activeModalWidget()
            try:
                selections.append(dialog.page.textCursor().selectedText())
                label = dialog.page.document().find("Worker 3")
                dialog.page.anchorClicked.emit(QUrl(label.charFormat().anchorHref()))
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, open_worker)
        chat.transcript.earlier_button.click()
        self.assertEqual(chat._run_transcript.run_id, worker["id"])
        chat._close_run_transcript()
        hit = SimpleNamespace(
            conversation=cid, run=worker["id"], sequence=21, match="reply", trailing_characters=0,
            role=previous["role"],
        )
        QTimer.singleShot(0, open_worker)
        self.assertEqual(chat._open_message_match(hit), "")
        self.assertEqual(chat._run_transcript.run_id, worker["id"])
        self.assertEqual(selections, ["", "reply"])
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertFalse(self.backend.calls)

    def test_same_provider_workers_keep_dispatch_numbers_when_replies_arrive_in_reverse(self):
        cid = self.backend.create()
        parent = self.backend.add_run(cid, status="success")
        first = self.backend.add_run(cid, parent=parent["id"], worker_number=1)
        second = self.backend.add_run(cid, parent=parent["id"], worker_number=2)
        self.backend.history[cid] = [
            {
                "role": role, "provider": "fake", "text": text, "run": run["id"],
                "parent": parent["id"], "worker_number": run["worker_number"],
            }
            for run, role, text in [
                (first, "user", "first objective"),
                (second, "user", "second objective"),
                (second, "tool", "working"),
                (second, "assistant", "early"),
                (first, "assistant", "late"),
            ]
        ]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript.toPlainText()
        self.assertIn("Worker 1 objective", transcript)
        self.assertIn("Worker 2 · Tool", transcript)
        self.assertIn("Worker 2\nearly", transcript)
        self.assertIn("Worker 1\nlate", transcript)
        self.assertTrue(chat.run_panel.select_run(second["id"]))
        self.assertIn("Worker 2", chat.run_panel.runs.currentItem().text(0))
        active = self.show_view("active")
        self.assertIn("Worker 2", active.activity.topLevelItem(1).text(0))

    @patch.dict(os.environ, DOCKPIPE_SURFACE_LAUNCH_ID="embedded-chat")
    def test_return_to_dockpipe_menu_and_f6_request_only_the_embedded_launch(self):
        with patch.object(QApplication, "platformName", return_value="xcb"):
            chat = self.show_view("chat", self.backend.create())
        chat.composer.setPlainText("private unsent draft")
        menu = chat.thread_options.menu()
        actions = menu.actions()
        self.assertIs(actions[actions.index(chat.view_terminal) + 1], chat.return_to_host)
        self.assertIn("Show beside → Terminal", chat.return_to_host.toolTip())
        self.assertFalse(chat.return_to_host.autoRepeat())
        with patch("builtins.print") as output:
            menu.popup(chat.thread_options.mapToGlobal(chat.thread_options.rect().bottomLeft()))
            QApplication.processEvents()
            menu.setActiveAction(chat.return_to_host)
            QTest.keyClick(menu, Qt.Key.Key_Return)
            output.assert_called_once_with("::dockpipe-focus::embedded-chat", flush=True)
            self.assertFalse(menu.isVisible())

            output.reset_mock()
            chat.composer.setFocus()
            QApplication.processEvents()
            QTest.keyClick(chat.composer, Qt.Key.Key_F6)
            output.assert_called_once_with("::dockpipe-focus::embedded-chat", flush=True)
        self.assertEqual(chat.composer.toPlainText(), "private unsent draft")
        self.assertEqual(self.backend.calls, [])

    def test_return_to_dockpipe_menu_requires_x11_and_a_valid_launch(self):
        for platform, launch in (("offscreen", "chat"), ("xcb", ""), ("xcb", "invalid\nmarker")):
            with self.subTest(platform=platform, launch=launch):
                with patch.object(QApplication, "platformName", return_value=platform):
                    with patch.dict(os.environ, DOCKPIPE_SURFACE_LAUNCH_ID=launch):
                        chat = self.show_view("chat", self.backend.create())
                self.assertNotIn(chat.return_to_host, chat.thread_options.menu().actions())
                self.assertIn("Show beside → Terminal", chat.view_terminal.toolTip())

    def test_f6_requests_host_focus_without_sending_the_draft(self):
        chat = self.show_view("chat", self.backend.create())
        chat.composer.setPlainText("private unsent draft")
        chat.composer.setFocus()
        QApplication.processEvents()
        with patch.dict(os.environ, DOCKPIPE_SURFACE_LAUNCH_ID="chat-launch"):
            with patch("builtins.print") as output:
                QTest.keyClick(chat.composer, Qt.Key.Key_F6)
                output.assert_called_once_with("::dockpipe-focus::chat-launch", flush=True)
                output.reset_mock()
                for launch in ("", "invalid\nmarker", "x" * 129):
                    os.environ["DOCKPIPE_SURFACE_LAUNCH_ID"] = launch
                    QTest.keyClick(chat.composer, Qt.Key.Key_F6)
                output.assert_not_called()
        self.assertEqual(chat.composer.toPlainText(), "private unsent draft")
        self.assertEqual(self.backend.calls, [])

    def test_dashboard_requests_existing_chat_only_after_saving_the_link(self):
        identity = self.backend.create()
        recent = self.show_view("recent")
        with patch.dict(os.environ, DOCKPIPE_SURFACE_LAUNCH_ID="widget-launch"):
            with patch("builtins.print") as output:
                recent.open_button.click()
                self.assertEqual(self.backend.focused, (identity, ""))
                output.assert_called_once_with("::dockpipe-focus::widget-launch", flush=True)

                output.reset_mock()
                with patch.object(self.backend, "focus", side_effect=ValueError("Missing chat")):
                    recent.open_button.click()
                output.assert_not_called()

                os.environ["DOCKPIPE_SURFACE_LAUNCH_ID"] = "bad\nmarker"
                recent.open_button.click()
                output.assert_not_called()
        self.assertEqual(self.backend.calls, [])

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
        self.assertTrue(chat.run_panel.select_run(parent["id"]))
        QTest.mouseClick(attention.open_button, Qt.MouseButton.LeftButton)
        self.assertEqual(self.backend.focused, (conversation_id, worker["id"]))
        chat.refresh()
        self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), worker["id"])
        self.assertTrue(chat.show_activity.isChecked())
        self.assertTrue(chat.run_panel.review.isVisible())
        self.assertEqual(self.backend.calls, [])

        worker["status"] = "success"
        chat.refresh()
        attention.refresh()
        self.assertFalse(chat.run_panel.review.isVisible())
        self.assertEqual(attention.activity.topLevelItemCount(), 0)

    def test_dashboard_question_is_private_until_review_and_choice_requires_confirmation(self):
        conversation_id = self.backend.create()
        parent = self.backend.add_run(conversation_id)
        question = self.backend.add_run(
            conversation_id,
            status="question",
            parent=parent["id"],
            question_id="question-1",
            question_text="<Choose a reviewed location>",
            question_options=[
                {"id": "selected", "label": "Current workspace", "description": "Use the approved directory."},
                {"id": "other", "label": "Another workspace"},
            ],
        )
        attention = self.show_view("attention")
        chat = self.show_view("chat", conversation_id)
        item = attention.activity.topLevelItem(0)
        self.assertEqual(item.text(2), "Answer needed")
        for column in range(attention.activity.columnCount()):
            self.assertNotIn("reviewed location", item.text(column))
            self.assertNotIn("Current workspace", item.text(column))

        self.assertTrue(chat.run_panel.select_run(parent["id"]))
        QTest.mouseClick(attention.open_button, Qt.MouseButton.LeftButton)
        capped = self.backend.snapshot()
        capped["runs"] = [parent.copy()]
        with patch.object(self.backend, "snapshot", return_value=capped):
            chat.refresh()
        self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), question["id"])
        self.assertTrue(chat.run_panel.answer_button.isVisible())
        self.assertFalse(chat.run_panel.steer.isVisible())
        observations = {}

        def choose_answer():
            dialog = QApplication.activeModalWidget()
            try:
                observations["dialog"] = isinstance(dialog, QuestionDialog)
                observations["review_disabled"] = not dialog.review_button.isEnabled()
                QTest.keyClick(dialog.choices, Qt.Key.Key_Down)
                observations["description"] = dialog.description.text()
                dialog.review_button.click()
                observations["answer_before_send"] = list(self.backend.answers)
                observations["preview"] = dialog.preview.toPlainText()
                dialog.choices.setCurrentIndex(1)
                dialog.send_button.click()
                observations["changed_choice_not_sent"] = not self.backend.answers
                observations["changed_choice_requires_review"] = dialog.pages.currentWidget() is dialog.entry
                dialog.choices.setCurrentIndex(0)
                dialog.review_button.click()
                dialog.send_button.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, choose_answer)
        QTest.mouseClick(chat.run_panel.answer_button, Qt.MouseButton.LeftButton)
        self.assertEqual(observations, {
            "dialog": True,
            "review_disabled": True,
            "description": "Use the approved directory.",
            "answer_before_send": [],
            "preview": "Current workspace",
            "changed_choice_not_sent": True,
            "changed_choice_requires_review": True,
        })
        self.assertEqual(self.backend.answers, [(question["id"], "question-1", "selected", "")])
        chat.refresh()
        attention.refresh()
        self.assertEqual(attention.activity.topLevelItemCount(), 0)
        self.assertFalse(chat.run_panel.answer_button.isVisible())

    def test_mcp_boolean_review_expires_if_the_option_becomes_text(self):
        cid = self.backend.create()
        request = self.backend.add_run(
            cid,
            status="question",
            question_id="compact-request",
            question_text="MCP server local-tools · Tool format · Field compact. Use compact output?",
            question_options=[
                {"id": "a", "label": "Decline request"},
                {"id": "b", "label": "Cancel request"},
                {"id": "c", "label": "Send boolean: false"},
                {"id": "d", "label": "Send boolean: true"},
            ],
        )
        dialog = QuestionDialog("Codex", "Chat", request, None)
        self.addCleanup(dialog.close)
        sent = []
        dialog.answer.connect(lambda choice, text: sent.append((choice, text)))
        self.assertEqual(dialog.choices.currentIndex(), -1)
        self.assertFalse(dialog.review_button.isEnabled())
        dialog.choices.setCurrentIndex(2)
        dialog.review_button.click()
        self.assertEqual(dialog.preview.toPlainText(), "Send boolean: false")
        self.assertTrue(dialog.send_button.isEnabled())
        self.assertEqual(sent, [])

        request["question_options"][2]["label"] = "Send value: false"
        self.assertFalse(dialog.verify(request))
        self.assertFalse(dialog.send_button.isEnabled())
        self.assertEqual(dialog.preview.toPlainText(), "")
        dialog.send_button.click()
        self.assertEqual(sent, [])

    def test_question_text_limit_and_confirmed_text_stay_out_of_chat_draft(self):
        conversation_id = self.backend.create()
        question = self.backend.add_run(
            conversation_id,
            status="question",
            question_id="question-1",
            question_text="Which convention should I follow?",
            question_options=[],
        )
        chat = self.show_view("chat", conversation_id)
        observations = {}

        def type_answer():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.editor.setPlainText("é" * 2049)
                observations["oversized"] = not dialog.review_button.isEnabled()
                dialog.editor.setPlainText("  ")
                observations["blank"] = not dialog.review_button.isEnabled()
                dialog.editor.setPlainText("Use the project convention.")
                dialog.review_button.click()
                observations["pending"] = list(self.backend.answers)
                dialog.send_button.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, type_answer)
        QTest.mouseClick(chat.run_panel.answer_button, Qt.MouseButton.LeftButton)
        self.assertEqual(observations, {"oversized": True, "blank": True, "pending": []})
        self.assertEqual(self.backend.answers, [(question["id"], "question-1", "", "Use the project convention.")])
        self.assertNotIn("Use the project convention.", chat.transcript.toPlainText())
        self.assertEqual(chat.composer.toPlainText(), "")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "")

    def test_question_keeps_reviewed_answer_after_sqlite_error_for_same_request(self):
        conversation_id = self.backend.create()
        question = self.backend.add_run(
            conversation_id,
            status="question",
            question_id="question",
            question_text="Which convention should I follow?",
            question_options=[],
        )
        chat = self.show_view("chat", conversation_id)
        observations = {}
        answer = self.backend.answer

        def retry_answer():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.editor.setPlainText("Keep this reviewed answer.")
                dialog.review_button.click()
                with patch.object(self.backend, "answer", side_effect=sqlite3.OperationalError("database is busy")):
                    dialog.send_button.click()
                observations["preview"] = dialog.preview.toPlainText()
                observations["status"] = dialog.status.text()
                observations["enabled"] = dialog.send_button.isEnabled()
                observations["answers"] = list(self.backend.answers)
                with patch.object(self.backend, "answer", wraps=answer):
                    dialog.send_button.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, retry_answer)
        QTest.mouseClick(chat.run_panel.answer_button, Qt.MouseButton.LeftButton)
        self.assertEqual(observations, {
            "preview": "Keep this reviewed answer.",
            "status": "The answer could not be submitted. Try sending it again.",
            "enabled": True,
            "answers": [],
        })
        self.assertEqual(self.backend.answers, [(question["id"], "question", "", "Keep this reviewed answer.")])
        self.assertIsNone(chat.run_panel._question_dialog)

    def test_stop_or_expiry_prevents_sending_a_reviewed_question_answer(self):
        conversation_id = self.backend.create()
        question = self.backend.add_run(
            conversation_id,
            status="question",
            question_id="first-question",
            question_text="Pick a direction",
            question_options=[],
        )
        chat = self.show_view("chat", conversation_id)
        self.assertTrue(chat.stop.isVisible())
        self.assertTrue(chat.run_panel.stop.isVisible())
        observations = {}

        def expire_during_review():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.editor.setPlainText("Discard after expiry")
                dialog.review_button.click()
                question["question_id"] = "replacement-question"
                chat.refresh()
                observations["message"] = dialog.status.text()
                observations["preview"] = dialog.preview.toPlainText()
                observations["text_cleared"] = all(
                    not widget.toPlainText() for widget in dialog.findChildren(QPlainTextEdit)
                )
                observations["actions"] = [
                    button.text() for button in dialog.findChildren(QPushButton) if button.isVisible()
                ]
                observations["disabled"] = not dialog.send_button.isEnabled()
                dialog.send_button.click()
            finally:
                dialog.reject()

        QTimer.singleShot(0, expire_during_review)
        QTest.mouseClick(chat.run_panel.answer_button, Qt.MouseButton.LeftButton)
        self.assertEqual(observations, {
            "message": "This question is no longer active.",
            "preview": "",
            "text_cleared": True,
            "actions": ["Close"],
            "disabled": True,
        })
        self.assertEqual(self.backend.answers, [])
        QTest.mouseClick(chat.run_panel.stop, Qt.MouseButton.LeftButton)
        self.assertIn(("cancel", question["id"]), self.backend.calls)

    def test_stop_tree_targets_completed_lead_and_preserves_individual_stop(self):
        identity = self.backend.create()
        lead = self.backend.add_run(identity, status="success")
        first = self.backend.add_run(identity, parent=lead["id"])
        second = self.backend.add_run(identity, parent=lead["id"], provider="peer")
        self.backend.add_run(identity, provider="peer")
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        self.assertTrue(panel.select_run(lead["id"]))
        self.assertFalse(panel.stop.isVisible())
        self.assertTrue(panel.stop_tree.isVisible())
        panel.stop_tree.click()
        self.assertTrue(panel.select_run(first["id"]))
        self.assertTrue(panel.stop_tree.isVisible())
        panel.stop.click()
        panel.stop_tree.click()
        self.assertEqual(self.backend.calls, [
            ("cancel", lead["id"]), ("cancel", first["id"]), ("cancel", lead["id"]),
        ])

        second["status"] = "cancelled"
        chat.refresh()
        self.assertFalse(panel.stop_tree.isVisible())
        self.assertTrue(panel.stop.isVisible())
        self.assertTrue(panel.select_run(lead["id"]))
        self.assertTrue(panel.stop_tree.isVisible())
        first["status"] = "cancelling"
        chat.refresh()
        self.assertFalse(panel.stop_tree.isVisible())
        self.assertFalse(panel.stop.isVisible())

    def test_activity_stop_run_excludes_a_worker_started_before_refresh(self):
        identity = self.backend.create()
        lead = self.backend.add_run(identity)
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        self.assertTrue(panel.select_run(lead["id"]))
        with patch.object(self.backend, "cancel") as stop:
            QTest.mousePress(panel.stop, Qt.MouseButton.LeftButton)
            self.backend.add_run(identity, parent=lead["id"])
            QTest.mouseRelease(panel.stop, Qt.MouseButton.LeftButton)
            stop.assert_called_once_with(lead["id"], include_workers=False)
            stop.reset_mock()
            chat.refresh()
            panel.stop_tree.click()
            stop.assert_called_once_with(lead["id"])

    def test_activity_presses_expire_across_selection_and_request_round_trips(self):
        identity = self.backend.create()
        lead = self.backend.add_run(identity)
        worker = self.backend.add_run(
            identity, parent=lead["id"], status="approval", approval_id="edit", has_command_output=True,
        )
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        opened = []
        panel.output_requested.connect(opened.append)
        with patch.object(panel, "_review") as review:
            for button in (panel.stop, panel.stop_tree, panel.review, panel.command_output):
                button.pressed.emit()
                self.assertTrue(panel.select_run(lead["id"]))
                self.assertTrue(panel.select_run(worker["id"]))
                button.clicked.emit()
            review.assert_not_called()
        self.assertEqual(opened, [])
        self.assertEqual(self.backend.calls, [])

        panel.stop.pressed.emit()
        worker["status_revision"] = worker.get("status_revision", 0) + 2
        chat.refresh()
        panel.stop.clicked.emit()
        self.assertEqual(self.backend.calls, [])

        panel.stop.pressed.emit()
        panel.suspend_requests()
        chat.refresh()
        panel.stop.clicked.emit()
        self.assertEqual(self.backend.calls, [])
        panel.stop.pressed.emit()
        self.backend.add_run(identity, provider="peer")
        chat.refresh()
        panel.stop.clicked.emit()
        self.assertEqual(self.backend.calls, [("cancel", worker["id"])])

    def test_stop_tree_does_not_redirect_when_selection_changes_during_click(self):
        identity = self.backend.create()
        leads = [self.backend.add_run(identity) for _ in range(2)]
        workers = [self.backend.add_run(identity, parent=lead["id"]) for lead in leads]
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        for button in (panel.stop, panel.stop_tree):
            self.assertTrue(panel.select_run(workers[0]["id"]))
            QTest.mousePress(button, Qt.MouseButton.LeftButton)
            self.assertTrue(panel.select_run(workers[1]["id"]))
            QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
            self.assertEqual(self.backend.calls, [])

    def test_stop_all_cannot_follow_a_switch_to_another_chat(self):
        original = self.backend.create()
        other = self.backend.create()
        self.backend.add_run(original)
        self.backend.add_run(other)
        chat = self.show_view("chat", original)
        with patch.object(self.backend, "cancel") as stop:
            QTest.mousePress(chat.stop, Qt.MouseButton.LeftButton)
            chat._open_thread(other)
            self.assertEqual(chat.conversation_id, other)
            QTest.mouseRelease(chat.stop, Qt.MouseButton.LeftButton)
            stop.assert_not_called()

    def test_stop_all_skips_replacement_turns_but_stops_surviving_workers(self):
        identity = self.backend.create()
        lead = self.backend.add_run(identity)
        worker = self.backend.add_run(identity, parent=lead["id"])
        peer = self.backend.add_run(identity, provider="peer")
        chat = self.show_view("chat", identity)
        with patch.object(self.backend, "cancel") as stop:
            QTest.mousePress(chat.stop, Qt.MouseButton.LeftButton)
            lead["status"] = "success"
            self.backend.add_run(identity)
            chat.refresh()
            QTest.mouseRelease(chat.stop, Qt.MouseButton.LeftButton)
            self.assertEqual(stop.call_args_list, [call(worker["id"]), call(peer["id"])])

    def test_stop_all_attempts_each_root_and_retains_earlier_errors(self):
        identity = self.backend.create()
        first = self.backend.add_run(identity)
        self.backend.add_run(identity, parent=first["id"])
        second = self.backend.add_run(identity, provider="peer")
        chat = self.show_view("chat", identity)

        with (
            patch.object(self.backend, "cancel", side_effect=[sqlite3.OperationalError("database is busy"), None]) as stop,
            patch.object(chat, "refresh", wraps=chat.refresh) as refresh,
        ):
            chat.stop.click()
        self.assertEqual(stop.call_args_list, [call(first["id"]), call(second["id"])])
        refresh.assert_called_once_with()
        self.assertTrue(chat.flash.isVisible())
        self.assertIn(f"Run {first['id']} · database is busy", chat.flash.text())

        with (
            patch.object(self.backend, "cancel") as stop,
            patch.object(chat, "refresh", wraps=chat.refresh) as refresh,
        ):
            chat.stop.click()
        self.assertEqual(stop.call_args_list, [call(first["id"]), call(second["id"])])
        refresh.assert_called_once_with()
        self.assertFalse(chat.flash.isVisible())

    def test_failed_draft_save_blocks_switch_until_retry_succeeds(self):
        original = self.backend.create()
        other = self.backend.create()
        self.backend.edit(other, draft="Saved draft in another chat")
        chat = self.show_view("chat", original)
        chat.composer.setPlainText("Unsaved local draft")

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            chat._open_thread(other)
            self.assertEqual(chat.conversation_id, original)
            self.assertEqual(chat.composer.toPlainText(), "Unsaved local draft")
            self.assertIn("Draft could not be saved", chat.flash.text())

        chat._open_thread(other)
        self.assertEqual(chat.conversation_id, other)
        self.assertEqual(chat.composer.toPlainText(), "Saved draft in another chat")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Unsaved local draft")

    def test_snapshot_failure_keeps_sidebar_and_draft_on_displayed_chat(self):
        original = self.backend.create()
        target = self.backend.create()
        self.backend.edit(original, draft="Draft for the first chat")
        self.backend.edit(target, draft="Draft for the second chat")
        chat = self.show_view("chat", original)
        entries = chat.sidebar.list
        target_entry = next(entries.item(index) for index in range(entries.count())
                            if entries.item(index).data(ITEM_DATA) == target)

        with patch.object(self.backend, "snapshot", side_effect=sqlite3.OperationalError("database is locked")):
            entries.setCurrentItem(target_entry)
            self.assertEqual(chat.conversation_id, original)
            self.assertEqual(entries.currentItem().data(ITEM_DATA), original)
            self.assertEqual(chat.composer.toPlainText(), "Draft for the first chat")
            self.assertIn("database is locked", chat.flash.text())
            chat.composer.setPlainText("Edit for the first chat only")

        chat.refresh()
        self.assertTrue(chat._save_draft())
        entries.setCurrentItem(target_entry)
        self.assertEqual(chat.conversation_id, target)
        self.assertEqual(chat.composer.toPlainText(), "Draft for the second chat")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Edit for the first chat only")
        self.assertEqual(self.backend.state["conversations"][1]["draft"], "Draft for the second chat")

    def test_changed_draft_during_delete_requires_new_review(self):
        cid = self.backend.create(draft="Saved")
        chat = self.show_view("chat", cid)
        chat.composer.setPlainText("Pending")

        def change_draft(*_):
            chat.composer.setPlainText("Keep this new draft")
            return True

        with patch.object(chat, "_confirm", side_effect=change_draft):
            chat.delete.trigger()
        self.assertEqual(chat.conversation_id, cid)
        self.assertEqual(chat.composer.draft_text(), "Keep this new draft")
        self.assertTrue(chat._draft_timer.isActive())
        self.assertTrue(chat._save_draft())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep this new draft")

    def test_committed_delete_clears_editor_even_when_snapshot_fails(self):
        deleted = self.backend.create()
        remaining = self.backend.create()
        self.backend.edit(remaining, draft="Draft to keep")
        self.backend.history[deleted] = [{"role": "assistant", "text": "Deleted transcript"}]
        chat = self.show_view("chat", deleted)
        chat.composer.setPlainText("Draft to delete")
        chat._pending_focus = (deleted, "")
        self.backend.focus(remaining)

        with (
            patch.object(chat, "_confirm", return_value=True),
            patch.object(self.backend, "snapshot", side_effect=sqlite3.OperationalError("database is locked")),
            patch.object(self.backend, "edit", wraps=self.backend.edit) as edit,
        ):
            chat.delete.trigger()
            self.assertIsNone(chat.conversation_id)
            self.assertFalse(chat.composer.isEnabled())
            self.assertFalse(chat.model.isEnabled())
            self.assertFalse(chat.send.isEnabled())
            self.assertEqual(chat.composer.toPlainText(), "")
            self.assertNotIn("Deleted transcript", chat.transcript.toPlainText())
            self.assertFalse(chat._draft_pending)
            self.assertFalse(chat._draft_timer.isActive())
            self.assertIsNone(chat._pending_focus)
            self.assertEqual(self.backend.focused, (remaining, ""))
            self.assertIn("database is locked", chat.flash.text())
            self.assertTrue(chat._save_draft())
            edit.assert_not_called()

        chat.refresh()
        self.assertEqual(chat.conversation_id, remaining)
        self.assertTrue(chat.composer.isEnabled())
        self.assertEqual(chat.composer.toPlainText(), "Draft to keep")
        self.assertEqual([item["id"] for item in self.backend.state["conversations"]], [remaining])

    def test_failed_delete_keeps_chat_and_unsaved_draft_editable(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, draft="Previously saved")
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Unsaved edit")

        with (
            patch.object(chat, "_confirm", return_value=True),
            patch.object(self.backend, "delete", side_effect=sqlite3.OperationalError("database is busy")),
        ):
            chat.delete.trigger()

        self.assertEqual(chat.conversation_id, conversation_id)
        self.assertTrue(chat.composer.isEnabled())
        self.assertTrue(chat._draft_pending)
        self.assertEqual(chat.composer.toPlainText(), "Unsaved edit")
        self.assertIn("database is busy", chat.flash.text())
        self.assertTrue(chat._save_draft())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Unsaved edit")

    def test_successful_manual_selection_clears_an_older_pending_dashboard_link(self):
        original = self.backend.create()
        pending = self.backend.create()
        chosen = self.backend.create()
        self.backend.edit(chosen, draft="Draft for the chosen chat")
        chat = self.show_view("chat", original)
        chat.composer.setPlainText("Unsaved draft")
        self.backend.focus(pending)
        with patch.object(self.backend, "edit", side_effect=ValueError("Draft too large")):
            chat.refresh()
            self.assertEqual(chat._pending_focus, (pending, ""))
            self.assertEqual(chat.conversation_id, original)
            self.assertFalse(chat._open_thread(chosen))
            self.assertEqual(chat._pending_focus, (pending, ""))

        chat.composer.setPlainText("Shorter draft")
        self.assertTrue(chat._open_thread(chosen))
        self.assertIsNone(chat._pending_focus)
        chat.refresh()
        self.assertEqual(chat.conversation_id, chosen)
        self.assertEqual(chat.composer.toPlainText(), "Draft for the chosen chat")

    def test_manual_selection_supersedes_link_still_queued_by_dashboard(self):
        original = self.backend.create()
        queued = self.backend.create()
        chosen = self.backend.create()
        chat = self.show_view("chat", original)
        self.backend.focus(queued)

        self.assertTrue(chat._open_thread(chosen))
        self.assertIsNone(chat._pending_focus)
        self.assertIsNone(self.backend.focused)
        chat.refresh()
        self.assertEqual(chat.conversation_id, chosen)

    def test_manual_selection_preserves_link_queued_after_claim(self):
        original = self.backend.create()
        earlier = self.backend.create()
        newer = self.backend.create()
        chosen = self.backend.create()
        chat = self.show_view("chat", original)
        self.backend.focus(earlier)
        snapshot = self.backend.snapshot

        def queue_new_link(*, draft_targets):
            self.assertEqual(draft_targets, (original, chosen))
            self.assertEqual(chat._pending_focus, (earlier, ""))
            self.assertIsNone(self.backend.focused)
            self.backend.focus(newer)
            return snapshot()

        with patch.object(self.backend, "snapshot", side_effect=queue_new_link):
            self.assertTrue(chat._open_thread(chosen))
        self.assertEqual(chat.conversation_id, chosen)
        self.assertEqual(self.backend.focused, (newer, ""))
        chat.refresh()
        self.assertEqual(chat.conversation_id, newer)

    def test_failed_manual_switch_preserves_claimed_dashboard_link(self):
        original = self.backend.create()
        queued = self.backend.create()
        chosen = self.backend.create()
        chat = self.show_view("chat", original)
        self.backend.focus(queued)

        with patch.object(self.backend, "snapshot", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertFalse(chat._open_thread(chosen))
        self.assertEqual(chat.conversation_id, original)
        self.assertEqual(chat._pending_focus, (queued, ""))
        chat.refresh()
        self.assertEqual(chat.conversation_id, queued)

    def test_locked_dashboard_queue_makes_manual_selection_retryable(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "workspace"
        workspace.mkdir()
        state = root / "state"
        self.backend = Backend(workspace, state, {})
        self.addCleanup(self.backend.close)
        self.backend.db.execute("PRAGMA busy_timeout = 0")
        original = self.backend.create()
        queued = self.backend.create()
        chosen = self.backend.create()
        chat = self.show_view("chat", original)
        self.backend.focus(queued)
        other = sqlite3.connect(state / "history.sqlite3")
        self.addCleanup(other.close)

        with other:
            other.execute("BEGIN IMMEDIATE")
            self.assertFalse(chat._open_thread(chosen))
            self.assertEqual(chat.conversation_id, original)
            self.assertIn("database is locked", chat.flash.text())
            self.assertEqual(self.backend.preference("focus"), queued + ":")

        self.assertTrue(chat._open_thread(chosen))
        chat.refresh()
        self.assertEqual(chat.conversation_id, chosen)
        self.assertEqual(self.backend.preference("focus"), "")

    def test_dashboard_link_resolves_missing_snapshot_row_and_reports_deleted_run(self):
        conversation_id = self.backend.create()
        parent = self.backend.add_run(conversation_id)
        older = self.backend.add_run(conversation_id, status="success", parent=parent["id"])
        chat = self.show_view("chat", conversation_id)
        snapshot = self.backend.snapshot()
        snapshot["runs"] = [parent.copy()]

        self.backend.focus(conversation_id, older["id"])
        with patch.object(self.backend, "snapshot", return_value=snapshot):
            chat.refresh()
            self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), older["id"])
            chat.refresh()
            self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), older["id"])

            self.backend.state["runs"].remove(older)
            self.backend.focus(conversation_id, older["id"])
            chat.refresh()
        self.assertIn("requested run was deleted", chat.flash.text())
        self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), parent["id"])

    def test_retained_dashboard_run_clears_only_its_lookup_error_without_reopening_activity(self):
        conversation_id = self.backend.create()
        parent = self.backend.add_run(conversation_id)
        older = self.backend.add_run(conversation_id, status="success", parent=parent["id"])
        chat = self.show_view("chat", conversation_id)
        self.backend.focus(conversation_id, older["id"])
        chat.refresh()
        self.assertTrue(chat.show_activity.isChecked())
        self.assertEqual(chat._linked_run, older["id"])
        self.assertIsNone(chat._pending_focus)
        chat.show_activity.setChecked(False)

        snapshot = self.backend.snapshot()
        snapshot["runs"] = [parent.copy()]
        with patch.object(self.backend, "snapshot", return_value=snapshot):
            with patch.object(self.backend, "selected_run", side_effect=sqlite3.OperationalError("database is busy")):
                chat.refresh()
            self.assertIn("requested run could not be loaded", chat.flash.text())
            self.assertTrue(chat.flash.isVisible())

            chat.refresh()
            self.assertFalse(chat.flash.isVisible())
            self.assertFalse(chat.show_activity.isChecked())
            self.assertTrue(chat.run_panel.select_run(older["id"]))

            with patch.object(self.backend, "selected_run", side_effect=sqlite3.OperationalError("database is busy")):
                chat.refresh()
            chat.composer.setPlainText("Keep this unsent draft")
            with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
                self.assertFalse(chat._save_draft())
            chat.refresh()
            self.assertTrue(chat.flash.isVisible())
            self.assertIn("Draft could not be saved", chat.flash.text())
            self.assertFalse(chat.show_activity.isChecked())

    def test_leaving_chat_discards_its_linked_run_error_only_after_selection_succeeds(self):
        original = self.backend.create()
        other = self.backend.create()
        run = self.backend.add_run(original, status="success")
        chat = self.show_view("chat", original)
        self.backend.focus(original, run["id"])
        with patch.object(self.backend, "selected_run", side_effect=sqlite3.OperationalError("run lookup is busy")):
            chat.refresh()
        self.assertIsNone(chat._linked_run)
        self.assertEqual(chat._pending_focus, (original, run["id"]))
        self.assertIn("run lookup is busy", chat.flash.text())

        with patch.object(chat, "_save_draft", return_value=False):
            self.assertFalse(chat._open_thread(other))
        self.assertEqual(chat.conversation_id, original)
        self.assertTrue(chat.flash.isVisible())
        self.assertIn("run lookup is busy", chat.flash.text())

        with patch.object(self.backend, "messages", side_effect=sqlite3.OperationalError("transcript is busy")):
            self.assertTrue(chat._open_thread(other))
        self.assertIn("transcript is busy", chat.flash.text())
        self.assertNotIn("run lookup is busy", chat.flash.text())

        chat._show_error("An independent action failed")
        self.assertTrue(chat._open_thread(original))
        self.assertTrue(chat.flash.isVisible())
        self.assertEqual(chat.flash.text(), "An independent action failed")

    def test_dashboard_switch_isolates_equal_drafts_and_their_undo_history(self):
        source = self.backend.create(draft="Only for the first lead")
        target = self.backend.create(lead="peer", draft="Shared wording")
        worker = self.backend.add_run(target, provider="peer", parent="lead")
        chat = self.show_view("chat", source)
        chat.composer.selectAll()
        chat.composer.insertPlainText("Shared wording")
        chat.composer.selectAll()
        self.assertTrue(chat.composer.document().isUndoAvailable())

        self.backend.focus(source)
        chat.refresh()
        self.assertTrue(chat.composer.document().isUndoAvailable())
        self.assertTrue(chat.composer.textCursor().hasSelection())

        self.backend.focus(target, worker["id"])
        chat.refresh()
        self.assertEqual(chat.conversation_id, target)
        self.assertEqual(chat.run_panel.selected_run_id(), worker["id"])
        chat.composer.undo()
        self.assertEqual(chat.composer.draft_text(), "Shared wording")
        self.assertFalse(chat.composer.textCursor().hasSelection())
        self.assertFalse(chat.composer.document().isRedoAvailable())
        self.assertFalse(self.backend.calls)

    def test_empty_draft_does_not_carry_redo_into_another_chat(self):
        source = self.backend.create()
        target = self.backend.create()
        chat = self.show_view("chat", source)
        chat.composer.insertPlainText("Only for this chat")
        chat.composer.undo()
        self.assertTrue(chat.composer.document().isRedoAvailable())
        self.assertTrue(chat._open_thread(target))
        chat.composer.redo()
        self.assertEqual(chat.composer.draft_text(), "")
        self.assertFalse(self.backend.calls)

    def test_focus_retries_draft_save_then_direct_run_lookup(self):
        original = self.backend.create()
        target = self.backend.create()
        parent = self.backend.add_run(target)
        worker = self.backend.add_run(target, status="success", parent=parent["id"])
        chat = self.show_view("chat", original)
        chat.composer.setPlainText("Unsaved draft")
        self.backend.focus(target, worker["id"])

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            chat.refresh()
            self.assertEqual(chat.conversation_id, original)
            self.assertEqual(chat.composer.toPlainText(), "Unsaved draft")
            self.assertIsNone(self.backend.focused)

        with patch.object(self.backend, "selected_run",
                          side_effect=sqlite3.OperationalError("database is busy")):
            chat.refresh()
            self.assertEqual(chat.conversation_id, target)
            self.assertIn("requested run could not be loaded", chat.flash.text())
            self.assertNotEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), worker["id"])

        chat.refresh()
        self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), worker["id"])
        self.assertTrue(chat.show_activity.isChecked())
        self.assertFalse(chat.flash.isVisible())
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Unsaved draft")

    def test_failed_model_save_during_dashboard_switch_preserves_just_saved_draft(self):
        original = self.backend.create()
        target = self.backend.create()
        self.backend.edit(original, draft="Earlier saved version")
        chat = self.show_view("chat", original)
        chat.composer.setPlainText("Updated draft")
        chat.model.setText("unsaved-model")
        chat._mark_model_dirty("unsaved-model")
        self.backend.focus(target)

        edit = self.backend.edit

        def reject_model_save(conversation_id, **updates):
            if "models" in updates:
                raise sqlite3.OperationalError("database is busy")
            edit(conversation_id, **updates)

        with patch.object(self.backend, "edit", side_effect=reject_model_save):
            chat.refresh()
            self.assertEqual(chat.conversation_id, original)
            self.assertEqual(chat.composer.toPlainText(), "Updated draft")
            self.assertEqual(self.backend.state["conversations"][0]["draft"], "Updated draft")
            self.assertIn("Model could not be saved", chat.flash.text())
            self.assertEqual(chat._pending_focus, (target, ""))
            chat.composer.insertPlainText("Additional edit. ")

        chat.refresh()
        self.assertEqual(chat.conversation_id, target)
        self.assertIsNone(chat._pending_focus)
        self.assertIn("Updated draft", self.backend.state["conversations"][0]["draft"])
        self.assertIn("Additional edit.", self.backend.state["conversations"][0]["draft"])

    def test_newer_focus_replaces_unresolved_link(self):
        original = self.backend.create()
        earlier = self.backend.create()
        latest = self.backend.create()
        chat = self.show_view("chat", original)
        chat.composer.setPlainText("Draft")
        self.backend.focus(earlier)

        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database is busy")):
            chat.refresh()
            self.assertEqual(chat.conversation_id, original)

        self.backend.focus(latest)
        chat.refresh()
        self.assertEqual(chat.conversation_id, latest)
        self.assertIsNone(chat._pending_focus)
        chat.refresh()
        self.assertEqual(chat.conversation_id, latest)

    def test_transcript_stream_updates_search_and_keeps_current_match(self):
        conversation_id = self.backend.create()
        history = [{"role": "assistant", "text": "First part\r"}]
        self.backend.history[conversation_id] = history
        chat = self.show_view("chat", conversation_id)
        chat._focus_transcript_search()
        search = chat.transcript_search
        search.query.setText("streamed")
        self.assertEqual(search.status.text(), "No matches")

        history[-1]["text"] += "\nstreamed later"
        chat.refresh()
        self.assertTrue(chat.transcript.toPlainText().endswith("First part\nstreamed later"))
        self.assertEqual(chat.transcript.textCursor().selectedText(), "streamed")
        self.assertEqual(search.status.text(), "")

        history[-1]["text"] += "\nstreamed twice"
        chat.refresh()
        search.find_next()
        selection_start = chat.transcript.textCursor().selectionStart()
        history[-1]["text"] += " now"
        chat.refresh()
        self.assertEqual(chat.transcript.textCursor().selectionStart(), selection_start)

    def test_reopening_find_searches_updates_that_arrived_while_hidden(self):
        conversation_id = self.backend.create()
        history = [{"role": "assistant", "text": "First part"}]
        self.backend.history[conversation_id] = history
        chat = self.show_view("chat", conversation_id)
        chat._focus_transcript_search()
        search = chat.transcript_search
        search.query.setText("finding")
        self.assertEqual(search.status.text(), "No matches")
        search.hide()

        history[-1]["text"] += " and another finding"
        chat.refresh()
        chat._focus_transcript_search()
        self.assertEqual(search.status.text(), "")
        self.assertEqual(chat.transcript.textCursor().selectedText(), "finding")

    def test_confirm_releases_message_box_after_reading_choice(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        confirm = object()
        with patch("ui_main.QMessageBox") as factory:
            dialog = factory.return_value
            dialog.addButton.side_effect = [confirm, object()]
            dialog.clickedButton.return_value = confirm
            self.assertTrue(chat._confirm("Title", "Confirm?", "Confirm"))
        dialog.clickedButton.assert_called_once()
        dialog.deleteLater.assert_called_once()

    def test_recover_prompt_copies_only_reviewed_text_into_a_fresh_chat(self):
        source = self.backend.create()
        self.backend.edit(source, lead="peer", both=True, draft="Unsent changes")
        self.backend.history[source] = [
            {"role": "user", "source": "prompt", "text": "Review\u00a0these notes"},
            {"role": "user", "source": "worker", "text": "Worker only"},
        ]
        chat = self.show_view("chat", source)
        with patch("ui_main.confirm_text", return_value=False):
            chat.copy_prompt.trigger()
        self.assertEqual(chat.conversation_id, source)
        with patch("ui_main.confirm_text", return_value=True) as reviewed:
            chat.copy_prompt.trigger()
        self.assertEqual(reviewed.call_args.args[3], "Review\u00a0these notes")
        self.assertIn("default lead", reviewed.call_args.args[2])
        self.assertNotEqual(chat.conversation_id, source)
        original, copied = self.backend.state["conversations"]
        self.assertEqual(original["draft"], "Unsent changes")
        self.assertEqual(copied["lead"], "fake")
        self.assertFalse(copied["both"])
        self.assertEqual(chat.composer.draft_text(), "Review\u00a0these notes")
        self.assertFalse(self.backend.messages(chat.conversation_id))
        self.assertFalse(self.backend.calls)

    def test_recover_prompt_rechecks_the_source_after_review(self):
        source = self.backend.create()
        self.backend.history[source] = [{"role": "user", "text": "First"}]
        chat = self.show_view("chat", source)

        def change_prompt(*args):
            self.backend.history[source].append({"role": "user", "text": "Changed"})
            return True

        with patch("ui_main.confirm_text", side_effect=change_prompt):
            chat.copy_prompt.trigger()
        self.assertEqual(chat.conversation_id, source)
        self.assertEqual(len(self.backend.state["conversations"]), 1)
        self.assertIn("changed", chat.flash.text())
        self.assertFalse(self.backend.calls)

    def test_new_draft_validates_before_creating_any_chat(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            backend = Backend(workspace, root / "state", {})
            try:
                with self.assertRaises(ValueError):
                    backend.create(draft="é" * 50001)
                self.assertFalse(backend.snapshot()["conversations"])
                identity = backend.create(draft="Saved with chat")
                self.assertEqual(backend.conversation(identity)["draft"], "Saved with chat")
                self.assertFalse(backend.snapshot()["runs"])
            finally:
                backend.close()

    def test_prompt_recovery_stops_when_snapshot_cannot_be_verified(self):
        source = self.backend.create()
        self.backend.history[source] = [{"role": "user", "text": "Earlier request"}]
        chat = self.show_view("chat", source)
        with patch.object(self.backend, "snapshot", side_effect=ValueError("History busy")):
            with patch("ui_main.confirm_text", return_value=True):
                chat.copy_prompt.trigger()
            self.assertEqual(len(self.backend.state["conversations"]), 1)
            chat.retry.trigger()
            self.assertEqual(chat.composer.draft_text(), "")
            self.assertIn("History busy", chat.flash.text())
        self.assertFalse(self.backend.calls)

    def test_restore_checks_for_changed_draft_after_replace_confirmation(self):
        source = self.backend.create()
        self.backend.edit(source, draft="Before review")
        self.backend.history[source] = [{"role": "user", "text": "Earlier request"}]
        chat = self.show_view("chat", source)

        def replace_draft(*args):
            chat.composer.setPlainText("Keep these edits")
            return True

        with patch.object(chat, "_confirm", side_effect=replace_draft):
            chat.retry.trigger()
        self.assertEqual(chat.composer.draft_text(), "Keep these edits")
        self.assertIn("changed", chat.flash.text())
        self.assertFalse(self.backend.calls)

    def test_restore_rechecks_chat_before_replacing_even_an_empty_draft(self):
        source = self.backend.create()
        other = self.backend.create()
        self.backend.edit(other, draft="Other chat draft")
        self.backend.history[source] = [{"role": "user", "text": "Earlier request"}]
        self.backend.history[other] = [{"role": "user", "text": "Earlier request"}]
        chat = self.show_view("chat", source)
        self.backend.focus(other)
        chat.retry.trigger()
        self.assertEqual(chat.conversation_id, other)
        self.assertEqual(chat.composer.draft_text(), "Other chat draft")
        self.assertFalse(self.backend.calls)

    def test_restore_rechecks_latest_prompt_and_active_runs(self):
        source = self.backend.create()
        self.backend.edit(source, draft="Keep me")
        self.backend.history[source] = [{"role": "user", "text": "First"}]
        chat = self.show_view("chat", source)

        def change_prompt(*args):
            self.backend.history[source].append({"role": "user", "text": "Second"})
            return True

        with patch.object(chat, "_confirm", side_effect=change_prompt):
            chat.retry.trigger()
        self.assertEqual(chat.composer.draft_text(), "Keep me")
        with patch.object(chat, "_confirm", return_value=True):
            self.backend.add_run(source)
            chat.retry.trigger()
        self.assertEqual(chat.composer.draft_text(), "Keep me")
        self.assertFalse(chat.retry.isEnabled())
        self.assertFalse(self.backend.calls)

    def test_restore_requires_current_routing_and_preserves_whitespace_until_confirmed(self):
        source = self.backend.create()
        self.backend.edit(source, draft="   ")
        self.backend.history[source] = [{"role": "user", "text": "Earlier request"}]
        chat = self.show_view("chat", source)
        with patch.object(chat, "_confirm", return_value=False) as confirm:
            chat.retry.trigger()
        confirm.assert_called_once()
        self.assertEqual(chat.composer.draft_text(), "   ")

        def change_lead(*args):
            self.backend.edit(source, lead="peer")
            return True

        with patch.object(chat, "_confirm", side_effect=change_lead):
            chat.retry.trigger()
        self.assertEqual(chat.composer.draft_text(), "   ")
        with patch.object(chat, "_confirm", return_value=True):
            chat.retry.trigger()
        self.assertEqual(chat.composer.draft_text(), "Earlier request")
        self.assertFalse(self.backend.calls)

    def test_retry_restores_user_prompt_after_worker_objective(self):
        conversation_id = self.backend.create()
        self.backend.history[conversation_id] = [
            {"role": "user", "source": "prompt", "text": "Reviewed chat prompt"},
            {"role": "user", "source": "worker", "text": "Do not restore worker objective"},
        ]
        chat = self.show_view("chat", conversation_id)
        self.assertTrue(chat.retry.isEnabled())
        chat.retry.trigger()
        self.assertEqual(chat.composer.toPlainText(), "Reviewed chat prompt")

    def test_new_run_reusing_approval_id_reopens_activity(self):
        conversation_id = self.backend.create()
        self.backend.add_run(conversation_id, status="approval", approval_id="reused")
        chat = self.show_view("chat", conversation_id)
        chat.show_activity.setChecked(False)

        first_run = self.backend.state["runs"][0]
        first_run["status"] = "success"
        current = self.backend.add_run(conversation_id, status="approval", approval_id="reused")
        chat.refresh()
        self.assertTrue(chat.show_activity.isChecked())
        self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), current["id"])

    def test_archive_requires_a_saved_model_and_restore_remains_available(self):
        cid = self.backend.create()
        chat = self.show_view("chat", cid)
        chat.model.setText("pending")
        chat._mark_model_dirty("pending")
        with patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("busy")) as save:
            chat._toggle_archive()
            save.assert_called_once_with(
                cid, models={"fake": "pending"}, expected_route=(cid, "fake", 0), expected_settings=({}, {}),
            )
        self.assertFalse(self.backend.state["conversations"][0]["archived"])
        self.assertTrue(chat._model_dirty)

        chat._toggle_archive()
        self.assertTrue(self.backend.state["conversations"][0]["archived"])
        chat._toggle_archive()
        self.assertFalse(self.backend.state["conversations"][0]["archived"])

    def test_delegate_reviews_persisted_model_and_rechecks_it_under_lock(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "workspace"
        workspace.mkdir()
        adapter = Path(__file__).with_name("worker.py").resolve()
        provider = Provider("fake", "Fake provider", ("model", "read_only"), adapter)
        self.backend = Backend(workspace, root / "state", {"fake": provider})
        self.addCleanup(self.backend.close)
        cid = self.backend.create()
        self.backend.edit(cid, models={"fake": "model-a"})
        with self.backend.db:
            rid = self.backend.add_run(cid, "fake", "lead")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))

        chat = self.show_view("chat", cid)
        chat.model.setText("model-b")
        chat._mark_model_dirty("model-b")

        def change_model(*args, **kwargs):
            self.assertIn("Model: model-b", args[2])
            self.backend.edit(cid, models={"fake": "model-c"})
            return True

        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(chat, "_worker_objective", return_value=nullcontext(lambda: ("read files", False, None))),
            patch.object(self.backend, "_start") as start,
        ):
            with patch("ui_main.confirm_text", side_effect=change_model):
                chat._delegate()
            start.assert_not_called()
            self.assertIn("Worker settings changed", chat.flash.text())
            with patch("ui_main.confirm_text", return_value=True) as confirm:
                chat._delegate()
            self.assertIn("Model: model-c", confirm.call_args.args[2])
            start.assert_called_once()
            turn = start.call_args.args[0][0][1]
            self.assertEqual(turn.request["model"], "model-c")

    def test_delegate_checks_latest_lead_run(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(conversation_id, status="success")
        self.backend.add_run(conversation_id, status="failure")
        chat = self.show_view("chat", conversation_id)
        self.assertFalse(chat.run_panel.delegate_button.isEnabled())

    def test_transcript_steering_follows_the_open_worker_when_activity_moves(self):
        identity = self.backend.create(draft="Unsent")
        parent = self.backend.add_run(identity, status="success")
        worker = self.backend.add_run(identity, parent=parent["id"], worker_number=1, read_only=True, status_revision=4)
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        chat._open_run_transcript(worker["id"])
        transcript = chat._run_transcript
        self.assertTrue(transcript.steer.isVisible())
        self.assertFalse(transcript.steer.autoDefault())
        instructions = "Check the second example."
        observations = []

        def steer_worker():
            dialog = QApplication.activeModalWidget()
            try:
                editor = dialog.findChild(QPlainTextEdit)
                editor.setPlainText(instructions)
                sibling = self.backend.add_run(
                    identity, parent=parent["id"], worker_number=2, status="question", question_id="question",
                )
                chat.refresh()
                observations.append((chat.run_panel.selected_run_id(), sibling["id"]))
                dialog.findChild(QPushButton, "confirmText").click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, steer_worker)
        transcript.steer.click()
        self.assertEqual(len(observations), 1)
        selected, sibling = observations[0]
        self.assertEqual(selected, sibling)
        self.assertEqual(self.backend.calls, [("steer", worker["id"], instructions, worker["status_revision"])])
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertTrue(transcript.isVisible())

    def test_transcript_steering_expires_on_status_change_or_lost_history(self):
        identity = self.backend.create()
        worker = self.backend.add_run(identity, parent="parent", worker_number=1, read_only=True)
        chat = self.show_view("chat", identity)
        for change in ("finished", "revision", "deleted"):
            with self.subTest(change=change):
                worker["status"] = "running"
                chat.refresh()
                chat._open_run_transcript(worker["id"])
                transcript = chat._run_transcript
                observations = []

                def expire_target():
                    dialog = QApplication.activeModalWidget()
                    try:
                        editor = dialog.findChild(QPlainTextEdit)
                        editor.setPlainText("Keep this for copying")
                        if change == "deleted":
                            self.backend.state["runs"].remove(worker)
                        elif change == "revision":
                            worker["status_revision"] += 2
                        else:
                            worker["status"] = "success"
                        chat.refresh()
                        send = dialog.findChild(QPushButton, "confirmText")
                        observations.append((send.isEnabled(), editor.isReadOnly(), editor.toPlainText()))
                    finally:
                        dialog.accept()

                QTimer.singleShot(0, expire_target)
                transcript.steer.click()
                self.assertEqual(observations, [(False, True, "Keep this for copying")])
                self.assertFalse(self.backend.calls)

    def test_worker_steering_expires_when_selection_changes_or_refresh_fails(self):
        identity = self.backend.create()
        parent = self.backend.add_run(identity)
        worker = self.backend.add_run(identity, parent=parent["id"], worker_number=2, read_only=True)
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        panel = chat.run_panel
        for change in ("selection", "completion", "offline"):
            with self.subTest(change=change):
                worker["status"] = "running"
                chat.refresh()
                self.assertTrue(panel.select_run(worker["id"]))
                observations = []

                def change_target():
                    dialog = QApplication.activeModalWidget()
                    try:
                        editor = dialog.findChild(QPlainTextEdit)
                        editor.setPlainText("Keep my instructions")
                        if change == "selection":
                            panel.select_run(parent["id"])
                            panel.select_run(worker["id"])
                        elif change == "completion":
                            worker["status"] = "success"
                            chat.refresh()
                        else:
                            panel.suspend_requests()
                            chat.refresh()
                        send = next(button for button in dialog.findChildren(QPushButton)
                                    if button.text() == "Send instructions")
                        observations.append((send.isEnabled(), editor.isReadOnly(), editor.toPlainText()))
                    finally:
                        dialog.accept()

                QTimer.singleShot(0, change_target)
                panel.steer.click()
                self.assertEqual(observations, [(False, True, "Keep my instructions")])
                self.assertEqual(self.backend.calls, [])

    def test_steering_dialog_preserves_nonbreaking_spaces_and_outer_whitespace(self):
        identity = self.backend.create()
        run = self.backend.add_run(identity)
        chat = self.show_view("chat", identity)
        chat.show_activity.setChecked(True)
        self.assertTrue(chat.run_panel.select_run(run["id"]))
        self.assertTrue(chat.run_panel.steer.isVisible())
        instructions = "  Read notes\u00a0file.txt\n"

        def enter_text(text):
            def enter():
                dialog = QApplication.activeModalWidget()
                try:
                    dialog.findChild(QPlainTextEdit).setPlainText(text)
                    send = next(
                        button for button in dialog.findChildren(QPushButton) if button.text() == "Send instructions"
                    )
                    send.click()
                finally:
                    if QApplication.activeModalWidget() is dialog:
                        dialog.reject()

            QTimer.singleShot(0, enter)
            chat.run_panel.steer.click()

        enter_text(" \u00a0\n")
        self.assertEqual(self.backend.calls, [])
        enter_text(instructions)
        self.assertEqual(self.backend.calls, [("steer", run["id"], instructions, run["status_revision"])])

    def test_keyboard_reaches_worker_scope_and_settings_before_review(self):
        cid = self.backend.create(draft="Private draft. Quoted draft.")
        self.backend.state["providers"][0].update(
            capabilities=["read_only", "model", "reasoning"], reasoning_efforts=["low", "high"],
        )
        chat = self.show_view("chat", cid)
        chat.transcript.setPlainText("Private text. Quoted notes.")
        chat.transcript.setTextCursor(chat.transcript.document().find("Quoted notes."))
        chat.composer.setTextCursor(chat.composer.document().find("Quoted draft."))
        order = [
            "workerReturnFormat", "workerContext", "workerDraftContext", "workerWriteAccess", "workerCustomSettings",
            "workerModel", "workerReasoning", "confirmText",
        ]
        visited = []

        def enter():
            dialog = QApplication.activeModalWidget()
            try:
                editor = dialog.findChild(QPlainTextEdit)
                editor.setFocus()
                QTest.keyClicks(editor, "Update notes")
                for name in order:
                    QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Tab)
                    control = dialog.focusWidget()
                    if not control.objectName() and isinstance(control, QPushButton):
                        QTest.keyClick(control, Qt.Key.Key_Tab)
                        control = dialog.focusWidget()
                    visited.append(control.objectName())
                    if control.objectName() != name:
                        return
                    if isinstance(control, QComboBox):
                        QTest.keyClick(control, Qt.Key.Key_Down)
                    elif isinstance(control, QLineEdit):
                        QTest.keyClicks(control, "worker-model")
                    else:
                        QTest.keyClick(control, Qt.Key.Key_Space)
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, enter)
        with chat._worker_objective("fake") as compose:
            prompt, writable, settings = compose()
        self.assertEqual(visited, order)
        self.assertTrue(writable)
        self.assertEqual(settings, WorkerSettings("worker-model", "low"))
        self.assertTrue(prompt.startswith("Update notes\n\nReturn a short summary"))
        self.assertIn("> Quoted notes.\n\nSelected draft text", prompt)
        self.assertTrue(prompt.endswith("> Quoted draft."))
        self.assertNotIn("Private text", prompt)
        self.assertNotIn("Private draft", prompt)
        self.assertNotIn("\t", prompt)

    def test_worker_settings_are_optional_and_use_only_the_selected_provider_choices(self):
        cid = self.backend.create()
        self.backend.state["providers"][0].update(
            capabilities=["read_only", "model", "reasoning"], reasoning_efforts=["low", "high"],
        )
        self.backend.edit(cid, models={"fake": "lead-model"}, reasoning={"fake": "high"})
        chat = self.show_view("chat", cid)
        observed = []

        def customize():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.findChild(QPlainTextEdit).setPlainText("Inspect")
                toggle = dialog.findChild(QCheckBox, "workerCustomSettings")
                model = dialog.findChild(QLineEdit, "workerModel")
                effort = dialog.findChild(QComboBox, "workerReasoning")
                observed.append((toggle.isChecked(), model.isVisible(), effort.isVisible()))
                toggle.click()
                observed.append((model.text(), effort.currentData(), [effort.itemData(i) for i in range(effort.count())]))
                model.setText("worker-model")
                effort.setCurrentIndex(effort.findData("low"))
                dialog.accept()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, customize)
        with chat._worker_objective("fake") as compose:
            self.assertEqual(compose(), ("Inspect", False, WorkerSettings("worker-model", "low")))
        self.assertEqual(observed, [(False, False, False), ("lead-model", "high", ["", "low", "high"])])
        self.assertEqual(chat.model.text(), "lead-model")

        def unsupported():
            dialog = QApplication.activeModalWidget()
            observed.append(dialog.findChild(QCheckBox, "workerCustomSettings"))
            dialog.reject()

        QTimer.singleShot(0, unsupported)
        with chat._worker_objective("peer") as compose:
            self.assertEqual(compose(), ("", False, None))
        self.assertIsNone(observed[-1])

    def test_worker_model_lookup_cancels_and_rejects_a_replaced_provider(self):
        cid = self.backend.create()
        self.backend.edit(cid, both=True, models={"peer": "saved"})
        provider = self.backend.state["providers"][1]
        provider["inspect"] = ["models"]
        provider["capabilities"].append("model")
        chat = self.show_view("chat", cid)
        observations = []

        def cancel():
            picker = QApplication.activeModalWidget()
            picker.reject()

        def replace_provider():
            picker = QApplication.activeModalWidget()
            try:
                future = self.backend.inspections[-1][2]
                future.set_result([{"id": "proposed", "text": "Worker model"}])
                picker.poll_result()
                picker.entries.setCurrentRow(1)
                provider["resolver_version"] = "changed"
                picker.apply.click()
                observations.append(picker.status.text())
            finally:
                picker.reject()

        def compose():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.findChild(QPlainTextEdit).setPlainText("Inspect")
                dialog.findChild(QCheckBox, "workerCustomSettings").click()
                browse = dialog.findChild(QPushButton, "workerBrowseModels")
                observations.append(len(self.backend.inspections))
                QTimer.singleShot(0, cancel)
                browse.click()
                observations.append(self.backend.inspections[-1][2].cancelled())
                QTimer.singleShot(0, replace_provider)
                browse.click()
                observations.append(dialog.findChild(QLineEdit, "workerModel").text())
            finally:
                dialog.reject()

        QTimer.singleShot(0, compose)
        with chat._worker_objective("peer") as objective:
            self.assertEqual(objective(), ("", False, None))
        self.assertEqual(observations[:2], [0, True])
        self.assertIn("worker changed", observations[2])
        self.assertEqual(observations[3], "saved")
        self.assertEqual([item[:2] for item in self.backend.inspections], [("peer", "models")] * 2)
        self.assertFalse(self.backend.calls)

    def test_edit_worker_objective_keeps_form_but_requires_new_write_consent(self):
        identity = self.backend.create()
        self.backend.state["providers"][0].update(capabilities=["read_only", "model"])
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)
        chat.transcript.setPlainText("Private excerpt")
        chat.transcript.selectAll()
        route = {
            "provider": "fake", "provider_name": "Fake provider", "workspace": "/workspaces/sample",
            "model": "worker-model", "reasoning": "", "workspace_write": True,
        }
        revised = dict(route, write_objective="Update notes")
        forms = []
        reviews = []

        def compose():
            dialog = QApplication.activeModalWidget()
            editor = dialog.findChild(QPlainTextEdit)
            include = dialog.findChild(QCheckBox, "workerContext")
            writable = dialog.findChild(QCheckBox, "workerWriteAccess")
            result = dialog.findChild(QComboBox, "workerReturnFormat")
            model = dialog.findChild(QLineEdit, "workerModel")
            if not forms:
                editor.setPlainText("Draft notes")
                result.setCurrentText("Checklist")
                include.click()
                writable.click()
                dialog.findChild(QCheckBox, "workerCustomSettings").click()
                model.setText("worker-model")
            forms.append((
                editor.toPlainText(), result.currentText(), include.isChecked(), writable.isChecked(), model.text(),
            ))
            if len(forms) == 2:
                include.click()
                result.setCurrentIndex(0)
                editor.setPlainText("Update notes")
            dialog.findChild(QPushButton, "confirmText").click()
            QTimer.singleShot(0, lambda: handle_dialog(review))

        def review():
            dialog = QApplication.activeModalWidget()
            consent = dialog.findChild(QCheckBox, "reviewOptIn")
            start = dialog.findChild(QPushButton, "confirmText")
            preview = dialog.findChild(QPlainTextEdit).toPlainText()
            reviews.append((preview, consent.isChecked(), start.isEnabled()))
            consent.click()
            if len(reviews) == 1:
                dialog.findChild(QPushButton, "editReview").click()
                QTimer.singleShot(0, lambda: handle_dialog(compose))
            else:
                start.click()

        def handle_dialog(action):
            dialog = QApplication.activeModalWidget()
            try:
                action()
            finally:
                if dialog is not None and QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(self.backend, "worker_route", side_effect=[route, revised], create=True) as prepare,
            patch.object(self.backend, "delegate", create=True) as delegate,
        ):
            QTimer.singleShot(0, lambda: handle_dialog(compose))
            chat._delegate()
        self.assertEqual(forms, [("Draft notes", "Checklist", True, True, "worker-model")] * 2)
        self.assertIn("> Private excerpt", reviews[0][0])
        self.assertEqual(reviews[1], ("Update notes", False, False))
        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(prepare.call_args.kwargs, {
            "write_objective": "Update notes", "settings": WorkerSettings("worker-model", ""),
        })
        delegate.assert_called_once_with(identity, "fake", "Update notes", reviewed_route=revised)

    def test_duplicate_worker_reopens_objective_without_reusing_capture_or_review(self):
        identity = self.backend.create()
        self.backend.state["providers"][0].update(capabilities=["read_only", "model", "terminal_output"])
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)
        original = {"provider": "fake", "model": "worker-model", "capture_output": True}
        revised = dict(original, capture_output=False)
        restored = []

        def enter():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.findChild(QPlainTextEdit).setPlainText("Inspect notes")
                dialog.findChild(QCheckBox, "workerCustomSettings").click()
                dialog.findChild(QLineEdit, "workerModel").setText("worker-model")
                dialog.findChild(QCheckBox, "workerCaptureOutput").click()
                dialog.accept()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        def revise():
            dialog = QApplication.activeModalWidget()
            try:
                editor = dialog.findChild(QPlainTextEdit)
                restored.append((
                    editor.toPlainText(),
                    dialog.findChild(QLineEdit, "workerModel").text(),
                    dialog.findChild(QCheckBox, "workerCaptureOutput").isChecked(),
                    any(label.isVisible() and "already active" in label.text() for label in dialog.findChildren(QLabel)),
                ))
                editor.setPlainText("Inspect examples")
                dialog.accept()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        def dispatch(cid, provider, objective, *, reviewed_route):
            if reviewed_route is original:
                QTimer.singleShot(0, revise)
                raise DuplicateWorkerError("This worker task is already active.")

        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(chat, "_confirm_worker", return_value=True) as confirm,
            patch.object(self.backend, "worker_route", side_effect=[original, revised], create=True) as prepare,
            patch.object(self.backend, "delegate", side_effect=dispatch, create=True) as delegate,
        ):
            QTimer.singleShot(0, enter)
            chat._delegate()
        self.assertEqual(restored, [("Inspect notes", "worker-model", False, True)])
        self.assertEqual(confirm.call_args_list, [call(original, "Inspect notes"), call(revised, "Inspect examples")])
        self.assertEqual(prepare.call_args.kwargs["settings"], WorkerSettings("worker-model", ""))
        delegate.assert_called_with(identity, "fake", "Inspect examples", reviewed_route=revised)

    def test_worker_write_access_requires_a_separate_review(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)
        route = {
            "provider": "fake", "provider_name": "Fake provider", "workspace": "/workspaces/sample",
            "model": "", "reasoning": "", "workspace_write": True, "write_objective": "Edit notes",
        }

        def enter_objective():
            dialog = QApplication.activeModalWidget()
            try:
                checkbox = dialog.findChild(QCheckBox, "workerWriteAccess")
                self.assertFalse(checkbox.isChecked())
                checkbox.click()
                dialog.findChild(QPlainTextEdit).setPlainText("Edit notes")
                dialog.accept()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(self.backend, "worker_route", return_value=route, create=True) as prepare,
            patch.object(self.backend, "delegate", create=True) as delegate,
            patch("ui_main.confirm_text", return_value=False) as confirm,
        ):
            QTimer.singleShot(0, enter_objective)
            chat._delegate()
            prepare.assert_called_once_with(identity, "fake", write_objective="Edit notes")
            self.assertIn("Workspace write", confirm.call_args.args[2])
            self.assertIn("edit the shared workspace", confirm.call_args.kwargs["opt_in"])
            delegate.assert_not_called()
            confirm.return_value = True
            QTimer.singleShot(0, enter_objective)
            chat._delegate()
            delegate.assert_called_once_with(identity, "fake", "Edit notes", reviewed_route=route)

    def test_worker_objective_dialog_preserves_nonbreaking_space_in_review_and_dispatch(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)
        objective = "Read notes\u00a0file.txt"
        route = {
            "provider": "fake", "provider_name": "Fake provider", "workspace": "/workspaces/sample",
            "model": "", "reasoning": "",
        }

        def enter_objective():
            dialog = QApplication.activeModalWidget()
            try:
                editor = dialog.findChild(QPlainTextEdit)
                editor.setPlainText(objective)
                review = next(button for button in dialog.findChildren(QPushButton) if button.text() == "Review objective")
                review.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(self.backend, "worker_route", return_value=route, create=True) as prepare,
            patch.object(self.backend, "delegate", create=True) as delegate,
            patch("ui_main.confirm_text", return_value=True) as confirm,
        ):
            QTimer.singleShot(0, enter_objective)
            chat._delegate()
        prepare.assert_called_once_with(identity, "fake", read_objective=objective)
        self.assertEqual(confirm.call_args.args[3], objective)
        delegate.assert_called_once_with(identity, "fake", objective, reviewed_route=route)

    def test_worker_prompt_quotes_only_opted_in_selection_and_binds_write_review(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)
        chat.transcript.setPlainText("Private\nShared 🌱\nNotes\u00a0here\nExcluded")
        cursor = chat.transcript.document().find("Shared")
        end = chat.transcript.document().find("here").selectionEnd()
        cursor.setPosition(end, cursor.MoveMode.KeepAnchor)
        chat.transcript.setTextCursor(cursor)
        observations = []

        def enter():
            dialog = QApplication.activeModalWidget()
            try:
                include = dialog.findChild(QCheckBox, "workerContext")
                formats = dialog.findChild(QComboBox, "workerReturnFormat")
                review = dialog.findChild(QPushButton, "confirmText")
                observations.append((include.isVisible(), include.isChecked(), formats.currentText()))
                formats.setCurrentText("JSON")
                include.click()
                observations.append(review.isEnabled())
                dialog.findChild(QCheckBox, "workerWriteAccess").click()
                editor = dialog.findChild(QPlainTextEdit)
                editor.setPlainText("é" * 3999)
                observations.append(review.isEnabled())
                editor.setPlainText("Check this")
                review.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        route = {
            "provider": "fake", "provider_name": "Fake provider", "workspace": "/workspaces/sample",
            "model": "", "reasoning": "", "workspace_write": True,
        }
        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(self.backend, "worker_route", return_value=route, create=True) as prepare,
            patch.object(self.backend, "delegate", create=True) as delegate,
            patch("ui_main.confirm_text", return_value=True) as confirm,
        ):
            QTimer.singleShot(0, enter)
            chat._delegate()
        self.assertEqual(observations, [(True, False, "Default reply"), False, False])
        prompt = confirm.call_args.args[3]
        self.assertTrue(prompt.startswith("Check this\n\nReturn only a JSON object"))
        self.assertTrue(prompt.endswith("> Shared 🌱\n> Notes\u00a0here"))
        self.assertNotIn("Private", prompt)
        self.assertNotIn("Excluded", prompt)
        prepare.assert_called_once_with(identity, "fake", write_objective=prompt)
        delegate.assert_called_once_with(identity, "fake", prompt, reviewed_route=route)

    def test_worker_picker_rechecks_provider_before_reading_selected_text(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)

        def remove_provider(*args):
            self.backend.state["providers"].pop(0)
            chat.refresh()
            return "fake"

        with (
            patch.object(chat, "_pick_provider", side_effect=remove_provider),
            patch.object(chat, "_show_error") as error,
            patch("ui_main.worker_objective") as compose,
        ):
            chat._delegate()
            compose.assert_not_called()
            error.assert_called_once()

    def test_worker_prompt_expires_when_the_lead_changes_during_composition(self):
        identity = self.backend.create()
        self.backend.edit(identity, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(identity, status="success")
        self.backend.add_run(identity, provider="peer", status="success")
        chat = self.show_view("chat", identity)

        def change_lead():
            self.backend.edit(identity, lead="peer", routing_revision=1)
            return "Inspect this selection", False, None

        route = {
            "provider": "fake", "provider_name": "Fake provider", "workspace": "/workspaces/sample",
            "model": "", "reasoning": "", "lead": "peer",
        }
        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(chat, "_worker_objective", return_value=nullcontext(change_lead)),
            patch.object(chat, "_show_error") as error,
            patch.object(self.backend, "worker_route", return_value=route, create=True) as prepare,
            patch("ui_main.confirm_text", return_value=False) as confirm,
        ):
            chat._delegate()
            prepare.assert_not_called()
            confirm.assert_not_called()
            error.assert_called_once()

    def test_worker_confirmation_expires_when_routing_is_restored(self):
        identity = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.add_run(identity, status="success")
        chat = self.show_view("chat", identity)
        route = {
            "provider": "fake", "provider_name": "Fake provider", "workspace": "/workspaces/sample",
            "model": "", "reasoning": "", "workspace_write": True,
        }

        def restore_routing(*args, **kwargs):
            self.backend.edit(identity, both=True, routing_revision=1)
            self.backend.edit(identity, both=False, routing_revision=2)
            return True

        with (
            patch.object(chat, "_pick_provider", return_value="fake"),
            patch.object(chat, "_worker_objective", return_value=nullcontext(lambda: ("Edit fixture", True, None))),
            patch.object(self.backend, "worker_route", return_value=route, create=True),
            patch("ui_main.confirm_text", side_effect=restore_routing) as confirm,
            patch.object(self.backend, "delegate", create=True) as delegate,
            patch.object(chat, "_show_error") as error,
        ):
            chat._delegate()
            confirm.assert_called_once()
            delegate.assert_not_called()
            error.assert_called_once()

    def test_worker_prompt_selection_is_never_implicitly_shared(self):
        chat = self.show_view("chat", self.backend.create(draft="Private unsent text"))
        chat.composer.selectAll()
        chat.transcript.setPlainText("Keep private")
        chat.transcript.selectAll()

        def enter():
            dialog = QApplication.activeModalWidget()
            dialog.findChild(QPlainTextEdit).setPlainText("Only this")
            dialog.accept()

        QTimer.singleShot(0, enter)
        with chat._worker_objective("fake") as compose:
            self.assertEqual(compose(), ("Only this", False, None))

    def test_worker_can_remove_draft_quote_to_fit_write_limit_and_keep_chat_quote(self):
        draft = "é" * 4000
        chat = self.show_view("chat", self.backend.create(draft=draft))
        chat.composer.selectAll()
        chat.transcript.setPlainText("Shared notes")
        chat.transcript.selectAll()
        states = []

        def enter():
            dialog = QApplication.activeModalWidget()
            dialog.findChild(QPlainTextEdit).setPlainText("Update example")
            dialog.findChild(QCheckBox, "workerContext").click()
            dialog.findChild(QCheckBox, "workerWriteAccess").click()
            include = dialog.findChild(QCheckBox, "workerDraftContext")
            review = dialog.findChild(QPushButton, "confirmText")
            states.append(review.isEnabled())
            include.click()
            states.append(review.isEnabled())
            include.click()
            states.append(review.isEnabled())
            dialog.accept()

        QTimer.singleShot(0, enter)
        with chat._worker_objective("fake") as compose:
            prompt, writable, _ = compose()
        self.assertEqual(states, [True, False, True])
        self.assertTrue(writable)
        self.assertTrue(prompt.endswith("> Shared notes"))
        self.assertNotIn("é", prompt)
        self.assertEqual(chat.composer.draft_text(), draft)

    def test_workspace_worker_threshold_requires_confirmation(self):
        chat = self.show_view("chat", self.backend.create())
        with (
            patch.object(self.backend, "worker_token_threshold", return_value=100, create=True),
            patch.object(self.backend, "set_worker_token_threshold", create=True) as save,
            patch("ui_main.QInputDialog.getInt", side_effect=[(0, False), (150, True)]) as ask,
        ):
            chat._set_worker_token_threshold()
            save.assert_not_called()
            self.assertIn("single call can exceed", ask.call_args.args[2])
            self.assertEqual(ask.call_args.args[3], 100)
            chat._set_worker_token_threshold()
            save.assert_called_once_with(150)

    def test_matching_provider_names_identify_the_lead_before_and_after_handoff(self):
        cid = self.backend.create(draft="Check this")
        first, second = self.backend.state["providers"]
        first["capabilities"].append("read_only")
        first["name"] = "Review"
        second["name"] = "Review"
        chat = self.show_view("chat", cid)
        self.assertEqual(chat.lead.currentText(), "Lead · Review (fake)")
        self.assertEqual(chat.lead.itemText(chat.lead.findData("peer")), "Lead · Review (peer)")
        with patch.object(chat, "_confirm", return_value=True) as enable:
            chat.enable_both.click()
        self.assertIn("Review (fake) and Review (peer)", enable.call_args.args[1])
        self.assertEqual(chat.send.text(), "Send to fake")
        self.assertTrue(chat.broadcast.isEnabled())
        with patch.object(chat, "_confirm", return_value=True) as handoff:
            chat._change_lead(chat.lead.findData("peer"))
        self.assertIn("from Review (fake) to Review (peer)", handoff.call_args.args[1])
        self.assertEqual(chat.send.text(), "Send to peer")
        self.assertIn("Review (peer)", chat.send.accessibleName())
        self.assertIn("Review (peer)", chat.send.toolTip())
        self.assertEqual(chat.composer.draft_text(), "Check this")
        self.assertEqual(self.backend.calls, [])
        with patch.object(self.backend, "send", wraps=self.backend.send) as dispatch:
            chat.send.click()
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.kwargs["expected_lead_route"][0], "peer")
        self.assertFalse(dispatch.call_args.kwargs["broadcast"])

    def test_dual_send_names_the_recipient_without_a_provider_keyboard_shortcut(self):
        cid = self.backend.create(draft="For the lead")
        self.backend.edit(cid, both=True)
        first, second = self.backend.state["providers"]
        first["capabilities"].append("read_only")
        first["name"] = "R&D"
        second["name"] = "Claude"
        chat = self.show_view("chat", cid)
        chat.resize(420, 600)
        self.app.processEvents()
        self.assertEqual(chat.send.text(), "Send to R&&D")
        self.assertTrue(chat.send.shortcut().isEmpty())
        self.assertIn("R&D", chat.send.accessibleName())
        for name in ("Both", " BOTH… ", "Both ...", " ", "A\nB"):
            with self.subTest(name=name):
                first["name"] = name
                chat.refresh()
                self.assertEqual(chat.send.text(), "Send to fake")
                self.assertEqual(chat.send.accessibleName(), "Send only to the lead (fake)")
                self.assertEqual(chat.send.toolTip(), "Send only to the lead (fake) (Ctrl+Enter)")
        first["name"] = "W" * 100
        chat.refresh()
        self.app.processEvents()
        self.assertEqual(chat.send.text(), "Send to fake")
        self.assertEqual(chat.width(), 420)
        self.assertIn(first["name"], chat.send.toolTip())
        self.backend.edit(cid, both=False)
        chat.refresh()
        self.assertEqual(chat.send.text(), "Send")
        self.assertFalse(self.backend.calls)

    def test_dual_chat_shows_eligible_worker_providers_without_a_second_picker(self):
        cid = self.backend.create(draft="Keep this draft")
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat", cid)
        self.assertFalse(chat.worker_choices.isVisible())
        self.backend.edit(cid, both=True)
        chat.refresh()
        self.assertTrue(chat.worker_choices.isVisible())
        self.assertEqual(chat.worker_choices.text(), "Worker options · Fake provider, Peer provider")
        self.assertTrue(chat.broadcast.isEnabled())
        self.backend.state["providers"][1]["name"] = "Fake provider"
        chat.refresh()
        self.assertEqual(chat.worker_choices.text(), "Worker options · Fake provider (fake), Fake provider (peer)")
        self.backend.state["providers"][1]["name"] = "Peer provider"
        self.backend.state["providers"][1]["error"] = "Unavailable"
        chat.refresh()
        self.assertEqual(chat.worker_choices.text(), "Worker options · Fake provider")
        self.assertFalse(chat.broadcast.isEnabled())
        self.backend.state["providers"][1].pop("error")
        self.backend.add_run(cid)
        chat.show_activity.setChecked(True)
        chat.refresh()
        self.assertFalse(chat.worker_choices.isVisible())
        self.assertTrue(chat.run_panel.worker_status.isVisible())
        self.assertEqual(chat.run_panel.worker_status.text(), "Worker options · Fake provider, Peer provider")
        self.backend.exhausted_worker_budgets.add(cid)
        chat.refresh()
        self.assertIn("budget reached", chat.run_panel.worker_status.text())
        self.assertNotIn("Worker options", chat.run_panel.worker_status.text())
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(self.backend.calls)

    def test_usage_warning_opens_only_the_displayed_worker_without_changing_activity(self):
        cid = self.backend.create(draft="Unsent")
        lead = self.backend.add_run(cid, status="success")
        first = self.backend.add_run(cid, parent=lead["id"], worker_number=1, status="success")
        second = self.backend.add_run(cid, parent=lead["id"], worker_number=2, status="success")
        self.backend.exhausted_worker_budgets.add(cid)
        warning = WorkerBudget(blocked_reason="Worker 1 usage is unconfirmed.", unconfirmed_run=first["id"])
        replacement = WorkerBudget(blocked_reason="Worker 2 usage is unconfirmed.", unconfirmed_run=second["id"])
        with patch.object(self.backend, "delegation_budget", return_value=warning) as budget:
            chat = self.show_view("chat", cid)
            chat.show_activity.setChecked(True)
            panel = chat.run_panel
            panel.select_run(lead["id"])
            button = panel.inspect_budget
            self.assertTrue(button.isVisible())
            self.assertEqual(button.accessibleDescription(), warning.blocked_reason)
            button.pressed.emit()
            budget.return_value = replacement
            chat.refresh()
            button.clicked.emit()
            self.assertIsNone(chat._run_transcript)

            budget.return_value = warning
            button.click()
            self.assertIsNone(chat._run_transcript)
            button.click()
            self.assertEqual(chat._run_transcript.run_id, first["id"])
            self.assertEqual(panel.selected_run_id(), lead["id"])
            self.assertEqual(chat.composer.toPlainText(), "Unsent")
            budget.return_value = WorkerBudget()
            chat.refresh()
            self.assertTrue(button.isHidden())

    def test_delegate_uses_backend_options_and_explains_worker_budget(self):
        conversation_id = self.backend.create()
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.state["providers"].append({
            "id": "peer-two", "name": "Second peer", "capabilities": ["read_only"],
        })
        self.backend.add_run(conversation_id, status="success")
        chat = self.show_view("chat", conversation_id)
        self.assertTrue(chat.dual.isEnabled())
        with patch.object(chat, "_confirm", return_value=True) as confirm:
            chat.dual.trigger()
        self.assertIn("exactly two", confirm.call_args.args[1])
        self.assertTrue(self.backend.state["conversations"][0]["both"])
        chat.composer.setPlainText("Request")
        self.assertFalse(chat.broadcast.isEnabled())

        with patch.object(self.backend, "worker_options", return_value=[]):
            chat.refresh()
            self.assertFalse(chat.worker_choices.isVisible())
            self.assertFalse(chat.run_panel.delegate_button.isEnabled())

        with patch.object(self.backend, "worker_options", return_value=["peer-two"]):
            chat.refresh()
            self.assertEqual(chat.worker_choices.text(), "Worker options · Second peer")
            self.assertTrue(chat.run_panel.delegate_button.isEnabled())
            with patch.object(chat, "_pick_provider", return_value="") as pick:
                chat._delegate()
            providers = pick.call_args.args[1]
            self.assertEqual([item["id"] for item in providers], ["peer-two"])

        self.backend.exhausted_worker_budgets.add(conversation_id)
        chat.show_activity.setChecked(True)
        chat.refresh()
        self.assertFalse(chat.run_panel.delegate_button.isEnabled())
        self.assertTrue(chat.run_panel.worker_status.isVisible())
        self.assertIn("Start a new lead turn", chat.run_panel.worker_status.text())

    def test_summarize_can_use_stored_report_outside_capped_snapshot(self):
        conversation_id = self.backend.create()
        parent = self.backend.add_run(conversation_id, status="success")
        self.backend.add_run(conversation_id, status="success", parent=parent["id"])
        snapshot = self.backend.snapshot()
        snapshot["runs"] = [parent.copy()]
        with patch.object(self.backend, "snapshot", return_value=snapshot):
            chat = self.show_view("chat", conversation_id)
        self.assertTrue(chat.summarize.isEnabled())

    def test_summary_does_not_start_until_edited_model_is_saved(self):
        conversation_id = self.backend.create()
        self.backend.edit(conversation_id, models={"fake": "saved-model"})
        parent = self.backend.add_run(conversation_id, status="success")
        self.backend.add_run(conversation_id, status="success", parent=parent["id"])
        chat = self.show_view("chat", conversation_id)
        self.assertTrue(chat.summarize.isEnabled())
        chat.model.setText("bad model")
        chat._mark_model_dirty("bad model")

        with (
            patch.object(self.backend, "edit", side_effect=ValueError("Invalid model ID")),
            patch.object(self.backend, "preview_summary", create=True) as preview,
            patch.object(self.backend, "summarize", create=True) as dispatch,
            patch("ui_main.confirm_summary") as confirm,
        ):
            chat.summarize.trigger()
        preview.assert_not_called()
        confirm.assert_not_called()
        dispatch.assert_not_called()
        self.assertIn("Model could not be saved", chat.flash.text())
        self.assertEqual(chat.model.text(), "bad model")

        chat.model.setText("corrected-model")

        review = SimpleNamespace(
            prompt="Worker report",
            lead=SimpleNamespace(id="fake", name="Fake provider"),
            model="corrected-model",
            reasoning="high",
            read_only=False,
            workspace="/workspaces/sample",
            thread="private-thread",
            history=SimpleNamespace(latest_run=""),
        )

        def preview_saved_model(cid):
            self.assertEqual(self.backend.state["conversations"][0]["models"], {"fake": "corrected-model"})
            return review

        with (
            patch.object(self.backend, "preview_summary", create=True, side_effect=preview_saved_model) as preview,
            patch.object(self.backend, "summarize", create=True) as dispatch,
            patch("ui_main.confirm_summary", side_effect=lambda parent, description, review, **actions: review) as confirm,
        ):
            chat.summarize.trigger()
        preview.assert_called_once_with(conversation_id)
        description, reviewed = confirm.call_args.args[1:]
        self.assertIn("corrected-model", description)
        self.assertIn("high", description)
        self.assertIn("Resume the lead thread", description)
        self.assertNotIn("private-thread", description)
        self.assertIs(reviewed, review)
        dispatch.assert_called_once_with(conversation_id, review)

    def _chat_with_worker_reports(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / "workspace"
        workspace.mkdir()
        adapter = Path(__file__).with_name("worker.py").resolve()
        provider = Provider("fake", "Fake provider", ("read_only",), adapter)
        self.backend = Backend(workspace, root / "state", {"fake": provider})
        self.addCleanup(self.backend.close)
        conversation_id = self.backend.create()
        with self.backend.db:
            parent = self.backend.add_run(conversation_id, "fake", "Lead prompt")
            worker = self.backend.add_run(conversation_id, "fake", "Worker task", parent=parent, source="worker")
            self.backend.append(worker, "assistant", "Worker report")
            self.backend.db.execute("UPDATE runs SET status='success'")
        return self.show_view("chat", conversation_id), parent

    def test_summary_lead_history_rechecks_each_page_and_keeps_worker_exclusions(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        review = self.backend.preview_summary(cid)
        self.assertEqual(review.history.latest_run, parent)
        with self.backend.db:
            self.backend.add_run(cid, "fake", "Other access mode", source="review", read_only=True)
            self.backend.db.execute("UPDATE runs SET status='success'")
        self.assertEqual(review, self.backend.preview_summary(cid))

        with patch("ui_main.confirm_summary", return_value=None) as confirm:
            chat._summarize()
        dialog = SummaryDialog(*confirm.call_args.args, **confirm.call_args.kwargs)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.share_text.click()
        prompt = dialog.prompt.toPlainText()
        with patch("ui_main.EarlierMessages") as viewer:
            dialog.view_lead.click()
        self.assertIn("Last local writable turn", viewer.call_args.kwargs["run_title"])
        load = viewer.call_args.args[1]
        self.assertEqual([message["text"] for message in load(cid)], ["Lead prompt"])
        self.assertFalse(dialog.share_text.isChecked())
        self.assertEqual(dialog.prompt.toPlainText(), prompt)
        with self.backend.db:
            self.backend.add_run(cid, "fake", "New attempt", source="compact")
        with patch.object(self.backend, "messages") as messages:
            with self.assertRaisesRegex(ValueError, "lead history changed"):
                load(cid, before=50)
            messages.assert_not_called()

    def test_worker_usage_groups_reported_amounts_without_filling_missing_values(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            self.backend.db.execute(
                "UPDATE runs SET run_tokens=12345, cost_usd_micros=0 WHERE parent=?", (parent,),
            )
            self.backend.db.execute(
                "UPDATE runs SET run_tokens=999999, cost_usd_micros=777777 WHERE id=?", (parent,),
            )
            failed = self.backend.add_run(
                cid, "fake", "Private task", parent=parent, source="worker",
                requested_model="private-worker-model", requested_reasoning="high",
            )
            other = self.backend.add_run(cid, "codex", "Other task", parent=parent, source="worker")
            self.backend.db.execute(
                "UPDATE runs SET status='failure', cost_usd_micros=1234567 WHERE id=?", (failed,),
            )
            self.backend.db.execute("UPDATE runs SET status='success', run_tokens=0 WHERE id=?", (other,))

        review = self.backend.preview_summary(cid)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertIn("$1.234567 USD", dialog.details.text())
        dialog.share_text.click()
        before = dialog.prompt.toPlainText()
        dialog.tabs.setCurrentWidget(dialog.usage)
        self.assertTrue(dialog.usage.isReadOnly())
        text = dialog.usage.toPlainText()
        self.assertIn("All providers · 3 workers\n12,345 tokens (2 of 3) · $1.234567 USD (2 of 3)", text)
        self.assertIn(
            "Worker 2 · Failed · — tokens · $1.234567 USD\n"
            "    Requested model · private-worker-model · Requested reasoning · high",
            text,
        )
        self.assertNotIn("private-worker-model", before)
        self.assertIn("fake · 2 workers", text)
        self.assertIn("12,345 tokens (1 of 2)", text)
        self.assertIn("$1.234567 USD (2 of 2)", text)
        self.assertIn("Worker 1 · Completed · 12,345 tokens · $0.000000 USD", text)
        self.assertIn("Worker 2 · Failed · — tokens · $1.234567 USD", text)
        self.assertIn("codex · 1 worker", text)
        self.assertIn("0 tokens (1 of 1)", text)
        self.assertIn("— USD (0 of 1)", text)
        for excluded in ("999,999", "0.777777", "Private task", "Other task"):
            self.assertNotIn(excluded, text)
        self.assertEqual(dialog.selector.currentIndex(), 1)
        self.assertFalse(dialog.share_text.isChecked())
        self.assertEqual(dialog.prompt.toPlainText(), before)
        for excluded in ("12345", "1.234567", "1234567", "cost_usd_micros", "run_tokens"):
            self.assertNotIn(excluded, before)

        local = SummaryDialog(chat, "Local", self.backend.local_worker_reports(cid), local_only=True)
        self.addCleanup(local.close)
        self.assertEqual(local.usage.toPlainText(), text)
        self.assertFalse(hasattr(local, "send"))

    def test_worker_report_counts_only_recorded_steering_and_keeps_it_local(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        notice = "Steering requested. Delivery unconfirmed."
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Review", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
            self.backend.append(worker, "assistant", notice)
            self.backend.append(worker, "tool", notice)
            self.backend.append(worker, "system", notice + " extra")
        before = self.backend.preview_summary(cid)
        self.assertEqual(before.evidence[1].steering_requests, 0)
        with self.backend.db:
            self.backend.append(worker, "user", "Private revised instructions")
            self.backend.append(worker, "system", notice)
            self.backend.append(worker, "system", "Steering could not be queued.")
            for count in (2, 2, 4):
                self.backend.append(worker, "system", notice + f" Attached images ({count}) are not saved in local history.")
        review = self.backend.preview_summary(cid)
        self.assertEqual(before.prompt, review.prompt)
        self.assertEqual(review.evidence, self.backend.local_worker_reports(cid).evidence)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Steering requests: 4. Delivery unconfirmed.", dialog.details.text())
        self.assertIn("Images not saved: 8.", dialog.details.text())
        self.assertNotIn("Private revised instructions", dialog.details.text())
        dialog.selector.setCurrentIndex(0)
        self.assertNotIn("Steering requests", dialog.details.text())

    def test_summary_denial_is_local_to_the_failed_codex_worker_and_exact_notice(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        notice = "Agents automatically declined a command because it could not offer a one-time review."
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Review", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))

        for role, message in (
            ("assistant", notice),
            ("tool", notice),
            ("system", notice + " private details"),
        ):
            with self.subTest(role=role), self.backend.db:
                self.backend.append(worker, role, message)
                self.assertFalse(self.backend.local_worker_reports(cid).evidence[1].denial_notice)

        with self.backend.db:
            self.backend.append(worker, "system", notice + " Codex continuation could not be saved.")
        review = self.backend.preview_summary(cid)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertIn("automatically declined a command", dialog.details.text())
        self.assertNotIn("private details", dialog.details.text())
        self.assertNotIn("One-time review was unavailable", review.prompt)
        dialog.selector.setCurrentIndex(0)
        self.assertNotIn("automatically declined", dialog.details.text())
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (worker,))
        self.assertFalse(self.backend.local_worker_reports(cid).evidence[1].denial_notice)

    def test_claude_permission_denial_requires_an_exact_terminal_record(self):
        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        denial = "Claude CLI denied permission; approve in the provider terminal and retry"
        with self.backend.db:
            worker = self.backend.add_run(cid, "claude", "Review", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))

        for role, message in (
            ("assistant", denial),
            ("tool", denial),
            ("system", denial + " extra text"),
            ("system", "Claude CLI failed; check provider authentication and permissions"),
            ("system", "The requested approval was declined."),
        ):
            with self.subTest(role=role, message=message), self.backend.db:
                self.backend.append(worker, role, message)
                self.assertFalse(self.backend.local_worker_reports(cid).evidence[1].denial_notice)

        with self.backend.db:
            self.backend.append(worker, "system", denial)
        evidence = self.backend.local_worker_reports(cid).evidence[1]
        self.assertIn("Claude CLI denied permission", evidence.denial_notice)
        self.assertFalse(evidence.file_warning)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='unknown' WHERE id=?", (worker,))
        self.assertFalse(self.backend.local_worker_reports(cid).evidence[1].denial_notice)

    def test_summary_settings_follow_the_selected_worker_and_stay_local(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(
                cid, "fake", "Inspect", parent=parent, source="worker", read_only=True,
                requested_model="worker-special", requested_reasoning="",
            )
        snapshot = self.backend.dashboard_snapshot(recent=False, show_titles=True)
        active, = [row for row in snapshot["runs"] if row["id"] == worker]
        self.assertNotIn("requested_model", active)
        self.assertNotIn("requested_reasoning", active)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Requested model · worker-special", dialog.details.text())
        self.assertIn("Requested reasoning · Provider default", dialog.details.text())
        self.assertNotIn("worker-special", dialog.prompt.toPlainText())
        dialog.selector.setCurrentIndex(0)
        self.assertIn("Model and reasoning not recorded", dialog.details.text())
        self.assertNotIn("worker-special", dialog.details.text())

    def test_summary_counts_only_local_claude_file_tool_events_for_selected_worker(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "claude", "Review", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))
            for label in (
                "Edit · Requested", "Edit · Completed", "Write · Requested",
                "Write · Failed", "NotebookEdit · Requested", "NotebookEdit · Result received",
                "MultiEdit", "Read · Completed", "Edit · Failed private.txt", "CustomEdit · Failed",
            ):
                self.backend.append(worker, "tool", label)
            self.backend.append(worker, "system", "Write · Completed")
            self.backend.append(parent, "tool", "Write · Completed")
        review = self.backend.preview_summary(cid)
        self.assertEqual(review.evidence[1].edit_events, (
            ("Requested", 3), ("Completed", 1), ("Failed", 1), ("Untracked", 1), ("Result without status", 1),
        ))
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Claude file tool events · Requested 3", dialog.details.text())
        self.assertIn("Paths unavailable", dialog.details.text())
        self.assertNotIn("private.txt", dialog.details.text())
        self.assertNotIn("Requested 3", review.prompt)
        dialog.selector.setCurrentIndex(0)
        self.assertNotIn("file tool events", dialog.details.text())
        with self.backend.db:
            self.backend.append(worker, "tool", "Edit · Requested")
        self.assertEqual(self.backend.preview_summary(cid).prompt, review.prompt)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, review)

    def test_summary_keeps_latest_worker_diff_paths_local_and_rechecks_changes(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        patch_text = (
            "Diff update\ndiff --git a/local.txt b/local.txt\n--- a/local.txt\n+++ b/local.txt\n"
            "@@ -1 +1 @@\n-old\n+private contents\n"
        )
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Report", parent=parent, source="worker")
            self.backend.append(worker, "tool", patch_text.replace("local.txt", "earlier.txt"))
            self.backend.append(worker, "tool", patch_text)
            self.backend.append(worker, "system", patch_text.replace("local.txt", "system.txt"))
            self.backend.db.execute("UPDATE runs SET read_only=1, run_tokens=12345 WHERE id=?", (worker,))
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))
        review = self.backend.preview_summary(cid)
        self.assertFalse(review.evidence[0].files)
        self.assertEqual(review.evidence[1].files, ("Edit · local.txt",))
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        self.assertIn("Workspace write · Token total unavailable", dialog.details.text())
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Read-only · 12,345 tokens reported for this run", dialog.details.text())
        self.assertIn("Model and reasoning not recorded", dialog.details.text())
        self.assertNotIn("12345", review.prompt)
        self.assertTrue(dialog.files.isReadOnly())
        files = dialog.files.toPlainText()
        self.assertIn("Worker 1 · fake · Completed\nNo structured file report", files)
        self.assertIn("Worker 2 · codex · Failed\nEdit · local.txt", files)
        for excluded in ("earlier.txt", "system.txt", "private contents"):
            self.assertNotIn(excluded, files)
        self.assertNotIn("local.txt", review.prompt)
        self.assertNotIn("private contents", review.prompt)
        self.assertEqual(dialog.prompt.toPlainText(), review.prompt)
        with self.backend.db:
            self.backend.append(worker, "tool", patch_text.replace("local.txt", "changed.txt"))
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, review)

    def test_reported_files_open_the_exact_section_without_changing_sharing(self):
        from ui_activity_preview import ActivityPreviewDialog
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        path = "local\u200b.txt"
        section = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+private\n"
        body = section.replace("private", "first") + section
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Inspect", parent=parent, source="worker")
            self.backend.append(worker, "tool", "Diff update\n" + body)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        dialog.share_text.click()
        dialog.selector.setCurrentIndex(0)
        dialog.tabs.setCurrentWidget(dialog.files)
        dialog.show()
        self.app.processEvents()
        reviewed = dialog.review
        self.assertEqual(reviewed.status_only, frozenset({2}))
        self.assertNotIn("private", reviewed.prompt)
        self.assertNotIn(path, reviewed.prompt)
        lines = dialog.files.toPlainText().splitlines()
        label = r"Edit · local\u200B.txt"
        self.assertEqual(lines.count(label), 2)
        captured = []

        def inspect(viewer):
            captured.append((
                viewer.selector.currentText(), viewer.files.currentIndex(),
                viewer.diff.textCursor().selectedText().replace("\u2029", "\n"),
                viewer.edit_file, viewer.add_quote, viewer.comparison.isVisible(),
            ))
            viewer.close()

        with patch.object(ActivityPreviewDialog, "exec", inspect):
            cursor = dialog.files.textCursor()
            cursor.setPosition(dialog.files.document().findBlockByNumber(lines.index(label) + 1).position())
            dialog.files.setTextCursor(cursor)
            QTest.keyClick(dialog.files, Qt.Key.Key_Return)
            heading = dialog.files.document().find("Worker 2 · codex")
            self.assertFalse(heading.isNull())
            dialog.files.setTextCursor(heading)
            QTest.mouseDClick(
                dialog.files.viewport(), Qt.MouseButton.LeftButton,
                pos=dialog.files.cursorRect(heading).center(),
            )
            self.assertFalse(dialog._open_file_line(0))
        title = "Worker 2 · codex · Completed · Unverified diff"
        self.assertEqual(captured, [
            (title, 2, section.rstrip(), None, None, False),
            (title, 0, "", None, None, False),
        ])
        self.assertEqual(dialog.selector.currentIndex(), 0)
        self.assertIs(dialog.tabs.currentWidget(), dialog.files)
        self.assertIs(dialog.review, reviewed)
        self.assertEqual(dialog.prompt.toPlainText(), reviewed.prompt)

    def test_summary_previews_only_the_selected_local_patch_and_rechecks_same_path(self):
        from ui_activity_preview import ActivityPreviewDialog
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        body = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+local-only\n"
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Inspect", parent=parent, source="worker")
            self.backend.append(worker, "tool", "Diff update\n" + body.replace("local-only", "previous"))
            self.backend.append(worker, "tool", "Diff update\n" + body)
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.view_patch.isHidden())
        dialog.selector.setCurrentIndex(1)
        self.assertFalse(dialog.view_patch.isHidden())
        dialog.share_text.click()
        reviewed = dialog.review
        self.assertIn(2, reviewed.status_only)
        self.assertNotIn("local-only", reviewed.prompt)
        captured = []

        def inspect_patch():
            viewer = QApplication.activeModalWidget()
            if isinstance(viewer, ActivityPreviewDialog):
                captured.append((
                    viewer.selector.currentText(), viewer.diff.toPlainText(),
                    viewer.edit_file, viewer.add_quote, viewer.diff.isReadOnly(),
                ))
            if viewer:
                viewer.close()

        QTimer.singleShot(0, inspect_patch)
        dialog.view_patch.click()
        self.assertEqual(captured, [("Worker 2 · codex · Failed · Unverified diff", body, None, None, True)])
        self.assertIs(dialog.review, reviewed)
        dialog.selector.setCurrentIndex(0)
        self.assertTrue(dialog.view_patch.isHidden())
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n" + body.replace("local-only", "different"))
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, reviewed)

    def test_reported_file_review_binds_worker_and_section_without_changing_sharing(self):
        from ui_activity_preview import ActivityPreviewDialog
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        section = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
        with self.backend.db:
            for read_only in (True, False, False):
                worker = self.backend.add_run(cid, "codex", "Inspect", parent=parent, source="worker", read_only=read_only)
                self.backend.append(worker, "tool", "Diff update\n" + section + section.replace("+new", "+second"))
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        chat.refresh()
        review = self.backend.preview_summary(cid)
        dialog = SummaryDialog(chat, "Review", review, workspace_review=chat._worker_patch_action(review))
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.share_text.click()
        before = dialog.review
        self.assertEqual(before.status_only, {1})
        dialog.tabs.setCurrentWidget(dialog.files)
        self.assertFalse(dialog.review_file.isEnabled())
        rows = [i for i, line in enumerate(dialog.files.toPlainText().splitlines()) if line == "Edit · a"]
        self.assertEqual(len(rows), 6)

        def select(row):
            cursor = dialog.files.textCursor()
            cursor.setPosition(dialog.files.document().findBlockByNumber(row).position())
            dialog.files.setTextCursor(cursor)

        select(rows[0])
        self.assertFalse(dialog.review_file.isEnabled())
        select(rows[2])
        self.assertTrue(dialog.review_file.isEnabled())
        cursor = dialog.files.textCursor()
        cursor.setPosition(dialog.files.document().findBlockByNumber(rows[3]).position(), cursor.MoveMode.KeepAnchor)
        dialog.files.setTextCursor(cursor)
        self.assertFalse(dialog.review_file.isEnabled())
        select(rows[2])
        self.assertIn("Worker 3", dialog.review_file.text())
        captured = []

        def inspect(viewer):
            captured.append((
                viewer.previews[0].writable_run, viewer.files.currentIndex(),
                viewer.diff.textCursor().selectedText().split("\u2029")[-1],
            ))
            viewer.close()

        with patch.object(ActivityPreviewDialog, "exec", inspect), patch.object(self.backend, "review_diff") as prepare:
            QTest.keyPress(dialog.review_file, Qt.Key.Key_Space)
            select(rows[-1])
            self.assertIn("Worker 4", dialog.review_file.text())
            QTest.keyRelease(dialog.review_file, Qt.Key.Key_Space)
            self.assertEqual(captured, [])
            dialog.review_file.click()
            self.assertEqual(captured, [(worker, 2, "+second")])
            self.assertEqual(dialog.selector.currentIndex(), 0)
            self.assertEqual(dialog.review, before)
            with self.backend.db:
                self.backend.append(worker, "tool", "Diff update\n" + section + section.replace("+new", "+second"))
            dialog.review_file.click()
            self.assertEqual(len(captured), 1)
            self.assertFalse(dialog.send.isEnabled())
            prepare.assert_not_called()

    def test_report_workspace_review_binds_worker_and_expires_identical_replacements(self):
        from PySide6.QtWidgets import QDialog
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        body = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
        with self.backend.db:
            for status, read_only in (("failure", False), ("success", True), ("success", False), ("success", False)):
                worker = self.backend.add_run(cid, "codex", "Inspect", parent=parent, source="worker", read_only=read_only)
                self.backend.append(worker, "tool", "Diff update\n" + body)
                self.backend.db.execute("UPDATE runs SET status=? WHERE id=?", (status, worker))
        chat.refresh()
        review = self.backend.preview_summary(cid)
        action = chat._worker_patch_action(review)
        dialog = SummaryDialog(chat, "Review", review, workspace_review=action)
        self.addCleanup(dialog.close)
        dialog.show()
        for index in (0, 1, 2):
            dialog.selector.setCurrentIndex(index)
            self.assertTrue(dialog.review_workspace.isHidden())
        dialog.selector.setCurrentIndex(3)
        self.assertTrue(dialog.review_workspace.isVisible())
        with patch("ui_main.ActivityPreviewDialog") as viewer, patch.object(self.backend, "review_diff") as prepare:
            QTest.keyPress(dialog.review_workspace, Qt.Key.Key_Space)
            dialog.selector.setCurrentIndex(4)
            QTest.keyRelease(dialog.review_workspace, Qt.Key.Key_Space)
            viewer.assert_not_called()
            self.assertTrue(dialog.isVisible())
            dialog.share_text.click()
            self.assertEqual(dialog.review.status_only, {5})
            dialog.review_workspace.click()
            self.assertTrue(dialog.isVisible())
            self.assertTrue(dialog.send.isEnabled())
            self.assertEqual(dialog.review.status_only, {5})
            self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
            viewer.assert_called_once()
            preview, = viewer.call_args.args[0]
            self.assertEqual(preview.writable_run, worker)
            self.assertIn("Worker 5", preview.title)
            self.assertEqual(preview.body, body)
            self.assertIsNone(viewer.call_args.kwargs["add_quote"])
            with self.backend.db:
                self.backend.append(worker, "tool", "Diff update\n" + body)
            with self.assertRaisesRegex(ValueError, "changed"):
                viewer.call_args.kwargs["edit_file"](preview, 1, False, None)
            prepare.assert_not_called()
            dialog.review_workspace.click()
            viewer.assert_called_once()
            self.assertFalse(dialog.send.isEnabled())
            self.assertIn("changed", dialog.notice.text())
            dialog.share_text.click()
            self.assertFalse(dialog.send.isEnabled())
            self.assertIsNone(dialog.review)
            with self.assertRaisesRegex(ValueError, "changed"):
                self.backend.summarize(cid, review)

    def test_workspace_return_preserves_exclusions_but_requires_fresh_prompt_after_write(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Private objective", parent=parent, source="worker")
            self.backend.append(worker, "assistant", "Private response")
            self.backend.append(worker, "tool", "File change · Declined")
            self.backend.append(worker, "tool", "Diff update\n+example")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        review = self.backend.preview_summary(cid)

        def change_workspace(index, file_number, *, on_review_failure):
            self.assertEqual(index, 1)
            self.assertIsNone(file_number)
            with self.backend.db:
                self.backend.set_preference("writer_generation", "new-generation")
            return self.backend.preview_summary(cid)

        dialog = SummaryDialog(chat, "Review", review, workspace_review=change_workspace)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.share_text.click()
        dialog.selector.setCurrentIndex(1)
        dialog.fields.setCurrentIndex(2)
        before = dialog.review
        self.assertEqual(before.status_only, {1})
        self.assertEqual(before.omitted_answers, {2})
        dialog.share_warning.click()
        self.assertEqual(dialog.review.shared_file_warnings, {2})
        dialog.review_workspace.click()
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.send.isEnabled())
        self.assertTrue(dialog.recheck_prompt.isVisible())
        self.assertIn("Workspace activity changed", dialog.notice.text())
        QTest.qWait(20)
        for control in (dialog.prompt, dialog.notice, dialog.recheck_prompt, dialog.send):
            self.assertTrue(dialog.rect().contains(control.mapTo(dialog, control.rect().topLeft())))
            self.assertTrue(dialog.rect().contains(control.mapTo(dialog, control.rect().bottomRight())))
        self.assertFalse(dialog.share_warning.isChecked())
        self.assertFalse(dialog.review.shared_file_warnings)
        self.assertEqual(dialog.prompt.toPlainText(), before.prompt)
        self.assertNotIn("Private response", dialog.prompt.toPlainText())
        self.assertNotIn("Worker report", dialog.prompt.toPlainText())
        self.assertIn("Private objective", dialog.prompt.toPlainText())
        with self.assertRaisesRegex(ValueError, "Workspace activity changed"):
            self.backend._validate_summary(cid, before)
        dialog.recheck_prompt.click()
        self.assertTrue(dialog.send.isEnabled())
        self.backend._validate_summary(cid, dialog.review)
        dialog.selector.setCurrentIndex(0)
        self.assertFalse(dialog.share_text.isChecked())
        dialog.share_text.click()
        self.assertFalse(dialog.recheck_prompt.isChecked())
        self.assertFalse(dialog.send.isEnabled())

    def test_worker_patch_attempt_requires_recheck_on_reopen_and_stays_local(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Edit", parent=parent, source="worker")
            self.backend.append(worker, "tool", "Diff update\n+example")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        initial = self.backend.preview_summary(cid)
        with self.backend.db:
            self.backend._reserve_writer(worker, file_token="reviewed-save")
        with self.backend.db:
            self.backend._release_writer("reviewed-save")
        reopened = self.backend.preview_summary(cid)
        self.assertEqual(reopened.prompt, initial.prompt)
        dialog = SummaryDialog(chat, "Review", reopened)
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertIn("reports from Worker 2.", dialog.notice.text())
        self.assertNotIn("Apply or Revert was attempted", dialog.details.text())
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Apply or Revert was attempted", dialog.details.text())
        self.assertFalse(dialog.send.isEnabled())
        self.assertTrue(dialog.recheck_prompt.isVisible())
        self.assertTrue(dialog.share_warning.isVisible())
        self.assertFalse(dialog.share_warning.isChecked())
        dialog.recheck_prompt.click()
        dialog.share_warning.click()
        self.assertFalse(dialog.send.isEnabled())
        self.assertIn("Worker 2 file warning: reported file state may be outdated", dialog.review.prompt)
        self.assertNotIn("Apply or Revert", dialog.review.prompt)
        dialog.recheck_prompt.click()
        self.assertTrue(dialog.send.isEnabled())
        dialog.share_text.click()
        self.assertFalse(dialog.send.isEnabled())
        self.assertFalse(dialog.share_warning.isChecked())
        self.assertNotIn("Worker 2 file warning", dialog.review.prompt)

    def test_retry_rechecks_only_changed_fields_that_are_still_shared(self):
        from ui_summary import SummaryDialog

        chat, _ = self._chat_with_worker_reports()
        cid = chat.conversation_id
        original = self.backend.preview_summary(cid)
        prior_prompt = original.prompt.replace("Worker task", "Earlier task")
        with self.backend.db:
            attempt = self.backend.add_run(cid, "fake", prior_prompt, source="summary")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (attempt,))

        retry = self.backend.preview_summary(cid)
        self.assertEqual(retry.changed_shared_fields, ["Worker 1 objective"])
        dialog = SummaryDialog(chat, "Review", retry)
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertIn("previous attempt for Worker 1 objective", dialog.notice.text())
        self.assertNotIn("Earlier task", dialog.review.prompt)
        self.assertFalse(dialog.send.isEnabled())
        dialog.recheck_prompt.click()
        self.assertTrue(dialog.send.isEnabled())

        dialog.fields.setCurrentIndex(1)
        self.assertNotIn("Worker task", dialog.review.prompt)
        self.assertNotIn("previous attempt", dialog.notice.text())
        self.assertTrue(dialog.recheck_prompt.isHidden())
        self.assertTrue(dialog.send.isEnabled())
        dialog.fields.setCurrentIndex(0)
        self.assertTrue(dialog.recheck_prompt.isVisible())
        self.assertFalse(dialog.recheck_prompt.isChecked())
        self.assertFalse(dialog.send.isEnabled())
        self.assertFalse(self.backend.turns)

    def test_held_recheck_cannot_confirm_a_changed_worker_prompt(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Private objective", parent=parent, source="worker")
            self.backend.append(worker, "assistant", "Private response")
            self.backend.append(worker, "tool", "File change · Declined")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
            self.backend._reserve_writer(worker, file_token="reviewed-save")
        with self.backend.db:
            self.backend._release_writer("reviewed-save")

        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.selector.setCurrentIndex(1)
        self.assertTrue(dialog.recheck_prompt.isVisible())
        dialog.fields.setCurrentIndex(2)
        self.assertNotIn("Private response", dialog.review.prompt)
        for change in ("response", "warning", "report"):
            with self.subTest(change=change):
                previous = dialog.review.prompt
                QTest.keyPress(dialog.recheck_prompt, Qt.Key.Key_Space)
                self.assertTrue(dialog.recheck_prompt.isDown())
                if change == "response":
                    dialog.fields.setCurrentIndex(0)
                elif change == "warning":
                    dialog.share_warning.click()
                else:
                    dialog.share_text.click()
                self.assertNotEqual(previous, dialog.review.prompt)
                QTest.keyRelease(dialog.recheck_prompt, Qt.Key.Key_Space)
                self.assertFalse(dialog.recheck_prompt.isChecked())
                self.assertFalse(dialog.send.isEnabled())
        dialog.selector.setCurrentIndex(0)
        dialog.share_text.click()
        self.assertIsNone(dialog.review)
        self.assertFalse(dialog.recheck_prompt.isEnabled())
        dialog.share_text.click()
        self.assertTrue(dialog.recheck_prompt.isEnabled())
        self.assertFalse(dialog.send.isEnabled())
        QTest.keyClick(dialog.recheck_prompt, Qt.Key.Key_Space)
        self.assertTrue(dialog.send.isEnabled())

    def test_patch_review_cannot_accept_a_new_save_attempt_from_a_sibling(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            for objective in ("Review this patch", "Sibling patch"):
                worker = self.backend.add_run(cid, "codex", objective, parent=parent, source="worker")
                self.backend.append(worker, "tool", "Diff update\n+same text")
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        initial = self.backend.preview_summary(cid)

        def save_sibling(index, file_number, *, on_review_failure):
            self.assertEqual(index, 1)
            with self.backend.db:
                self.backend._reserve_writer(initial.workers[2], file_token="sibling-save")
                self.backend._release_writer("sibling-save")
            return self.backend.preview_summary(cid)

        dialog = SummaryDialog(chat, "Review", initial, workspace_review=save_sibling)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.selector.setCurrentIndex(1)
        dialog.review_workspace.click()
        self.assertIsNone(dialog.review)
        self.assertFalse(dialog.send.isEnabled())
        self.assertIn("Reopen the reports", dialog.notice.text())

    def test_synthesis_distinguishes_failed_file_review_from_another_workers_change(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            for change in ("first", "second", "third"):
                worker = self.backend.add_run(cid, "codex", "Edit", parent=parent, source="worker")
                self.backend.append(worker, "tool", "Diff update\n+" + change)
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))

        def review_patch(index, file_number, *, on_review_failure):
            if index == 1:
                on_review_failure()
            elif index == 2:
                with self.backend.db:
                    self.backend.set_preference("writer_generation", "next")
            return self.backend.preview_summary(cid)

        review = self.backend.preview_summary(cid)
        dialog = SummaryDialog(chat, "Review", review, workspace_review=review_patch)
        self.addCleanup(dialog.close)
        dialog.show()
        for index in (1, 2, 3):
            dialog.tabs.setCurrentIndex(0)
            dialog.selector.setCurrentIndex(index)
            dialog.review_workspace.click()
            self.assertFalse(dialog.send.isEnabled())
            self.assertEqual(dialog.prompt.toPlainText(), review.prompt)
        notices = dialog.notice.text().splitlines()
        failed, = [line for line in notices if line.startswith("File review failed")]
        changed, = [line for line in notices if line.startswith("Workspace activity changed")]
        self.assertIn("File review failed for Worker 2.", failed)
        self.assertIn("reports from Worker 3.", changed)
        self.assertNotIn("Worker 4", failed)
        self.assertNotIn("Worker 4", changed)
        disclosure, = [line for line in notices if "objectives without response text" in line]
        self.assertIn("Worker 4 (codex)", disclosure)
        dialog.recheck_prompt.click()
        self.assertTrue(dialog.send.isEnabled())

    def test_held_patch_action_cannot_follow_a_different_worker(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            for change in ("first", "second"):
                worker = self.backend.add_run(cid, "codex", "Edit", parent=parent, source="worker")
                self.backend.append(worker, "tool", "Diff update\n+" + change)
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))

        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.selector.setCurrentIndex(1)
        dialog.share_text.click()
        original = dialog.review
        with patch("ui_summary.ActivityPreviewDialog") as viewer:
            QTest.keyPress(dialog.view_patch, Qt.Key.Key_Space)
            self.assertTrue(dialog.view_patch.isDown())
            dialog.selector.setCurrentIndex(2)
            QTest.keyRelease(dialog.view_patch, Qt.Key.Key_Space)
            dialog.view_patch.pressed.emit()
            dialog.selector.setCurrentIndex(1)
            dialog.selector.setCurrentIndex(2)
            dialog.view_patch.clicked.emit()
            viewer.assert_not_called()
            QTest.keyClick(dialog.view_patch, Qt.Key.Key_Space)
            viewer.assert_called_once()
            preview, = viewer.call_args.args[0]
            self.assertEqual(preview.body, "+second")
            self.assertIn("Worker 3", preview.title)
        self.assertIs(dialog.review, original)
        self.assertEqual(original.status_only, {2})

    def test_summary_distinguishes_an_unavailable_diff_from_no_update_without_sharing_it(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Edit", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        before = self.backend.preview_summary(cid)
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n")
        after = self.backend.preview_summary(cid)
        self.assertEqual(before.prompt, after.prompt)
        self.assertNotEqual(before.evidence, after.evidence)
        local = SummaryDialog(chat, "Local reports", after, local_only=True)
        self.addCleanup(local.close)
        self.assertIn("No patch preview for Worker 2 (codex)", local.overview.text())
        local.selector.setCurrentIndex(1)
        self.assertTrue(local.share_warning.isHidden())
        dialog = SummaryDialog(chat, "Review", after)
        self.addCleanup(dialog.close)
        self.assertNotIn("No preview", dialog.details.text())
        self.assertIn("No patch preview for Worker 2 (codex)", dialog.overview.text())
        self.assertNotIn("Worker 1", dialog.overview.text())
        dialog.selector.setCurrentIndex(1)
        self.assertTrue(dialog.view_patch.isHidden())
        self.assertIn("No preview", dialog.details.text())
        self.assertIn("Check the workspace", dialog.files.toPlainText())
        dialog.share_warning.click()
        self.assertIn("Worker 2 file warning: latest patch preview unavailable", dialog.review.prompt)
        dialog.share_text.click()
        self.assertFalse(dialog.share_warning.isChecked())
        self.assertNotIn("file warning:", dialog.review.prompt)
        self.assertIn("No patch preview for Worker 2", dialog.overview.text())
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, before)

    def test_summary_limits_local_patch_bytes_and_rechecks_oversized_changes(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        body = "🌱" * 2048
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Inspect", parent=parent, source="worker")
            self.backend.append(worker, "tool", "Diff update\n" + body)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        exact = self.backend.preview_summary(cid).evidence[1]
        self.assertEqual(exact.diff_body, body)
        self.assertFalse(exact.missing_patch_preview)
        self.assertFalse(exact.file_warning)
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n" + body + "x")
        review = self.backend.preview_summary(cid)
        self.assertFalse(review.evidence[1].diff_body)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertTrue(dialog.view_patch.isHidden())
        self.assertIn("run transcript", dialog.details.text())
        self.assertIn("No patch preview for Worker 2", dialog.overview.text())
        dialog.share_warning.click()
        self.assertIn("Worker 2 file warning: latest patch preview unavailable", dialog.review.prompt)
        self.assertNotIn("🌱", dialog.review.prompt)
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n" + body + "y")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, dialog.review)

    def test_summary_identifies_only_shared_excerpts_independently_of_report_text(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            first = self.backend.preview_summary(cid).workers[0]
            self.backend.append(first, "assistant", "\n[truncated]\nLiteral marker")
            second = self.backend.add_run(cid, "fake", "🧪" * 1600, parent=parent, source="worker")
            self.backend.append(second, "assistant", "A" * 6000 + "Final result")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (second,))
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertNotIn("shortened", dialog.details.text())
        self.assertNotIn("All objectives and responses", dialog.notice.text())
        self.assertIn("Worker 2 objective, Worker 2 response", dialog.notice.text())
        self.assertIn("Worker 2 objective, Worker 2 response", dialog.review.prompt)
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Objective shortened", dialog.details.text())
        self.assertIn("Response shortened", dialog.details.text())
        dialog.fields.setCurrentText("Response only")
        self.assertEqual(dialog.review.shared_excerpts, ["Worker 2 response"])
        self.assertNotIn("Worker 2 objective", dialog.review.prompt)
        self.assertNotIn("Worker 2 objective", dialog.notice.text())
        dialog.fields.setCurrentText("Objective only")
        self.assertEqual(dialog.review.shared_excerpts, ["Worker 2 objective"])
        self.assertNotIn("Worker 2 response", dialog.review.prompt)
        self.assertNotIn("Final result", dialog.review.prompt)
        dialog.share_text.click()
        self.assertNotIn("beginning and end", dialog.notice.text())
        self.assertNotIn("beginning and end", dialog.review.prompt)
        self.assertIn("Literal marker", dialog.review.prompt)
        self.assertEqual(dialog.prompt.toPlainText(), dialog.review.prompt)

    def test_summary_field_selection_follows_each_worker_and_survives_status_toggle(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            second = self.backend.add_run(cid, "fake", "Review notes", parent=parent, source="worker")
            self.backend.append(second, "assistant", "Sensitive response")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (second,))
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.show()
        QTest.keyClick(dialog.fields, Qt.Key.Key_Down)
        self.assertEqual(dialog.fields.currentText(), "Response only")
        dialog.selector.setCurrentIndex(1)
        self.assertEqual(dialog.fields.currentIndex(), 0)
        dialog.fields.setCurrentText("Objective only")
        self.assertNotIn("Sensitive response", dialog.review.prompt)
        self.assertIn("Review notes", dialog.review.prompt)
        self.assertNotIn("unverified responses", dialog.notice.text())
        self.assertIn("Responses withheld for workers 2", dialog.notice.text())
        dialog.share_text.click()
        self.assertFalse(dialog.fields.isEnabled())
        self.assertNotIn("Review notes", dialog.review.prompt)
        self.assertEqual(dialog.review.status_only, {2})
        self.assertFalse(dialog.review.omitted_answers)
        dialog.share_text.click()
        self.assertEqual(dialog.review.omitted_answers, {2})
        dialog.selector.setCurrentIndex(0)
        self.assertEqual(dialog.fields.currentText(), "Response only")
        self.assertEqual(dialog.review.omitted_objectives, {1})
        self.assertNotIn("Worker task", dialog.review.prompt)
        self.assertIn("Worker report", dialog.review.prompt)
        self.assertNotIn("Sensitive response", dialog.review.prompt)
        with self.backend.db:
            self.backend.append(second, "assistant", "More private text")
        with self.assertRaisesRegex(ValueError, "worker batch"):
            self.backend.summarize(cid, dialog.review)

    def test_summary_can_keep_one_response_local_and_send_the_reviewed_subset(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            second = self.backend.add_run(cid, "fake", "private objective", parent=parent, source="worker")
            self.backend.append(second, "assistant", "private response")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (second,))
        chat.refresh()
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.selector.setCurrentIndex(1)
        dialog.share_text.click()
        self.assertEqual(dialog.answer.toPlainText(), "private response")
        self.assertEqual(dialog.review.status_only, frozenset({2}))
        dialog.selector.setCurrentIndex(0)
        self.assertIn("Worker 1", dialog.share_text.text())
        self.assertTrue(dialog.share_text.isChecked())
        QTest.keyPress(dialog.share_text, Qt.Key.Key_Space)
        self.assertTrue(dialog.share_text.isDown())
        dialog.selector.setCurrentIndex(1)
        QTest.keyRelease(dialog.share_text, Qt.Key.Key_Space)
        self.assertIn("Worker 2", dialog.share_text.text())
        self.assertFalse(dialog.share_text.isChecked())
        self.assertNotIn("private", dialog.prompt.toPlainText())
        self.assertEqual(dialog.review.status_only, frozenset({2}))
        dialog.selector.setCurrentIndex(0)
        dialog.share_text.click()
        self.assertFalse(dialog.send.isEnabled())
        self.assertIsNone(dialog.review)
        self.assertEqual(dialog.prompt.toPlainText(), "")
        dialog.share_text.click()
        dialog.selector.setCurrentIndex(1)
        self.assertFalse(dialog.share_text.isChecked())
        self.assertTrue(dialog.send.isEnabled())
        prompt = dialog.prompt.toPlainText()
        self.assertNotIn("private", prompt)
        self.assertIn("Worker report", prompt)
        with (
            patch("ui_main.confirm_summary", side_effect=[None, dialog.review]),
            patch.object(self.backend, "send") as send,
        ):
            chat.summarize.trigger()
            send.assert_not_called()
            chat.summarize.trigger()
            send.assert_called_once()
            self.assertEqual(send.call_args.args, (cid, prompt))

    def test_codex_edit_outcomes_bind_review_without_counting_other_tools_or_patch_revisions(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Edit notes", parent=parent, source="worker")
            for label in (
                "File change · Requested", "File change · Patch updated", "File change · Completed",
                "File change · Failed private.txt", "Write · Failed", "Command execution · Declined",
            ):
                self.backend.append(worker, "tool", label)
            self.backend.append(worker, "system", "File change · Failed")
            self.backend.append(parent, "tool", "File change · Failed")
            self.backend.append(worker, "assistant", "The notes are ready.")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        original = self.backend.preview_summary(cid)
        self.assertEqual(original.evidence[1].edit_events, (("Requested", 1), ("Completed", 1)))
        with self.backend.db:
            self.backend.append(worker, "tool", "File change · Requested")
            self.backend.append(worker, "tool", "File change · Failed")
        review = self.backend.preview_summary(cid)
        self.assertEqual(review.prompt, original.prompt)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, original)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        self.assertIn("Worker 2 (codex)", dialog.notice.text())
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Codex file changes · Requested 2 · Completed 1 · Failed 1", dialog.details.text())
        self.assertNotIn("Claude", dialog.details.text())
        self.assertIn("file tool failed", dialog.response_label.text())
        dialog.share_text.click()
        self.assertNotIn("unverified", dialog.notice.text())
        self.assertNotIn("The notes are ready.", dialog.prompt.toPlainText())

    def test_summary_warns_about_missing_file_outcomes_without_changing_shared_text(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Update notes", parent=parent, source="worker")
            self.backend.append(worker, "assistant", "Saved.")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        original = self.backend.preview_summary(cid)
        with self.backend.db:
            self.backend.append(worker, "tool", "File change · Requested")
            self.backend.append(worker, "tool", "File change · Patch updated")
        review = self.backend.preview_summary(cid)
        self.assertEqual(review.prompt, original.prompt)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        self.assertIn("Unconfirmed file changes from Worker 2 (codex)", dialog.notice.text())
        self.assertNotIn("Worker 1", dialog.notice.text())
        dialog.selector.setCurrentIndex(1)
        self.assertIn("unconfirmed", dialog.response_label.text())
        self.assertEqual(dialog.answer.accessibleName(), dialog.response_label.text())
        dialog.share_text.click()
        self.assertNotIn("Saved.", dialog.prompt.toPlainText())
        self.assertIn("Unconfirmed file changes", dialog.notice.text())
        with self.backend.db:
            self.backend.append(worker, "tool", "File change · Completed")
        refreshed = self.backend.preview_summary(cid)
        self.assertFalse(refreshed.evidence[1].has_unconfirmed_edit)
        self.assertEqual(refreshed.prompt, original.prompt)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, review)

    def test_summary_flags_untracked_and_statusless_claude_writes(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            for label in ("Edit", "Write · Result received"):
                worker = self.backend.add_run(cid, "claude", "Update notes", parent=parent, source="worker")
                self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))
                self.backend.append(worker, "tool", label)
        review = self.backend.preview_summary(cid)
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        self.assertIn("Unconfirmed file changes from Worker 2 (claude), Worker 3 (claude)", dialog.notice.text())
        for index in (1, 2):
            dialog.selector.setCurrentIndex(index)
            self.assertIn("Check the workspace", dialog.details.text())
            self.assertEqual(dialog.answer.toPlainText(), "")
        self.assertNotIn("Unconfirmed file changes", review.prompt)

    def test_sharing_file_warnings_requires_a_current_included_report(self):
        from dataclasses import replace
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "codex", "Edit notes", parent=parent, source="worker")
            self.backend.append(worker, "tool", "File change · Requested")
            self.backend.append(worker, "tool", "File change · Declined")
            self.backend.append(worker, "tool", "File change · Requested")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        review = self.backend.preview_summary(cid)
        local = SummaryDialog(chat, "Local", self.backend.local_worker_reports(cid), local_only=True)
        self.addCleanup(local.close)
        local.selector.setCurrentIndex(1)
        self.assertTrue(local.share_warning.isHidden())
        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        self.assertTrue(dialog.share_warning.isHidden())
        dialog.selector.setCurrentIndex(1)
        self.assertFalse(dialog.share_warning.isHidden())
        self.assertFalse(dialog.share_warning.isChecked())
        dialog.share_warning.click()
        included = dialog.review
        self.assertIn("Worker 2 file warning: file change declined, file operation outcome unconfirmed", included.prompt)
        self.assertEqual(dialog.prompt.toPlainText(), included.prompt)
        dialog.selector.setCurrentIndex(0)
        self.assertFalse(dialog.share_warning.isChecked())
        self.assertEqual(dialog.review, included)
        dialog.selector.setCurrentIndex(1)
        self.assertTrue(dialog.share_warning.isChecked())
        dialog.share_text.click()
        self.assertFalse(dialog.share_warning.isEnabled())
        self.assertFalse(dialog.share_warning.isChecked())
        self.assertNotIn("file warning:", dialog.review.prompt)
        with self.assertRaisesRegex(ValueError, "warnings changed"):
            replace(dialog.review, shared_file_warnings=frozenset({2}))
        dialog.share_text.click()
        self.assertEqual(dialog.review.prompt, review.prompt)
        with self.backend.db:
            self.backend.append(worker, "tool", "File change · Completed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, included)

    def test_completed_worker_with_failed_file_tool_keeps_warning_local(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            worker = self.backend.add_run(cid, "claude", "Write notes", parent=parent, source="worker")
            self.backend.append(worker, "assistant", "I saved the file.")
            self.backend.append(worker, "tool", "Edit · Completed")
            self.backend.append(worker, "tool", "Read · Failed")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        original = self.backend.preview_summary(cid)
        self.assertFalse(original.evidence[1].has_failed_edit)
        with self.backend.db:
            self.backend.append(worker, "tool", "Write · Failed")
            self.backend.append(worker, "tool", "Edit · Completed")
        review = self.backend.preview_summary(cid)
        self.assertEqual(original.prompt, review.prompt)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.summarize(cid, original)

        dialog = SummaryDialog(chat, "Review", review)
        self.addCleanup(dialog.close)
        self.assertIn("Workers completed: 2 of 2", dialog.overview.text())
        self.assertIn("Worker 2 (claude)", dialog.notice.text())
        self.assertNotIn("Worker 1", dialog.notice.text())
        dialog.selector.setCurrentIndex(1)
        self.assertIn("file tool failed", dialog.response_label.text())
        self.assertEqual(dialog.answer.accessibleName(), dialog.response_label.text())
        self.assertIn("I saved the file.", dialog.prompt.toPlainText())
        dialog.share_text.click()
        self.assertNotIn("Worker 2 (claude)", dialog.notice.text())
        self.assertNotIn("I saved the file.", dialog.prompt.toPlainText())
        self.assertIn("file tool failed", dialog.response_label.text())
        dialog.share_text.click()
        dialog.selector.setCurrentIndex(0)
        self.assertIn("Worker 2 (claude)", dialog.notice.text())
        self.assertEqual(dialog.response_label.text(), "Response")

    def test_compact_worker_review_keeps_warnings_and_confirmation_reachable(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            for provider, status in (("codex", "failure"), ("claude", "cancelled")):
                worker = self.backend.add_run(cid, provider, "Edit notes", parent=parent, source="worker")
                self.backend.append(worker, "assistant", "I saved the changes.")
                self.backend.db.execute("UPDATE runs SET status=? WHERE id=?", (status, worker))

        review = self.backend.preview_summary(cid)
        description = "Review before sending to the lead with workspace write access.\nWorkspace: /" + "long-folder" * 12
        dialog = SummaryDialog(chat, description, review)
        self.addCleanup(dialog.close)
        dialog.resize(420, 400)
        dialog.show()
        QTest.qWait(20)
        self.assertEqual((dialog.width(), dialog.height()), (420, 400))
        self.assertEqual(dialog.scope.toPlainText(), description)
        self.assertEqual(dialog.scope.horizontalScrollBar().maximum(), 0)
        self.assertEqual(dialog.scope.verticalScrollBar().maximum(), 0)
        self.assertEqual(dialog.scroll.horizontalScrollBar().maximum(), 0)
        scroll = dialog.scroll.verticalScrollBar()
        self.assertGreater(scroll.maximum(), 0)
        self.assertEqual(scroll.value(), 0)
        self.assertIn("Worker 2 (codex)", dialog.notice.text())
        self.assertIn("Worker 3 (claude)", dialog.notice.text())
        dialog.selector.setCurrentIndex(1)
        dialog.share_text.click()
        dialog.tabs.setCurrentWidget(dialog.prompt)
        QTest.qWait(20)
        self.assertIn("Status only for workers 2", dialog.notice.text())
        self.assertIn("Worker 3 (claude)", dialog.notice.text())
        self.assertEqual(dialog.prompt.toPlainText(), dialog.review.prompt)
        self.assertGreaterEqual(dialog.notice.height(), dialog.notice.heightForWidth(dialog.notice.width()))
        self.assertGreaterEqual(dialog.prompt.height(), dialog.prompt.minimumHeight())
        dialog.tabs.setCurrentIndex(0)
        QTest.qWait(20)
        self.assertGreater(scroll.maximum(), 0)
        dialog.tabs.setCurrentWidget(dialog.prompt)
        QTest.qWait(20)
        scroll.setValue(scroll.maximum())
        self.app.processEvents()
        for control in (dialog.notice, dialog.send):
            self.assertTrue(dialog.rect().contains(control.mapTo(dialog, control.rect().topLeft())))
            self.assertTrue(dialog.rect().contains(control.mapTo(dialog, control.rect().bottomRight())))
        QTest.keyClick(dialog.send, Qt.Key.Key_Escape)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(self.backend.preview_summary(cid), review)

    def test_summary_flags_unverified_claims_without_changing_the_worker_response(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        claim = "I wrote the file."
        with self.backend.db:
            worker = self.backend.add_run(cid, "claude", "Write a file", parent=parent, source="worker")
            self.backend.append(worker, "tool", "Write · Failed")
            self.backend.append(worker, "assistant", claim)
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (worker,))

        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        self.assertIn("Worker 2 (claude)", dialog.notice.text())
        self.assertIn("unverified", dialog.notice.text())
        self.assertNotIn(claim, dialog.notice.text())
        dialog.selector.setCurrentIndex(1)
        self.assertIn("Failed · Verify claims", dialog.response_label.text())
        self.assertEqual(dialog.answer.accessibleName(), dialog.response_label.text())
        self.assertEqual(dialog.answer.toPlainText(), claim)
        self.assertIn("Treat claims from unsuccessful runs as unverified", dialog.review.prompt)
        self.assertIn(claim, dialog.review.prompt)
        self.assertNotIn("Write · Failed", dialog.review.prompt)

        dialog.share_text.click()
        self.assertNotIn(claim, dialog.review.prompt)
        self.assertNotIn("unverified", dialog.notice.text())
        self.assertIn("Verify claims", dialog.response_label.text())
        dialog.share_text.click()
        dialog.selector.setCurrentIndex(0)
        self.assertIn("Worker 2 (claude)", dialog.notice.text())
        self.assertEqual(dialog.response_label.text(), "Response")
        self.assertNotIn("Verify claims", dialog.answer.accessibleName())

    def test_only_literal_truncation_marker_can_be_shared_as_a_response(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            for answer in (" " * 6000 + "private middle" + " " * 6000, "[truncated]"):
                worker = self.backend.add_run(cid, "fake", "Review", parent=parent, source="worker")
                self.backend.append(worker, "assistant", answer)
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        dialog = SummaryDialog(chat, "Review", self.backend.preview_summary(cid))
        self.addCleanup(dialog.close)
        dialog.selector.setCurrentIndex(1)
        self.assertTrue(dialog.fields.isHidden())
        dialog.selector.setCurrentIndex(2)
        self.assertFalse(dialog.fields.isHidden())

    def test_summary_review_matches_exact_prompt_and_keeps_empty_failures_distinct(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            second = self.backend.add_run(cid, "fake", "<i>other</i>", parent=parent, source="worker")
            self.backend.db.execute("UPDATE runs SET status='failure' WHERE id=?", (second,))
            previous = self.backend.preview_summary(cid)
            retry = self.backend.add_run(cid, "fake", previous.prompt, source="summary")
            self.backend.db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (retry,))
        review = self.backend.preview_summary(cid)
        dialog = SummaryDialog(chat, "Both reports", review)
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertIn("Workers completed: 1 of 2", dialog.overview.text())
        self.assertIn("Previous cancelled summary attempts", dialog.overview.text())
        disclosure = "objectives without response text from Worker 2 (fake)"
        self.assertIn(disclosure, dialog.notice.text())
        self.assertNotIn("All objectives and responses", dialog.notice.text())
        self.assertNotIn("<i>other</i>", dialog.notice.text())
        self.assertEqual(dialog.selector.count(), 2)
        self.assertEqual(dialog.selector.currentText(), "Worker 1 · fake · Completed")
        self.assertEqual(dialog.objective.toPlainText(), "Worker task")
        self.assertEqual(dialog.answer.toPlainText(), "Worker report")
        dialog.selector.setCurrentIndex(1)
        self.assertEqual(dialog.selector.currentText(), "Worker 2 · fake · Failed")
        self.assertEqual(dialog.objective.toPlainText(), "<i>other</i>")
        self.assertEqual(dialog.answer.toPlainText(), "")
        self.assertIn("No response", dialog.answer.placeholderText())
        self.assertIn("No worker text", dialog.answer.accessibleName())
        dialog.share_text.click()
        self.assertNotIn(disclosure, dialog.notice.text())
        self.assertNotIn("<i>other</i>", dialog.review.prompt)
        dialog.share_text.click()
        self.assertIn(disclosure, dialog.notice.text())
        dialog.tabs.setCurrentWidget(dialog.prompt)
        self.assertEqual(dialog.prompt.toPlainText(), review.prompt)
        for editor in (dialog.prompt, dialog.objective, dialog.answer):
            self.assertTrue(editor.isReadOnly())
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.result(), 0)

    def test_chat_reviews_only_the_pending_proposal_without_changing_activity(self):
        from PySide6.QtCore import QUrl

        cid = self.backend.create(draft="Keep this")
        lead = self.backend.add_run(
            cid, status="approval", approval_id="same", approval_kind="delegation",
        )
        self.backend.history[cid] = [
            dict(
                role="assistant", run=lead["id"], provider="fake", worker_proposal=True,
                text='{"delegate":"fake","objective":"Edit","access":"workspace_write"}',
            ),
        ]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript

        def review_link():
            return transcript.document().find("Review worker…").charFormat().anchorHref()

        link = review_link()
        self.assertTrue(link)
        sibling = self.backend.add_run(cid, status="approval", approval_id="same")
        chat.refresh()
        panel = chat.run_panel
        self.assertEqual(panel.selected_run_id(), sibling["id"])
        with patch.object(panel, "_review") as review:
            transcript.anchorClicked.emit(QUrl(link))
            review.assert_called_once_with(lead)
            self.assertEqual(panel.selected_run_id(), sibling["id"])
            review.reset_mock()
            lead["status_revision"] += 1
            chat.refresh()
            transcript.anchorClicked.emit(QUrl(link))
            review.assert_not_called()
            self.assertTrue(review_link())
            lead["approval_kind"] = "command"
            chat.refresh()
            self.assertFalse(review_link())
            self.assertIn("View original proposal", transcript.toPlainText())
        self.assertFalse(self.backend.calls)

    def test_chat_formats_only_confirmed_worker_proposals(self):
        from PySide6.QtCore import QUrl
        from ui_transcript import Transcript

        opened = []
        chat = Transcript(open_run=opened.append)
        self.addCleanup(chat.close)
        raw = 'Checking the sample.\n{"delegate":"other","objective":"Count the steps."}'
        message = dict(role="assistant", run="lead", provider="demo", text=raw)
        providers = {"other": {"name": "Other"}}
        chat.update_messages("chat", [message], providers, set())
        self.assertIn(raw, chat.toPlainText())
        message["worker_proposal"] = True
        chat.update_messages("chat", [message], providers, set())
        self.assertIn("Checking the sample.", chat.toPlainText())
        self.assertIn("Proposed worker · Other · Read-only", chat.toPlainText())
        self.assertIn("Count the steps.", chat.toPlainText())
        self.assertNotIn('"delegate"', chat.toPlainText())
        link = chat.document().find("View original proposal").charFormat().anchorHref()
        self.assertTrue(link)
        chat.anchorClicked.emit(QUrl(link))
        self.assertEqual(opened, ["lead"])

        chat.set_searching(True)
        self.assertIn(raw, chat.toPlainText())
        chat.set_searching(False)
        self.assertNotIn('"delegate"', chat.toPlainText())
        chat.anchorClicked.emit(QUrl(link))
        self.assertEqual(opened, ["lead"])

        message["text"] = '{"delegate":"other","objective":"Edit","access":"workspace_write"}'
        chat.update_messages("chat", [message], providers, set())
        self.assertIn("Proposed worker · Other · Workspace write", chat.toPlainText())
        original = Transcript()
        self.addCleanup(original.close)
        original.update_messages("chat", [message], providers, set())
        self.assertIn(message["text"], original.toPlainText())

        message["text"] = r'{"delegate":"other","objective":"a\u00a0b\\c\u200b"}'
        chat.update_messages("chat", [message], providers, set())
        self.assertIn(r"a\u00A0b\\c\u200B", chat.toPlainText())
        self.assertIn("Literal backslashes are doubled", chat.toPlainText())
        chat.set_searching(True)
        self.assertIn(message["text"], chat.toPlainText())
        chat.set_searching(False)

        repeated = r'{"delegate":"other","objective":"A","object\u0069ve":"B"}'
        for partial in (
            dict(message, has_earlier=True), dict(message, text='{"delegate":'), dict(message, text=repeated),
        ):
            chat.update_messages("chat", [partial], providers, set())
            self.assertIn(partial["text"], chat.toPlainText())
            self.assertNotIn("View original proposal", chat.toPlainText())

    def test_synthesis_request_opens_only_its_run_without_repeating_the_prompt_in_chat(self):
        cid = self.backend.create(draft="Keep my draft")
        run = self.backend.add_run(cid, source="summary", status="running")
        prompt = 'Summarize the reports.\n[{"worker":1,"answer":"<b>plain text</b>"}]'
        rows = self.backend.history[cid] = [
            dict(run, role="user", run=run["id"], text=prompt),
        ]
        chat = self.show_view("chat", cid)
        transcript = chat.transcript
        self.assertNotIn("Summarize the reports", transcript.toPlainText())
        self.assertIn("View synthesis request", transcript.toPlainText())

        rows.append(dict(run, role="assistant", run=run["id"], text="Worker 1"))
        chat.refresh()
        rows[-1]["text"] += " found the answer."
        chat.refresh()
        self.app.processEvents()
        reply = transcript.document().find("Worker 1 found the answer.")
        self.assertFalse(reply.isNull())
        self.assertFalse(reply.charFormat().isAnchor())
        request = transcript.document().find("View synthesis request")
        point = transcript.cursorRect(request).center()
        point.setX(point.x() - 12)
        QTest.mouseClick(transcript.viewport(), Qt.MouseButton.LeftButton, pos=point)
        dialog = chat._run_transcript
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.run_id, run["id"])
        self.assertIn(prompt, dialog.transcript.toPlainText())
        self.assertNotIn("View synthesis request", dialog.transcript.toPlainText())
        self.assertEqual(chat.composer.toPlainText(), "Keep my draft")
        self.assertFalse(self.backend.calls)

    def test_synthesis_links_expire_on_chat_change_and_never_parse_message_text(self):
        from PySide6.QtCore import QUrl
        from ui_transcript import Transcript

        opened = []
        transcript = Transcript(open_run=opened.append)
        self.addCleanup(transcript.close)
        message = dict(role="user", source="unsent_summary", run="first", text="Original prompt")
        transcript.update_messages("first chat", [message], {}, set())
        self.assertIn("Unsent synthesis request", transcript.toPlainText())
        link = transcript.document().find("View synthesis request").charFormat().anchorHref()
        transcript.anchorClicked.emit(QUrl(link))
        self.assertEqual(opened, ["first"])

        rows = [
            dict(message, run="other", source="summary"),
            dict(message, run="other", role="assistant", text=f'<a href="{link}">Link</a>'),
        ]
        transcript.update_messages("second chat", rows, {}, set())
        transcript.anchorClicked.emit(QUrl(link))
        transcript.anchorClicked.emit(QUrl("https://example.invalid"))
        self.assertEqual(opened, ["first"])
        self.assertIn(rows[-1]["text"], transcript.toPlainText())
        self.assertFalse(transcript.document().find("Link").charFormat().isAnchor())
        current = transcript.document().find("View synthesis request").charFormat().anchorHref()
        transcript.anchorClicked.emit(QUrl(current))
        self.assertEqual(opened, ["first", "other"])

    def test_generated_summary_and_unsent_requests_are_attributed_separately(self):
        cid = self.backend.create()
        run = self.backend.add_run(cid, source="summary", status="success")
        self.backend.history[cid] = [
            {"role": "user", "provider": "fake", "source": "unsent_summary", "text": "first attempt"},
            {"role": "user", "provider": "fake", "source": "summary", "text": "reviewed prompt"},
            {"role": "assistant", "provider": "fake", "source": "summary", "text": "lead reply"},
        ]
        chat = self.show_view("chat", cid)
        text = chat.transcript.toPlainText()
        self.assertIn("Unsent synthesis request", text)
        self.assertIn("Synthesis request · To", text)
        self.assertIn("Worker synthesis", text)
        self.assertNotIn("You · To", text)
        self.assertTrue(chat.run_panel.select_run(run["id"]))
        self.assertIn("Worker synthesis", chat.run_panel.runs.currentItem().text(0))

    def test_report_transcript_rechecks_worker_and_chat_before_loading(self):
        from ui_summary import SummaryDialog

        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            sibling = self.backend.add_run(cid, "fake", "Sibling", parent=parent, source="worker")
            self.backend.append(sibling, "assistant", "Other answer")
            self.backend.db.execute("UPDATE runs SET status='success'")
        review = self.backend.preview_summary(cid)
        action = chat._worker_transcript_action(review)
        reports = SummaryDialog(chat, "Review", review, transcript_review=action)
        self.addCleanup(reports.close)
        with patch("ui_main.EarlierMessages") as viewer:
            reports.view_transcript.pressed.emit()
            reports.selector.setCurrentIndex(1)
            reports.selector.setCurrentIndex(0)
            reports.view_transcript.clicked.emit()
            viewer.assert_not_called()
            reports.view_transcript.click()
            loader = viewer.call_args.args[1]
        with patch.object(self.backend, "messages") as messages:
            with patch.object(self.backend, "selected_run", return_value=self.backend.selected_run(cid, sibling)):
                with self.assertRaisesRegex(ValueError, "worker changed"):
                    loader(cid)
            with patch.object(chat, "conversation_id", "different"):
                with self.assertRaisesRegex(ValueError, "chat changed"):
                    loader(cid, before=100)
            messages.assert_not_called()

    def test_report_transcript_pages_only_selected_worker_and_preserves_sharing(self):
        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            second = self.backend.add_run(cid, "fake", "Another task", parent=parent, source="worker")
            self.backend.append(second, "user", "Private steering instruction")
            for _ in range(4000):
                self.backend.append(second, "tool", "Progress")
            self.backend.append(second, "user", "Another task")
            self.backend.append(second, "assistant", "Second answer")
            self.backend.db.execute("UPDATE runs SET status='success'")
        chat.refresh()
        observed = {}

        def page():
            viewer = self.app.activeModalWidget()
            try:
                observed["latest"] = viewer.page.toPlainText()
                observed["read_only"] = viewer.page.isReadOnly()
                for _ in range(10):
                    if not viewer.older.isEnabled():
                        break
                    viewer.older.click()
                observed["earliest"] = viewer.page.toPlainText()
                observed["newer"] = viewer.newer.isEnabled()
            finally:
                viewer.reject()

        def inspect():
            reports = self.app.activeModalWidget()
            try:
                reports.selector.setCurrentIndex(1)
                reports.share_text.click()
                observed["before"] = reports.review.prompt
                QTimer.singleShot(0, page)
                QTest.keyClick(reports.view_transcript, Qt.Key.Key_Space)
                observed["after"] = reports.review.prompt
                observed["worker"] = reports.selector.currentIndex()
                observed["shared"] = reports.share_text.isChecked()
            finally:
                reports.reject()

        QTimer.singleShot(0, inspect)
        with patch.object(self.backend, "summarize") as dispatch:
            chat.summarize.trigger()
        dispatch.assert_not_called()
        self.assertIn("Second answer", observed["latest"])
        self.assertIn("Worker 2 steering request", observed["latest"])
        self.assertNotIn("Worker 2 objective", observed["latest"])
        self.assertIn("Worker 2 objective", observed["earliest"])
        self.assertIn("Worker 2 steering request", observed["earliest"])
        self.assertIn("Private steering instruction", observed["earliest"])
        self.assertNotIn("Worker report", observed["earliest"])
        self.assertTrue(observed["read_only"])
        self.assertTrue(observed["newer"])
        self.assertEqual(observed["worker"], 1)
        self.assertFalse(observed["shared"])
        self.assertEqual(observed["before"], observed["after"])
        self.assertNotIn("Second answer", observed["after"])
        self.assertNotIn("Private steering instruction", observed["after"])

    def test_worker_transcript_opens_its_original_reports_after_another_lead_turn(self):
        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            second = self.backend.add_run(cid, "fake", "Second objective", parent=parent, source="worker")
            self.backend.append(second, "assistant", "Second answer")
            later = self.backend.add_run(cid, "fake", "New lead turn")
            self.backend.add_run(cid, "fake", "Other objective", parent=later, source="worker")
            self.backend.db.execute("UPDATE runs SET status='success'")
        self.backend.edit(cid, archived=True)
        chat.refresh()
        self.assertTrue(chat.inspect_reports.isVisible())
        self.assertFalse(chat.summarize.isVisible())
        self.assertIn("archived", chat.inspect_reports.toolTip())
        self.assertEqual(self.backend.local_worker_reports(cid).parent, later)
        chat._open_run_transcript(second)
        viewer = chat._run_transcript
        self.assertTrue(viewer.worker_reports.isVisible())
        observed = {}

        def read_worker():
            transcript = self.app.activeModalWidget()
            try:
                observed["archived"] = transcript.page.toPlainText()
            finally:
                transcript.reject()

        def inspect():
            dialog = self.app.activeModalWidget()
            try:
                observed["count"] = dialog.selector.count()
                observed["selected"] = dialog.selector.currentIndex()
                observed["objective"] = dialog.objective.toPlainText()
                observed["answer"] = dialog.answer.toPlainText()
                QTimer.singleShot(0, read_worker)
                dialog.view_transcript.click()
                dialog.selector.setCurrentIndex(0)
                observed["first"] = dialog.answer.toPlainText()
            finally:
                dialog.reject()

        QTimer.singleShot(0, inspect)
        viewer.worker_reports.setFocus()
        QTest.keyClick(viewer.worker_reports, Qt.Key.Key_Space)
        archived = observed.pop("archived")
        self.assertIn("Second answer", archived)
        self.assertNotIn("Other objective", archived)
        self.assertEqual(observed, {
            "count": 2, "selected": 1, "objective": "Second objective",
            "answer": "Second answer", "first": "Worker report",
        })
        self.assertTrue(self.backend.conversation(cid)["archived"])
        self.assertFalse(self.backend.can_summarize(cid))
        chat._open_run_transcript(later)
        self.assertTrue(chat._run_transcript.worker_reports.isHidden())
        with patch.object(chat, "_show_local_reports") as show:
            chat._inspect_run_reports(viewer)
            show.assert_not_called()

    def test_read_only_worker_reports_stay_local_when_lead_is_unavailable(self):
        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET read_only=1 WHERE id=?", (parent,))
        with patch.dict(self.backend.providers, clear=True):
            chat.refresh()
            self.assertTrue(chat.inspect_reports.isVisible())
            self.assertIn("unavailable", chat.inspect_reports.toolTip())
            self.assertFalse(chat.summarize.isVisible())
            batch = self.backend.local_worker_reports(cid)
            self.assertTrue(batch.read_only)
            self.assertEqual(batch.reports[0].answer, "Worker report")
            self.assertFalse(hasattr(batch, "prompt"))
            self.assertFalse(hasattr(batch, "write_session"))
        chat.refresh()
        self.assertTrue(chat.summarize.isEnabled())
        with self.assertRaisesRegex(ValueError, "Review the worker reports"):
            self.backend.summarize(cid, batch)

    def test_local_worker_reports_cannot_turn_into_a_send_when_writes_resume(self):
        chat, _ = self._chat_with_worker_reports()
        chat.composer.setPlainText("Unsent draft")
        writer = SimpleNamespace(request={"read_only": False}, terminal_conversation=None)
        observed = {}

        def inspect():
            dialog = self.app.activeModalWidget()
            try:
                observed["answer"] = dialog.answer.toPlainText()
                self.backend.turns.pop("other-writer")
                chat.refresh()
                observed["buttons"] = [
                    button.text() for button in dialog.findChildren(QPushButton) if button.isVisible()
                ]
                observed["tabs"] = [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())]
            finally:
                dialog.accept()

        with (
            patch.dict(self.backend.turns, {"other-writer": writer}),
            patch.object(self.backend, "summarize") as send,
        ):
            chat.refresh()
            self.assertTrue(chat.inspect_reports.isVisible())
            QTimer.singleShot(0, inspect)
            chat.inspect_reports.trigger()
            self.assertEqual(observed["answer"], "Worker report")
            self.assertEqual(observed["buttons"], ["View worker transcript…", "Close"])
            self.assertEqual(observed["tabs"], ["Worker reports"])
            self.assertFalse(chat.inspect_reports.isVisible())
            self.assertTrue(chat.summarize.isEnabled())
            self.assertEqual(chat.composer.toPlainText(), "Unsent draft")
            chat._inspect_reports()
            self.assertIn("availability changed", chat.flash.text())
            send.assert_not_called()

    def test_summary_action_explains_active_and_unresolved_workspace_writers(self):
        chat, parent = self._chat_with_worker_reports()
        self.assertTrue(chat.summarize.isEnabled())
        writer = SimpleNamespace(request={"read_only": False}, terminal_conversation=None)
        with patch.dict(self.backend.turns, {"other-writer": writer}):
            chat.refresh()
            self.assertFalse(chat.summarize.isEnabled())
            self.assertFalse(chat.summarize.isVisible())
            self.assertTrue(chat.inspect_reports.isVisible())
            self.assertIn("Another conversation", chat.inspect_reports.toolTip())

        with self.backend.db:
            self.backend.set_preference("workspace_writer", "unresolved-writer")
        with patch("ui_main.confirm_summary") as confirm:
            chat._summarize()
        confirm.assert_not_called()
        self.assertIn("Verify the previous writer", chat.flash.text())
        chat.refresh()
        self.assertFalse(chat.summarize.isEnabled())
        self.assertIn("Workspace settings", chat.inspect_reports.toolTip())

        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET read_only=1 WHERE id=?", (parent,))
        chat.refresh()
        self.assertTrue(chat.summarize.isEnabled())
        self.assertTrue(chat.summarize.isVisible())
        self.assertFalse(chat.inspect_reports.isVisible())
        with (
            patch("ui_main.confirm_summary", side_effect=lambda parent, description, review, **actions: review) as confirm,
            patch.object(self.backend, "send") as send,
        ):
            chat.summarize.trigger()
        self.assertIn("in read-only mode", confirm.call_args.args[1])
        send.assert_called_once()
        self.assertTrue(send.call_args.kwargs["read_only"])

    def test_summary_dispatch_rejects_a_saved_model_change_during_review(self):
        chat, _ = self._chat_with_worker_reports()

        def change_model(parent, description, review, *, workspace_review, transcript_review, lead_review):
            self.backend.edit(chat.conversation_id, models={"fake": "different-model"})
            return review

        with (
            patch("ui_main.confirm_summary", side_effect=change_model),
            patch.object(self.backend, "_request") as prepare,
        ):
            chat.summarize.trigger()
        prepare.assert_not_called()
        self.assertIn("lead settings", chat.flash.text())
        self.assertEqual(len(self.backend.snapshot()["runs"]), 2)

    def test_summary_dispatch_rechecks_reservation_and_reviewed_access_mode(self):
        chat, parent = self._chat_with_worker_reports()
        conversation_id = chat.conversation_id

        def reserve_while_reviewing(parent, description, review, *, workspace_review, transcript_review, lead_review):
            with self.backend.db:
                self.backend.set_preference("workspace_writer", "new-writer")
            return review

        with (
            patch("ui_main.confirm_summary", side_effect=reserve_while_reviewing),
            patch("threading.Thread.start") as dispatch,
        ):
            chat.summarize.trigger()
        dispatch.assert_not_called()
        self.assertIn("may still be editing", chat.flash.text())
        self.assertEqual(len(self.backend.snapshot()["runs"]), 2)

        with self.backend.db:
            self.backend.set_preference("workspace_writer", "")
        preview = self.backend.preview_summary(conversation_id)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET read_only=1 WHERE id=?", (parent,))
        with patch.object(self.backend, "_request") as prepare:
            with self.assertRaisesRegex(ValueError, "access mode changed"):
                self.backend.summarize(conversation_id, preview)
        prepare.assert_not_called()

    def test_missing_comparison_peer_keeps_setup_and_lead_send_available(self):
        cid = self.backend.create(draft="For the lead")
        self.backend.edit(cid, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        peer = self.backend.state["providers"][1]
        peer["error"] = "Missing tools"
        chat = self.show_view("chat", cid)
        self.assertTrue(chat.setup_button.isVisible())
        self.assertIn("Send still goes only to Fake provider", chat.setup.text())
        self.assertFalse(chat.broadcast.isEnabled())
        self.assertTrue(chat.send.isEnabled())
        self.assertEqual(chat.lead.currentData(), "fake")
        peer.pop("error")
        chat.refresh()
        self.assertFalse(chat.setup_button.isVisible())
        self.assertNotIn("second provider", chat.setup.text())
        self.assertTrue(chat.broadcast.isEnabled())
        self.assertEqual(chat.composer.toPlainText(), "For the lead")
        self.assertFalse(self.backend.calls)

    def test_comparison_setup_identifies_missing_read_only_support_without_switching_lead(self):
        cid = self.backend.create(draft="Keep local")
        self.backend.edit(cid, both=True)
        lead, peer = self.backend.state["providers"]
        chat = self.show_view("chat", cid)
        for unsupported in (lead, peer):
            with self.subTest(provider=unsupported["id"]):
                unsupported["capabilities"] = ["cancel"]
                chat.refresh()
                reason = f"Send to both needs read-only support from {unsupported['id']}."
                self.assertIn(reason, chat.setup.text())
                self.assertEqual(chat.broadcast.toolTip(), reason)
                self.assertTrue(chat.setup_button.isVisible())
                self.assertFalse(chat.broadcast.isEnabled())
                self.assertTrue(chat.send.isEnabled())
                self.assertEqual(chat.lead.currentData(), "fake")
                unsupported["capabilities"].append("read_only")
                chat.refresh()
                self.assertTrue(chat.broadcast.isEnabled())
                self.assertFalse(chat.setup_button.isVisible())
                self.assertNotIn(reason, chat.setup.text())
        self.assertEqual(chat.composer.toPlainText(), "Keep local")
        self.assertFalse(self.backend.calls)

    def test_provider_removal_keeps_lead_and_draft(self):
        conversation_id = self.backend.create()
        chat = self.show_view("chat", conversation_id)
        chat.composer.setPlainText("Keep this draft")
        self.backend.state["providers"] = self.backend.state["providers"][1:]
        chat.refresh()
        self.assertIn("saved lead is unavailable", chat.setup.text())
        self.assertTrue(chat.setup_button.isVisible())
        self.assertEqual(chat.lead.currentData(), "fake")
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(chat.send.isEnabled())
        self.assertEqual(self.backend.calls, [])


    def test_comparison_history_rechecks_each_page_and_never_substitutes_a_worker_or_writer(self):
        chat, parent = self._chat_with_worker_reports()
        cid = chat.conversation_id
        with self.backend.db:
            turn = self.backend.add_run(cid, "fake", "Compare", read_only=True)
            self.backend.append(turn, "assistant", "Only this result")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (turn,))
        history = self.backend.review_history(cid, "fake")
        with patch("ui_main.EarlierMessages") as viewer:
            chat._comparison_history(self.backend, "Lead", history, chat)
            load = viewer.call_args.args[1]
        self.assertEqual(load(cid)[-1]["text"], "Only this result")
        with patch.object(self.backend, "messages") as messages:
            for override in ({"parent": parent}, {"read_only": False}, {"provider": "peer"}):
                changed = dict(self.backend.selected_run(cid, turn), **override)
                with patch.object(self.backend, "selected_run", return_value=changed):
                    with self.assertRaisesRegex(ValueError, "read-only turn changed"):
                        load(cid, before=50)
            with self.backend.db:
                self.backend.add_run(cid, "fake", "Newer attempt", read_only=True)
            with self.assertRaisesRegex(ValueError, "comparison changed"):
                load(cid, before=50)
            messages.assert_not_called()

    def test_long_comparison_routes_wrap_without_pushing_confirmation_offscreen(self):
        from PySide6.QtWidgets import QDialogButtonBox, QTextEdit

        cid = self.backend.create(draft="Compare notes")
        self.backend.edit(cid, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        self.backend.state["workspace"] = "/" + "/".join(["x" * 240] * 5)
        self.backend.read_thread = "a" * 128
        self.backend.peer_thread = "b" * 128
        chat = self.show_view("chat", cid)
        observed = {}

        def inspect():
            dialog = QApplication.activeModalWidget()
            try:
                details = dialog.findChild(QTextEdit)
                if details is None:
                    return
                observed["scope"] = details.toPlainText()
                observed["read_only"] = details.isReadOnly()
                observed["width"] = dialog.width()
                observed["horizontal"] = details.horizontalScrollBar().maximum()
                observed["vertical"] = details.verticalScrollBar().maximum()
                observed["draft"] = dialog.findChild(QPlainTextEdit).toPlainText()
                buttons = dialog.findChild(QDialogButtonBox)
                observed["visible"] = dialog.rect().contains(buttons.geometry())
                observed["cancel"] = buttons.button(QDialogButtonBox.StandardButton.Cancel).isDefault()
            finally:
                dialog.reject()

        QTimer.singleShot(0, inspect)
        chat.broadcast.click()
        self.assertIn(self.backend.state["workspace"], observed["scope"])
        self.assertIn(self.backend.read_thread, observed["scope"])
        self.assertIn(self.backend.peer_thread, observed["scope"])
        self.assertTrue(observed["read_only"])
        self.assertLessEqual(observed["width"], 560)
        self.assertEqual(observed["horizontal"], 0)
        self.assertGreater(observed["vertical"], 0)
        self.assertTrue(observed["visible"])
        self.assertTrue(observed["cancel"])
        self.assertEqual(observed["draft"], "Compare notes")
        self.assertFalse(self.backend.calls)

    def test_comparison_reviews_both_threads_and_invalidates_changed_output_choice(self):
        cid = self.backend.create(draft="Compare notes")
        self.backend.edit(cid, both=True)
        self.backend.state["providers"][0]["capabilities"].extend(["read_only", "terminal_output"])
        self.backend.read_thread = "first-thread"
        self.backend.peer_thread = "second-thread"
        chat = self.show_view("chat", cid)
        chat.capture_output.setChecked(True)

        def change_output(*_):
            chat.capture_output.setChecked(False)
            return True

        with patch("ui_main.confirm_text", side_effect=change_output) as confirm:
            chat._broadcast()
        description = confirm.call_args.args[2]
        self.assertIn("first-thread", description)
        self.assertIn("second-thread", description)
        self.assertIn("Workspace · /workspaces/sample", description)
        self.assertIn("Lead · fake", description)
        self.assertIn("Peer · peer", description)
        self.assertIn("Collect for this send", description)
        self.assertIn("two billable calls", description)
        self.assertEqual(confirm.call_args.args[3], "Compare notes")
        self.assertFalse(self.backend.calls)
        self.assertEqual(chat.composer.draft_text(), "Compare notes")

    def test_full_comparison_offers_excerpt_review_and_rechecks_selection(self):
        cid = self.backend.create(draft="Private notes\nPublic question")
        self.backend.edit(cid, both=True)
        self.backend.state["providers"][0]["capabilities"].append("read_only")
        chat = self.show_view("chat", cid)
        chat.composer.setTextCursor(chat.composer.document().find("Public question"))

        def change_selection(*args, **kwargs):
            chat.composer.selectAll()
            return None

        with patch("ui_main.confirm_text", side_effect=change_selection) as review:
            chat._broadcast()
        self.assertEqual(review.call_count, 1)
        self.assertEqual(review.call_args.kwargs.get("edit_label"), "Review selection only…")
        self.assertIn("outside your selection", review.call_args.args[2])
        self.assertEqual(review.call_args.args[3], "Private notes\nPublic question")
        self.assertEqual(review.call_args.args[4], "Send full draft to both")
        self.assertFalse(self.backend.calls)
        self.assertIn("changed", chat.flash.text())

        with patch("ui_main.confirm_text", return_value=False) as review:
            chat._broadcast()
        self.assertFalse(review.call_args.kwargs.get("edit_label"))
        self.assertFalse(self.backend.calls)

        chat.composer.setTextCursor(chat.composer.document().find("Public question"))
        with patch("ui_main.confirm_text", return_value=True):
            chat._broadcast()
        self.assertEqual(self.backend.calls, [(cid, "Private notes\nPublic question", "", True)])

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
            if start["read_only"]:
                emit(type="delta", text="Working on an isolated task.")
                control = json.loads(sys.stdin.readline())
                emit(type="done", status="cancelled" if control["op"] == "cancel" else "success")
                sys.exit()
            emit(type="thread", thread="fake-thread")
            emit(type="delta", text="Received: " + start["prompt"])
            emit(type="approval", id="decision-one", text="Inspect the selected text file.",
                 approval_kind="command_execution", denial_ends_turn=True)
            decision = json.loads(sys.stdin.readline())
            emit(type="delta", text=" Approved." if decision["allow"] else " Denied.")
            emit(type="usage", input=0, output=24)
            emit(type="done", status="success")
        """), encoding="utf-8")
        provider = Provider("fake", "Fake provider", ("approval", "cancel", "resume", "read_only"), adapter)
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
        self.assertEqual(run["approval_kind"], "command_execution")
        self.assertTrue(run["denial_ends_turn"])
        self.assertNotIn("approval_kind", observer.dashboard_snapshot(recent=False, show_titles=False)["runs"][0])
        attention.refresh()
        self.assertEqual(attention.activity.topLevelItemCount(), 1)
        QTest.mouseClick(attention.open_button, Qt.MouseButton.LeftButton)
        chat.refresh()
        self.assertTrue(chat.run_panel.review.isVisible())
        self.assertIn("Received: Test through the real backend", chat.transcript.toPlainText())

        reviewed = []

        def deny_from_dialog():
            dialog = QApplication.activeModalWidget()
            try:
                editor = dialog.findChild(QPlainTextEdit)
                if editor:
                    reviewed.append(editor.toPlainText())
                for button in dialog.findChildren(QPushButton):
                    if button.text() == "Deny":
                        button.click()
                        return
            finally:
                if QApplication.activeModalWidget() is dialog and dialog is not None:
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

        self.backend.delegate(conversation_id, "fake", "Check the isolated case")
        worker = self._wait_for_status("running")
        self.assertEqual(worker["parent"], run["id"])
        for _ in range(200):
            if any(
                row["run"] == worker["id"] and row["text"] == "Working on an isolated task."
                for row in self.backend.messages(conversation_id)
            ):
                break
            QTest.qWait(10)
        else:
            self.fail("The adapter did not produce worker output before Stop.")
        active = create_window(observer, "active")
        self.widgets.append(active)
        active.show()
        self.assertEqual(active.activity.topLevelItemCount(), 1)
        chat.refresh()
        self.assertTrue(chat.run_panel.select_run(run["id"]))
        QTest.mouseClick(active.open_button, Qt.MouseButton.LeftButton)
        chat.refresh()
        self.assertEqual(chat.run_panel.runs.currentItem().data(0, ITEM_DATA), worker["id"])
        QTest.mouseClick(chat.run_panel.stop, Qt.MouseButton.LeftButton)
        self._wait_for_status("cancelled")

    def _wait_for_status(self, status):
        for _ in range(200):
            runs = self.backend.snapshot()["runs"]
            if runs and runs[0]["status"] == status:
                return runs[0]
            QTest.qWait(10)
        self.fail(f"No run reached {status}: {runs}")


if __name__ == "__main__":
    unittest.main()
