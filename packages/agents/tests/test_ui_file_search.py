"""Exercise explicit provider file search and draft-safe context insertion."""

from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, QTest, Qt, create_window

from backend import MAX_PROMPT


class WorkspaceFileSearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.chat_id = self.backend.create()
        self.provider = self.backend.state["providers"][0]
        self.provider["capabilities"].append("workspace_files")
        self.backend.inspect = Mock(side_effect=lambda *args, **kwargs: Future())
        self.backend.workspace_file_text = Mock(return_value="<b>Literal file text</b>\r\nSecond line")
        self.chat = create_window(self.backend, "chat", self.chat_id)
        self.addCleanup(self.chat.close)
        self.chat.show()

    def open_dialog(self):
        self.chat.find_workspace_file.trigger()
        dialog = self.chat._file_search
        self.assertIsNotNone(dialog)
        self.assertTrue(dialog.isVisible())
        return dialog

    def load_paths(self, dialog, paths):
        dialog.query.setText("readme")
        dialog.search_button.click()
        pending = dialog._future
        self.assertIsNotNone(pending)
        pending.set_result([{"id": str(index), "text": path} for index, path in enumerate(paths)])
        dialog.poll_result()

    def test_path_insertion_reads_no_file_and_preserves_existing_draft(self):
        self.chat.composer.setPlainText("Original draft")
        dialog = self.open_dialog()
        self.backend.inspect.assert_not_called()
        self.backend.workspace_file_text.assert_not_called()
        self.load_paths(dialog, ["docs/README.md", "README.md"])
        self.backend.inspect.assert_called_once_with("fake", "workspace_files", search="readme")
        self.assertEqual(dialog.results.item(0).text(), "docs/README.md")
        self.assertEqual(dialog.results.item(1).text(), "README.md")
        self.backend.workspace_file_text.assert_not_called()
        dialog.path_button.click()
        self.backend.workspace_file_text.assert_not_called()
        self.assertEqual(self.chat.composer.toPlainText(), "Original draft\n\ndocs/README.md")
        self.assertIsNone(self.chat._file_search)
        self.assertEqual(dialog.results.count(), 0)
        self.assertEqual(dialog.query.text(), "")
        self.assertEqual(self.backend.calls, [])

    def test_text_is_read_only_after_preview_and_attached_only_on_confirmation(self):
        dialog = self.open_dialog()
        self.load_paths(dialog, ["docs/README.md", "README.md"])
        self.assertFalse(dialog.attach_button.isVisible())
        dialog.preview_button.click()
        self.backend.workspace_file_text.assert_called_once_with("docs/README.md")
        self.assertTrue(dialog.preview.isReadOnly())
        self.assertEqual(dialog.preview.toPlainText(), "<b>Literal file text</b>\nSecond line")
        self.assertEqual(self.chat.composer.toPlainText(), "")
        dialog.results.setCurrentRow(1)
        self.assertFalse(dialog.attach_button.isVisible())
        self.assertEqual(dialog.preview.toPlainText(), "")
        dialog.preview_button.click()
        self.backend.workspace_file_text.assert_called_with("README.md")
        dialog.attach_button.click()
        self.assertEqual(self.chat.composer.toPlainText(), "README.md\n<b>Literal file text</b>\nSecond line")
        self.assertIsNone(self.chat._file_search)
        self.assertEqual(dialog.preview.toPlainText(), "")

    def test_excerpt_copies_only_reviewed_range_and_preserves_draft(self):
        self.chat.composer.setPlainText("Please explain")
        dialog = self.open_dialog()
        self.load_paths(dialog, ["docs/a.txt", "docs/b.txt"])
        self.backend.workspace_file_text.return_value = "omit 🐈\r\nfirst\r\nsecond\r\nnot shared"
        dialog.preview_button.click()
        self.assertFalse(dialog.selection_button.isEnabled())
        cursor = dialog.preview.textCursor()
        document = dialog.preview.document()
        cursor.setPosition(document.findBlockByNumber(3).position())
        cursor.setPosition(document.findBlockByNumber(1).position(), cursor.MoveMode.KeepAnchor)
        dialog.preview.setTextCursor(cursor)
        self.backend.workspace_file_text.return_value = "changed on disk"
        dialog.selection_button.click()
        self.assertEqual(self.chat.composer.draft_text(), "Please explain\n\ndocs/a.txt#L2-L3\nfirst\nsecond\n")
        self.backend.workspace_file_text.assert_called_once_with("docs/a.txt")
        self.assertEqual(self.backend.calls, [])

    def test_excerpt_cannot_follow_a_new_path_or_replace_a_changed_draft(self):
        dialog = self.open_dialog()
        self.load_paths(dialog, ["a.txt", "b.txt"])
        dialog.preview_button.click()
        dialog.preview.selectAll()
        self.assertTrue(dialog.selection_button.isEnabled())
        dialog.results.setCurrentRow(1)
        self.assertFalse(dialog.selection_button.isVisible())
        dialog.preview_button.click()
        self.assertFalse(dialog.selection_button.isEnabled())
        dialog.preview.selectAll()
        self.chat.composer.setPlainText("Changed")
        dialog.selection_button.click()
        self.assertIn("draft changed", dialog.status.text())
        self.assertEqual(self.chat.composer.draft_text(), "Changed")
        self.assertEqual(self.backend.calls, [])

    def test_preview_rejects_stale_draft_and_checks_total_utf8_budget(self):
        self.chat.composer.setPlainText("Original draft")
        dialog = self.open_dialog()
        self.load_paths(dialog, ["README.md"])
        dialog.preview_button.click()
        self.chat.composer.setPlainText("New draft")
        dialog.attach_button.click()
        self.assertEqual(self.chat.composer.toPlainText(), "New draft")
        self.assertIn("draft changed", dialog.status.text())
        dialog.reject()

        near_limit = "é" * ((MAX_PROMPT - 4) // 2)
        self.chat.composer.setPlainText(near_limit)
        dialog = self.open_dialog()
        self.load_paths(dialog, ["README.md"])
        dialog.path_button.click()
        self.assertEqual(self.chat.composer.toPlainText(), near_limit)
        self.assertIn("UTF-8 bytes", dialog.status.text())
        self.assertTrue(dialog.isVisible())

    def test_query_change_and_dashboard_switch_discard_pending_results(self):
        dialog = self.open_dialog()
        dialog.query.setText("readme")
        QTest.keyClick(dialog.query, Qt.Key.Key_Return)
        stale = dialog._future
        stale.set_running_or_notify_cancel()
        dialog.query.setText("news")
        dialog.search_button.click()
        current = dialog._future
        stale.set_result([{"id": "old", "text": "old/README.md"}])
        dialog.poll_result()
        self.assertEqual(dialog.results.count(), 0)

        other = self.backend.create()
        self.backend.focus(other)
        self.chat.refresh()
        self.assertTrue(current.cancelled())
        self.assertIsNone(self.chat._file_search)
        self.assertEqual(self.chat.conversation_id, other)
        self.assertFalse(dialog.isVisible())

    def test_insert_rechecks_dashboard_link_and_capability_before_mutating(self):
        dialog = self.open_dialog()
        self.load_paths(dialog, ["README.md"])
        dialog.preview_button.click()
        other = self.backend.create()
        self.backend.focus(other)
        dialog.attach_button.click()
        self.assertEqual(self.chat.conversation_id, other)
        self.assertEqual(self.chat.composer.toPlainText(), "")
        self.assertIsNone(self.chat._file_search)

        dialog = self.open_dialog()
        self.load_paths(dialog, ["README.md"])
        self.provider["capabilities"].remove("workspace_files")
        dialog.path_button.click()
        self.assertFalse(self.chat.find_workspace_file.isVisible())
        self.assertIsNone(self.chat._file_search)
        self.assertEqual(self.chat.composer.toPlainText(), "")

    def test_queries_are_bounded_and_backend_errors_are_redacted(self):
        dialog = self.open_dialog()
        dialog.search_button.click()
        dialog.query.setText("é" * 129)
        dialog.search_button.click()
        self.backend.inspect.assert_not_called()
        self.assertIn("256 UTF-8 bytes", dialog.status.text())
        dialog.query.setText("é" * 128)
        dialog.search_button.click()
        dialog._future.set_exception(ValueError("private provider diagnostics"))
        dialog.poll_result()
        self.assertIn("Could not search", dialog.status.text())
        self.assertNotIn("private provider diagnostics", dialog.status.text())
        self.backend.workspace_file_text.assert_not_called()

    def test_path_whitespace_survives_review_and_send(self):
        self.provider["capabilities"].append("read_only")
        self.chat.refresh()
        path = " notes\u00a0file.txt "
        for button in (self.chat.send, self.chat.send_read_only):
            if button is self.chat.send_read_only:
                self.backend.state["active_writer"] = "other"
                self.chat.refresh()
            dialog = self.open_dialog()
            self.load_paths(dialog, [path])
            dialog.path_button.click()
            with patch("ui_main.confirm_text", return_value=True) as review:
                button.click()
            if button is self.chat.send_read_only:
                self.assertEqual(review.call_args.args[3], path)
            self.assertEqual(self.backend.calls[-1][1], path)
        self.assertEqual(len(self.backend.calls), 2)

    def test_context_insertion_validates_entire_draft_before_editing(self):

        composer = self.chat.composer
        original = "é" * ((MAX_PROMPT - 10) // 2)
        composer.setPlainText(original)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "notes.txt"
            path.write_bytes(b"a" * 32)
            with (
                patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(path), "")),
                patch("ui_composer.review_file", return_value=("notes.txt", "a" * 32)),
                patch("ui_composer.QMessageBox.warning") as warning,
            ):
                composer.attach_file()
                warning.assert_called_once()
                self.assertEqual(composer.draft_text(), original)
        with (
            patch("ui_composer.request_context", return_value="é"),
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            composer.add_context()
            warning.assert_called_once()
            self.assertEqual(composer.draft_text(), original)
        composer.setPlainText(original[:-1])
        composer.append_context("Context", "é")
        self.assertEqual(len(composer.draft_text().encode("utf-8")), MAX_PROMPT)

    def test_pasted_context_preserves_nonbreaking_spaces_only_on_accept(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPlainTextEdit

        composer = self.chat.composer
        composer.setPlainText("Original")

        def fill_context(accept):
            dialog = QApplication.activeModalWidget()
            dialog.findChild(QPlainTextEdit).setPlainText("notes\u00a0file.txt")
            if accept:
                dialog.accept()
            else:
                dialog.reject()

        QTimer.singleShot(0, lambda: fill_context(False))
        composer.add_context()
        self.assertEqual(composer.draft_text(), "Original")
        QTimer.singleShot(0, lambda: fill_context(True))
        composer.add_context()
        self.assertEqual(composer.draft_text(), "Original\n\nContext\nnotes\u00a0file.txt")

    def test_crlf_counts_as_one_byte_before_context_insertion(self):
        composer = self.chat.composer
        original = "a" * (MAX_PROMPT - 14)
        composer.setPlainText(original)
        with self.assertRaises(ValueError):
            composer.append_context("notes.txt", "ab\r\n")
        self.assertEqual(composer.draft_text(), original)
        composer.append_context("notes.txt", "a\r\n")
        self.assertEqual(composer.draft_text(), original + "\n\nnotes.txt\na\n")
