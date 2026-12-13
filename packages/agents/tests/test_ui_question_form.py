"""Exercise multi-question review, exact answers, retry, and expiry."""

import sqlite3
import unittest
from unittest.mock import Mock

from test_ui_surfaces import QApplication, FakeBackend, QTimer, create_window

from PySide6.QtWidgets import QLabel, QScrollArea

from ui_composer import editor_text
from ui_question import QuestionDialog


class QuestionFormTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.chat_id = self.backend.create()
        self.fields = [
            {
                "id": "target",
                "header": "Workspace",
                "text": "Which workspace should I use?",
                "options": [
                    {"id": "current", "label": "Current workspace", "description": "Use the existing workspace."},
                    {"id": "other", "label": "Other workspace"},
                ],
            },
            {"id": "filename", "text": "What filename should I use?", "options": []},
        ]
        self.run = self.backend.add_run(
            self.chat_id, status="question", question_id="request-41", question_fields=self.fields,
        )
        self.chat = create_window(self.backend, "chat", self.chat_id)
        self.addCleanup(self.chat.close)
        self.chat.show()
        self.chat.run_panel.select_run(self.run["id"])
        self.backend.answer = Mock(side_effect=self._answer)

    def _answer(self, run_id, question_id, *, answers):
        self.run["status"] = "running"
        self.run["question_id"] = ""

    def open_form(self, action):
        results = {}

        def inspect_dialog():
            dialog = QApplication.activeModalWidget()
            try:
                results["dialog"] = isinstance(dialog, QuestionDialog)
                if results["dialog"]:
                    action(dialog, results)
            finally:
                if dialog is not None and QApplication.activeModalWidget() is dialog:
                    dialog.reject()

        QTimer.singleShot(0, inspect_dialog)
        self.chat.run_panel.answer_button.click()
        self.assertTrue(results.get("dialog"))
        return results

    def test_mixed_fields_send_one_ordered_response_and_preserve_nonbreaking_space(self):
        self.assertEqual(self.chat.run_panel.answer_button.text(), "Answer questions…")
        name = "notes\u00a0file.txt"

        def answer_form(dialog, results):
            choice, text = dialog.fields
            results["initially_disabled"] = not dialog.review_button.isEnabled()
            results["initial_choice"] = choice.choices.currentIndex()
            choice.choices.setCurrentIndex(0)
            results["description"] = choice.description.text()
            results["missing_text"] = not dialog.review_button.isEnabled()
            text.editor.setPlainText("é" * 2049)
            results["oversized"] = not dialog.review_button.isEnabled()
            text.editor.setPlainText(name)
            dialog.review_button.click()
            results["preview"] = editor_text(dialog.preview)
            results["dispatch_count_before_review"] = self.backend.answer.call_count
            choice.choices.setCurrentIndex(1)
            dialog.send_button.click()
            results["changed_choice_requires_review"] = dialog.pages.currentWidget() is dialog.entry
            results["dispatch_count_after_changed_choice"] = self.backend.answer.call_count
            choice.choices.setCurrentIndex(0)
            dialog.review_button.click()
            dialog.send_button.click()

        results = self.open_form(answer_form)
        self.assertTrue(results["initially_disabled"])
        self.assertEqual(results["initial_choice"], -1)
        self.assertEqual(results["description"], "Use the existing workspace.")
        self.assertTrue(results["missing_text"])
        self.assertTrue(results["oversized"])
        self.assertIn("Which workspace should I use?", results["preview"])
        self.assertIn("Current workspace", results["preview"])
        self.assertIn(name, results["preview"])
        self.assertEqual(results["dispatch_count_before_review"], 0)
        self.assertTrue(results["changed_choice_requires_review"])
        self.assertEqual(results["dispatch_count_after_changed_choice"], 0)
        self.backend.answer.assert_called_once_with(
            self.run["id"], "request-41", answers=[
                {"id": "target", "choice": "current"},
                {"id": "filename", "text": name},
            ],
        )
        self.assertNotIn(name, self.chat.transcript.toPlainText())
        self.assertEqual(self.chat.composer.draft_text(), "")
        self.assertFalse(self.chat.run_panel.answer_button.isVisible())

    def test_transient_write_failure_preserves_entire_review_for_retry(self):
        def answer_after_retry(run_id, question_id, *, answers):
            if self.backend.answer.call_count == 1:
                raise sqlite3.OperationalError("database is busy")
            self._answer(run_id, question_id, answers=answers)

        self.backend.answer.side_effect = answer_after_retry

        def retry(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(1)
            dialog.fields[1].editor.setPlainText("file name")
            dialog.review_button.click()
            original = editor_text(dialog.preview)
            dialog.send_button.click()
            results["review_unchanged"] = editor_text(dialog.preview) == original
            results["enabled"] = dialog.send_button.isEnabled()
            results["status"] = dialog.status.text()
            dialog.send_button.click()

        results = self.open_form(retry)
        self.assertTrue(results["review_unchanged"])
        self.assertTrue(results["enabled"])
        self.assertIn("Try sending them again", results["status"])
        self.assertEqual(self.backend.answer.call_count, 2)
        self.assertEqual(self.backend.answer.call_args_list[0], self.backend.answer.call_args_list[1])
        self.assertFalse(self.chat.run_panel.answer_button.isVisible())

    def test_replaced_request_clears_all_answers_and_blocks_submission(self):
        def replace_request(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(0)
            dialog.fields[1].editor.setPlainText("Discard this filename")
            dialog.review_button.click()
            self.run["question_id"] = "replacement-id"
            self.chat.refresh()
            results["choices"] = dialog.fields[0].choices.currentIndex()
            results["text"] = editor_text(dialog.fields[1].editor)
            results["review"] = editor_text(dialog.preview)
            results["send_disabled"] = not dialog.send_button.isEnabled()
            dialog.send_button.click()

        results = self.open_form(replace_request)
        self.assertEqual(results["choices"], -1)
        self.assertEqual(results["text"], "")
        self.assertEqual(results["review"], "")
        self.assertTrue(results["send_disabled"])
        self.backend.answer.assert_not_called()

    def test_eight_question_form_scrolls_and_review_later_clears_answers(self):
        self.run["question_fields"] = [
            {"id": f"field-{index}", "text": f"Provider question {index}", "options": []}
            for index in range(8)
        ]
        self.chat.refresh()

        def review_later(dialog, results):
            results["scrollable"] = isinstance(dialog.entry, QScrollArea) and dialog.entry.verticalScrollBar().maximum() > 0
            headings = [label.text() for label in dialog.findChildren(QLabel)]
            results["heading"] = "Fake provider · New conversation" in headings
            results["origin"] = f"Run {self.run['id']}" in headings
            for field in dialog.fields:
                field.editor.setPlainText("Unsaved field")
            dialog.review_button.click()

            def check_clear(_):
                results["fields_cleared"] = all(editor_text(field.editor) == "" for field in dialog.fields)
                results["review_cleared"] = editor_text(dialog.preview) == ""

            dialog.finished.connect(check_clear)
            dialog.reject()

        results = self.open_form(review_later)
        self.assertTrue(results["scrollable"])
        self.assertTrue(results["heading"])
        self.assertTrue(results["origin"])
        self.assertTrue(results["fields_cleared"])
        self.assertTrue(results["review_cleared"])
        self.backend.answer.assert_not_called()

    def _single_custom_field(self):
        first = self.fields[0]
        first["allow_other"] = True
        first["options"][1]["label"] = "Write your own answer"
        self.run["question_fields"] = [first]
        self.chat.refresh()

    def test_single_field_custom_text_needs_explicit_mode_and_sends_text_only(self):
        self._single_custom_field()
        self.assertEqual(self.chat.run_panel.answer_button.text(), "Answer question…")
        answer = "notes\u00a0file.txt"

        def custom_text(dialog, results):
            field = dialog.fields[0]
            results["defaults"] = field.choices.currentIndex(), field.custom_answer.isChecked()
            results["editor_hidden"] = field.editor.isHidden()
            field.choices.setCurrentIndex(1)
            results["provider_choice"] = field.selection()
            field.custom_answer.click()
            results["choice_disabled"] = not field.choices.isEnabled()
            results["choice_cleared"] = field.choices.currentIndex() == -1
            results["blank"] = not dialog.review_button.isEnabled()
            field.editor.setPlainText("é" * 2049)
            results["too_large"] = not dialog.review_button.isEnabled()
            field.editor.setPlainText("é" * 2048)
            results["at_limit"] = dialog.review_button.isEnabled()
            field.editor.setPlainText(answer)
            field.custom_answer.click()
            results["discarded"] = editor_text(field.editor) == ""
            results["no_choice_after_switch"] = not dialog.review_button.isEnabled()
            field.custom_answer.click()
            field.editor.setPlainText(answer)
            dialog.review_button.click()
            results["review"] = editor_text(dialog.preview)
            results["not_dispatched"] = not self.backend.answer.called
            dialog.send_button.click()

        results = self.open_form(custom_text)
        self.assertEqual(results["defaults"], (-1, False))
        self.assertTrue(results["editor_hidden"])
        self.assertEqual(results["provider_choice"], ("other", ""))
        self.assertTrue(results["choice_disabled"])
        self.assertTrue(results["choice_cleared"])
        self.assertTrue(results["blank"])
        self.assertTrue(results["too_large"])
        self.assertTrue(results["at_limit"])
        self.assertTrue(results["discarded"])
        self.assertTrue(results["no_choice_after_switch"])
        self.assertIn(f"Custom text answer\n{answer}", results["review"])
        self.assertTrue(results["not_dispatched"])
        self.backend.answer.assert_called_once_with(
            self.run["id"], "request-41", answers=[{"id": "target", "text": answer}],
        )

    def test_provider_option_with_custom_answer_label_still_sends_choice(self):
        self._single_custom_field()

        def provider_choice(dialog, results):
            field = dialog.fields[0]
            field.choices.setCurrentIndex(1)
            dialog.review_button.click()
            results["review"] = editor_text(dialog.preview)
            dialog.send_button.click()

        results = self.open_form(provider_choice)
        self.assertIn("Write your own answer", results["review"])
        self.assertNotIn("Custom text answer", results["review"])
        self.backend.answer.assert_called_once_with(
            self.run["id"], "request-41", answers=[{"id": "target", "choice": "other"}],
        )

    def test_expiry_clears_custom_choice_mode_and_text(self):
        self._single_custom_field()

        def expire(dialog, results):
            field = dialog.fields[0]
            field.custom_answer.click()
            field.editor.setPlainText("Discard this custom text")
            dialog.review_button.click()
            self.run["question_id"] = "replacement-id"
            self.chat.refresh()
            results["cleared"] = not field.custom_answer.isChecked() and editor_text(field.editor) == ""
            results["preview"] = editor_text(dialog.preview)
            results["send_disabled"] = not dialog.send_button.isEnabled()
            dialog.send_button.click()

        results = self.open_form(expire)
        self.assertTrue(results["cleared"])
        self.assertEqual(results["preview"], "")
        self.assertTrue(results["send_disabled"])
        self.backend.answer.assert_not_called()
