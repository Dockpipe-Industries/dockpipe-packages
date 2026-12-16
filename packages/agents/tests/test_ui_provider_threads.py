"""The provider browser must stay isolated from local conversation state."""

from concurrent.futures import Future
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, QTest, Qt, QTimer, create_window

from PySide6.QtWidgets import QCheckBox, QDialogButtonBox

from backend import LocalThreadLink


class ProviderThreadsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.chat_id = self.backend.create()
        self.provider = self.backend.state["providers"][0]
        self.provider["inspect"] = ["threads", "archived_threads", "thread_messages"]
        self.pending = []

        def lookup(*args, **kwargs):
            future = Future()
            self.pending.append(future)
            return future

        self.backend.inspect = Mock(side_effect=lookup)
        self.chat = create_window(self.backend, "chat", self.chat_id)
        self.chat.show()
        self.app.processEvents()
        self.addCleanup(self.chat.close)
        self.backend.inspect.assert_not_called()

    def open_browser(self):
        action = self.chat.catalog_actions["threads"]
        self.assertTrue(action.isVisible())
        action.trigger()
        self.backend.inspect.assert_called_once_with("fake", "threads", search="")
        return self.chat._catalog

    def load_titles(self, browser):
        self.pending[-1].set_result([
            {"id": "t1", "text": "Same title\n2026-01-01T12:00:00Z"},
            {"id": "t2", "text": "Same title\n2026-01-01T12:00:00Z"},
        ])
        browser.poll_result()

    def test_open_linked_chat_preserves_both_drafts_and_cancels_preview(self):
        target = self.backend.create(draft="Existing draft")
        self.backend.local_thread_link = Mock(
            side_effect=lambda provider, thread: LocalThreadLink(target, True) if thread == "t2" else None,
        )
        self.chat.composer.setPlainText("Keep my first draft")
        browser = self.open_browser()
        self.load_titles(browser)
        self.assertFalse(browser.local_button.isEnabled())
        browser.threads.setCurrentRow(1)
        self.assertTrue(browser.local_button.isEnabled())
        self.assertIn("read-only", browser.local_button.text())
        browser.preview_button.click()
        preview = self.pending[-1]
        browser.local_button.click()
        self.assertTrue(preview.cancelled())
        self.backend.local_thread_link.assert_called_with("fake", "t2")
        self.assertIsNone(self.chat._catalog)
        self.assertEqual(self.chat.conversation_id, target)
        self.assertEqual(self.chat.composer.toPlainText(), "Existing draft")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep my first draft")
        self.assertFalse(self.backend.calls)

    def test_open_worker_link_selects_the_exact_local_transcript(self):
        target = self.backend.create(draft="Keep the lead draft")
        lead = self.backend.add_run(target, status="success")
        worker = self.backend.add_run(target, parent=lead["id"], worker_number=1, status="success")
        self.backend.history[target] = [
            dict(lead, role="user", run=lead["id"], text="Lead only"),
            dict(worker, role="assistant", run=worker["id"], text="Worker answer"),
        ]
        self.backend.local_thread_link = Mock(return_value=LocalThreadLink(target, False, worker["id"]))
        browser = self.open_browser()
        self.load_titles(browser)
        self.assertEqual(browser.local_button.text(), "Open worker transcript (writable)")
        browser.local_button.click()
        self.assertEqual(self.chat.conversation_id, target)
        dialog = self.chat._run_transcript
        self.assertEqual(dialog.run_id, worker["id"])
        self.assertIn("Worker answer", dialog.transcript.toPlainText())
        self.assertNotIn("Lead only", dialog.transcript.toPlainText())
        self.assertEqual(self.chat.composer.toPlainText(), "Keep the lead draft")
        self.assertFalse(self.backend.calls)

    def test_failed_draft_save_prevents_linked_chat_switch(self):
        target = self.backend.create()
        self.backend.local_thread_link = Mock(return_value=LocalThreadLink(target, False))
        browser = self.open_browser()
        self.load_titles(browser)
        self.chat.composer.setPlainText("Unsaved draft")
        with patch.object(self.backend, "edit", side_effect=OSError("disk full")):
            browser.local_button.click()
        self.assertIs(self.chat._catalog, browser)
        self.assertEqual(self.chat.conversation_id, self.chat_id)
        self.assertEqual(self.chat.composer.toPlainText(), "Unsaved draft")
        self.assertIn("Could not switch", browser.status.text())
        self.assertFalse(self.backend.calls)

    def test_current_chat_link_closes_browser_without_overwriting_draft(self):
        self.backend.local_thread_link = Mock(return_value=LocalThreadLink(self.chat_id, False))
        browser = self.open_browser()
        self.load_titles(browser)
        self.chat.composer.setPlainText("Current draft")
        self.assertIn("writable", browser.local_button.text())
        browser.local_button.click()
        self.assertIsNone(self.chat._catalog)
        self.assertEqual(self.chat.composer.toPlainText(), "Current draft")
        self.assertFalse(self.backend.calls)

    def test_changed_link_cannot_redirect_to_another_local_chat(self):
        original = self.backend.create()
        replacement = self.backend.create()
        self.backend.local_thread_link = Mock(return_value=LocalThreadLink(original, False))
        browser = self.open_browser()
        self.load_titles(browser)
        self.backend.local_thread_link.return_value = LocalThreadLink(replacement, False)
        browser.local_button.click()
        self.assertEqual(self.chat.conversation_id, self.chat_id)
        self.assertIs(self.chat._catalog, browser)
        self.assertIn("changed", browser.status.text())
        self.assertFalse(browser.local_button.isEnabled())
        self.assertFalse(self.backend.calls)

    def test_goal_editor_validates_budget_and_keeps_the_complete_objective(self):
        from ui_goal import GoalEditor

        editor = GoalEditor(self.chat, "Provider goal · Paused\n\nObjective\nExample\n\nObjective\nNotes")
        self.addCleanup(editor.close)
        self.assertEqual(editor.changes(), {"objective": "Example\n\nObjective\nNotes", "budget_action": ""})
        editor.policy.setCurrentIndex(1)
        for amount in ("", "-1", "0", "1.2", "9007199254740992"):
            editor.amount.setText(amount)
            self.assertFalse(editor.review.isEnabled())
        editor.amount.setText("123")
        self.assertTrue(editor.review.isEnabled())
        self.assertEqual(editor.changes()["token_budget"], 123)
        editor.policy.setCurrentIndex(2)
        self.assertNotIn("token_budget", editor.changes())
        editor.objective.setPlainText("é" * 1537)
        self.assertFalse(editor.review.isEnabled())

    def test_create_goal_requires_verified_absence(self):
        self.provider["capabilities"].extend(["thread_goal", "goal_changes"])
        self.backend.workspace = "/fixture"
        self.backend.goal_target = Mock(return_value=object())
        self.backend.change_goal = Mock(return_value=Future())
        self.chat.refresh()
        browser = self.open_browser()
        self.load_titles(browser)
        create = browser.goal_buttons["save_paused"]
        browser.goal_button.click()
        self.pending[-1].set_exception(ValueError("Unavailable"))
        browser.poll_result()
        self.assertTrue(create.isHidden())
        browser.goal_button.click()
        self.pending[-1].set_result([])
        browser.poll_result()
        self.assertTrue(create.isVisible())
        self.assertTrue(browser.goal_buttons["clear"].isHidden())
        options = {"objective": "Review", "budget_action": "set", "token_budget": 800}
        with (
            patch("ui_provider_threads.edit_goal", return_value=options),
            patch("ui_provider_threads.confirm_text", return_value=True) as confirm,
        ):
            create.click()
        self.assertIn("Token budget · 800", confirm.call_args.args[3])
        self.backend.change_goal.assert_called_once_with(
            "fake", "t1", "", "save_paused", reviewed_provider=self.backend.goal_target.return_value,
            confirm_goal=True, **options,
        )

    def test_large_thread_actions_fit_without_changing_the_preview(self):
        self.chat.resize(390, 690)
        self.provider["capabilities"].extend(["thread_goal", "goal_changes", "thread_search"])
        self.backend.workspace = "/fixture"
        self.backend.goal_target = Mock(return_value=object())
        self.backend.change_goal = Mock(return_value=Future())
        self.backend.local_thread_link = Mock(return_value=None)
        browser = self.action_browser(paged=True)
        self.load_titles(browser)
        browser.goal_button.click()
        goal = "Provider goal · Active\n\nObjective\nReview notes"
        self.pending[-1].set_result([{"id": "t1", "text": goal}])
        browser.poll_result()
        lookups = self.backend.inspect.call_count
        browser.setStyleSheet("QWidget { font-size: 17px; }")
        for width in (390, 850, 390):
            browser.resize(width, 690)
            QTest.qWait(10)
            self.assertEqual(browser.width(), width)
            for button in (browser.archive_button, browser.rename_button, *browser.goal_buttons.values()):
                self.assertTrue(button.isVisible())
                self.assertGreaterEqual(button.width(), button.minimumSizeHint().width(), button.text())
                corner = button.mapTo(browser, button.rect().bottomRight())
                self.assertTrue(browser.rect().contains(corner))
            self.assertEqual(browser.preview.toPlainText(), goal)
            self.assertEqual(browser.threads.currentRow(), 0)
            self.assertEqual(self.backend.inspect.call_count, lookups)
        self.backend.change_goal.assert_not_called()
        self.backend.thread_action.assert_not_called()

    def test_goal_changes_require_current_preview_and_provider(self):
        self.provider["capabilities"].extend(["thread_goal", "goal_changes"])
        self.backend.workspace = "/fixture"
        target = object()
        self.backend.goal_target = Mock(return_value=target)
        self.backend.change_goal = Mock(return_value=Future())
        self.chat.refresh()
        browser = self.open_browser()
        self.load_titles(browser)
        expected = "Provider goal · Active\n\nObjective\nReview notes"

        def preview(thread):
            browser.goal_button.click()
            self.backend.inspect.assert_called_with("fake", "thread_goal", thread=thread, reviewed_provider=target)
            self.pending[-1].set_result([{"id": thread, "text": expected}])
            browser.poll_result()

        preview("t1")
        pause = browser.goal_buttons["pause"]
        self.assertTrue(pause.isEnabled())
        with patch("ui_provider_threads.confirm_text", return_value=False):
            pause.click()
        self.backend.change_goal.assert_not_called()

        def switch(*args):
            browser.threads.setCurrentRow(1)
            return True

        with patch("ui_provider_threads.confirm_text", side_effect=switch):
            pause.click()
        self.backend.change_goal.assert_not_called()
        self.assertTrue(pause.isHidden())
        preview("t2")
        with patch("ui_provider_threads.confirm_text", return_value=True) as confirm:
            pause.click()
        self.assertIn(expected, confirm.call_args.args[3])
        self.backend.change_goal.assert_called_once_with(
            "fake", "t2", expected, "pause", reviewed_provider=target, confirm_goal=True,
        )
        self.assertFalse(pause.isEnabled())
        self.backend.change_goal.return_value.set_result(None)
        browser.poll_result()
        self.assertIn("Goal paused", browser.status.text())

    def test_goal_is_explicit_and_late_response_cannot_follow_selection(self):
        self.provider["capabilities"].extend(["thread_goal", "thread_pages"])
        self.chat.refresh()
        before = self.backend.snapshot()
        browser = self.open_browser()
        self.load_titles(browser)
        self.assertTrue(browser.goal_button.isVisible())
        self.assertEqual(len(self.pending), 1)
        browser.goal_button.click()
        self.backend.inspect.assert_called_with("fake", "thread_goal", thread="t1")
        stale = self.pending[-1]
        stale.set_running_or_notify_cancel()
        browser.threads.setCurrentRow(1)
        stale.set_result([{"id": "t1", "text": "Do not show the old goal"}])
        browser.poll_result()
        self.assertFalse(browser.preview.toPlainText())
        browser.goal_button.click()
        self.backend.inspect.assert_called_with("fake", "thread_goal", thread="t2")
        self.pending[-1].set_result([{"id": "t2", "text": "Paused\n\nObjective\n<b>Literal</b>"}])
        browser.poll_result()
        self.assertEqual(browser.preview.toPlainText(), "Paused\n\nObjective\n<b>Literal</b>")
        self.assertTrue(browser.message_pages.isHidden())
        browser.goal_button.click()
        self.pending[-1].set_result([])
        browser.poll_result()
        self.assertIn("no goal", browser.status.text())
        self.assertFalse(browser.preview.toPlainText())
        browser.preview_button.click()
        self.assertFalse(browser.message_pages.isHidden())
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="t2")
        self.assertEqual(before, self.backend.snapshot())
        self.provider["capabilities"].remove("thread_goal")
        self.chat.refresh()
        self.assertIsNone(self.chat._catalog)
        self.assertTrue(self.pending[-1].cancelled())

    def test_goal_button_is_unavailable_for_message_only_providers(self):
        browser = self.open_browser()
        self.load_titles(browser)
        self.assertTrue(browser.goal_button.isHidden())
        self.assertFalse(browser.goal_button.isEnabled())
        self.assertEqual(len(self.pending), 1)

    def test_title_search_and_explicit_read_do_not_change_local_chat(self):
        before = self.backend.snapshot()
        browser = self.open_browser()
        browser.query.setText("title")
        self.assertTrue(self.pending[0].cancelled())
        QTest.keyClick(browser.query, Qt.Key.Key_Return)
        self.backend.inspect.assert_called_with("fake", "threads", search="title")
        browser.archived.click()
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="title")
        self.load_titles(browser)
        browser.threads.setCurrentRow(1)
        self.assertEqual(len(self.pending), 3)
        browser.preview_button.click()
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="t2")
        self.pending[-1].set_result([
            {"id": "user-1", "text": "<b>Literal</b>"},
            {"id": "assistant-2", "text": "A reply"},
        ])
        browser.poll_result()
        self.assertEqual(browser.preview.toPlainText(), "You\n<b>Literal</b>\n\nAssistant\nA reply")
        browser.threads.setCurrentRow(0)
        self.assertEqual(browser.preview.toPlainText(), "")
        self.assertEqual(self.backend.snapshot(), before)
        self.assertFalse(self.backend.calls)

    def test_late_results_cannot_replace_a_changed_selection(self):
        browser = self.open_browser()
        self.load_titles(browser)
        browser.preview_button.click()
        stale = self.pending[-1]
        stale.set_running_or_notify_cancel()
        browser.threads.setCurrentRow(1)
        browser.preview_button.click()
        stale.set_result([{"id": "assistant-1", "text": "Stale content"}])
        browser.poll_result()
        self.assertFalse(browser.preview.toPlainText())
        self.chat._open_thread(self.backend.create())
        self.assertTrue(self.pending[-1].cancelled())
        self.assertIsNone(self.chat._catalog)

    def test_capability_loss_closes_pending_lookup(self):
        browser = self.open_browser()
        self.provider["inspect"] = ["threads"]
        self.chat.refresh()
        self.assertTrue(self.pending[0].cancelled())
        self.assertIsNone(self.chat._catalog)
        self.assertFalse(browser.isVisible())
        self.chat.catalog_actions["threads"].trigger()
        limited = self.chat._catalog
        self.assertTrue(limited.archived.isHidden())
        self.assertTrue(limited.preview_button.isHidden())
        self.load_titles(limited)
        limited.open_selected()
        self.assertEqual(len(self.pending), 2)
        self.backend.edit(self.chat_id, lead="peer")
        self.chat.refresh()
        self.assertFalse(self.chat.catalog_actions["threads"].isVisible())
        self.assertIsNone(self.chat._catalog)

    def test_archived_only_provider_uses_only_its_supported_list(self):
        self.provider["inspect"] = ["archived_threads"]
        self.chat.refresh()
        self.chat.catalog_actions["threads"].trigger()
        browser = self.chat._catalog
        self.assertTrue(browser.archived.isHidden())
        self.backend.inspect.assert_called_once_with("fake", "archived_threads", search="")
        browser.query.setText("release")
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="release")

    def test_directional_marks_get_a_query_error_but_rtl_titles_are_searchable(self):
        browser = self.open_browser()
        browser.query.setText("Find\u200eme")
        browser.search_button.click()
        self.assertIn("directional marks", browser.status.text())
        self.assertEqual(len(self.pending), 1)
        browser.query.setText("مرحبا")
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="مرحبا")

    def test_bounded_query_and_redacted_errors(self):
        browser = self.open_browser()
        browser.query.setText("é" * 129)
        browser.search_button.click()
        self.assertIn("256", browser.status.text())
        self.assertEqual(len(self.pending), 1)
        browser.query.setText("é" * 128)
        browser.search_button.click()
        self.pending[-1].set_exception(ValueError("raw diagnostics"))
        browser.poll_result()
        self.assertNotIn("raw diagnostics", browser.status.text())
        self.assertIn("Could not search", browser.status.text())
        browser.search_button.click()
        self.pending[-1].set_result([])
        browser.poll_result()
        self.assertIn("No matching", browser.status.text())
        self.assertFalse(browser.preview_button.isEnabled())

    def paged_browser(self):
        self.provider["capabilities"].append("thread_pages")
        self.chat.refresh()
        return self.open_browser()

    def finish_page(self, browser, rows, cursor=None):
        from backend import ThreadPage

        self.pending[-1].set_result(ThreadPage(rows, next_cursor=cursor))
        browser.poll_result()

    def test_empty_page_retry_back_and_query_reset(self):
        browser = self.paged_browser()
        pages = browser.thread_pages
        self.finish_page(browser, [], "older")
        self.assertIn("Older threads", browser.status.text())
        pages.older.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="", cursor="older")
        self.assertFalse(pages.isEnabled())
        self.pending[-1].set_exception(ValueError("older"))
        browser.poll_result()
        self.assertEqual(pages.label.text(), "Page 1")
        self.assertTrue(pages.older.isEnabled())
        pages.older.click()
        self.load_titles(browser)
        self.assertEqual(pages.label.text(), "Page 2")
        self.assertFalse(pages.older.isEnabled())
        pages.newer.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="")
        self.finish_page(browser, [], "older")
        self.assertEqual(browser.threads.count(), 0)
        self.assertFalse(browser.preview_button.isEnabled())
        pages.older.click()
        browser.query.setText("new")
        self.assertTrue(self.pending[-1].cancelled())
        self.assertFalse(pages.older.isEnabled())
        self.assertFalse(pages.newer.isEnabled())
        browser.archived.click()
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="new")

    def test_message_navigation_preserves_list_and_resets_on_selection(self):
        browser = self.paged_browser()
        titles = [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}]
        self.finish_page(browser, titles, "list")
        browser.preview_button.click()
        recent = [{"id": "assistant-1", "text": "Recent"}]
        self.finish_page(browser, recent, "previous")
        pages = browser.message_pages
        pages.older.click()
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="a", cursor="previous")
        self.finish_page(browser, [{"id": "user-2", "text": "Earlier"}])
        self.assertEqual(browser.preview.toPlainText(), "You\nEarlier")
        pages.newer.click()
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="a")
        self.finish_page(browser, recent, "previous")
        pages.older.click()
        browser.threads.setCurrentRow(1)
        self.assertTrue(self.pending[-1].cancelled())
        self.assertFalse(browser.preview.toPlainText())
        self.assertFalse(pages.older.isEnabled())
        browser.preview_button.click()
        self.finish_page(browser, recent, "other")
        browser.thread_pages.older.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="", cursor="list")
        self.finish_page(browser, [])
        self.assertFalse(browser.preview.toPlainText())
        self.assertFalse(pages.older.isEnabled())

    def test_cyclic_cursor_and_bounded_back_navigation(self):
        browser = self.paged_browser()
        pages = browser.thread_pages
        pages.BACK_LIMIT = 2
        self.finish_page(browser, [], "first")
        for token in ("second", "third", "first"):
            pages.older.click()
            self.finish_page(browser, [], token)
        self.assertFalse(pages.older.isEnabled())
        pages.newer.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="", cursor="second")
        self.finish_page(browser, [], "third")
        pages.newer.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="", cursor="first")
        self.finish_page(browser, [], "second")
        self.assertFalse(pages.newer.isEnabled())

    def test_paging_capability_loss_closes_and_discards_pages(self):
        browser = self.paged_browser()
        self.finish_page(browser, [], "older")
        self.provider["capabilities"].remove("thread_pages")
        self.chat.refresh()
        self.assertIsNone(self.chat._catalog)
        self.assertFalse(browser.thread_pages.older.isEnabled())
        self.chat.catalog_actions["threads"].trigger()
        self.assertTrue(self.chat._catalog.thread_pages.isHidden())
        self.assertTrue(self.chat._catalog.message_pages.isHidden())

    def message_search_browser(self, *, paged=False):
        self.provider["capabilities"].append("thread_search")
        if paged:
            self.provider["capabilities"].append("thread_pages")
        self.chat.refresh()
        browser = self.open_browser()
        self.assertEqual(browser.search_mode.currentText(), "Titles")
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("messages"))
        self.assertEqual(browser.search_mode.currentText(), "Messages")
        self.assertTrue(self.pending[0].cancelled())
        self.assertEqual(len(self.pending), 1)
        return browser

    def combined_search_browser(self):
        browser = self.message_search_browser(paged=True)
        browser.query.setText("milestone")
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("all_messages"))
        self.assertEqual(browser.search_mode.currentData(), "all_messages")
        self.assertTrue(browser.archived.isHidden())
        self.assertEqual(len(self.pending), 1)
        QTest.keyClick(browser.query, Qt.Key.Key_Return)
        self.backend.inspect.assert_called_with("fake", "search_threads", search="milestone")
        return browser

    def test_combined_title_view_can_read_goals_without_changing_them(self):
        self.provider["capabilities"].extend(["thread_goal", "goal_changes"])
        self.backend.workspace = "/fixture"
        self.backend.goal_target = Mock(return_value=object())
        self.backend.change_goal = Mock(return_value=Future())
        browser = self.action_browser(paged=True)
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("all_titles"))
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="")
        self.finish_page(browser, [{"id": "live", "text": "Current"}])
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="")
        self.finish_page(browser, [{"id": "old", "text": "Previous"}])
        for index, thread in enumerate(("live", "old")):
            browser.threads.setCurrentRow(index)
            browser.goal_button.click()
            self.finish_page(browser, [{"id": thread, "text": "Review notes"}])
            self.assertEqual(browser.preview.toPlainText(), "Review notes")
            self.assertIsNone(browser._current_goal())
            for button in browser.goal_buttons.values():
                self.assertTrue(button.isHidden())
        self.backend.change_goal.assert_not_called()
        self.backend.thread_action.assert_not_called()

    def test_combined_title_search_without_message_search_keeps_actions_in_single_lists(self):
        browser = self.action_browser(paged=True)
        self.assertEqual(browser.search_mode.findData("messages"), -1)
        browser.archived.click()
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("all_titles"))
        self.assertEqual(browser.search_mode.currentData(), "all_titles")
        self.assertTrue(browser.archived.isHidden())
        browser.query.setText("milestone")
        QTest.keyClick(browser.query, Qt.Key.Key_Return)
        self.backend.inspect.assert_called_with("fake", "threads", search="milestone")
        title = "Same milestone\n2026-01-01T12:00:00Z"
        self.finish_page(browser, [{"id": "live", "text": title}])
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="milestone")
        self.assertEqual(browser.threads.count(), 0)
        self.finish_page(browser, [{"id": "old", "text": title}], "old-2")
        self.assertEqual(browser.threads.item(0).text(), "Active · " + title)
        self.assertEqual(browser.threads.item(1).text(), "Archived · " + title)
        self.assertIn("32", browser.status.text())
        browser.threads.setCurrentRow(1)
        self.assertTrue(browser.archive_button.isHidden())
        self.assertTrue(browser.rename_button.isHidden())
        self.assertTrue(browser.match_button.isHidden())
        self.assertIsNone(browser._action_target())
        browser.preview_button.click()
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="old")
        self.finish_page(browser, [{"id": "assistant-1", "text": "Old details"}])
        self.assertIn("Old details", browser.preview.toPlainText())
        browser.thread_pages.older.click()
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="milestone", cursor="old-2")
        self.finish_page(browser, [{"id": "older", "text": title}])
        self.assertEqual(browser.threads.count(), 1)
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("titles"))
        self.assertTrue(browser.archived.isChecked())
        self.assertEqual(browser.threads.count(), 0)
        self.backend.thread_action.assert_not_called()

    def test_combined_message_search_pages_each_scope_and_opens_the_selected_match(self):
        browser = self.combined_search_browser()
        self.finish_page(browser, [{"id": "a", "text": "Same milestone"}], "active-2")
        self.assertEqual(browser.threads.count(), 0)
        self.backend.inspect.assert_called_with("fake", "search_archived_threads", search="milestone")
        self.finish_page(browser, [{"id": "b", "text": "Same milestone"}], "archived-2")
        self.assertEqual(browser.threads.count(), 2)
        self.assertIn("Active", browser.threads.item(0).text())
        self.assertIn("Archived", browser.threads.item(1).text())
        browser.threads.setCurrentRow(1)
        browser.match_button.click()
        self.backend.inspect.assert_called_with("fake", "search_messages", search="milestone", thread="b")
        self.finish_page(browser, [{"id": "assistant-1", "text": "milestone"}])
        self.assertIn("milestone", browser.preview.toPlainText())
        browser.thread_pages.older.click()
        self.backend.inspect.assert_called_with("fake", "search_threads", search="milestone", cursor="active-2")
        self.finish_page(browser, [])
        self.backend.inspect.assert_called_with(
            "fake", "search_archived_threads", search="milestone", cursor="archived-2",
        )
        self.finish_page(browser, [], "archived-3")
        self.assertIn("Try Older threads", browser.status.text())
        browser.thread_pages.older.click()
        self.backend.inspect.assert_called_with(
            "fake", "search_archived_threads", search="milestone", cursor="archived-3",
        )
        self.finish_page(browser, [{"id": "c", "text": "Last milestone"}])
        self.assertFalse(browser.thread_pages.older.isEnabled())
        self.assertIn("Archived", browser.threads.item(0).text())
        browser.thread_pages.newer.click()
        self.backend.inspect.assert_called_with("fake", "search_threads", search="milestone", cursor="active-2")
        self.assertFalse(self.backend.calls)

    def test_combined_lookup_cancels_and_drops_results_when_the_query_changes(self):
        browser = self.combined_search_browser()
        self.finish_page(browser, [{"id": "a", "text": "private milestone"}])
        second = self.pending[-1]
        browser.query.setText("new query")
        self.assertTrue(second.cancelled())
        self.assertEqual(browser.threads.count(), 0)
        self.assertFalse(browser.match_button.isEnabled())
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("messages"))
        self.assertTrue(browser.archived.isVisible())
        browser.search_button.click()
        self.finish_page(browser, [{"id": "b", "text": "fresh"}])
        self.assertEqual(browser.threads.count(), 1)
        self.assertEqual(browser.threads.item(0).text(), "fresh")

    def test_combined_search_without_paging_has_no_mutating_actions(self):
        self.provider["capabilities"].extend(("thread_actions", "archive_descendants"))
        self.backend.thread_action = Mock()
        browser = self.message_search_browser()
        browser.archived.click()
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("all_messages"))
        browser.query.setText("milestone")
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "search_threads", search="milestone")
        self.finish_page(browser, [{"id": "active", "text": "First match"}])
        self.finish_page(browser, [{"id": "old", "text": "Archived match"}])
        browser.threads.setCurrentRow(1)
        self.assertTrue(browser.archive_button.isHidden())
        self.assertTrue(browser.rename_button.isHidden())
        self.assertTrue(browser.thread_pages.isHidden())
        self.assertIsNone(browser._action_target())
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("titles"))
        self.assertTrue(browser.archived.isChecked())
        self.assertEqual(browser.threads.count(), 0)
        self.backend.thread_action.assert_not_called()

    def test_combined_search_failure_keeps_previous_page_and_retries_the_same_cursors(self):
        browser = self.combined_search_browser()
        self.finish_page(browser, [{"id": "a", "text": "original"}], "active-2")
        self.finish_page(browser, [], "archived-2")
        browser.thread_pages.older.click()
        self.finish_page(browser, [{"id": "b", "text": "partial"}])
        self.pending[-1].set_exception(ValueError("private failure"))
        browser.poll_result()
        self.assertIn("original", browser.threads.currentItem().text())
        self.assertFalse(browser.thread_pages.newer.isEnabled())
        browser.thread_pages.older.click()
        self.backend.inspect.assert_called_with("fake", "search_threads", search="milestone", cursor="active-2")
        self.finish_page(browser, [])
        self.backend.inspect.assert_called_with(
            "fake", "search_archived_threads", search="milestone", cursor="archived-2",
        )
        browser.reject()
        self.assertTrue(self.pending[-1].cancelled())
        self.assertIsNone(browser._combined_page)

    def test_combined_search_rejects_partial_and_conflicting_pages(self):
        browser = self.combined_search_browser()
        active = [{"id": "a", "text": "private match"}]
        self.finish_page(browser, active, "next")
        self.pending[-1].set_exception(ValueError("private failure"))
        browser.poll_result()
        self.assertIn("Could not check", browser.status.text())
        self.assertNotIn("private", browser.status.text())
        self.assertEqual(browser.threads.count(), 0)
        self.assertFalse(browser.thread_pages.older.isEnabled())
        browser.search_button.click()
        self.finish_page(browser, active)
        self.finish_page(browser, active)
        self.assertEqual(browser.threads.count(), 0)
        self.assertIn("changed", browser.status.text())
        self.assertFalse(browser.local_button.isEnabled())

    def test_message_mode_is_explicit_and_previews_matches_or_full_thread(self):
        before = self.backend.snapshot()
        browser = self.message_search_browser()
        browser.search_button.click()
        self.assertIn("Enter text", browser.status.text())
        self.assertEqual(len(self.pending), 1)
        browser.query.setText("release note")
        QTest.keyClick(browser.query, Qt.Key.Key_Return)
        self.backend.inspect.assert_called_with("fake", "search_threads", search="release note")
        self.finish_page(browser, [{
            "id": "t1", "text": "Title\n2026-01-01T12:00:00Z\n<b>Excerpt</b>\n" + "more " * 75,
        }])
        self.assertIn("<b>Excerpt</b>", browser.threads.currentItem().text())
        self.assertTrue(browser.threads.currentItem().text().endswith("…"))
        self.assertIn("<b>Excerpt</b>\nmore", browser.threads.currentItem().text())
        self.assertTrue(browser.thread_pages.isHidden())
        self.assertEqual(len(self.pending), 2)
        browser.threads.itemActivated.emit(browser.threads.currentItem())
        self.backend.inspect.assert_called_with("fake", "search_messages", thread="t1", search="release note")
        self.finish_page(browser, [{"id": "assistant-2", "text": "<b>Matching excerpt</b>"}])
        self.assertEqual(browser.preview.toPlainText(), "Assistant\n<b>Matching excerpt</b>")
        self.assertIn("matching messages", browser.status.text())
        browser.preview_button.click()
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="t1")
        self.finish_page(browser, [{"id": "user-1", "text": "Full original message"}])
        self.assertEqual(browser.preview.toPlainText(), "You\nFull original message")
        self.assertTrue(browser.message_pages.isHidden())
        self.assertEqual(self.backend.snapshot()["conversations"], before["conversations"])
        self.assertFalse(self.backend.calls)

    def test_message_mode_paginates_empty_thread_and_match_pages(self):
        browser = self.message_search_browser(paged=True)
        browser.query.setText("release")
        browser.archived.click()
        self.backend.inspect.assert_called_with("fake", "search_archived_threads", search="release")
        self.finish_page(browser, [], "threads-second")
        self.assertIn("Try Older threads", browser.status.text())
        self.assertTrue(browser.thread_pages.older.isEnabled())
        browser.thread_pages.older.click()
        self.backend.inspect.assert_called_with(
            "fake", "search_archived_threads", search="release", cursor="threads-second",
        )
        self.finish_page(browser, [{"id": "t1", "text": "Archived match"}])
        browser.match_button.click()
        self.backend.inspect.assert_called_with("fake", "search_messages", thread="t1", search="release")
        self.finish_page(browser, [], "matches-second")
        self.assertIn("Try Earlier messages", browser.status.text())
        self.assertTrue(browser.message_pages.older.isEnabled())
        browser.message_pages.older.click()
        self.backend.inspect.assert_called_with(
            "fake", "search_messages", thread="t1", search="release", cursor="matches-second",
        )
        self.pending[-1].set_exception(ValueError("private provider diagnostics"))
        browser.poll_result()
        self.assertNotIn("private provider diagnostics", browser.status.text())
        self.assertTrue(browser.message_pages.older.isEnabled())
        browser.message_pages.older.click()
        self.finish_page(browser, [{"id": "user-1", "text": "Earlier match"}])
        self.assertEqual(browser.preview.toPlainText(), "You\nEarlier match")
        self.assertEqual(browser.message_pages.label.text(), "Page 2")
        browser.message_pages.newer.click()
        self.backend.inspect.assert_called_with("fake", "search_messages", thread="t1", search="release")

    def test_final_empty_message_thread_page_is_not_reported_as_empty_workspace(self):
        browser = self.message_search_browser(paged=True)
        browser.query.setText("release")
        browser.search_button.click()
        self.finish_page(browser, [{"id": "t1", "text": "Page one result"}], "threads-final")
        browser.thread_pages.older.click()
        self.finish_page(browser, [])
        self.assertEqual(browser.status.text(), "No matching provider threads on this page.")
        self.assertTrue(browser.thread_pages.newer.isEnabled())

    def test_changing_mode_invalidates_late_results_and_capability_removal_closes_lookup(self):
        browser = self.message_search_browser()
        browser.query.setText("release")
        browser.search_button.click()
        stale = self.pending[-1]
        stale.set_running_or_notify_cancel()
        browser.search_mode.setCurrentIndex(0)
        self.assertFalse(browser.match_button.isVisible())
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="release")
        stale.set_result([{"id": "old", "text": "Stale"}])
        browser.poll_result()
        self.assertEqual(browser.threads.count(), 0)

        self.provider["capabilities"].remove("thread_search")
        self.chat.refresh()
        self.assertTrue(self.pending[-1].cancelled())
        self.assertIsNone(self.chat._catalog)
        self.chat.catalog_actions["threads"].trigger()
        self.assertEqual(self.chat._catalog.search_mode.findData("messages"), -1)
        self.assertEqual(self.chat._catalog.search_mode.findData("all_messages"), -1)
        self.assertGreaterEqual(self.chat._catalog.search_mode.findData("all_titles"), 0)

    def test_archived_only_message_search_uses_archived_scope(self):
        self.provider["inspect"] = ["archived_threads", "thread_messages"]
        self.provider["capabilities"].append("thread_search")
        self.chat.refresh()
        self.chat.catalog_actions["threads"].trigger()
        browser = self.chat._catalog
        self.assertTrue(browser.archived.isHidden())
        self.assertEqual(browser.search_mode.findData("all_messages"), -1)
        self.assertEqual(browser.search_mode.findData("all_titles"), -1)
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("messages"))
        browser.query.setText("release")
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "search_archived_threads", search="release")

    def action_browser(self, *, paged=False, archive_descendants=True):
        self.provider["capabilities"].append("thread_actions")
        if archive_descendants:
            self.provider["capabilities"].append("archive_descendants")
        if paged:
            self.provider["capabilities"].append("thread_pages")
        self.backend.thread_action = Mock(side_effect=lambda *args, **kwargs: Future())
        self.chat.refresh()
        return self.open_browser()

    def test_link_labels_keep_the_original_metadata_and_refresh_on_selection(self):
        chat = LocalThreadLink(self.chat_id, True)
        worker = LocalThreadLink(self.chat_id, False, "worker-run")
        self.backend.local_thread_links = Mock(return_value={"t1": chat, "t2": worker})
        self.backend.local_thread_link = Mock(return_value=chat)
        browser = self.action_browser()
        self.load_titles(browser)
        self.backend.local_thread_links.assert_called_once_with("fake", ["t1", "t2"])
        self.assertIn("Linked chat · read-only", browser.threads.item(0).text())
        self.assertIn("Worker transcript · writable", browser.threads.item(1).text())
        original = "Same title\n2026-01-01T12:00:00Z"
        self.assertEqual(browser._action_target().expected, original)
        self.backend.local_thread_link.return_value = None
        browser.threads.setCurrentRow(1)
        self.assertEqual(browser.threads.item(1).text(), original)
        self.assertFalse(browser.local_button.isEnabled())
        self.assertEqual(browser._action_target().expected, original)
        self.assertFalse(self.backend.calls)

    def test_page_link_lookup_failure_keeps_previews_and_retries_the_selection(self):
        self.backend.local_thread_links = Mock(side_effect=ValueError("busy"))
        self.backend.local_thread_link = Mock(return_value=LocalThreadLink(self.chat_id, False))
        browser = self.open_browser()
        self.load_titles(browser)
        self.assertEqual(browser.threads.count(), 2)
        self.assertIn("Linked chat · writable", browser.threads.item(0).text())
        self.assertNotIn("Linked chat", browser.threads.item(1).text())
        browser.threads.setCurrentRow(1)
        self.assertIn("Linked chat · writable", browser.threads.item(1).text())
        self.assertTrue(browser.preview_button.isEnabled())
        self.assertFalse(self.backend.calls)

    def test_invalid_timestamps_disable_changes_before_review(self):
        browser = self.action_browser()
        self.pending[-1].set_result([
            {"id": "fraction", "text": "Title\n2026-01-01T12:00:00.000Z"},
            {"id": "offset", "text": "Title\n2026-01-01T12:00:00+00:00"},
            {"id": "date", "text": "Title\n2026-02-30T12:00:00Z"},
        ])
        browser.poll_result()
        self.assertEqual(browser.threads.count(), 3)
        for row in range(3):
            browser.threads.setCurrentRow(row)
            self.assertFalse(browser.rename_button.isEnabled())
            self.assertFalse(browser.archive_button.isEnabled())

    def test_archive_confirms_exact_native_row_and_uses_current_page_cursor(self):
        before = self.backend.snapshot()["conversations"]
        browser = self.action_browser(paged=True)
        browser.query.setText(" release ")
        browser.search_button.click()
        self.finish_page(browser, [{"id": "first", "text": "First title\n2026-01-01T12:00:00Z"}], "second-page")
        browser.thread_pages.older.click()
        selected = "Release title\n2026-01-02T12:00:00Z"
        self.finish_page(browser, [{"id": "native-2", "text": selected}], "third-page")
        self.assertTrue(browser.rename_button.isVisible())
        self.assertEqual(browser.archive_button.text(), "Archive with descendants…")

        with patch("ui_provider_threads.confirm_text", return_value=False) as confirm:
            browser.archive_button.click()
        self.backend.thread_action.assert_not_called()
        self.assertIn("provider’s thread index", confirm.call_args.args[2])
        self.assertIn("Local chats", confirm.call_args.args[2])
        self.assertIn("Other open provider sessions", confirm.call_args.args[2])
        self.assertIn("other workspaces", confirm.call_args.args[2])
        self.assertIn("leave those descendants archived", confirm.call_args.args[2])
        self.assertIn("other workspaces", confirm.call_args.kwargs["opt_in"])
        self.assertIn("Provider · Fake provider", confirm.call_args.args[3])
        self.assertIn("Native thread · native-2", confirm.call_args.args[3])
        self.assertIn("Current title or preview · Release title", confirm.call_args.args[3])
        self.assertIn("Updated at (UTC) · 2026-01-02T12:00:00Z", confirm.call_args.args[3])

        with patch("ui_provider_threads.confirm_text", return_value=True):
            browser.archive_button.click()
        self.backend.thread_action.assert_called_once_with(
            "fake", "archive", "native-2", selected,
            name=None, search="release", cursor="second-page", include_descendants=True,
        )
        self.assertFalse(browser.archive_button.isEnabled())
        self.assertFalse(browser.rename_button.isEnabled())
        self.assertFalse(browser.threads.isEnabled())
        self.assertFalse(browser.thread_pages.isEnabled())
        self.assertIn("continue after this window closes", browser.status.text())
        browser._action_future.set_result(None)
        browser.poll_result()
        self.backend.inspect.assert_called_with("fake", "threads", search="release")
        self.assertEqual(browser.thread_pages.label.text(), "Page 1")
        self.assertEqual(browser.threads.count(), 0)
        self.assertEqual(self.backend.snapshot()["conversations"], before)
        self.assertIn("Eligible descendants may also be archived", browser.status.text())
        self.finish_page(browser, [])
        self.assertIn("Eligible descendants may also be archived", browser.status.text())

    def test_archive_confirmation_requires_separate_checkbox_opt_in(self):
        browser = self.action_browser()
        self.load_titles(browser)
        observed = {}

        def opt_in_then_archive():
            dialog = QApplication.activeModalWidget()
            try:
                checkbox = dialog.findChild(QCheckBox, "reviewOptIn")
                footer = dialog.findChild(QDialogButtonBox)
                archive = next(button for button in footer.buttons() if button.text() == "Archive with descendants")
                cancel = footer.button(QDialogButtonBox.StandardButton.Cancel)
                observed["unchecked"] = not checkbox.isChecked()
                observed["disabled"] = not archive.isEnabled()
                observed["cancel_default"] = cancel.isDefault()
                archive.click()
                observed["undispatched"] = not self.backend.thread_action.called
                checkbox.click()
                observed["enabled"] = archive.isEnabled()
                archive.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, opt_in_then_archive)
        browser.archive_button.click()
        self.assertEqual(observed, {
            "unchecked": True, "disabled": True, "cancel_default": True, "undispatched": True, "enabled": True,
        })
        self.assertTrue(self.backend.thread_action.call_args.kwargs["include_descendants"])

    def test_archive_cascade_capability_is_required_only_for_archive(self):
        browser = self.action_browser(archive_descendants=False)
        self.load_titles(browser)
        self.assertTrue(browser.archive_button.isHidden())
        self.assertTrue(browser.rename_button.isEnabled())
        browser._archive_or_restore()
        self.backend.thread_action.assert_not_called()
        browser.archived.click()
        self.load_titles(browser)
        self.assertTrue(browser.archive_button.isEnabled())
        self.assertEqual(browser.archive_button.text(), "Restore…")

    def test_confirmed_restore_with_uncertain_shutdown_does_not_retry(self):
        from backend import ConfirmedThreadActionShutdownError

        browser = self.action_browser()
        browser.archived.click()
        self.load_titles(browser)
        before = self.backend.inspect.call_count
        with patch("ui_provider_threads.confirm_text", return_value=True):
            browser.archive_button.click()
        browser._action_future.set_exception(ConfirmedThreadActionShutdownError("private provider details"))
        browser.poll_result()
        self.assertIn("Restore confirmed", browser.status.text())
        self.assertIn("shutdown is unconfirmed", browser.status.text())
        self.assertNotIn("private provider details", browser.status.text())
        self.assertEqual(browser.threads.count(), 0)
        self.assertEqual(self.backend.inspect.call_count, before)
        self.backend.thread_action.assert_called_once()

    def test_restore_failure_clears_stale_rows_and_requires_explicit_search(self):
        browser = self.action_browser()
        browser.archived.click()
        self.load_titles(browser)
        self.assertEqual(browser.archive_button.text(), "Restore…")
        self.assertTrue(browser.rename_button.isHidden())
        before = self.backend.inspect.call_count
        with patch("ui_provider_threads.confirm_text", return_value=True) as confirm:
            browser.archive_button.click()
        self.backend.thread_action.assert_called_once_with(
            "fake", "restore", "t1", "Same title\n2026-01-01T12:00:00Z", name=None, search="", cursor=None,
        )
        self.assertNotIn("opt_in", confirm.call_args.kwargs)
        self.assertIn("descendants archived", confirm.call_args.args[2])
        browser._action_future.set_exception(ValueError("private provider details"))
        browser.poll_result()
        self.assertEqual(browser.threads.count(), 0)
        self.assertFalse(browser.archive_button.isEnabled())
        self.assertEqual(self.backend.inspect.call_count, before)
        self.assertIn("Search again to verify", browser.status.text())
        self.assertNotIn("private provider details", browser.status.text())
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "archived_threads", search="")

    def test_rename_requires_a_valid_title_and_same_selection_after_review(self):
        browser = self.action_browser()
        self.load_titles(browser)

        with (
            patch("ui_provider_threads.QInputDialog.getText", return_value=(" invalid ", True)),
            patch("ui_provider_threads.confirm_text") as confirm,
        ):
            browser.rename_button.click()
        confirm.assert_not_called()
        self.backend.thread_action.assert_not_called()

        def change_selected_thread(*_):
            browser.threads.setCurrentRow(1)
            return True

        with (
            patch("ui_provider_threads.QInputDialog.getText", return_value=("Renamed thread", True)),
            patch("ui_provider_threads.confirm_text", side_effect=change_selected_thread) as confirm,
        ):
            browser.rename_button.click()
        self.assertIn("New title · Renamed thread", confirm.call_args.args[3])
        self.backend.thread_action.assert_not_called()
        self.assertIn("selected thread or page changed", browser.status.text())

        with (
            patch("ui_provider_threads.QInputDialog.getText", return_value=("Renamed thread", True)),
            patch("ui_provider_threads.confirm_text", return_value=True),
        ):
            browser.rename_button.click()
        self.backend.thread_action.assert_called_once_with(
            "fake", "rename", "t2", "Same title\n2026-01-01T12:00:00Z",
            name="Renamed thread", search="", cursor=None,
        )

    def test_message_mode_and_missing_scope_hide_thread_actions(self):
        self.provider["capabilities"].append("thread_search")
        browser = self.action_browser()
        self.load_titles(browser)
        self.assertTrue(browser.archive_button.isEnabled())
        browser.search_mode.setCurrentIndex(browser.search_mode.findData("messages"))
        self.assertTrue(browser.archive_button.isHidden())
        self.assertTrue(browser.rename_button.isHidden())
        browser.reject()

        self.provider["inspect"].remove("archived_threads")
        self.chat.refresh()
        self.chat.catalog_actions["threads"].trigger()
        limited = self.chat._catalog
        self.load_titles(limited)
        self.assertTrue(limited.archive_button.isHidden())
        self.assertTrue(limited.rename_button.isHidden())

    def test_closing_browser_does_not_cancel_inflight_provider_action(self):
        browser = self.action_browser()
        self.load_titles(browser)
        with patch("ui_provider_threads.confirm_text", return_value=True):
            browser.archive_button.click()
        pending = browser._action_future
        browser.reject()
        self.assertFalse(pending.cancelled())
        self.assertIsNone(self.chat._catalog)
        pending.set_result(None)
        browser.poll_result()
        self.backend.inspect.assert_called_once()

    def test_capability_loss_during_review_prevents_dispatch(self):
        browser = self.action_browser()
        self.load_titles(browser)

        def lose_ability(*_args, **_options):
            self.provider["capabilities"].remove("archive_descendants")
            return True

        with patch("ui_provider_threads.confirm_text", side_effect=lose_ability):
            browser.archive_button.click()
        self.backend.thread_action.assert_not_called()
        self.assertIsNone(self.chat._catalog)

    def test_synchronous_guard_explains_why_no_provider_action_started(self):
        browser = self.action_browser()
        self.load_titles(browser)
        self.backend.thread_action.side_effect = ValueError("This thread is linked to a local chat.")
        with patch("ui_provider_threads.confirm_text", return_value=True):
            browser.archive_button.click()
        self.assertEqual(browser.status.text(), "This thread is linked to a local chat.")
        self.assertIsNone(browser._pending_action)
        self.assertIsNone(browser._action_future)
        self.backend.inspect.assert_called_once()

    def test_message_hits_highlight_only_the_body_and_clear_when_switching_preview(self):
        browser = self.message_search_browser()
        browser.query.setText("assistant")
        browser.search_button.click()
        self.finish_page(browser, [{"id": "t1", "text": "Title"}])
        browser.match_button.click()
        body = "🚲 " * 500 + "ASSISTANT"
        self.finish_page(browser, [
            {"id": "assistant-1", "text": body},
            {"id": "user-2", "text": "assistant on call"},
        ])
        highlights = browser.preview.extraSelections()
        self.assertEqual([item.cursor.selectedText() for item in highlights], ["ASSISTANT", "assistant"])
        self.assertFalse(browser.preview.textCursor().hasSelection())
        self.assertEqual(browser.preview.textCursor().position(), highlights[0].cursor.selectionStart())
        browser.preview_button.click()
        self.assertFalse(browser.preview.extraSelections())
        self.finish_page(browser, [{"id": "assistant-1", "text": body}])
        self.assertFalse(browser.preview.extraSelections())

    def test_narrow_thread_browser_preserves_paging_and_the_current_match(self):
        self.chat.resize(390, 690)
        self.app.processEvents()
        browser = self.message_search_browser(paged=True)
        browser.query.setText("release")
        browser.search_button.click()
        self.finish_page(browser, [{"id": "t1", "text": "First page"}], "older")
        browser.thread_pages.older.click()
        self.finish_page(browser, [{"id": "t2", "text": "Second page"}])
        browser.match_button.click()
        self.finish_page(browser, [{"id": "user-1", "text": "release and RELEASE"}], "earlier")
        self.app.processEvents()
        browser.preview.setFocus()
        QTest.keyClick(browser.preview, Qt.Key.Key_F3)
        lookups = self.backend.inspect.call_count
        self.assertEqual(browser.width(), 390)

        for width in (850, 390):
            browser.resize(width, 690)
            self.app.processEvents()
            self.assertEqual(browser.width(), width)
            threads = browser.threads.mapTo(browser, browser.threads.rect().bottomRight())
            preview = browser.preview.mapTo(browser, browser.preview.rect().topLeft())
            if width == 390:
                self.assertLess(threads.y(), preview.y())
                self.assertGreater(browser.query.width(), 180)
            else:
                self.assertLess(threads.x(), preview.x())
            self.assertTrue(browser.preview.hasFocus())
            self.assertEqual(browser.match_position.text(), "Match 2 of 2")
            self.assertTrue(browser.thread_pages.newer.isEnabled())
            self.assertTrue(browser.message_pages.older.isEnabled())
            self.assertEqual(self.backend.inspect.call_count, lookups)

        browser.message_pages.older.click()
        self.backend.inspect.assert_called_with(
            "fake", "search_messages", thread="t2", search="release", cursor="earlier",
        )

    def test_step_through_repeated_provider_matches_without_fetching_or_selecting_text(self):
        browser = self.message_search_browser(paged=True)
        browser.query.setText("assistant")
        browser.search_button.click()
        self.finish_page(browser, [{"id": "t1", "text": "Title"}])
        browser.match_button.click()
        self.finish_page(browser, [
            {"id": "assistant-1", "text": "🚲 ASSISTANT\r\n🚲 Assistant"},
            {"id": "user-2", "text": "assistant"},
        ], "earlier")
        self.app.processEvents()
        previous_calls = self.backend.inspect.call_count
        self.assertTrue(browser.match_controls.isVisible())

        def check_hit(number, expected):
            self.assertEqual(browser.match_position.text(), f"Match {number} of 3")
            highlights = browser.preview.extraSelections()
            active, = [item.cursor for item in highlights if item.format.fontUnderline()]
            self.assertEqual(active.selectedText(), expected)
            self.assertFalse(browser.preview.textCursor().hasSelection())
            self.assertEqual(browser.preview.textCursor().position(), active.selectionStart())

        check_hit(1, "ASSISTANT")
        browser.preview.setFocus()
        QTest.keyClick(browser.preview, Qt.Key.Key_F3)
        check_hit(2, "Assistant")
        browser.next_match.click()
        check_hit(3, "assistant")
        browser.next_match.click()
        check_hit(1, "ASSISTANT")
        QTest.keyClick(browser.preview, Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
        check_hit(3, "assistant")
        browser.previous_match.click()
        check_hit(2, "Assistant")
        self.assertEqual(self.backend.inspect.call_count, previous_calls)
        browser.message_pages.older.click()
        self.finish_page(browser, [{"id": "user-3", "text": "Assistant"}])
        self.assertTrue(browser.match_controls.isHidden())
        self.assertEqual(browser.match_position.text(), "Match 1 of 1")
        browser.query.clear()
        self.assertFalse(browser.preview.extraSelections())
        self.assertEqual(browser.match_position.text(), "")

    def test_frequent_provider_matches_keep_page_highlights_bounded(self):
        browser = self.message_search_browser()
        browser.query.setText("x")
        browser.search_button.click()
        self.finish_page(browser, [{"id": "t1", "text": "Title"}])
        browser.match_button.click()
        rows = [{"id": f"user-{index}", "text": "x" * 4096} for index in range(1, 65)]
        self.finish_page(browser, rows)
        browser.previous_match.click()
        self.assertEqual(browser.match_position.text(), "Match 262144 of 262144")
        self.assertLessEqual(len(browser.preview.extraSelections()), 65)
        self.assertEqual(browser.preview.textCursor().position(), browser.preview.document().characterCount() - 2)

    def test_excerpt_keeps_a_complete_match_at_the_display_boundary(self):
        browser = self.message_search_browser()
        query = "x" * 256
        browser.query.setText(query)
        browser.search_button.click()
        excerpt = "p" * 104 + query + "z"
        self.finish_page(browser, [{"id": "t1", "text": "Title\nTimestamp\n" + excerpt}])
        self.assertTrue(browser.threads.currentItem().text().endswith(query + "…"))

    def test_message_hit_highlights_raw_nonbreaking_space_after_unicode_prefix(self):
        browser = self.message_search_browser()
        query = "release\u00a0notes"
        browser.query.setText(query)
        browser.search_button.click()
        self.finish_page(browser, [{"id": "t1", "text": "Title"}])
        browser.match_button.click()
        match = "RELEASE\u00a0notes"
        self.finish_page(browser, [{"id": "user-1", "text": f"Before\r\n🚲 {match} after"}])
        highlights = browser.preview.extraSelections()
        self.assertEqual(len(highlights), 1)
        self.assertEqual(highlights[0].cursor.selection().toRawText(), match)
        self.assertEqual(browser.preview.textCursor().position(), highlights[0].cursor.selectionStart())

    def test_message_excerpt_preserves_repeated_spaces(self):
        browser = self.message_search_browser()
        browser.query.setText("release  notes")
        browser.search_button.click()
        row = "Title\nTimestamp\nSee release  notes for details."
        self.finish_page(browser, [{"id": "t1", "text": row}])
        self.assertEqual(browser.threads.currentItem().text(), row)
