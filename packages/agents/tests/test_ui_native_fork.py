"""Verify native fork review, receipt recovery, and draft preservation."""

from concurrent.futures import Future
from dataclasses import replace
import sqlite3
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, QTimer, create_window

from PySide6.QtWidgets import QDialog

from backend import MAX_PROMPT, NativeForkTarget, ReviewHistory, ThreadPage
from ui_composer import editor_text
from ui_native_fork import NativeForkDialog


class NativeForkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.provider = self.backend.state["providers"][0]
        self.provider["capabilities"].append("thread_fork")
        self.cid = self.backend.create()
        self.target = NativeForkTarget(
            conversation=self.cid,
            provider="fake",
            thread="native-source",
            model="reviewed-model",
            reasoning="high",
            read_only=True,
            workspace=self.backend.state["workspace"],
            source_run="source-run",
        )
        self.backend.native_fork_target = Mock(
            side_effect=lambda cid: self.target if cid == self.cid else None
        )
        self.backend.fork_thread = Mock(side_effect=lambda *_: self.backend.create())
        self.chat = create_window(self.backend, "chat", self.cid)
        self.chat.show()
        self.addCleanup(self.chat.close)

    def choose_prompt(self, text, *, before_review=None):
        def fill_dialog():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.editor.setPlainText(text)
                if before_review is not None:
                    before_review()
                dialog.review_button.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, fill_dialog)

    def test_earlier_turn_requires_selection_and_inclusive_review(self):
        self.provider["capabilities"].append("fork_points")
        self.chat.refresh()
        point = "point-" + "a" * 64
        future = Future()
        future.set_result(ThreadPage([{"id": point, "text": "Turn 2 · First attempt"}]))
        self.backend.inspect = Mock(return_value=future)
        self.backend.fork_thread = Mock(side_effect=lambda *args, **kwargs: self.backend.create())

        def select():
            dialog = QApplication.activeModalWidget()
            dialog.choose_turn.setChecked(True)
            dialog._receive_points()
            dialog.points.setCurrentRow(0)

        self.choose_prompt("Branch here", before_review=select)
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            self.chat.fork_native_thread.trigger()
        self.backend.inspect.assert_called_once_with("fake", "fork_points", thread=self.target.thread, cursor=None)
        content = confirm.call_args.args[3]
        self.assertIn("Through Turn 2 · First attempt (inclusive)", content)
        self.assertNotIn(point, content)
        self.backend.fork_thread.assert_called_once_with(self.target, "Branch here", point=point)

    def test_paging_never_submits_a_previous_selection_or_defaults_on_failure(self):
        first = Future()
        first.set_result(ThreadPage([{"id": "point-" + "a" * 64, "text": "Turn 7"}], next_cursor="older"))
        second = Future()
        lookup = Mock(side_effect=[first, second])
        dialog = NativeForkDialog(self.chat, "Fixture", lookup)
        self.addCleanup(dialog.close)
        dialog.editor.setPlainText("Prompt")
        self.assertTrue(dialog.review_button.isEnabled())
        dialog.choose_turn.setChecked(True)
        dialog._receive_points()
        self.assertFalse(dialog.review_button.isEnabled())
        dialog.points.setCurrentRow(0)
        self.assertTrue(dialog.review_button.isEnabled())
        dialog.older.click()
        lookup.assert_called_with("older")
        self.assertFalse(dialog.review_button.isEnabled())
        second.set_exception(ValueError("failure"))
        dialog._receive_points()
        self.assertFalse(dialog.review_button.isEnabled())
        self.assertIn("Could not load", dialog.point_status.text())
        dialog.choose_turn.setChecked(False)
        self.assertTrue(dialog.review_button.isEnabled())

    def test_closing_picker_cancels_the_lookup(self):
        pending = Future()
        dialog = NativeForkDialog(self.chat, "Fixture", lambda cursor: pending)
        dialog.show()
        dialog.choose_turn.setChecked(True)
        dialog.reject()
        self.assertTrue(pending.cancelled())
        self.assertFalse(dialog.poll.isActive())

    def test_action_requires_backend_support_capability_and_eligible_chat(self):
        self.assertTrue(self.chat.fork_native_thread.isEnabled())
        self.assertTrue(self.chat.fork_native_thread.isVisible())
        self.backend.edit(self.cid, both=True)
        self.chat.refresh()
        self.assertFalse(self.chat.fork_native_thread.isEnabled())
        self.backend.edit(self.cid, both=False, archived=True)
        self.chat.refresh()
        self.assertFalse(self.chat.fork_native_thread.isEnabled())
        self.backend.edit(self.cid, archived=False)
        self.backend.add_run(self.cid, status="running")
        self.chat.refresh()
        self.assertFalse(self.chat.fork_native_thread.isEnabled())
        self.backend.state["runs"][0]["status"] = "success"
        self.target = None
        self.chat.refresh()
        self.assertFalse(self.chat.fork_native_thread.isEnabled())
        self.provider["capabilities"].remove("thread_fork")
        self.chat.refresh()
        self.assertFalse(self.chat.fork_native_thread.isVisible())
        self.provider["capabilities"].append("thread_fork")
        del self.backend.fork_thread
        self.chat.refresh()
        self.assertFalse(self.chat.fork_native_thread.isVisible())

    def test_prompt_validates_utf8_budget_and_preserves_exact_text(self):
        dialog = NativeForkDialog(self.chat, "Fake provider")
        self.addCleanup(dialog.deleteLater)
        dialog.editor.setPlainText(" \n\u00a0")
        self.assertFalse(dialog.review_button.isEnabled())
        dialog.editor.setPlainText("é" * (MAX_PROMPT // 2 + 1))
        dialog.review_button.click()
        self.assertIsNone(dialog.prompt)
        self.assertIn("UTF-8 bytes", dialog.status.text())
        prompt = "  Explain notes\u00a0file.txt\nwith an example.\n"
        dialog.editor.setPlainText(prompt)
        self.assertEqual(editor_text(dialog.editor), prompt)
        dialog.review_button.click()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.prompt, prompt)

    def test_confirmation_reviews_same_provider_history_mode_and_exact_prompt(self):
        prompt = "Explain notes\u00a0file.txt\nwith an example.\n"
        self.chat.composer.setPlainText("Keep the source draft")
        self.choose_prompt(prompt)
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            self.chat.fork_native_thread.trigger()

        self.backend.fork_thread.assert_called_once_with(self.target, prompt)
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.chat.conversation_id, "chat-2")
        self.assertEqual(self.chat.composer.draft_text(), "")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep the source draft")
        _, _, description, content, action = confirm.call_args.args
        self.assertEqual(action, "Fork and send")
        self.assertIn("source thread’s history", description)
        self.assertIn("billable", description)
        self.assertIn("may keep a separate copy", description)
        self.assertIn("Continue using Send read-only", description)
        self.assertIn("Fake provider", content)
        self.assertIn("/workspaces/sample", content)
        self.assertIn("native-source", content)
        self.assertIn("reviewed-model", content)
        self.assertIn("Reasoning · high", content)
        self.assertIn("Mode · Read-only", content)
        self.assertTrue(content.endswith(prompt))

    def test_cancel_from_either_dialog_leaves_source_and_draft_alone(self):
        self.chat.composer.setPlainText("Keep this draft")
        QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
        with patch("ui_main.confirm_text") as confirm:
            self.chat.fork_native_thread.trigger()
        confirm.assert_not_called()

        self.choose_prompt("Follow up")
        with patch("ui_main.confirm_text", return_value=False):
            self.chat.fork_native_thread.trigger()
        self.backend.fork_thread.assert_not_called()
        self.assertEqual(self.chat.conversation_id, self.cid)
        self.assertEqual(self.chat.composer.draft_text(), "Keep this draft")

    def test_source_run_change_in_prompt_dialog_requires_review_again(self):
        def change_source_run():
            self.target = replace(self.target, source_run="newer-run")

        self.choose_prompt("Follow up", before_review=change_source_run)
        with patch("ui_main.confirm_text") as confirm:
            self.chat.fork_native_thread.trigger()
        confirm.assert_not_called()
        self.backend.fork_thread.assert_not_called()
        self.assertIn("native thread changed", self.chat.flash.text())

    def test_dashboard_navigation_during_confirmation_blocks_dispatch(self):
        other = self.backend.create()

        def navigate(*_):
            self.backend.focus(other)
            return True

        self.choose_prompt("Follow up")
        with patch("ui_main.confirm_text", side_effect=navigate):
            self.chat.fork_native_thread.trigger()
        self.assertEqual(self.chat.conversation_id, other)
        self.backend.fork_thread.assert_not_called()

    def test_draft_save_failure_blocks_dispatch_and_keeps_editor(self):
        self.chat.composer.setPlainText("Keep this draft")
        self.choose_prompt("Follow up")
        with (
            patch("ui_main.confirm_text", return_value=True),
            patch.object(self.backend, "edit", side_effect=sqlite3.OperationalError("database locked")),
        ):
            self.chat.fork_native_thread.trigger()
        self.backend.fork_thread.assert_not_called()
        self.assertIn("Draft could not be saved", self.chat.flash.text())
        self.assertEqual(self.chat.composer.draft_text(), "Keep this draft")

    def test_dispatch_rejection_stays_on_source_and_preserves_saved_draft(self):
        self.target = replace(self.target, read_only=False)
        self.chat.composer.setPlainText("Keep the source draft")
        self.backend.fork_thread.side_effect = ValueError("Native thread is no longer available.")
        self.choose_prompt("Follow up")
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            self.chat.fork_native_thread.trigger()
        self.assertIn("Workspace writes allowed", confirm.call_args.args[3])
        self.assertIn("Continue using regular Send", confirm.call_args.args[2])
        self.assertEqual(self.chat.conversation_id, self.cid)
        self.assertEqual(self.chat.composer.draft_text(), "Keep the source draft")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep the source draft")
        self.assertIn("Native thread is no longer available.", self.chat.flash.text())

    def test_unconfirmed_child_opens_and_keeps_provider_approval_actionable(self):
        self.provider["capabilities"].append("read_only")

        def start_unconfirmed_fork(_target, prompt):
            child = self.backend.create()
            self.backend.edit(child, native_fork_blocked=True, native_fork_provider="fake", native_fork_mode="read_only")
            run = self.backend.add_run(child, source="fork", status="approval", approval_id="pending-approval")
            self.backend.history[child] = [
                {"role": "user", "source": "fork", "provider": "fake", "run": run["id"], "text": prompt}
            ]
            return child

        self.backend.fork_thread.side_effect = start_unconfirmed_fork
        self.choose_prompt("A follow-up in the child")
        with patch("ui_main.confirm_text", return_value=True):
            self.chat.fork_native_thread.trigger()
        self.assertEqual(self.chat.conversation_id, "chat-2")
        self.assertIn("A follow-up in the child", self.chat.transcript.toPlainText())
        self.assertIn("awaiting provider confirmation", self.chat.setup.text())
        self.chat.composer.setPlainText("Do not send yet")
        self.assertFalse(self.chat.send.isEnabled())
        self.assertFalse(self.chat.send_read_only.isEnabled())
        self.chat.show_activity.setChecked(True)
        run = self.backend.state["runs"][0]
        self.assertTrue(self.chat.run_panel.select_run(run["id"]))
        self.assertTrue(self.chat.run_panel.review.isVisible())
        self.assertTrue(self.chat.run_panel.review.isEnabled())

        run.update(status="failure", approval_id="")
        self.chat.refresh()
        self.assertIn("did not confirm this fork", self.chat.setup.text())
        self.assertFalse(self.chat.send.isEnabled())
        self.assertEqual(self.backend.calls, [])

    def test_confirmed_read_only_child_has_explicit_mode_choices(self):
        self.backend.review_history = Mock(return_value=ReviewHistory(self.cid, "fake", "", ""))
        self.provider["capabilities"].append("read_only")
        self.backend.edit(self.cid, native_fork_blocked=False, native_fork_provider="fake", native_fork_mode="read_only")
        self.chat.refresh()
        self.chat.composer.setPlainText("Continue the fork")
        self.assertIn("Use Send read-only to continue", self.chat.setup.text())
        self.assertIn("separate history", self.chat.send.text())
        self.assertTrue(self.chat.send_read_only.isVisible())
        self.assertTrue(self.chat.send_read_only.isEnabled())

        with patch("ui_main.confirm_text", return_value=False) as confirm:
            self.chat.send.click()
        self.assertIn("workspace write access", confirm.call_args.args[2])
        self.assertIn("New writable thread", confirm.call_args.args[2])
        self.assertIn("Command output · Off", confirm.call_args.args[2])
        self.assertEqual(self.backend.calls, [])
        with patch("ui_main.confirm_text", return_value=True):
            self.chat.send_read_only.click()
        self.assertEqual(self.backend.read_only_calls, [self.cid])

        self.backend.edit(self.cid, lead="peer")
        self.chat.refresh()
        self.assertEqual(self.chat.send.text(), "Send")
        self.assertFalse(self.chat.send_read_only.isVisible())

    def test_separate_history_review_binds_writable_thread_and_output_choice(self):
        self.provider["capabilities"].extend(("read_only", "terminal_output"))
        self.backend.edit(self.cid, native_fork_provider="fake", native_fork_mode="read_only")
        history = ReviewHistory(self.cid, "fake", "writable-thread", "latest")
        self.backend.review_history = Mock(return_value=history)
        self.chat.refresh()
        self.chat.composer.setPlainText("Only on the writable thread")
        self.chat.capture_action.trigger()

        def change_capture(*args):
            self.chat.capture_action.trigger()
            return True

        with patch("ui_main.confirm_text", side_effect=change_capture) as confirm:
            self.chat.send.click()
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.chat.composer.draft_text(), "Only on the writable thread")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Only on the writable thread")
        self.backend.review_history.assert_called_once_with(self.cid, "fake", read_only=False)
        description = confirm.call_args.args[2]
        self.assertIn("Fake provider (fake)", description)
        self.assertIn("/workspaces/sample", description)
        self.assertIn("Resume writable thread · writable-thread", description)
        self.assertIn("Command output · Collect for this send", description)

        with patch("ui_main.confirm_text", return_value=True), patch.object(self.backend, "send") as send:
            self.chat.send.click()
        send.assert_called_once()
        self.assertEqual(send.call_args.kwargs["expected_writable_history"], history)
        self.assertNotIn("capture_output_from", send.call_args.kwargs)

    def test_skill_and_image_follow_derived_fork_mode_without_a_busy_writer(self):
        fork = ReviewHistory(self.cid, "fake", "derived-thread", "fork-run")
        self.backend.review_history = Mock(return_value=fork)
        self.provider["capabilities"].extend(("read_only", "image", "images", "skill_input"))
        self.backend.edit(self.cid, native_fork_provider="fake", native_fork_mode="read_only", draft="Review this")
        self.chat.refresh()

        image, _ = self.chat._image_target(self.backend.snapshot(), require_multiple=True)
        self.assertTrue(image.read_only)
        self.assertEqual(image.history, fork)
        self.backend.review_history.assert_called_once_with(self.cid, "fake", read_only=True)
        self.assertTrue(self.chat._skill_send_target().read_only)

        self.provider["capabilities"].remove("read_only")
        self.chat.refresh()
        self.assertIsNone(self.chat._image_target(self.backend.snapshot())[0])
        self.assertIsNone(self.chat._skill_send_target())
        self.assertFalse(self.chat.send_image.isEnabled())
        self.assertFalse(self.chat.send_skill.isEnabled())

        self.backend.edit(self.cid, native_fork_provider="other")
        self.backend.review_history.return_value = ReviewHistory(self.cid, "fake", "", "")
        self.chat.refresh()
        image, _ = self.chat._image_target(self.backend.snapshot())
        self.assertFalse(image.read_only)
        self.assertFalse(image.history.thread)
        self.backend.review_history.assert_called_with(self.cid, "fake", read_only=False)
        self.assertFalse(self.chat._skill_send_target().read_only)

    def arm_recovery(self):
        lookup = Future()
        self.backend.recover_fork = Mock(return_value=lookup)
        self.backend.edit(
            self.cid,
            native_fork_provider="fake",
            native_fork_recoverable=True,
            native_fork_blocked=True,
        )
        self.chat.refresh()
        return lookup

    def test_pending_fork_locks_model_controls_even_after_switching_leads(self):
        peer = self.backend.state["providers"][1]
        peer["capabilities"].extend(["model", "reasoning"])
        peer["inspect"] = ["models"]
        self.arm_recovery()
        self.backend.edit(self.cid, lead="peer", bound_models=["fake"], native_fork_recoverable=False)
        self.chat.refresh()
        self.assertFalse(self.chat.model.isEnabled())
        self.assertFalse(self.chat.reasoning_menu.menuAction().isEnabled())
        self.assertFalse(self.chat.browse_models.isEnabled())
        self.assertIn("fork", self.chat.model.toolTip())
        self.assertTrue(self.chat.lead.isEnabled())
        self.chat.lead.setCurrentIndex(self.chat.lead.findData("fake"))
        with patch.object(self.chat, "_confirm", return_value=True):
            self.chat.lead.activated.emit(self.chat.lead.currentIndex())
        self.assertEqual(self.chat._conversation()["lead"], "fake")
        self.chat._create_thread()
        self.assertNotEqual(self.chat.conversation_id, self.cid)
        self.assertTrue(self.chat.model.isEnabled())

    def test_recovery_review_checks_access_and_cancel_keeps_fork_blocked(self):
        lookup = self.arm_recovery()
        self.assertTrue(self.chat.recover_native_fork.isEnabled())
        self.assertIn("Recover provider fork…", self.chat.setup.text())
        self.backend.edit(self.cid, native_fork_recoverable=False)
        self.chat.refresh()
        self.assertFalse(self.chat.recover_native_fork.isVisible())
        self.backend.edit(self.cid, native_fork_recoverable=True)
        self.chat.refresh()
        with patch.object(self.chat, "_confirm", return_value=False) as confirm:
            self.chat.recover_native_fork.trigger()
        self.backend.recover_fork.assert_not_called()
        self.assertFalse(lookup.done())
        _, description, action = confirm.call_args.args
        self.assertIn("saved Fake provider fork receipt locally", description)
        self.assertIn("replays no commands", description)
        self.assertIn("another app archived the thread", description)
        self.assertIn("transcript may be incomplete", description)
        self.assertIn("previous writer stopped separately", description)
        self.assertEqual(action, "Look up receipt")
        self.assertFalse(self.chat.send.isEnabled())

    def test_success_refreshes_chat_but_preserves_draft_and_writer_pause(self):
        lookup = self.arm_recovery()
        self.backend.state["uncertain_writer"] = "prior-writer"
        self.chat.composer.setPlainText("Keep this draft")
        with patch.object(self.chat, "_confirm", return_value=True):
            self.chat.recover_native_fork.trigger()
            self.chat._recover_provider_fork()
        self.backend.recover_fork.assert_called_once_with(self.cid)
        self.assertIn("Looking up the saved", self.chat.setup.text())
        self.assertFalse(self.chat.recover_native_fork.isEnabled())
        self.assertFalse(self.chat.send.isEnabled())
        self.backend.edit(self.cid, native_fork_blocked=False, native_fork_recoverable=False)
        lookup.set_result(True)
        self.chat.refresh()
        self.assertFalse(self.chat.recover_native_fork.isVisible())
        self.assertIn("Provider fork recovered", self.chat.setup.text())
        self.assertIn("Workspace writes are paused", self.chat.setup.text())
        self.assertTrue(self.chat.confirm_writer.isEnabled())
        self.assertFalse(self.chat.send.isEnabled())
        self.assertEqual(self.chat.composer.draft_text(), "Keep this draft")
        self.assertEqual(self.backend.calls, [])
        self.backend.fork_thread.assert_not_called()

    def test_completion_failure_allows_explicit_retry_in_same_chat(self):
        lookup = self.arm_recovery()
        with patch.object(self.chat, "_confirm", return_value=True):
            self.chat.recover_native_fork.trigger()
        lookup.set_exception(ValueError("The saved fork receipt is unavailable."))
        self.chat.refresh()
        self.assertEqual(self.chat.flash.text(), "The saved fork receipt is unavailable.")
        self.assertTrue(self.chat.recover_native_fork.isEnabled())
        self.assertFalse(self.chat.send.isEnabled())
        self.backend.recover_fork.assert_called_once()

    def test_navigation_during_confirmation_aborts_before_lookup(self):
        self.arm_recovery()
        other = self.backend.create()

        def navigate(*_):
            self.backend.focus(other)
            return True

        with patch.object(self.chat, "_confirm", side_effect=navigate):
            self.chat.recover_native_fork.trigger()
        self.assertEqual(self.chat.conversation_id, other)
        self.backend.recover_fork.assert_not_called()

    def test_pending_lookup_cannot_duplicate_after_switch_and_does_not_flash_on_other_chat(self):
        lookup = self.arm_recovery()
        self.assertTrue(lookup.set_running_or_notify_cancel())
        other = self.backend.create()
        with patch.object(self.chat, "_confirm", return_value=True):
            self.chat.recover_native_fork.trigger()
            self.chat._open_thread(other)
            self.chat._open_thread(self.cid)
            self.assertFalse(self.chat.recover_native_fork.isEnabled())
            self.chat._recover_provider_fork()
        self.chat._open_thread(other)
        lookup.set_exception(ValueError("Error from the original chat."))
        self.chat.refresh()
        self.assertEqual(self.chat.conversation_id, other)
        self.assertTrue(self.chat.flash.isHidden())
        self.backend.recover_fork.assert_called_once()

    def test_close_cancels_lookup_that_has_not_started(self):
        lookup = self.arm_recovery()
        with patch.object(self.chat, "_confirm", return_value=True):
            self.chat.recover_native_fork.trigger()
        self.chat.close()
        self.assertTrue(lookup.cancelled())
