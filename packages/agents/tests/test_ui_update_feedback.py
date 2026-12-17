"""Quote selected read-only Activity text into the draft without sending it."""

from concurrent.futures import Future
import unittest
from unittest.mock import patch

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication

from ui_activity_preview import ActivityPreviewDialog
from ui_main import create_window
from workspace_files import WorkspacePage


class UpdateFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def create_chat(self):
        backend = FakeBackend()
        conversation_id = backend.create()
        draft = "Existing draft\nKeep this line."
        backend.edit(conversation_id, draft=draft)
        backend.history[conversation_id] = [
            {
                "role": "tool",
                "provider": "codex",
                "text": "Plan update\nCheck <literal>\n\nRead notes\u00a0file.txt\n  ",
            },
            {
                "role": "tool",
                "provider": "codex",
                "text": "Diff update\n@@ -1 +1 @@\n-old value\n+new <literal>\n\n notes\u00a0file.txt\n  ",
            },
        ]
        chat = create_window(backend, "chat", conversation_id)
        self.addCleanup(chat.close)
        chat.show()
        self.app.processEvents()
        self.assertTrue(chat.review_updates.isEnabled())
        self.assertEqual(chat.composer.toPlainText(), draft)
        return backend, conversation_id, chat, draft

    def open_preview(self, chat, inspect):
        errors = []

        def inspect_dialog():
            dialog = QApplication.activeModalWidget()
            try:
                self.assertIsInstance(dialog, ActivityPreviewDialog)
                inspect(dialog)
            except Exception as error:
                errors.append(error)
            finally:
                active = QApplication.activeModalWidget()
                if isinstance(active, ActivityPreviewDialog):
                    active.reject()

        QTimer.singleShot(0, inspect_dialog)
        chat.review_updates.trigger()
        if errors:
            raise errors[0]

    def choose_preview(self, dialog, kind):
        index = next(index for index, preview in enumerate(dialog.previews) if preview.kind == kind)
        dialog.selector.setCurrentIndex(index)
        return dialog.previews[index], dialog.views.currentWidget()

    @staticmethod
    def select_all(editor):
        cursor = editor.textCursor()
        cursor.select(QTextCursor.SelectionType.Document)
        editor.setTextCursor(cursor)

    def test_worker_comparison_uses_codex_capability_without_changing_lead(self):
        backend, conversation_id, chat, draft = self.create_chat()
        codex = {"id": "codex", "name": "Codex", "capabilities": ["workspace_files"]}
        backend.state["providers"].append(codex)
        backend.history[conversation_id][-1].update(
            parent="lead", worker_number=2, run="worker",
            text="Diff update\ndiff --git a/name b/name\n--- a/name\n+++ b/name\n@@ -1 +1 @@\n-a\n+b",
        )
        backend.workspace_file_page = self.fail
        chat.refresh()
        self.assertIsNone(chat._workspace_file_target())

        def inspect(dialog):
            self.choose_preview(dialog, "diff")
            dialog.files.setCurrentIndex(1)
            view = dialog.comparison
            self.assertFalse(view.isHidden())
            for stale in (False, True):
                read = Future()
                with patch("ui_main.begin_file_read", return_value=read) as begin:
                    view.open_button.click()
                    begin.assert_called_once()
                    self.assertEqual(begin.call_args.args[1], "name")
                if stale:
                    codex["capabilities"].clear()
                read.set_result(WorkspacePage("local contents", 0, 1, (12,)))
                view._finish()
                if stale:
                    self.assertEqual(view.text.toPlainText(), "")
                    self.assertIn("provider changed", view.status.text())
                else:
                    self.assertEqual(view.text.toPlainText(), "local contents")

        self.open_preview(chat, inspect)
        self.assertEqual(chat._conversation()["lead"], "fake")
        self.assertEqual(chat.composer.draft_text(), draft)
        self.assertEqual(backend.inspections, [])

    def test_diff_comparison_is_hidden_without_a_capable_codex_resolver(self):
        backend, conversation_id, chat, draft = self.create_chat()
        backend.history[conversation_id][-1]["text"] = (
            "Diff update\ndiff --git a/name b/name\n--- a/name\n+++ b/name\n@@ -1 +1 @@\n-a\n+b"
        )
        backend.state["providers"][0]["capabilities"].append("workspace_files")
        chat.refresh()

        def inspect(dialog):
            self.choose_preview(dialog, "diff")
            dialog.files.setCurrentIndex(1)
            self.assertTrue(dialog.comparison.isHidden())

        self.open_preview(chat, inspect)
        self.assertEqual(chat.composer.draft_text(), draft)
        self.assertEqual(backend.inspections, [])

    def test_quote_selected_plan_appends_title_and_exact_plain_text_without_sending(self):
        self.assert_quotes_selection("plan")

    def test_quote_selected_diff_appends_title_and_exact_plain_text_without_sending(self):
        self.assert_quotes_selection("diff")

    def assert_quotes_selection(self, kind):
        backend, conversation_id, chat, draft = self.create_chat()
        selected = {}

        def quote(dialog):
            preview, editor = self.choose_preview(dialog, kind)
            selected["title"] = preview.title
            selected["text"] = preview.body
            self.assertEqual(editor.document().toRawText().replace("\u2029", "\n"), preview.body)
            self.assertIn("<literal>", selected["text"])
            self.assertIn("notes\u00a0file.txt", selected["text"])
            self.select_all(editor)
            self.assertTrue(dialog.quote_button.isEnabled())
            dialog.quote_button.click()

        self.open_preview(chat, quote)
        expected = draft + "\n\n" + selected["title"] + "\n" + "\n".join(
            "> " + line for line in selected["text"].split("\n")
        )
        self.assertEqual(chat.composer.draft_text(), expected + "\n\n")
        self.assertEqual(backend.calls, [])
        self.assertEqual(backend.inspections, [])
        self.assertEqual(len(backend.history[conversation_id]), 2)

    def test_quote_is_disabled_without_selection_or_with_whitespace_only(self):
        backend, _, chat, draft = self.create_chat()

        def inspect(dialog):
            self.assertFalse(dialog.quote_button.isEnabled())
            for kind in ("plan", "diff"):
                with self.subTest(kind=kind):
                    _, editor = self.choose_preview(dialog, kind)
                    self.assertFalse(editor.textCursor().hasSelection())
                    self.assertFalse(dialog.quote_button.isEnabled())
                    cursor = editor.textCursor()
                    cursor.movePosition(QTextCursor.MoveOperation.End)
                    cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock, QTextCursor.MoveMode.KeepAnchor)
                    editor.setTextCursor(cursor)
                    self.assertTrue(cursor.hasSelection())
                    self.assertFalse(cursor.selectedText().strip())
                    self.assertFalse(dialog.quote_button.isEnabled())
                    dialog.quote_button.click()
            dialog.reject()

        self.open_preview(chat, inspect)
        self.assertEqual(chat.composer.toPlainText(), draft)
        self.assertEqual(backend.calls, [])

    def test_switching_preview_resets_selection_and_quote_eligibility(self):
        backend, _, chat, draft = self.create_chat()

        def inspect(dialog):
            for kind in ("plan", "diff", "plan"):
                _, editor = self.choose_preview(dialog, kind)
                self.assertFalse(editor.textCursor().hasSelection())
                self.assertFalse(dialog.quote_button.isEnabled())
                self.select_all(editor)
                self.assertTrue(editor.textCursor().hasSelection())
                self.assertTrue(dialog.quote_button.isEnabled())
            dialog.reject()

        self.open_preview(chat, inspect)
        self.assertEqual(chat.composer.toPlainText(), draft)
        self.assertEqual(backend.calls, [])

    def test_cancelling_with_selected_text_preserves_the_existing_draft(self):
        backend, conversation_id, chat, draft = self.create_chat()

        def cancel(dialog):
            _, editor = self.choose_preview(dialog, "diff")
            self.select_all(editor)
            self.assertTrue(dialog.quote_button.isEnabled())
            dialog.reject()

        self.open_preview(chat, cancel)
        self.assertEqual(chat.composer.toPlainText(), draft)
        conversation = next(row for row in backend.state["conversations"] if row["id"] == conversation_id)
        self.assertEqual(conversation["draft"], draft)
        self.assertEqual(backend.calls, [])


if __name__ == "__main__":
    unittest.main()
