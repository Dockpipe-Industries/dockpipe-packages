"""Offscreen tests for read-only plan and diff previews."""

import unittest

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui_activity_preview import ActivityPreviewDialog, activity_previews
from ui_main import create_window


class ActivityPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_only_codex_tool_update_frames_are_classified(self):
        messages = [
            {"role": "assistant", "provider": "codex", "text": "Diff update\n+Assistant"},
            {"role": "tool", "provider": "other", "text": "Diff update\n+Other provider"},
            {"role": "tool", "provider": "codex", "text": "Plan update\nUnstructured tool text"},
            {"role": "tool", "provider": "codex", "text": "Command execution"},
            {"role": "tool", "provider": "codex", "text": "Diff update\n+Supported"},
        ]
        previews = activity_previews(messages, {})
        self.assertEqual([(preview.kind, preview.body) for preview in previews], [("diff", "+Supported")])

    def test_chat_menu_opens_keyboard_accessible_read_only_previews(self):
        backend = FakeBackend()
        conversation_id = backend.create()
        chat = create_window(backend, "chat", conversation_id)
        self.addCleanup(chat.close)
        chat.show()
        self.app.processEvents()
        self.assertFalse(chat.review_updates.isEnabled())

        patch = "--- a/example.txt\n+++ b/example.txt\n@@ -1 +1 @@\n-old\n+<img src='file:///secret'>"
        backend.history[conversation_id] = [
            {"role": "tool", "provider": "codex", "text": "Plan update\n<Keep literal>\n- [inProgress] Check <input>\n- [pending] Verify"},
            {"role": "tool", "provider": "codex", "text": f"Diff update\n{patch}"},
        ]
        chat.refresh()
        self.assertTrue(chat.review_updates.isEnabled())
        results = {}

        def inspect_dialog():
            dialog = QApplication.activeModalWidget()
            if not isinstance(dialog, ActivityPreviewDialog):
                if dialog:
                    dialog.reject()
                return

            try:
                results["diff"] = (dialog.diff.toPlainText(), dialog.diff.isReadOnly())
                dialog.selector.setFocus()
                QTest.keyClick(dialog.selector, Qt.Key.Key_Down)
                results["selector_name"] = dialog.selector.accessibleName()
                results["active_view"] = dialog.views.currentWidget() is dialog.plan
                results["plan"] = dialog.plan.toPlainText()
                results["plan_read_only"] = dialog.plan.isReadOnly()
                results["links"] = dialog.plan.openLinks()
            finally:
                dialog.reject()

        QTimer.singleShot(0, inspect_dialog)
        chat.review_updates.trigger()
        self.assertEqual(results["diff"], (patch, True))
        self.assertEqual(results["selector_name"], "Choose a plan or diff update")
        self.assertTrue(results["active_view"])
        self.assertTrue(results["plan_read_only"])
        self.assertFalse(results["links"])
        self.assertIn("<Keep literal>", results["plan"])
        self.assertIn("Step 1 · In progress\nCheck <input>", results["plan"])
        self.assertIn("Step 2 · Pending\nVerify", results["plan"])
        self.assertEqual(chat.composer.toPlainText(), "")
        self.assertEqual(backend.calls, [])
        self.assertEqual(backend.inspections, [])
