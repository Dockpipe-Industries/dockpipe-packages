"""Check cancellable text attachment reads and draft targeting."""

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
import unittest
from unittest.mock import patch

from test_ui_surfaces import QApplication, FakeBackend, QTest, QTimer, create_window

from PySide6.QtWidgets import QDialogButtonBox, QPlainTextEdit, QPushButton

from ui_composer import MAX_ATTACHMENT_BYTES, _read_attachment, review_file


class ComposerAttachmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.conversation = self.backend.create()
        self.chat = create_window(self.backend, "chat", self.conversation)
        self.addCleanup(self.chat.close)
        self.chat.show()
        self.composer = self.chat.composer
        self.composer.setPlainText("Original draft")

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "notes.txt"
        self.path.write_text("Reviewed context", encoding="utf-8")

    def _start_busy_reader(self):
        entered = Event()
        released = Event()
        workers = []

        def read(selected):
            workers.append(current_thread())
            entered.set()
            if not released.wait(3):
                raise OSError("Timed out waiting for test to release the read.")
            return _read_attachment(selected)

        def release_worker():
            released.set()
            for worker in workers:
                if worker is not current_thread():
                    worker.join(1)

        self.addCleanup(release_worker)
        reader = patch("ui_composer._read_attachment", side_effect=read)
        self.addCleanup(reader.stop)
        reader.start()
        return entered, release_worker, workers

    def _when_loading(self, entered, action):
        timer = QTimer(self.chat)
        timer.setInterval(5)
        self.addCleanup(timer.stop)

        def dispatch():
            if entered.is_set() and self.app.activeModalWidget() is not None:
                timer.stop()
                action()

        timer.timeout.connect(dispatch)
        timer.start()

    def test_cancel_releases_gui_and_blocks_extra_reads_until_first_exits(self):
        entered, release_worker, workers = self._start_busy_reader()
        cancelled = []

        def click_cancel():
            buttons = self.app.activeModalWidget().findChild(QDialogButtonBox)
            buttons.button(QDialogButtonBox.StandardButton.Cancel).click()
            cancelled.append(True)

        self._when_loading(entered, click_cancel)
        with (
            patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_composer.review_file", return_value=("notes.txt", "Reviewed context")) as preview,
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            self.composer.attach_file()
            self.assertEqual(cancelled, [True])
            self.assertEqual(len(workers), 1)
            self.assertIsNot(workers[0], current_thread())
            self.assertTrue(workers[0].is_alive())
            self.composer.attach_file()
            self.assertEqual(len(workers), 1)
            self.assertIn("previous attachment", warning.call_args.args[2])
            warning.assert_called_once()

            release_worker()
            QTest.qWait(40)
            preview.assert_not_called()
            self.assertEqual(self.composer.draft_text(), "Original draft")

            self.composer.attach_file()
            preview.assert_called_once_with(
                self.composer, "notes.txt", "Reviewed context"
            )
            self.assertEqual(self.composer.draft_text(), "Original draft\n\nnotes.txt\nReviewed context")

    def test_switching_chat_invalidates_a_pending_read_even_when_switching_back(self):
        entered, release_worker, workers = self._start_busy_reader()
        other = self.backend.create()
        selections = []

        def switch_chat():
            selections.append(self.chat._open_thread(other))
            selections.append(self.chat._open_thread(self.conversation))

        self._when_loading(entered, switch_chat)
        with (
            patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_composer.review_file") as preview,
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            self.composer.attach_file()
            self.assertEqual(selections, [True, True])
            self.assertTrue(workers[0].is_alive())
            release_worker()
            QTest.qWait(40)
            preview.assert_not_called()
            warning.assert_not_called()
            self.assertEqual(self.composer.draft_text(), "Original draft")

    def test_closing_chat_does_not_wait_for_a_pending_read(self):
        entered, release_worker, workers = self._start_busy_reader()
        self._when_loading(entered, self.chat.close)
        with (
            patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_composer.review_file") as preview,
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            self.composer.attach_file()
            self.assertFalse(self.chat.isVisible())
            self.assertTrue(workers[0].is_alive())
            release_worker()
            QTest.qWait(40)
            preview.assert_not_called()
            warning.assert_not_called()

    def test_early_accept_does_not_wait_for_the_attachment(self):
        entered, release_worker, workers = self._start_busy_reader()
        self._when_loading(entered, lambda: self.app.activeModalWidget().accept())
        with (
            patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_composer.review_file") as preview,
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            self.composer.attach_file()
            self.assertTrue(workers[0].is_alive())
            release_worker()
            QTest.qWait(40)
            preview.assert_not_called()
            warning.assert_not_called()
            self.assertEqual(self.composer.draft_text(), "Original draft")

    def test_preview_approval_for_previous_chat_cannot_modify_the_new_draft(self):
        other = self.backend.create()

        def switch_chat(*_args):
            self.assertTrue(self.chat._open_thread(other))
            return "notes.txt#L1", "Reviewed"

        with (
            patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_composer.review_file", side_effect=switch_chat) as preview,
        ):
            self.composer.attach_file()
            preview.assert_called_once()
        self.assertEqual(self.chat.conversation_id, other)
        self.assertEqual(self.composer.draft_text(), "")

    def test_file_preview_distinguishes_selection_whole_file_and_cancel(self):
        contents = "private\r\nchoose 🐈\u00a0here\r\nprivate"
        for action, expected in (
            ("Add selection to draft", ("notes.txt#L2", "🐈\u00a0here")),
            ("Add whole file to draft", ("notes.txt", contents.replace("\r\n", "\n"))),
            ("Cancel", None),
        ):
            with self.subTest(action=action):
                initial = []

                def select():
                    dialog = self.app.activeModalWidget()
                    try:
                        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
                        editor = dialog.findChild(QPlainTextEdit)
                        initial.append(buttons["Add selection to draft"].isEnabled())
                        cursor = editor.textCursor()
                        cursor.setPosition(editor.document().findBlockByNumber(1).position() + len("choose "))
                        cursor.movePosition(cursor.MoveOperation.EndOfBlock, cursor.MoveMode.KeepAnchor)
                        editor.setTextCursor(cursor)
                        buttons[action].click()
                    finally:
                        if dialog.isVisible():
                            dialog.reject()

                QTimer.singleShot(0, select)
                result = review_file(self.composer, "notes.txt", contents)
                self.assertEqual(initial, [False])
                self.assertEqual(result, expected)
                self.assertEqual(self.backend.calls, [])

    def test_invalid_data_is_rejected_before_preview(self):
        cases = (
            (b"a" * (MAX_ATTACHMENT_BYTES + 1), "32 KiB"),
            (b"\xff", "UTF-8"),
            (b"text\0", "text file"),
        )
        for data, reason in cases:
            with self.subTest(reason=reason):
                self.path.write_bytes(data)
                with (
                    patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
                    patch("ui_composer.review_file") as preview,
                    patch("ui_composer.QMessageBox.warning") as warning,
                ):
                    self.composer.attach_file()
                    preview.assert_not_called()
                    warning.assert_called_once()
                    self.assertIn(reason, warning.call_args.args[2])
                self.assertEqual(self.composer.draft_text(), "Original draft")

    def test_regular_file_and_byte_limit_checked_before_preview(self):
        exact_limit = "é" * (MAX_ATTACHMENT_BYTES // 2)
        self.path.write_bytes(exact_limit.encode("utf-8"))
        with (
            patch(
                "ui_composer.QFileDialog.getOpenFileName",
                side_effect=[(str(self.path.parent), ""), (str(self.path), "")],
            ),
            patch("ui_composer.review_file", return_value=None) as preview,
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            self.composer.attach_file()
            preview.assert_not_called()
            warning.assert_called_once_with(self.composer, "Could not attach file", "Select a regular text file.")
            self.composer.attach_file()
            preview.assert_called_once_with(
                self.composer, "notes.txt", exact_limit
            )
        self.assertEqual(self.composer.draft_text(), "Original draft")

    def test_unexpected_read_error_stays_in_the_attachment_warning(self):
        with (
            patch("ui_composer.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_composer._read_attachment", side_effect=RuntimeError("private details")),
            patch("ui_composer.review_file") as preview,
            patch("ui_composer.QMessageBox.warning") as warning,
        ):
            self.composer.attach_file()
            preview.assert_not_called()
            warning.assert_called_once_with(
                self.composer, "Could not attach file", "The selected attachment could not be read."
            )
