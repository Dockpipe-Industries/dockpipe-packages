"""Exercise transient skill selection, one-message review, and exact dispatch."""

from concurrent.futures import Future
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, create_window
from backend import ReviewHistory, SkillReview
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest


SKILL_ID = "skill-" + "a" * 64
SKILL = {"id": SKILL_ID, "text": "Review checklist", "efforts": []}


class SkillInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.provider = self.backend.state["providers"][0]
        self.provider["capabilities"].extend(("skill_input", "read_only", "reasoning", "terminal_output"))
        self.cid = self.backend.create()
        self.history = ReviewHistory(self.cid, "fake", "skill-thread", "previous-run")
        self.backend.review_history = Mock(return_value=self.history)
        self.backend.edit(self.cid, models={"fake": "review-model"}, reasoning={"fake": "medium"})
        self.lookups = []

        def inspect(*_args, **_options):
            future = Future()
            self.lookups.append(future)
            return future

        self.backend.inspect = Mock(side_effect=inspect)
        self.chat = create_window(self.backend, "chat", self.cid)
        self.chat.show()
        self.addCleanup(self.chat.close)

    def open_picker(self):
        self.chat.send_skill.trigger()
        picker = self.chat._skill_picker
        self.assertIsNotNone(picker)
        self.assertTrue(picker.isVisible())
        return picker

    def test_single_filter_clears_hidden_choice_without_sending_or_reloading(self):
        self.chat.composer.setPlainText("Review")
        picker = self.open_picker()
        picker.search.setText("63")
        options = [
            {"id": f"skill-{index:064x}", "text": f"Build checklist {index:02}", "efforts": []}
            for index in range(64)
        ]
        self.lookups[-1].set_result(options)
        picker.poll_result()
        self.app.processEvents()
        QTest.keyClick(picker.search, Qt.Key.Key_Tab)
        QTest.keyClick(picker.skills, Qt.Key.Key_Home)
        QTest.keyClick(picker.skills, Qt.Key.Key_Space)
        self.app.processEvents()
        self.assertTrue(picker.review_button.isEnabled())
        picker.search.setFocus()
        picker.search.selectAll()
        QTest.keyClicks(picker.search, "03")
        self.app.processEvents()
        self.assertEqual(picker.skills.count(), 1)
        self.assertEqual(picker.skills.item(0).text(), "Build checklist 03")
        self.assertFalse(picker.review_button.isEnabled())
        self.assertEqual(picker.skills.selectedItems(), [])
        picker.search.setText("missing")
        self.assertIn("No matches", picker.status.text())
        self.assertFalse(picker.review_button.isEnabled())
        picker._choose()
        self.assertIsNone(picker.selected)
        picker.search.clear()
        self.assertEqual(picker.skills.count(), 64)
        self.assertFalse(picker.review_button.isEnabled())
        self.backend.inspect.assert_called_once()
        picker.reject()
        self.assertEqual(self.chat.composer.draft_text(), "Review")

    def test_multi_filter_keeps_picks_visible_and_reviews_in_catalog_order(self):
        self.provider["capabilities"].append("multi_skill_input")
        self.chat.composer.setPlainText("Review")
        picker = self.open_picker()
        picker.search.setText("  FORMAT ")
        QTest.keyClick(picker.search, Qt.Key.Key_Return)
        self.assertTrue(picker.isVisible())
        formatter = {"id": "skill-" + "b" * 64, "text": "Format", "efforts": []}
        self.lookups[-1].set_result([SKILL, formatter])
        picker.poll_result()
        self.assertEqual(picker.skills.count(), 1)
        second = picker.skills.item(0)
        self.assertEqual(second.text(), "Format")
        picker.skills.setFocus()
        QTest.keyClick(picker.skills, Qt.Key.Key_Home)
        QTest.keyClick(picker.skills, Qt.Key.Key_Space)
        self.assertTrue(second.isSelected())
        picker.search.setText("check")
        first = picker.skills.item(0)
        self.assertEqual(first.text(), "Review checklist")
        self.assertIs(picker.skills.item(1), second)
        second.setSelected(False)
        self.assertEqual(picker.skills.count(), 1)
        self.assertFalse(picker.review_button.isEnabled())
        picker.search.clear()
        second.setSelected(True)
        first.setSelected(True)
        picker.search.setText("missing")
        self.assertIn("No matches. 2 selected", picker.status.text())
        self.assertEqual(picker.skills.count(), 2)
        with patch("ui_main.confirm_text", return_value=False) as confirm, patch.object(self.backend, "send") as send:
            picker.review_button.click()
        self.assertIn("Skill · Review checklist\nSkill · Format", confirm.call_args.args[3])
        send.assert_not_called()
        self.backend.inspect.assert_called_once()

    def test_multi_selection_reviews_every_name_in_catalog_order_and_limits_count(self):
        self.provider["capabilities"].append("multi_skill_input")
        self.chat.composer.setPlainText("Review")
        picker = self.open_picker()
        options = [
            {"id": "skill-" + letter * 64, "text": f"Skill {letter}", "efforts": []}
            for letter in "abcde"
        ]
        self.lookups[-1].set_result(options)
        picker.poll_result()
        for index in reversed(range(5)):
            picker.skills.item(index).setSelected(True)
        self.assertFalse(picker.review_button.isEnabled())
        picker.skills.item(4).setSelected(False)
        self.assertTrue(picker.review_button.isEnabled())
        with patch("ui_main.confirm_text", return_value=True) as confirm, patch.object(self.backend, "send") as send:
            picker.review_button.click()
        details = confirm.call_args.args[3]
        self.assertIn("Skill · Skill a\nSkill · Skill b\nSkill · Skill c\nSkill · Skill d", details)
        self.assertNotIn("Skill e", details)
        self.assertNotIn("skill-", details.split("Workspace")[0])
        review = send.call_args.kwargs["expected_skill_route"]
        self.assertEqual(review.skill_id, options[0]["id"])
        self.assertEqual(review.additional, tuple((row["id"], row["text"]) for row in options[1:4]))

    def select_skill(self):
        picker = self.open_picker()
        self.lookups[-1].set_result([SKILL])
        picker.poll_result()
        self.assertFalse(picker.review_button.isEnabled())
        picker.skills.setCurrentRow(0)
        self.assertTrue(picker.review_button.isEnabled())
        return picker

    def test_skill_capability_and_nonblank_message_gate_the_lookup(self):
        self.assertFalse(self.chat.send_skill.isEnabled())
        self.assertFalse(self.chat.send_read_only_skill.isEnabled())
        self.backend.inspect.assert_not_called()
        self.chat.composer.setPlainText("Ordinary lead message")
        self.assertTrue(self.chat.send.isEnabled())
        self.assertTrue(self.chat.send_skill.isEnabled())
        self.backend.inspect.assert_not_called()
        self.provider["capabilities"].remove("skill_input")
        self.chat.refresh()
        self.assertFalse(self.chat.send_skill.isVisible())
        self.assertFalse(self.chat.send_read_only_skill.isVisible())
        self.assertTrue(self.chat.send.isEnabled())
        self.backend.inspect.assert_not_called()

    def test_read_only_skill_in_writable_chat_replaces_the_open_writable_picker(self):
        self.chat.composer.setPlainText("Review notes")
        writable = self.open_picker()
        self.backend.review_history.assert_called_with(self.cid, "fake", read_only=False)
        history = ReviewHistory(self.cid, "fake", "read-thread", "read-run")
        self.backend.review_history.return_value = history
        self.assertTrue(self.chat.send_read_only_skill.isEnabled())
        self.chat.send_read_only_skill.trigger()
        picker = self.chat._skill_picker
        self.assertIsNot(picker, writable)
        self.assertTrue(self.lookups[0].cancelled())
        self.assertIn("Read-only", picker.windowTitle())
        self.lookups[-1].set_result([SKILL])
        picker.poll_result()
        picker.skills.setCurrentRow(0)
        with patch("ui_main.confirm_text", return_value=True) as confirm, patch.object(self.backend, "send") as send:
            picker.review_button.click()
        self.assertIn("in read-only mode", confirm.call_args.args[2])
        self.assertIn("Resume thread read-thread", confirm.call_args.args[3])
        self.assertTrue(send.call_args.kwargs["read_only"])
        self.assertEqual(send.call_args.kwargs["expected_skill_route"].history, history)
        self.backend.review_history.assert_called_with(self.cid, "fake", read_only=True)

    def test_skill_send_reviews_current_saved_route_and_leaves_capture_for_later(self):
        draft = "Read notes\u00a0file.txt"
        self.chat.composer.setPlainText(draft)
        self.chat.model.setText("updated-model")
        self.chat._mark_model_dirty("updated-model")
        self.chat.capture_output.setChecked(True)
        picker = self.select_skill()
        self.backend.inspect.assert_called_once_with("fake", "skill_choices")

        def send_message(cid, prompt, **_options):
            self.assertEqual(self.backend.state["conversations"][0]["draft"], prompt)
            self.backend.edit(cid, draft="")

        with (
            patch("ui_main.confirm_text", return_value=True) as confirm,
            patch.object(self.backend, "send", side_effect=send_message) as send,
        ):
            picker.review_button.click()
        send.assert_called_once_with(
            self.cid, draft, skill_id=SKILL_ID, skill_name="Review checklist",
            expected_skill_route=SkillReview(
                self.history, False, "updated-model", "medium", draft, SKILL_ID, SKILL["text"],
                workspace=Path("/workspaces/sample"), state_dir=Path("/history/provider-fake"),
            ),
            read_only=False,
        )
        description, scope = confirm.call_args.args[2:4]
        self.assertIn("Fake provider", description)
        self.assertIn("workspace write access", description)
        self.assertIn("billable", description)
        self.assertIn("command-output selection stays ready", description)
        self.assertIn("Skill · Review checklist", scope)
        self.assertIn("History · Resume thread skill-thread", scope)
        self.backend.review_history.assert_called_with(self.cid, "fake", read_only=False)
        self.assertIn("Workspace · /workspaces/sample", scope)
        self.assertIn("Model · updated-model", scope)
        self.assertIn("Reasoning · medium", scope)
        self.assertTrue(scope.endswith(draft))
        self.assertTrue(self.chat.capture_output.isChecked())
        self.assertEqual(self.chat.composer.draft_text(), "")

    def test_reviewed_read_only_skill_stays_read_only_when_writer_finishes(self):
        self.history = ReviewHistory(self.cid, "fake", "", "")
        self.backend.review_history.return_value = self.history
        draft = "Read code with the selected skill"
        self.chat.composer.setPlainText(draft)
        self.backend.state["active_writer"] = "another-writer"
        self.chat.refresh()
        self.assertFalse(self.chat.send.isEnabled())
        self.assertFalse(self.chat.send_read_only_skill.isVisible())
        picker = self.select_skill()

        def writer_finishes(*args):
            self.assertIn("in read-only mode", args[2])
            self.assertIn("History · New thread", args[3])
            self.assertEqual(args[4], "Send read-only with skill")
            self.backend.state["active_writer"] = ""
            return True

        with (
            patch("ui_main.confirm_text", side_effect=writer_finishes),
            patch.object(self.backend, "send") as send,
        ):
            picker.review_button.click()
        send.assert_called_once_with(
            self.cid, draft, skill_id=SKILL_ID, skill_name=SKILL["text"],
            expected_skill_route=SkillReview(
                self.history, True, "review-model", "medium", draft, SKILL_ID, SKILL["text"],
                workspace=Path("/workspaces/sample"), state_dir=Path("/history/provider-fake"),
            ),
            read_only=True,
        )
        self.backend.review_history.assert_called_with(self.cid, "fake", read_only=True)

    def test_lookup_cancels_on_draft_edit_or_dashboard_navigation(self):
        self.chat.composer.setPlainText("First draft")
        self.open_picker()
        initial = self.lookups[-1]
        self.chat.composer.setPlainText("Other draft")
        self.assertTrue(initial.cancelled())
        self.assertIsNone(self.chat._skill_picker)

        picker = self.open_picker()
        pending = self.lookups[-1]
        other = self.backend.create()
        self.backend.focus(other)
        self.chat.refresh()
        self.assertTrue(pending.cancelled())
        self.assertIsNone(self.chat._skill_picker)
        self.assertFalse(picker.isVisible())
        self.assertEqual(self.chat.conversation_id, other)
        self.assertFalse(self.backend.calls)

    def test_review_blocks_stale_draft_or_workspace_action_without_consuming_draft(self):
        self.chat.composer.setPlainText("Reviewed draft")
        picker = self.select_skill()

        def edit_draft(*_args):
            self.chat.composer.setPlainText("Updated draft")
            return True

        with (
            patch("ui_main.confirm_text", side_effect=edit_draft),
            patch.object(self.backend, "send") as send,
        ):
            picker.review_button.click()
        send.assert_not_called()
        self.assertEqual(self.chat.composer.draft_text(), "Updated draft")

        picker = self.select_skill()

        def pause_workspace(*_args):
            self.backend.state["uncertain_action"] = {"id": "paused"}
            return True

        with (
            patch("ui_main.confirm_text", side_effect=pause_workspace),
            patch.object(self.backend, "send") as send,
        ):
            picker.review_button.click()
        send.assert_not_called()
        self.assertEqual(self.chat.composer.draft_text(), "Updated draft")
        self.assertFalse(self.chat.send_skill.isEnabled())

    def test_history_read_failure_keeps_draft_and_skips_lookup(self):
        self.chat.composer.setPlainText("Keep the draft")
        self.backend.review_history.side_effect = ValueError("Cannot verify history")
        self.chat.send_skill.trigger()
        self.backend.inspect.assert_not_called()
        self.assertEqual(self.chat.composer.draft_text(), "Keep the draft")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep the draft")
        self.assertFalse(self.backend.calls)

    def test_changed_thread_while_choosing_skill_requires_new_lookup(self):
        self.chat.composer.setPlainText("Keep the draft")
        picker = self.select_skill()
        self.backend.review_history.return_value = ReviewHistory(self.cid, "fake", "other-thread", "")
        with patch("ui_main.confirm_text", return_value=True) as confirm, patch.object(self.backend, "send") as send:
            picker.review_button.click()
        confirm.assert_not_called()
        send.assert_not_called()
        self.assertIn("history", self.chat.flash.text())
        self.assertEqual(self.chat.composer.draft_text(), "Keep the draft")

    def test_new_run_on_same_thread_during_confirmation_blocks_skill(self):
        self.chat.composer.setPlainText("Check this")
        picker = self.select_skill()

        def advance_history(*_args):
            self.backend.review_history.return_value = ReviewHistory(self.cid, "fake", "skill-thread", "later")
            return True

        with patch("ui_main.confirm_text", side_effect=advance_history), patch.object(self.backend, "send") as send:
            picker.review_button.click()
        send.assert_not_called()
        self.assertEqual(self.chat.composer.draft_text(), "Check this")

    def test_changed_history_directory_during_confirmation_keeps_skill_local(self):
        self.chat.composer.setPlainText("Keep this draft")
        picker = self.select_skill()

        def change_location(*args):
            self.backend.history_root = Path("/other")
            return True

        with (
            patch("ui_main.confirm_text", side_effect=change_location),
            patch.object(self.backend, "send") as send,
        ):
            picker.review_button.click()
        send.assert_not_called()
        self.assertIn("changed", self.chat.flash.text())
        self.assertEqual(self.chat.composer.draft_text(), "Keep this draft")

    def test_changed_saved_reasoning_during_confirmation_prevents_dispatch(self):
        self.chat.composer.setPlainText("Keep my reviewed message")
        picker = self.select_skill()

        def change_reasoning(*_args):
            self.backend.edit(self.cid, reasoning={"fake": "high"})
            return True

        with (
            patch("ui_main.confirm_text", side_effect=change_reasoning),
            patch.object(self.backend, "send") as send,
        ):
            picker.review_button.click()
        send.assert_not_called()
        self.assertIn("settings changed", self.chat.flash.text())
        self.assertEqual(self.chat.composer.draft_text(), "Keep my reviewed message")

    def test_cancel_and_invalid_list_preserve_draft(self):
        self.chat.composer.setPlainText("Keep this message")
        picker = self.select_skill()
        with patch("ui_main.confirm_text", return_value=False):
            picker.review_button.click()
        self.assertFalse(self.backend.calls)
        self.assertEqual(self.chat.composer.draft_text(), "Keep this message")

        picker = self.open_picker()
        self.lookups[-1].set_result([{"id": SKILL_ID, "text": "/private/path/SKILL.md", "efforts": []}])
        picker.poll_result()
        self.assertEqual(picker.skills.count(), 0)
        self.assertFalse(picker.review_button.isEnabled())
        self.assertNotIn("/private/path", picker.status.text())
