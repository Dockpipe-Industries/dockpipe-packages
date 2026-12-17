"""Exercise plan editing through the actual preview and conversation composer."""

import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from backend import MAX_PROMPT
from ui_activity_preview import ActivityPreviewDialog, activity_previews
from ui_main import create_window
from ui_plan_revision import PlanRevisionDialog
from ui_steering import SteeringScope


def plan(text):
    return {"role": "tool", "provider": "codex", "text": "Plan update v1\n" + text}


class PlanRevisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.identity = self.backend.create()
        self.backend.edit(self.identity, draft="Existing feedback")
        self.source = plan("- [completed] Inspect\n- [pending] Build\nExplanation\nInternal note")
        self.backend.history[self.identity] = [self.source.copy()]
        self.chat = create_window(self.backend, "chat", self.identity)
        self.addCleanup(self.chat.close)
        self.chat.show()
        self.app.processEvents()

    def edit_plan(self, operation):
        errors = []
        opened = []

        def edit():
            editor = QApplication.activeModalWidget()
            try:
                self.assertIsInstance(editor, PlanRevisionDialog)
                opened.append(True)
                operation(editor)
            except Exception as error:
                errors.append(error)
            finally:
                if editor and editor.isVisible():
                    editor.reject()

        def open_preview():
            dialog = QApplication.activeModalWidget()
            try:
                self.assertIsInstance(dialog, ActivityPreviewDialog)
                self.assertTrue(dialog.revise_button.isVisible())
                QTimer.singleShot(0, edit)
                dialog.revise_button.click()
            except Exception as error:
                errors.append(error)
            finally:
                if dialog and dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, open_preview)
        self.chat.review_updates.trigger()
        if errors:
            raise errors[0]
        self.assertEqual(opened, [True])
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.backend.inspections, [])

    def test_edit_reorder_insert_and_remove_only_change_the_draft(self):
        def edit(editor):
            self.assertFalse(editor.apply.isEnabled())
            self.assertFalse(editor.move_up.isEnabled())
            editor.move_down.click()
            self.assertEqual(editor.editor.text(), "Inspect")
            editor.editor.selectAll()
            QTest.keyClicks(editor.editor, "Inspect <literal>")
            editor.insert_step.click()
            self.assertFalse(editor.apply.isEnabled())
            QTest.keyClicks(editor.editor, "Verify")
            editor.steps.setCurrentRow(0)
            editor.remove_step.click()
            self.assertTrue(editor.apply.isEnabled())
            editor.apply.click()

        self.edit_plan(edit)
        self.assertEqual(self.backend.history[self.identity], [self.source])
        self.assertEqual(
            self.chat.composer.draft_text(),
            "Existing feedback\n\nProposed revision to Plan update 1 · codex\n1. Inspect <literal>\n2. Verify\n\n",
        )

    def test_cancel_keeps_draft_and_bounds_are_enforced(self):
        def edit(editor):
            editor.remove_step.click()
            self.assertFalse(editor.remove_step.isEnabled())
            editor.editor.selectAll()
            editor.editor.setText("é" * 257)
            editor.editor.textEdited.emit(editor.editor.text())
            self.assertFalse(editor.apply.isEnabled())
            self.assertIn("512", editor.notice.text())
            editor.editor.selectAll()
            QTest.keyClicks(editor.editor, "Revised")
            for number in range(29):
                editor.insert_step.click()
                QTest.keyClicks(editor.editor, str(number))
            self.assertFalse(editor.insert_step.isEnabled())
            self.assertTrue(editor.apply.isEnabled())
            editor.reject()

        self.edit_plan(edit)
        self.assertEqual(self.chat.composer.draft_text(), "Existing feedback")

    def test_cannot_overwrite_changed_draft_or_revise_superseded_plan(self):
        def edit(editor):
            editor.insert_step.click()
            QTest.keyClicks(editor.editor, "Verify")
            self.backend.history[self.identity].append(plan("- [pending] Newer"))
            editor.apply.click()
            self.assertTrue(editor.isVisible())
            self.assertIn("newer plan", editor.notice.text())
            self.chat.composer.setPlainText("Updated draft")
            editor.apply.click()
            self.assertIn("draft changed", editor.notice.text())

        self.edit_plan(edit)
        self.assertEqual(self.chat.composer.draft_text(), "Updated draft")

    def test_structured_steering_reviews_only_ordered_steps_and_rechecks_edited_text(self):
        scope = SteeringScope(self.identity, "worker", "codex", "parent", "Worker 2", False, 1)
        preview, = activity_previews([self.source], {})
        send = Mock()
        editor = PlanRevisionDialog(preview, send, self.chat, steering=scope)
        self.addCleanup(editor.close)
        editor.show()
        editor.move_down.click()
        self.assertEqual(editor.apply.text(), "Review steering…")

        def change_after_review(*args):
            QTest.keyClicks(editor.editor, " navigation")
            return True

        with patch("ui_plan_revision.confirm_text", side_effect=change_after_review) as confirm:
            editor.apply.click()
        self.assertEqual(confirm.call_args.args[3], "Proposed plan revision\n1. Build\n2. Inspect")
        self.assertIn("revision changed", editor.notice.text())
        send.assert_not_called()
        self.assertEqual(self.chat.composer.draft_text(), "Existing feedback")

    def test_steering_byte_limit_includes_heading_and_leaves_the_draft_unchanged(self):
        scope = SteeringScope(self.identity, "worker", "codex", "parent", "Worker 2", False, 1)
        preview, = activity_previews([dict(self.source, text="Plan update\nOriginal")], {})
        send = Mock()
        editor = PlanRevisionDialog(preview, send, self.chat, steering=scope)
        self.addCleanup(editor.close)
        editor.show()
        remaining = 4096 - len("Proposed plan revision\n")
        proposal = "é" * (remaining // 2) + "x" * (remaining % 2)
        editor.editor.setPlainText(proposal + "x")
        self.assertFalse(editor.apply.isEnabled())
        self.assertIn("4096", editor.notice.text())
        editor.editor.setPlainText(proposal)
        self.assertTrue(editor.apply.isEnabled())
        with patch("ui_plan_revision.confirm_text", return_value=True):
            editor.apply.click()
        send.assert_called_once_with("Proposed plan revision\n" + proposal)
        self.assertEqual(self.chat.composer.draft_text(), "Existing feedback")

    def test_completed_plan_preserves_literal_text_and_only_appends_the_revision(self):
        body = "- [pending] Inspect <literal>\n\n    Verify\u00a0results"
        completed = {"role": "tool", "provider": "codex", "text": "Plan update\n" + body}
        self.backend.history[self.identity].append(completed.copy())
        self.chat.refresh()

        def edit(editor):
            self.assertFalse(editor.apply.isEnabled())
            self.assertIn("<literal>", editor.editor.toPlainText())
            editor.editor.setPlainText("   ")
            self.assertFalse(editor.apply.isEnabled())
            editor.editor.setPlainText(("é" * (MAX_PROMPT // 2)) + "x")
            self.assertFalse(editor.apply.isEnabled())
            self.assertIn("UTF-8", editor.notice.text())
            editor.editor.setPlainText(body)
            self.assertFalse(editor.apply.isEnabled())
            editor.editor.appendPlainText("Report findings")
            self.assertTrue(editor.apply.isEnabled())
            editor.apply.click()

        self.edit_plan(edit)
        self.assertEqual(self.backend.history[self.identity], [self.source, completed])
        self.assertEqual(
            self.chat.composer.draft_text(),
            f"Existing feedback\n\nProposed revision to Plan update 2 · codex\n{body}\nReport findings\n\n",
        )

    def test_latest_worker_plan_remains_editable_after_the_transcript_pages_past_it(self):
        earlier = dict(self.source, run="worker", parent="lead", worker_number=2, first_sequence=5)
        self.backend.latest_plan = Mock(return_value=earlier)
        page = [{"role": "assistant", "text": "Done", "has_earlier": True, "first_sequence": 22}]
        self.backend.history[self.identity] = page
        self.chat.refresh()
        self.assertTrue(self.chat.review_updates.isEnabled())
        self.assertNotIn("Inspect", self.chat.transcript.toPlainText())
        preview, = self.chat._activity_previews
        self.assertEqual(preview.sequence, 5)
        self.assertEqual(preview.message_index, -1)
        self.assertIn("Worker 2", preview.title)

        def edit(editor):
            editor.insert_step.click()
            QTest.keyClicks(editor.editor, "Verify")
            editor.apply.click()

        self.edit_plan(edit)
        self.assertIn("Worker 2", self.chat.composer.draft_text())
        self.assertIn("2. Verify", self.chat.composer.draft_text())
        self.assertEqual(self.backend.history[self.identity], page)
        self.backend.latest_plan.assert_called_once_with(self.identity)

    def test_plan_lookup_retries_without_displacing_a_visible_diff_or_reusing_an_old_plan(self):
        earlier = dict(self.source, run="lead", first_sequence=8)
        self.backend.latest_plan = Mock(side_effect=[OSError("History temporarily unavailable"), earlier])
        patch = dict(self.source, text="Diff update\n+line", has_earlier=True, first_sequence=22)
        self.backend.history[self.identity] = [patch]
        self.chat.refresh()
        self.assertIn("History temporarily unavailable", self.chat.flash.text())
        self.assertEqual([item.kind for item in self.chat._activity_previews], ["diff"])
        self.chat.refresh()
        self.assertTrue(self.chat.flash.isHidden())
        self.assertEqual([item.kind for item in self.chat._activity_previews], ["diff", "plan"])
        self.backend.history[self.identity].append(dict(earlier, first_sequence=23))
        self.chat.refresh()
        self.assertEqual([item.sequence for item in self.chat._activity_previews], [23, 22])
        self.assertEqual(self.backend.latest_plan.call_count, 2)

    def test_plan_arriving_after_page_read_waits_for_the_next_transcript_refresh(self):
        newer = dict(self.source, run="lead", first_sequence=30)
        self.backend.latest_plan = Mock(return_value=newer)
        page = [{"role": "assistant", "text": "Done", "has_earlier": True, "first_sequence": 22}]
        self.backend.history[self.identity] = page
        self.chat.refresh()
        self.assertFalse(self.chat.review_updates.isEnabled())
        page.append(newer)
        self.chat.refresh()
        preview, = self.chat._activity_previews
        self.assertEqual(preview.message_index, 1)
        self.assertEqual(preview.sequence, 30)
        self.backend.latest_plan.assert_called_once_with(self.identity)

    def test_identical_plan_at_the_same_page_position_requires_a_fresh_revision(self):
        original = dict(self.source, run="lead", first_sequence=20, has_earlier=True)
        self.backend.history[self.identity] = [original]
        self.chat.refresh()

        def edit(editor):
            editor.insert_step.click()
            QTest.keyClicks(editor.editor, "Review")
            self.backend.history[self.identity] = [dict(original, first_sequence=4020)]
            editor.apply.click()
            self.assertTrue(editor.isVisible())
            self.assertIn("update changed", editor.notice.text())

        self.edit_plan(edit)
        self.assertEqual(self.chat.composer.draft_text(), "Existing feedback")

    def test_completed_plan_cannot_replace_a_newer_structured_update(self):
        self.backend.history[self.identity].append(
            {"role": "tool", "provider": "codex", "text": "Plan update\nVerify"}
        )
        self.chat.refresh()

        def edit(editor):
            editor.editor.appendPlainText("Recheck")
            self.backend.history[self.identity].append(plan("- [pending] Retest"))
            editor.apply.click()
            self.assertTrue(editor.isVisible())
            self.assertIn("newer plan", editor.notice.text())
            self.assertEqual(editor.editor.toPlainText(), "Verify\nRecheck")

        self.edit_plan(edit)
        self.assertEqual(self.chat.composer.draft_text(), "Existing feedback")

    def test_no_editor_for_old_or_malformed_plans_diffs_or_read_only_previews(self):
        messages = [
            self.source,
            {"role": "tool", "provider": "codex", "text": "Plan update\nEarlier"},
            plan("Missing progress label"),
            {"role": "tool", "provider": "codex", "text": "Diff update\n+Added"},
        ]
        previews = activity_previews(messages, {})
        dialog = ActivityPreviewDialog(previews, None, add_revision=lambda *_: self.fail("Unexpected edit"))
        self.addCleanup(dialog.close)
        for index in range(len(previews)):
            dialog.selector.setCurrentIndex(index)
            self.assertTrue(dialog.revise_button.isHidden())
        readonly = ActivityPreviewDialog(activity_previews([self.source], {}), None)
        self.addCleanup(readonly.close)
        self.assertTrue(readonly.revise_button.isHidden())
