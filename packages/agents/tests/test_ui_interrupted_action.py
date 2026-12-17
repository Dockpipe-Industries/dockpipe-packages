"""Exercise the interrupted provider action gate through the Qt surfaces."""

from concurrent.futures import Future
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, create_window


class InterruptedActionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        provider = self.backend.state["providers"][0]
        provider["capabilities"].extend(("review", "read_only", "image", "thread_actions", "archive_descendants"))
        provider["inspect"] = ["threads", "archived_threads", "thread_messages"]
        self.cid = self.backend.create()
        self.backend.edit(self.cid, both=True, draft="Keep this draft")
        parent = self.backend.add_run(self.cid, status="success")
        self.backend.add_run(self.cid, status="success", parent=parent["id"])
        self.backend.review = Mock()
        self.backend.review_history = Mock()
        self.backend.thread_action = Mock(side_effect=lambda *args, **kwargs: Future())
        self.backend.confirm_action_stopped = Mock(side_effect=self.release)
        self.lookups = []

        def inspect(*_args, **_kwargs):
            future = Future()
            self.lookups.append(future)
            return future

        self.backend.inspect = Mock(side_effect=inspect)
        self.chat = create_window(self.backend, "chat", self.cid)
        self.chat.show()
        self.addCleanup(self.chat.close)

    def interrupt(self, action_id="action-12"):
        self.backend.state["uncertain_action"] = {
            "id": action_id,
            "provider": "fake",
            "action": "archive",
            "thread": "native-thread",
            "started": "2026-12-12 06:01:02 UTC",
            "include_descendants": True,
        }

    def release(self, action_id):
        self.assertEqual(action_id, self.backend.state["uncertain_action"]["id"])
        self.backend.state["uncertain_action"] = {}

    def open_thread_browser(self):
        self.chat.catalog_actions["threads"].trigger()
        browser = self.chat._catalog
        self.lookups[-1].set_result([{"id": "native-thread", "text": "Provider title\n2026-12-12T06:00:00Z"}])
        browser.poll_result()
        return browser

    def test_skill_recovery_allows_refresh_but_blocks_review_in_open_and_new_dialogs(self):
        provider = self.backend.state["providers"][0]
        provider["capabilities"].append("skill_settings")
        self.backend.skill_settings_target = Mock(return_value=Mock())
        self.backend.skill_settings_target.return_value.name = "Fake"
        self.backend.change_skill_setting = Mock()
        self.chat.refresh()
        row = {"id": "setting-" + "c" * 64, "text": "Sample · user · Enabled"}

        def load():
            self.chat.catalog_actions["skill_settings"].trigger()
            dialog = self.chat._catalog
            self.lookups[-1].set_result([row])
            dialog._finish_request()
            dialog.skills.setCurrentRow(0)
            return dialog

        dialog = load()
        self.assertTrue(dialog.review_button.isEnabled())
        self.backend.state["provider_change_active"] = True
        self.chat.refresh()
        self.assertFalse(dialog.review_button.isEnabled())
        self.assertIn("cleanup", dialog.blocked_notice.text())
        self.backend.state["provider_change_active"] = False
        self.interrupt()
        self.backend.state["uncertain_action"].update(action="skill_setting", include_descendants=False)
        self.chat.refresh()
        self.assertIn("Skill settings", self.chat.setup.text())
        self.assertFalse(dialog.review_button.isEnabled())
        dialog.close()
        dialog = load()
        self.assertFalse(dialog.review_button.isEnabled())
        self.assertTrue(dialog.refresh_button.isEnabled())
        dialog.refresh_button.click()
        self.lookups[-1].set_result([row])
        dialog._finish_request()
        dialog.skills.setCurrentRow(0)
        self.assertFalse(dialog.review_button.isEnabled())
        self.assertTrue(dialog.blocked_notice.isVisible())
        with patch.object(self.chat, "_confirm", return_value=True) as confirm:
            self.chat.confirm_action.trigger()
            self.assertIn("Skill settings", confirm.call_args.args[1])
        self.assertTrue(dialog.review_button.isEnabled())
        self.assertFalse(dialog.blocked_notice.isVisible())
        self.backend.change_skill_setting.assert_not_called()

    def test_interrupted_action_pauses_new_turns_but_keeps_inspection_available(self):
        self.assertTrue(self.chat.send.isEnabled())
        self.assertTrue(self.chat.broadcast.isEnabled())
        self.assertTrue(self.chat.start_review.isEnabled())
        self.assertTrue(self.chat.summarize.isEnabled())
        self.assertTrue(self.chat.run_panel.delegate_button.isEnabled())
        self.interrupt()
        self.chat.refresh()
        self.assertTrue(self.chat.confirm_action.isEnabled())
        self.assertIn("New turns and provider thread changes are paused", self.chat.setup.text())
        self.assertFalse(self.chat.send.isEnabled())
        self.assertFalse(self.chat.broadcast.isEnabled())
        self.assertFalse(self.chat.send_image.isEnabled())
        self.assertFalse(self.chat.start_review.isEnabled())
        self.assertFalse(self.chat.summarize.isEnabled())
        self.assertFalse(self.chat.run_panel.delegate_button.isEnabled())
        self.assertTrue(self.chat.composer.isEnabled())
        self.backend.state["active_writer"] = "another-turn"
        self.chat.refresh()
        self.assertFalse(self.chat.send_read_only.isEnabled())

        browser = self.open_thread_browser()
        self.assertFalse(browser.archive_button.isEnabled())
        self.assertFalse(browser.rename_button.isEnabled())
        self.assertTrue(browser.preview_button.isEnabled())
        self.assertTrue(browser.search_button.isEnabled())
        self.assertTrue(browser.action_blocked_notice.isVisible())
        browser.preview_button.click()
        self.backend.inspect.assert_called_with("fake", "thread_messages", thread="native-thread")
        self.backend.thread_action.assert_not_called()

    def test_confirmation_cites_action_and_requires_explicit_release_no_replay(self):
        self.interrupt()
        self.chat.refresh()
        with patch.object(self.chat, "_confirm", return_value=False) as confirm:
            self.chat.confirm_action.trigger()
        self.backend.confirm_action_stopped.assert_not_called()
        description = confirm.call_args.args[1]
        for fragment in ("have stopped", "Refresh the provider thread list", "action-12", "fake", "archive",
                         "native-thread", "2026-12-12 06:01:02 UTC", "other workspaces"):
            self.assertIn(fragment, description)
        self.assertEqual(confirm.call_args.args[2], "Confirm stopped and refreshed")

        with patch.object(self.chat, "_confirm", return_value=True):
            self.chat.confirm_action.trigger()
        self.backend.confirm_action_stopped.assert_called_once_with("action-12")
        self.assertFalse(self.chat.confirm_action.isEnabled())
        self.assertTrue(self.chat.send.isEnabled())
        self.assertTrue(self.chat.start_review.isEnabled())
        self.assertEqual(self.chat.composer.draft_text(), "Keep this draft")
        self.assertFalse(self.backend.calls)
        self.backend.review.assert_not_called()
        self.backend.thread_action.assert_not_called()

    def test_changed_action_during_confirmation_remains_blocking(self):
        self.interrupt()
        self.chat.refresh()

        def replace(*_args):
            self.interrupt("action-13")
            return True

        with patch.object(self.chat, "_confirm", side_effect=replace):
            self.chat.confirm_action.trigger()
        self.backend.confirm_action_stopped.assert_not_called()
        self.assertTrue(self.chat.confirm_action.isEnabled())
        self.assertFalse(self.chat.send.isEnabled())
        self.assertIn("action changed", self.chat.flash.text())

    def test_barrier_arriving_during_thread_review_preserves_browser_but_blocks_dispatch(self):
        browser = self.open_thread_browser()
        self.assertTrue(browser.archive_button.isEnabled())

        def interrupt_before_dispatch(*_args, **_options):
            self.interrupt()
            return True

        with patch("ui_provider_threads.confirm_text", side_effect=interrupt_before_dispatch):
            browser.archive_button.click()
        self.backend.thread_action.assert_not_called()
        self.assertIs(self.chat._catalog, browser)
        self.assertFalse(browser.archive_button.isEnabled())
        self.assertTrue(browser.search_button.isEnabled())
        self.assertTrue(browser.action_blocked_notice.isVisible())
        browser.search_button.click()
        self.backend.inspect.assert_called_with("fake", "threads", search="")

    def test_barrier_arriving_during_read_only_send_review_preserves_draft(self):
        self.backend.state["active_writer"] = "another-turn"
        self.chat.refresh()
        self.assertTrue(self.chat.send_read_only.isEnabled())

        def interrupt_before_dispatch(*_args):
            self.interrupt()
            return True

        with patch("ui_main.confirm_text", side_effect=interrupt_before_dispatch):
            self.chat.send_read_only.click()
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.chat.send_read_only.isEnabled())
        self.assertEqual(self.chat.composer.draft_text(), "Keep this draft")
