"""Exercise read-only native review scope, confirmation, and transcript display."""

import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, QTimer, create_window

from PySide6.QtWidgets import QDialog

from backend import ReviewHistory
from ui_composer import editor_text
from ui_review import CodeReviewDialog


class CodeReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.provider = self.backend.state["providers"][0]
        self.provider["capabilities"].extend(("review", "read_only"))
        self.backend.review = Mock()
        self.cid = self.backend.create()
        self.history = ReviewHistory(self.cid, "fake", "", "")
        self.backend.review_history = Mock(return_value=self.history)
        self.chat = create_window(self.backend, "chat", self.cid)
        self.chat.show()
        self.addCleanup(self.chat.close)

    def test_dialog_produces_all_four_exact_target_shapes(self):
        targets = [
            {"type": "uncommittedChanges"},
            {"type": "baseBranch", "branch": "main"},
            {"type": "commit", "sha": "a" * 40},
            {"type": "custom", "instructions": "Review piñata.py\n\tFocus on correctness."},
        ]
        for target in targets:
            with self.subTest(target=target):
                dialog = CodeReviewDialog(self.chat)
                self.addCleanup(dialog.deleteLater)
                self.assertFalse(dialog.review_button.isEnabled())
                dialog.scope.setCurrentIndex(dialog.scope.findData(target["type"]))
                if "branch" in target:
                    dialog.detail.setText(target["branch"])
                if "sha" in target:
                    dialog.detail.setText(target["sha"])
                if "instructions" in target:
                    dialog.instructions.setPlainText(target["instructions"])
                dialog.review_button.click()
                self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
                self.assertEqual(dialog.target, target)
        self.backend.review.assert_not_called()

    def test_invalid_nonbreaking_space_stays_literal_in_custom_editor(self):
        dialog = CodeReviewDialog(self.chat)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.scope.setCurrentIndex(dialog.scope.findData("custom"))
        instructions = "Read notes\u00a0file.txt"
        dialog.instructions.setPlainText(instructions)
        dialog.review_button.click()
        self.assertIsNone(dialog.target)
        self.assertTrue(dialog.isVisible())
        self.assertIn("printable review instructions", dialog.status.text())
        self.assertEqual(editor_text(dialog.instructions), instructions)
        self.backend.review.assert_not_called()

    def test_invalid_commit_keeps_scope_editor_open(self):
        dialog = CodeReviewDialog(self.chat)
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.scope.setCurrentIndex(dialog.scope.findData("commit"))
        dialog.detail.setText("short")
        dialog.review_button.click()
        self.assertIsNone(dialog.target)
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.status.text())
        self.backend.review.assert_not_called()

    def choose_uncommitted_scope(self):
        def choose_scope():
            dialog = QApplication.activeModalWidget()
            try:
                dialog.scope.setCurrentIndex(dialog.scope.findData("uncommittedChanges"))
                dialog.review_button.click()
            finally:
                if QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, choose_scope)

    def test_uncommitted_review_confirms_scope_without_changing_draft(self):
        self.backend.edit(self.cid, draft="Keep saved draft")
        self.backend.add_run(self.cid, status="success", source="prompt")
        self.chat.refresh()
        self.assertTrue(self.chat.run_panel.delegate_button.isEnabled())
        self.chat.composer.setPlainText("Keep pending draft")

        def mark_review(cid, lead, target, *, expected_settings, expected_history):
            run = self.backend.add_run(cid, source="review")
            self.backend.history[cid] = [
                {"role": "user", "source": "review", "provider": lead, "run": run["id"], "text": "Requested review."},
                {"role": "assistant", "source": "review", "provider": lead, "run": run["id"], "text": "Review findings."},
            ]

        self.backend.review.side_effect = mark_review
        self.choose_uncommitted_scope()
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            self.chat.start_review.trigger()
        self.backend.review.assert_called_once_with(
            self.cid, "fake", {"type": "uncommittedChanges"},
            expected_settings=("", ""), expected_history=self.history,
        )
        self.assertIn("New read-only thread", confirm.call_args.args[3])
        self.assertIn("Model · Provider default", confirm.call_args.args[3])
        self.assertIn("Fake provider", confirm.call_args.args[2])
        self.assertIn("read-only mode", confirm.call_args.args[2])
        self.assertIn("billable", confirm.call_args.args[2])
        self.assertIn("/workspaces/sample", confirm.call_args.args[3])
        self.assertIn("untracked files", confirm.call_args.args[3])
        self.assertEqual(confirm.call_args.args[4], "Start read-only review")
        self.assertEqual(self.chat.composer.draft_text(), "Keep pending draft")
        self.assertEqual(self.backend.state["conversations"][0]["draft"], "Keep saved draft")
        self.assertIn("Fake provider · Read-only review", self.chat.transcript.toPlainText())
        self.assertIn("Review findings.", self.chat.transcript.toPlainText())
        self.chat.show_activity.setChecked(True)
        panel = self.chat.run_panel
        review_run = next(run for run in self.backend.state["runs"] if run["source"] == "review")
        self.assertTrue(panel.select_run(review_run["id"]))
        self.assertIn("Read-only review", panel.runs.currentItem().text(0))
        self.assertFalse(panel.steer.isVisible())
        self.assertFalse(panel.delegate_button.isEnabled())

    def test_review_confirmation_names_the_existing_read_only_thread(self):
        history = ReviewHistory(self.cid, "fake", "native-123", "run-123")
        self.backend.review_history.return_value = history
        self.choose_uncommitted_scope()
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            self.chat.start_review.trigger()
        self.assertIn("Resume read-only thread · native-123", confirm.call_args.args[3])
        self.assertEqual(self.backend.review.call_args.kwargs["expected_history"], history)

    def test_detached_review_confirms_copy_before_opening_the_child_chat(self):
        self.provider["capabilities"].extend(("detached_review", "resume", "thread_fork", "fork_recovery"))
        history = ReviewHistory(self.cid, "fake", "readonly-parent", "lead-run")
        self.backend.review_history.return_value = history
        self.chat.refresh()
        self.chat.composer.setPlainText("Keep in original")
        self.backend.review.side_effect = lambda *args, **kwargs: self.backend.create()
        observed = []

        def choose_detached():
            dialog = QApplication.activeModalWidget()
            observed.append((dialog.detached.isVisible(), dialog.detached.isChecked()))
            dialog.detached.setChecked(True)
            dialog.scope.setCurrentIndex(dialog.scope.findData("uncommittedChanges"))
            dialog.review_button.click()

        QTimer.singleShot(0, choose_detached)
        with patch("ui_main.confirm_text", return_value=True) as confirm:
            self.chat.start_review.trigger()
        self.assertEqual(observed, [(True, False)])
        self.assertIn("Copy read-only thread · readonly-parent", confirm.call_args.args[3])
        self.assertIn("keep the copy", confirm.call_args.args[2])
        self.backend.review.assert_called_once_with(
            self.cid, "fake", {"type": "uncommittedChanges"},
            expected_settings=("", ""), expected_history=history, detached=True,
        )
        self.assertNotEqual(self.chat.conversation_id, self.cid)
        source = next(row for row in self.backend.state["conversations"] if row["id"] == self.cid)
        self.assertEqual(source["draft"], "Keep in original")

    def test_review_stops_when_history_cannot_be_verified(self):
        self.backend.review_history.side_effect = ValueError("History unavailable")
        with patch("ui_main.confirm_text") as confirm:
            self.chat.start_review.trigger()
        confirm.assert_not_called()
        self.backend.review.assert_not_called()
        self.assertIn("History unavailable", self.chat.flash.text())

    def test_review_does_not_run_after_model_change_during_confirmation(self):
        self.provider["capabilities"].append("model")
        self.backend.edit(self.cid, models={"fake": "original"})
        self.chat.refresh()

        def change_model(*args):
            self.assertIn("Model · original", args[3])
            self.backend.edit(self.cid, models={"fake": "changed"})
            return True

        self.choose_uncommitted_scope()
        with patch("ui_main.confirm_text", side_effect=change_model):
            self.chat.start_review.trigger()
        self.backend.review.assert_not_called()
        self.assertIn("settings changed", self.chat.flash.text())

    def test_cancel_and_dashboard_switch_before_dispatch_are_nonmutating(self):
        self.choose_uncommitted_scope()
        with patch("ui_main.confirm_text", return_value=False):
            self.chat.start_review.trigger()
        self.backend.review.assert_not_called()

        other = self.backend.create()

        def focus_another_chat(*_):
            self.backend.focus(other)
            return True

        self.choose_uncommitted_scope()
        with patch("ui_main.confirm_text", side_effect=focus_another_chat):
            self.chat.start_review.trigger()
        self.assertEqual(self.chat.conversation_id, other)
        self.backend.review.assert_not_called()

    def test_review_requires_both_capabilities_and_an_idle_chat(self):
        self.assertTrue(self.chat.start_review.isEnabled())
        self.provider["capabilities"].remove("read_only")
        self.chat.refresh()
        self.assertFalse(self.chat.start_review.isVisible())
        self.provider["capabilities"].append("read_only")
        self.backend.add_run(self.cid)
        self.chat.refresh()
        self.assertTrue(self.chat.start_review.isVisible())
        self.assertFalse(self.chat.start_review.isEnabled())
        self.backend.review.assert_not_called()

    def test_command_output_opt_in_survives_review_until_an_accepted_send(self):
        self.provider["capabilities"].append("terminal_output")
        self.backend.edit(self.cid, draft="Prompt after review")
        self.chat.refresh()
        self.assertTrue(self.chat.capture_action.isVisible())
        self.chat.capture_action.trigger()
        self.assertTrue(self.chat.capture_output.isVisible())

        def mark_review(cid, expected_lead, target, *, expected_settings, expected_history):
            self.backend.add_run(cid, source="review")

        self.backend.review.side_effect = mark_review
        self.choose_uncommitted_scope()
        with patch("ui_main.confirm_text", return_value=True):
            self.chat.start_review.trigger()
        self.backend.review.assert_called_once_with(
            self.cid, "fake", {"type": "uncommittedChanges"},
            expected_settings=("", ""), expected_history=self.history,
        )
        self.assertTrue(self.chat.capture_output.isHidden())
        self.assertTrue(self.chat.capture_output.isChecked())
        self.assertEqual(self.chat.composer.draft_text(), "Prompt after review")

        self.backend.state["runs"][0]["status"] = "success"
        self.chat.refresh()
        self.assertTrue(self.chat.capture_output.isVisible())
        self.assertTrue(self.chat.capture_output.isChecked())
        self.assertFalse(self.chat.run_panel.delegate_button.isEnabled())
        with patch.object(self.backend, "send", side_effect=ValueError("The provider could not start.")) as send:
            self.chat.send.click()
        self.assertTrue(self.chat.capture_output.isChecked())
        self.assertEqual(send.call_args.kwargs["capture_output_from"], "fake")

        def send_prompt(cid, *_args, **_options):
            self.backend.edit(cid, draft="")

        with patch.object(self.backend, "send", side_effect=send_prompt) as send:
            self.chat.send.click()
        self.assertFalse(self.chat.capture_output.isChecked())
        send.assert_called_once_with(
            self.cid, "Prompt after review", model="", broadcast=False, read_only=False, capture_output_from="fake",
            expected_lead_route=("fake", 0),
            expected_lead_settings=("", ""),
            expected_draft="Prompt after review",
            expected_writable_history=self.history,
        )

    def test_command_output_opt_in_clears_when_chat_changes(self):
        self.provider["capabilities"].append("terminal_output")
        self.chat.refresh()
        self.chat.capture_output.setChecked(True)
        other = self.backend.create()
        self.assertTrue(self.chat._open_thread(other))
        self.assertTrue(self.chat.capture_action.isVisible())
        self.assertFalse(self.chat.capture_action.isChecked())
        self.assertTrue(self.chat.capture_output.isHidden())
        self.assertFalse(self.chat.capture_output.isChecked())
