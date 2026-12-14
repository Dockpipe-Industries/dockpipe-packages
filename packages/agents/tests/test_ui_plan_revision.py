"""Exercise plan editing through the actual preview and conversation composer."""

import unittest

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui_activity_preview import ActivityPreviewDialog, activity_previews
from ui_main import create_window
from ui_plan_revision import PlanRevisionDialog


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

    def test_no_editor_for_old_or_unstructured_plans_diffs_or_read_only_previews(self):
        messages = [
            self.source,
            {"role": "tool", "provider": "codex", "text": "Plan update\nLegacy"},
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
