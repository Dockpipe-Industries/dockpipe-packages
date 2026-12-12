"""The provider browser must stay isolated from local conversation state."""

from concurrent.futures import Future
import unittest
from unittest.mock import Mock

from test_ui_surfaces import QApplication, FakeBackend, QTest, Qt, create_window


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
