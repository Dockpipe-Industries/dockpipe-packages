"""Exercise multi-question review, exact answers, retry, and expiry."""

import sqlite3
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, QTimer, create_window

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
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

    def _answer(self, run_id, question_id, *, answers, expected_revision):
        self.assertEqual(expected_revision, self.run.get("status_revision", 0))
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

    def test_inspect_hidden_answers_without_changing_the_reviewed_text(self):
        text = " name\u00a0with\tspaces \n\\u200B\u200b\U000e0001  "

        def inspect(dialog, results):
            choice, filename = dialog.fields
            choice.choices.setCurrentIndex(0)
            filename.editor.setPlainText(text)
            dialog.review_button.click()
            results["original"] = editor_text(dialog.preview)
            results["available"] = dialog.show_hidden.isVisible()
            dialog.show_hidden.click()
            results["escaped"] = editor_text(dialog.preview)
            results["status"] = dialog.status.text()
            dialog.show_hidden.click()
            results["restored"] = editor_text(dialog.preview)
            dialog.show_hidden.click()
            dialog.send_button.click()

        results = self.open_form(inspect)
        self.assertTrue(results["available"])
        self.assertIn("display only", results["status"])
        self.assertTrue(results["original"].endswith(text))
        self.assertEqual(results["restored"], results["original"])
        self.assertTrue(results["escaped"].endswith(
            r"\u0020name\u00A0with\u0009spaces\u0020" + "\n" + r"\\u200B\u200B\U000E0001\u0020\u0020"
        ))
        self.backend.answer.assert_called_once_with(
            self.run["id"], "request-41", expected_revision=0, answers=[
                {"id": "target", "choice": "current"},
                {"id": "filename", "text": text},
            ],
        )

    def test_back_and_expiry_discard_both_versions_of_the_answer_preview(self):
        def inspect(dialog, results):
            choice, filename = dialog.fields
            choice.choices.setCurrentIndex(0)
            filename.editor.setPlainText(" private\\file ")
            dialog.review_button.click()
            dialog.show_hidden.click()
            results["edge_only"] = editor_text(dialog.preview)
            dialog.back_button.click()
            results["back"] = (dialog._review_text, dialog._escaped_text, editor_text(dialog.preview))
            filename.editor.setPlainText("public")
            dialog.review_button.click()
            results["ordinary"] = (dialog.show_hidden.isHidden(), dialog.show_hidden.isChecked())
            dialog.back_button.click()
            filename.editor.setPlainText("private\tfile")
            dialog.review_button.click()
            dialog.show_hidden.click()
            dialog.expire()
            dialog.show_hidden.click()
            results["expired"] = (dialog._review_text, dialog._escaped_text, editor_text(dialog.preview))
            results["disabled"] = not dialog.send_button.isEnabled()

        results = self.open_form(inspect)
        self.assertTrue(results["edge_only"].endswith(r"\u0020private\\file\u0020"))
        self.assertEqual(results["ordinary"], (True, False))
        self.assertEqual(results["back"], ("", "", ""))
        self.assertEqual(results["expired"], ("", "", ""))
        self.assertTrue(results["disabled"])
        self.backend.answer.assert_not_called()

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
            self.run["id"], "request-41", expected_revision=0, answers=[
                {"id": "target", "choice": "current"},
                {"id": "filename", "text": name},
            ],
        )
        self.assertNotIn(name, self.chat.transcript.toPlainText())
        self.assertEqual(self.chat.composer.draft_text(), "")
        self.assertFalse(self.chat.run_panel.answer_button.isVisible())

    def test_changed_prompt_before_poll_cannot_receive_the_original_answer(self):
        def change(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(0)
            dialog.fields[1].editor.setPlainText("private filename")
            dialog.review_button.click()
            self.fields[1]["text"] = "A different question"
            dialog.send_button.click()
            results["preview"] = editor_text(dialog.preview)
            results["disabled"] = not dialog.send_button.isEnabled()

        results = self.open_form(change)
        self.backend.answer.assert_not_called()
        self.assertEqual(results["preview"], "")
        self.assertTrue(results["disabled"])

    def test_relabelled_choice_expires_review_even_with_the_same_request_id(self):
        def relabel(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(0)
            dialog.fields[1].editor.setPlainText("draft.txt")
            dialog.review_button.click()
            self.fields[0]["options"][0]["label"] = "Different workspace"
            self.chat.refresh()
            results["text"] = editor_text(dialog.fields[1].editor)
            results["disabled"] = not dialog.send_button.isEnabled()
            dialog.send_button.click()

        results = self.open_form(relabel)
        self.backend.answer.assert_not_called()
        self.assertTrue(results["disabled"])
        self.assertEqual(results["text"], "")

    def test_failed_refresh_holds_review_until_verified_and_never_sends_automatically(self):
        def retry(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(0)
            dialog.fields[1].editor.setPlainText("draft.txt")
            dialog.review_button.click()
            with patch.object(self.backend, "snapshot", side_effect=sqlite3.OperationalError("busy")):
                self.chat.refresh()
            results["paused"] = not dialog.send_button.isEnabled()
            results["notice"] = dialog.status.text()
            self.chat.refresh()
            results["preview"] = editor_text(dialog.preview)
            results["ready"] = dialog.send_button.isEnabled()
            results["calls"] = self.backend.answer.call_count
            dialog.send_button.click()

        results = self.open_form(retry)
        self.assertTrue(results["paused"])
        self.assertIn("verify", results["notice"])
        self.assertIn("draft.txt", results["preview"])
        self.assertTrue(results["ready"])
        self.assertEqual(results["calls"], 0)
        self.assertEqual(self.backend.answer.call_count, 1)

    def test_transient_write_failure_preserves_entire_review_for_retry(self):
        def answer_after_retry(run_id, question_id, *, answers, expected_revision):
            if self.backend.answer.call_count == 1:
                raise sqlite3.OperationalError("database is busy")
            self._answer(run_id, question_id, answers=answers, expected_revision=expected_revision)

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

    def test_revision_change_before_send_discards_even_an_identical_form(self):
        def replace_before_send(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(1)
            dialog.fields[1].editor.setPlainText("Not for the next request")
            dialog.review_button.click()
            results["enabled"] = dialog.send_button.isEnabled()
            self.run["status_revision"] += 2
            dialog.send_button.click()
            results["expired"] = dialog.question_body.isHidden()
            results["text"] = editor_text(dialog.fields[1].editor)
            results["preview"] = editor_text(dialog.preview)

        results = self.open_form(replace_before_send)
        self.assertTrue(results["enabled"])
        self.backend.answer.assert_not_called()
        self.assertTrue(results["expired"])
        self.assertEqual(results["text"], "")
        self.assertEqual(results["preview"], "")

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

    def test_expiry_clears_visible_questions_and_options_without_changing_the_run(self):
        def withdraw(dialog, results):
            choice = dialog.fields[0]
            choice.choices.setCurrentIndex(0)
            dialog.fields[1].editor.setPlainText("Pending answer")
            dialog.suspend()
            results["preserved"] = (
                choice.choices.currentIndex() == 0
                and editor_text(dialog.fields[1].editor) == "Pending answer"
            )
            self.run["status"] = "cancelled"
            self.chat.refresh()
            results["hidden"] = dialog.question_body.isHidden()
            results["remaining"] = [label.text() for label in dialog.entry.findChildren(QLabel)]
            results["choices"] = choice.choices.count()
            results["prompt"] = choice.prompt
            results["answer"] = editor_text(dialog.fields[1].editor)
            results["dismiss"] = dialog.dismiss_button.text()
            results["attributes"] = (choice.choices.accessibleName(), dialog.fields[1].editor.accessibleName())

        results = self.open_form(withdraw)
        self.assertTrue(results["preserved"])
        self.assertTrue(results["hidden"])
        self.assertNotIn("Workspace", results["remaining"])
        self.assertNotIn("Which workspace should I use?", results["remaining"])
        self.assertEqual(results["choices"], 0)
        self.assertEqual(results["prompt"], "")
        self.assertEqual(results["answer"], "")
        self.assertEqual(results["dismiss"], "Close")
        self.assertEqual(results["attributes"], ("", ""))
        self.assertEqual(self.fields[0]["options"][0]["label"], "Current workspace")
        self.backend.answer.assert_not_called()

    def test_enter_on_choice_keeps_the_unsubmitted_form_open(self):
        def enter_on_choice(dialog, results):
            choice, text = dialog.fields
            text.editor.setPlainText("Keep this draft")
            choice.choices.setCurrentIndex(0)
            choice.choices.setFocus()
            QTest.keyClick(choice.choices, Qt.Key.Key_Return)
            results["open"] = dialog.isVisible()
            results["text"] = editor_text(text.editor)
            results["editing"] = dialog.pages.currentWidget() is dialog.entry

        results = self.open_form(enter_on_choice)
        self.assertTrue(results["open"])
        self.assertTrue(results["editing"])
        self.assertEqual(results["text"], "Keep this draft")
        self.backend.answer.assert_not_called()

    def test_keyboard_reviews_and_sends_without_appending_tabs_to_answers(self):
        def navigate(dialog, results):
            choice, text = dialog.fields
            choice.choices.setFocus()
            QTest.keyClick(choice.choices, Qt.Key.Key_Down)
            QTest.keyClick(choice.choices, Qt.Key.Key_Tab)
            results["text"] = dialog.focusWidget() is text.editor
            QTest.keyClicks(text.editor, "notes.txt")
            QTest.keyClick(text.editor, Qt.Key.Key_Tab)
            results["answer"] = editor_text(text.editor)
            results["review"] = dialog.focusWidget() is dialog.review_button
            if not results["review"]:
                return
            QTest.keyClick(dialog.review_button, Qt.Key.Key_Space)
            results["preview"] = dialog.focusWidget() is dialog.preview
            QTest.keyClick(dialog.preview, Qt.Key.Key_Return)
            results["pending"] = self.backend.answer.call_count == 0 and dialog.isVisible()
            QTest.keyClick(dialog.preview, Qt.Key.Key_Tab)
            results["back"] = dialog.focusWidget() is dialog.back_button
            QTest.keyClick(dialog.back_button, Qt.Key.Key_Tab)
            results["send"] = dialog.focusWidget() is dialog.send_button
            if results["send"]:
                QTest.keyClick(dialog.send_button, Qt.Key.Key_Space)

        results = self.open_form(navigate)
        self.assertEqual(results["answer"], "notes.txt")
        for step in ("text", "review", "preview", "pending", "back", "send"):
            self.assertTrue(results[step], step)
        self.backend.answer.assert_called_once_with(
            self.run["id"], "request-41", expected_revision=0, answers=[
                {"id": "target", "choice": "current"},
                {"id": "filename", "text": "notes.txt"},
            ],
        )

    def test_single_text_answer_preview_does_not_default_to_send(self):
        self.run.pop("question_fields")
        self.run.update(question_text="Which notes?", question_options=[])
        self.chat.refresh()

        def navigate(dialog, results):
            dialog.editor.setFocus()
            QTest.keyClicks(dialog.editor, "Line one")
            QTest.keyClick(dialog.editor, Qt.Key.Key_Return)
            QTest.keyClicks(dialog.editor, "Line two")
            QTest.keyClick(dialog.editor, Qt.Key.Key_Tab)
            results["review"] = dialog.focusWidget() is dialog.review_button
            QTest.keyClick(dialog.review_button, Qt.Key.Key_Space)
            results["preview"] = editor_text(dialog.preview)
            results["default"] = dialog.send_button.isDefault()
            QTest.keyClick(dialog.preview, Qt.Key.Key_Enter)
            results["open"] = dialog.isVisible()

        results = self.open_form(navigate)
        self.assertTrue(results["review"])
        self.assertEqual(results["preview"], "Line one\nLine two")
        self.assertFalse(results["default"])
        self.assertTrue(results["open"])
        self.backend.answer.assert_not_called()

    def test_custom_answer_keyboard_navigation_and_expiry_clear_the_private_header(self):
        self.run["question_fields"] = [dict(self.fields[0], allow_other=True, header="Private planning notes")]
        self.chat.refresh()

        def navigate(dialog, results):
            field = dialog.fields[0]
            QTest.keyClick(field.custom_answer, Qt.Key.Key_Space)
            QTest.keyClicks(field.editor, "Alternative")
            QTest.keyClick(field.editor, Qt.Key.Key_Backtab)
            results["back"] = dialog.focusWidget() is field.custom_answer
            results["text"] = editor_text(field.editor)
            dialog.expire()
            results["cleared"] = editor_text(field.editor)
            results["name"] = field.custom_answer.accessibleName()

        results = self.open_form(navigate)
        self.assertEqual(results["name"], "")
        self.assertEqual(results["cleared"], "")
        self.assertEqual(results["text"], "Alternative")
        self.assertTrue(results["back"])
        self.backend.answer.assert_not_called()

    def test_first_incomplete_scrolls_to_invalid_answer_and_never_submits(self):
        self.run["question_fields"] = [
            {"id": f"field-{index}", "text": f"Provider question {index}", "options": []}
            for index in range(8)
        ]
        self.chat.refresh()

        def navigate(dialog, results):
            for field in dialog.fields[:-1]:
                field.editor.setPlainText("Ready")
            dialog.fields[6].editor.setPlainText("é" * 2049)
            dialog.incomplete_button.click()
            results["first"] = dialog.focusWidget() is dialog.fields[6].editor
            results["scroll"] = dialog.entry.verticalScrollBar().value()
            dialog.fields[6].editor.setPlainText("Fixed")
            dialog.incomplete_button.click()
            results["second"] = dialog.focusWidget() is dialog.fields[7].editor
            dialog.fields[7].editor.setPlainText("Done")
            results["complete"] = dialog.incomplete_button.isHidden() and dialog.review_button.isEnabled()
            dialog.fields[2].editor.clear()
            results["again"] = not dialog.incomplete_button.isHidden()
            dialog.expire()
            results["expired"] = dialog.incomplete_button.isHidden() and dialog.defer_notice.isHidden()

        results = self.open_form(navigate)
        self.assertTrue(results["first"])
        self.assertGreater(results["scroll"], 0)
        self.assertTrue(results["second"])
        self.assertTrue(results["complete"])
        self.assertTrue(results["again"])
        self.assertTrue(results["expired"])
        self.backend.answer.assert_not_called()

    def test_long_question_id_can_be_inspected_without_losing_an_answer(self):
        self.run.update(parent="b" * 32, worker_number=3, question_id="q" * 512)
        dialog = QuestionDialog("Codex", "W" * 200, self.run, self.chat)
        self.addCleanup(dialog.close)
        dialog.resize(480, 580)
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.width(), 480)
        self.assertTrue(dialog.heading.toPlainText().startswith("Codex · Worker 3"))
        self.assertTrue(dialog.origin.toPlainText().endswith(self.run["question_id"]))
        self.assertEqual(dialog.origin.horizontalScrollBar().maximum(), 0)
        editor = dialog.fields[1].editor
        editor.setPlainText("local notes")
        dialog.origin.setFocus()
        QTest.keyClick(dialog.origin, Qt.Key.Key_PageDown)
        self.assertGreater(dialog.origin.verticalScrollBar().value(), 0)
        self.assertEqual(editor_text(editor), "local notes")
        self.assertTrue(dialog.dismiss_button.isVisibleTo(dialog))
        self.backend.answer.assert_not_called()

    def test_eight_question_form_scrolls_and_review_later_clears_answers(self):
        self.run["question_fields"] = [
            {"id": f"field-{index}", "text": f"Provider question {index}", "options": []}
            for index in range(8)
        ]
        self.chat.refresh()

        def review_later(dialog, results):
            results["scrollable"] = isinstance(dialog.entry, QScrollArea) and dialog.entry.verticalScrollBar().maximum() > 0
            results["heading"] = dialog.heading.toPlainText() == "Fake provider · New conversation"
            origin = f"Conversation {self.chat_id}\nRun {self.run['id']}\nRequest request-41"
            results["origin"] = dialog.origin.toPlainText() == origin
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
            self.run["id"], "request-41", expected_revision=0, answers=[{"id": "target", "text": answer}],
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
            self.run["id"], "request-41", expected_revision=0, answers=[{"id": "target", "choice": "other"}],
        )

    def test_failed_send_time_lookup_requires_a_fresh_check_and_another_click(self):
        def retry(dialog, results):
            dialog.fields[0].choices.setCurrentIndex(0)
            dialog.fields[1].editor.setPlainText("draft.txt")
            dialog.review_button.click()
            with patch.object(self.backend, "selected_run", side_effect=sqlite3.OperationalError("busy")):
                dialog.send_button.click()
            results["paused"] = not dialog.send_button.isEnabled()
            self.chat.refresh()
            results["count"] = self.backend.answer.call_count
            dialog.send_button.click()

        results = self.open_form(retry)
        self.assertTrue(results["paused"])
        self.assertEqual(results["count"], 0)
        self.assertEqual(self.backend.answer.call_count, 1)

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
