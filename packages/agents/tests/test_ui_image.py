"""Verify image preparation and reviewed, single-lead dispatch."""

import base64
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

try:
    from PySide6.QtCore import QMimeData, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtGui import QColor, QImage, QPixmap
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QPlainTextEdit, QPushButton, QTabWidget
    from PySide6.QtWidgets import QTextEdit
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("PySide6 is required for Qt surface tests.") from error

from backend import ImageSendTarget, ImageSteerTarget, ReviewHistory
from test_ui_surfaces import FakeBackend
from ui_image import ImagePreview, MAX_IMAGE_BYTES, PNG_SIGNATURE, confirm_image, confirm_images, load_image, load_images
from ui_main import ConversationWindow


class ImageInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "selected.png"

    def save_image(self, path, image_format):
        image = QImage(18, 12, QImage.Format.Format_RGBA8888)
        image.fill(QColor("#1d565e"))
        image.setText("Description", "private source metadata")
        self.assertTrue(image.save(str(path), image_format))

    def test_load_image_uses_encoded_content_and_removes_metadata(self):
        self.save_image(self.path, "PNG")
        self.assertIn(b"private source metadata", self.path.read_bytes())
        result = load_image(self.path)
        self.assertNotIn(b"private source metadata", result.data)
        self.assertEqual(result.media_subtype, "png")
        image = QImage.fromData(result.data)
        self.assertFalse(image.isNull())
        self.assertEqual(image.pixelColor(0, 0), QColor("#1d565e"))
        self.assertEqual((image.width(), image.height()), (18, 12))

        self.save_image(self.path, "JPEG")
        jpeg = load_image(self.path)
        self.assertEqual(jpeg.media_subtype, "jpeg")
        self.assertTrue(jpeg.data_url.startswith("data:image/jpeg;base64,"))
        self.assertFalse(QImage.fromData(jpeg.data).textKeys())

    def test_reject_input_over_byte_or_dimension_limit(self):
        self.path.write_bytes(b"x" * (MAX_IMAGE_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "512 KiB"):
            load_image(self.path)

        oversized = QImage(4097, 1, QImage.Format.Format_RGBA8888)
        oversized.fill(QColor("#1d565e"))
        self.assertTrue(oversized.save(str(self.path), "PNG"))
        with self.assertRaisesRegex(ValueError, "4096"):
            load_image(self.path)

    def test_preview_shows_exact_prompt_and_image_and_defaults_to_cancel(self):
        self.save_image(self.path, "PNG")
        attachment = load_image(self.path)
        target = ImageSendTarget(
            "chat", "fake", "  Describe this image  ", "", "", True,
            ReviewHistory("chat", "fake", "existing-thread", "run"), True,
            Path("/sample/\u200bname\nfolder"), Path("/history/provider-fake"),
        )
        seen = []

        def inspect_dialog():
            dialog = self.app.activeModalWidget()
            try:
                labels = dialog.findChildren(QLabel)
                workspace = dialog.findChild(QTextEdit)
                seen.append((workspace.isReadOnly(), workspace.toPlainText()))
                seen.extend(label.text() for label in labels if "Resume thread" in label.text())
                preview = next(label for label in labels if label.accessibleName() == "Image to send")
                mode = next(label.text() for label in labels if "will receive" in label.text())
                editor = dialog.findChild(QPlainTextEdit)
                buttons = dialog.findChild(QDialogButtonBox)
                cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
                seen.append((mode, editor.toPlainText(), preview.pixmap().isNull(), cancel.isDefault()))
            finally:
                dialog.reject()

        QTimer.singleShot(0, inspect_dialog)
        self.assertFalse(confirm_image(None, attachment, target, "Fake provider"))
        read_only, location = seen.pop(0)
        self.assertTrue(read_only)
        self.assertIn(r"\u200Bname\u000Afolder", location)
        self.assertIn("Unicode escapes", location)
        self.assertEqual(seen.pop(0), "Resume thread existing-thread · Collect command output")
        self.assertEqual(seen, [(
            "Fake provider (fake) will receive this image and message in read-only mode. This starts a provider call.",
            "  Describe this image  ", False, True,
        )])

    def test_rejects_selected_symlink_and_file_substitution(self):
        self.save_image(self.path, "PNG")
        replacement = self.path.with_name("replacement.png")
        self.save_image(replacement, "PNG")
        symlink = self.path.with_name("selected-link.png")
        try:
            symlink.symlink_to(self.path)
        except OSError:
            symlink = None
        if symlink is not None:
            with self.assertRaisesRegex(ValueError, "regular"):
                load_image(symlink)

        open_file = os.open

        def substitute(path, flags):
            replacement.replace(path)
            return open_file(path, flags)

        with patch("ui_image.os.open", side_effect=substitute):
            with self.assertRaisesRegex(ValueError, "file changed"):
                load_image(self.path)

    def make_chat(self, *, image=True, multiple=False):
        self.save_image(self.path, "PNG")
        backend = FakeBackend()
        if image:
            backend.state["providers"][0]["capabilities"].extend(("image", "read_only", "reasoning"))
        if multiple:
            backend.state["providers"][0]["capabilities"].append("images")
        cid = backend.create()
        backend.review_history = Mock(return_value=ReviewHistory(cid, "fake", "", ""))
        backend.edit(cid, models={"fake": "review-model"}, reasoning={"fake": "medium"})
        chat = ConversationWindow(backend, cid)
        self.addCleanup(chat.close)
        chat.show()
        return chat, backend, cid

    def test_image_steering_review_names_the_worker_provider_id(self):
        self.save_image(self.path, "PNG")
        target = ImageSteerTarget("worker-id", "chat", "peer", "Review", True, True, "", "", "Look", 7)
        labels = []

        def inspect_dialog():
            dialog = self.app.activeModalWidget()
            try:
                labels.extend(label.text() for label in dialog.findChildren(QLabel))
            finally:
                dialog.reject()

        attachment = load_image(self.path)
        QTimer.singleShot(0, inspect_dialog)
        self.assertFalse(confirm_images(None, (attachment,), target, target.provider_name))
        self.assertTrue(any("Steer Review (peer) · worker worker-id" in text for text in labels))

    def test_image_steer_reviews_exact_worker_and_sends_only_prepared_bytes(self):
        chat, backend, cid = self.make_chat()
        chat.composer.setPlainText("Keep the draft")
        target = ImageSteerTarget("worker-id", cid, "peer", "Peer", True, True, "model", "high", "Look", 7)
        backend.image_steer_target = Mock(return_value=target)
        backend.steer_images = Mock()
        prepared = load_image(self.path)

        def review(parent, attachments, destination, name):
            self.assertEqual(name, "Peer")
            self.assertEqual(destination, target)
            self.assertEqual(attachments, (prepared,))
            self.path.write_bytes(b"changed after review")
            return attachments

        with patch("ui_main.QFileDialog.getOpenFileNames", return_value=([str(self.path)], "")) as choose:
            chat._run_action("steer_images", ("worker-id", "Look", 5))
            choose.assert_not_called()
            with patch("ui_main.confirm_images", return_value=False):
                chat._run_action("steer_images", ("worker-id", "Look", 7))
            backend.steer_images.assert_not_called()
            with patch("ui_main.confirm_images", side_effect=review):
                chat._run_action("steer_images", ("worker-id", "Look", 7))
        backend.steer_images.assert_called_once_with(target, [prepared.data_url])
        self.assertEqual(chat.composer.toPlainText(), "Keep the draft")
        self.assertEqual(backend.calls, [])

    def test_steering_attachment_choice_requires_image_steer_and_expires_with_the_worker(self):
        from PySide6.QtWidgets import QComboBox

        chat, backend, cid = self.make_chat()
        worker = backend.add_run(cid, parent="parent", worker_number=1, read_only=True)
        chat.refresh()
        chat._open_run_transcript(worker["id"])
        transcript = chat._run_transcript
        states = []

        def inspect():
            dialog = self.app.activeModalWidget()
            try:
                source = dialog.findChild(QComboBox)
                if source is None:
                    states.append("text only")
                    return
                editor = dialog.findChild(QPlainTextEdit)
                editor.setPlainText("Check screenshot")
                source.setCurrentText("Clipboard image")
                worker["status_revision"] += 2
                chat.refresh()
                send = dialog.findChild(QPushButton, "confirmText")
                states.append((source.isEnabled(), send.isEnabled(), editor.toPlainText()))
            finally:
                dialog.accept()

        with patch("ui_image.QApplication") as application:
            QTimer.singleShot(0, inspect)
            transcript.steer.click()
            backend.state["providers"][0]["capabilities"].append("image_steer")
            chat.refresh()
            QTimer.singleShot(0, inspect)
            transcript.steer.click()
            application.clipboard.assert_not_called()
        self.assertEqual(states, ["text only", (False, False, "Check screenshot")])
        self.assertFalse(backend.calls)

    def test_steering_clipboard_requires_current_target_and_confirmation(self):
        chat, backend, cid = self.make_chat()
        chat.composer.setPlainText("Keep the draft")
        target = ImageSteerTarget("worker-id", cid, "peer", "Peer", True, True, "model", "high", "Look", 7)
        backend.image_steer_target = Mock(return_value=target)
        backend.steer_images = Mock()
        mime = QMimeData()
        mime.setText("unrelated clipboard text")
        with patch("ui_image.QApplication") as application, patch("ui_main.confirm_images", return_value=()) as review:
            application.clipboard.return_value.mimeData.return_value = mime
            chat._run_action("steer_clipboard", ("worker-id", "Look", 5))
            application.clipboard.assert_not_called()
            chat._run_action("steer_clipboard", ("worker-id", "Look", 7))
            review.assert_not_called()
            self.assertIn("PNG or JPEG", chat.flash.text())
            mime.setData("image/png", self.path.read_bytes())
            chat._run_action("steer_clipboard", ("worker-id", "Look", 7))
            review.assert_called_once_with(chat, (load_image(self.path),), target, "Peer")
        backend.steer_images.assert_not_called()
        self.assertEqual(chat.composer.toPlainText(), "Keep the draft")
        self.assertEqual(backend.calls, [])

    def test_clipboard_requires_capability_prompt_and_explicit_action(self):
        with patch("ui_image.QApplication") as application:
            unavailable, _, _ = self.make_chat(image=False)
            unavailable.composer.setPlainText("Describe")
            self.assertFalse(unavailable.clipboard_image.isVisible())
            chat, _, _ = self.make_chat()
            self.assertFalse(chat.clipboard_image.isEnabled())
            chat.composer.setPlainText("Describe")
            chat.refresh()
            self.assertTrue(chat.clipboard_image.isEnabled())
            application.clipboard.assert_not_called()

    def test_clipboard_rejects_nonimages_oversize_and_invalid_data_without_dispatch(self):
        chat, backend, _ = self.make_chat()
        chat.composer.setPlainText("Keep this draft")
        with (
            patch("ui_image.QApplication") as application,
            patch("ui_main.confirm_image") as confirm,
            patch.object(backend, "send") as send,
        ):
            for kind, data in (
                ("text/uri-list", b"file:///private/test.png"),
                ("text/plain", b"data:image/png;base64,AAAA"),
                ("image/png", b"x" * (MAX_IMAGE_BYTES + 1)),
                ("image/jpeg", b"not an image"),
            ):
                with self.subTest(kind=kind):
                    mime = QMimeData()
                    mime.setData(kind, data)
                    application.clipboard.return_value.mimeData.return_value = mime
                    chat.clipboard_image.trigger()
                    self.assertTrue(chat.flash.text())
                    self.assertEqual(chat.composer.draft_text(), "Keep this draft")
            confirm.assert_not_called()
            send.assert_not_called()

    def test_native_clipboard_pixels_are_reviewed_as_a_metadata_free_png_for_the_lead(self):
        chat, backend, cid = self.make_chat(multiple=True)
        chat.composer.setPlainText("Review my screenshot")
        original = QImage(str(self.path))
        original.setText("Description", "private screenshot metadata")
        original.setPixelColor(0, 0, QColor(10, 80, 40, 128))
        mime = QMimeData()
        mime.setImageData(original)
        mime.setText("Private clipboard text")
        self.assertFalse(mime.hasFormat("image/png"))
        reviewed = []

        def review(parent, attachment, target, provider):
            self.assertEqual(attachment.media_subtype, "png")
            image = QImage.fromData(attachment.data)
            self.assertEqual(image.pixelColor(0, 0), QColor(10, 80, 40, 128))
            self.assertEqual(image.size(), original.size())
            self.assertFalse(image.textKeys())
            reviewed.append(attachment.data_url)
            mime.clear()
            return True

        with (
            patch("ui_image.QApplication") as application,
            patch("ui_main.confirm_image", side_effect=review),
            patch.object(backend, "send") as send,
        ):
            application.clipboard.return_value.mimeData.return_value = mime
            chat.clipboard_image.trigger()
        self.assertEqual(len(reviewed), 1)
        send.assert_called_once_with(
            cid, "Review my screenshot", model="review-model", broadcast=False, read_only=False,
            image=reviewed[0], expected_image_route=self.reviewed_target(cid, "Review my screenshot"),
        )

    def test_native_clipboard_limits_and_encoded_format_precedence(self):
        from ui_image import load_clipboard_image

        self.save_image(self.path, "PNG")
        mime = QMimeData()
        with patch("ui_image.QApplication") as application:
            application.clipboard.return_value.mimeData.return_value = mime
            mime.setImageData(QImage(4097, 1, QImage.Format.Format_RGBA8888))
            with self.assertRaisesRegex(ValueError, "4096"):
                load_clipboard_image()
            mime.setImageData(QImage(str(self.path)))
            with patch("ui_image.MAX_IMAGE_BYTES", 16):
                with self.assertRaisesRegex(ValueError, "512 KiB"):
                    load_clipboard_image()
            mime.setData("image/webp", b"unavailable")
            with self.assertRaises(ValueError):
                load_clipboard_image()
            mime.removeFormat("image/webp")
            mime.setImageData(QPixmap(str(self.path)))
            self.assertEqual(load_clipboard_image(), load_image(self.path))
            mime.setData("image/png", b"invalid")
            with self.assertRaises(ValueError):
                load_clipboard_image()
            mime.setData("image/png", self.path.read_bytes())
            mime.setImageData(QImage(4097, 1, QImage.Format.Format_RGBA8888))
            self.assertEqual(load_clipboard_image(), load_image(self.path))

    def test_clipboard_image_is_sanitized_once_and_bound_to_reviewed_history(self):
        chat, backend, cid = self.make_chat(multiple=True)
        chat.composer.setPlainText("Describe the screenshot")
        mime = QMimeData()
        mime.setData("image/png", self.path.read_bytes())
        mime.setText("Unrelated private text")
        expected = load_image(self.path)

        def review(parent, attachment, target, provider):
            self.assertEqual(attachment, expected)
            self.assertNotIn(b"private source metadata", attachment.data)
            self.assertEqual(target.draft, "Describe the screenshot")
            mime.clear()
            return True

        with (
            patch("ui_image.QApplication") as application,
            patch("ui_main.confirm_image", side_effect=review),
            patch.object(backend, "send") as send,
        ):
            application.clipboard.return_value.mimeData.return_value = mime
            chat.clipboard_image.trigger()
            application.clipboard.assert_called_once()
        send.assert_called_once_with(
            cid, "Describe the screenshot", model="review-model", broadcast=False, read_only=False,
            image=expected.data_url, expected_image_route=self.reviewed_target(cid, "Describe the screenshot"),
        )

    def test_clipboard_cancel_or_changed_thread_keeps_jpeg_unsent(self):
        chat, backend, cid = self.make_chat()
        self.save_image(self.path, "JPEG")
        mime = QMimeData()
        mime.setData("image/jpeg", self.path.read_bytes())
        chat.composer.setPlainText("Hold this message")

        def change_thread(parent, attachment, target, provider):
            self.assertEqual(attachment.media_subtype, "jpeg")
            backend.review_history.return_value = ReviewHistory(cid, "fake", "other", "")
            return True

        with patch("ui_image.QApplication") as application, patch.object(backend, "send") as send:
            application.clipboard.return_value.mimeData.return_value = mime
            with patch("ui_main.confirm_image", return_value=False) as confirm:
                chat.clipboard_image.trigger()
                confirm.assert_called_once()
            with patch("ui_main.confirm_image", side_effect=change_thread):
                chat.clipboard_image.trigger()
            send.assert_not_called()
            self.assertIn("changed", chat.flash.text())
            self.assertEqual(chat.composer.draft_text(), "Hold this message")

    def test_only_image_capable_lead_offers_action_for_nonempty_draft(self):
        chat, _, _ = self.make_chat(image=False)
        chat.composer.setPlainText("Describe this image")
        self.assertFalse(chat.send_image.isVisible())

        supported, _, _ = self.make_chat()
        self.assertTrue(supported.send_image.isVisible())
        self.assertFalse(supported.send_image.isEnabled())

    def reviewed_target(self, cid, draft):
        return ImageSendTarget(
            cid, "fake", draft, "review-model", "medium", False, ReviewHistory(cid, "fake", "", ""), False,
            Path("/workspaces/sample"), Path("/history/provider-fake"),
        )

    def test_confirmation_sends_the_reviewed_bytes_even_if_path_changes(self):
        chat, backend, cid = self.make_chat()
        chat.composer.setPlainText("  Describe this image  ")
        observed = []

        def review(parent, attachment, target, provider):
            observed.append(attachment.data_url)
            self.path.write_bytes(b"changed after review opened")
            self.assertEqual(provider, "Fake provider")
            self.assertEqual(target.expected_route, ("fake", "review-model", "medium"))
            self.assertFalse(target.read_only)
            return True

        def accepted(conversation, prompt, **options):
            backend.edit(conversation, draft="")

        with (
            patch("ui_main.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_main.confirm_image", side_effect=review),
            patch.object(backend, "send", side_effect=accepted) as send,
        ):
            chat.send_image.trigger()

        send.assert_called_once_with(
            cid, "  Describe this image  ", model="review-model", broadcast=False, read_only=False,
            image=observed[0], expected_image_route=self.reviewed_target(cid, "  Describe this image  "),
        )
        payload = base64.b64decode(observed[0].split(",", 1)[1], validate=True)
        self.assertTrue(payload.startswith(PNG_SIGNATURE))
        self.assertEqual(chat.composer.toPlainText(), "")

    def test_cancel_and_changed_saved_settings_do_not_dispatch(self):
        chat, backend, cid = self.make_chat()
        chat.composer.setPlainText("Keep this draft")

        def changed(*_):
            backend.edit(cid, models={"fake": "different-model"})
            return True

        with (
            patch("ui_main.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch.object(backend, "send") as send,
        ):
            with patch("ui_main.confirm_image", return_value=False):
                chat.send_image.trigger()
            send.assert_not_called()
            with patch("ui_main.confirm_image", side_effect=changed):
                chat.send_image.trigger()
            send.assert_not_called()

        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertIn("settings changed", chat.flash.text())

    def test_review_blocks_changed_history_capture_or_saved_draft(self):
        for change in ("thread", "run", "capture", "draft", "workspace", "history location"):
            with self.subTest(change=change):
                chat, backend, cid = self.make_chat()
                chat.composer.setPlainText("Describe the image")

                def change_during_review(*_):
                    if change == "thread":
                        backend.review_history.return_value = ReviewHistory(cid, "fake", "new-thread", "")
                    elif change == "run":
                        backend.review_history.return_value = ReviewHistory(cid, "fake", "", "new-run")
                    elif change == "capture":
                        chat.capture_output.setChecked(True)
                    elif change == "workspace":
                        backend.state["workspace"] = "/workspaces/other"
                    elif change == "history location":
                        backend.history_root = Path("/other")
                    else:
                        backend.edit(cid, draft="Changed elsewhere")
                    return True

                with (
                    patch("ui_main.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
                    patch("ui_main.confirm_image", side_effect=change_during_review),
                    patch.object(backend, "send") as send,
                ):
                    chat.send_image.trigger()
                send.assert_not_called()
                self.assertIn("changed", chat.flash.text())

    def test_explicit_read_only_image_actions_use_separate_history_without_a_writer(self):
        chat, backend, cid = self.make_chat(multiple=True)
        history = ReviewHistory(cid, "fake", "read-only-history", "latest")
        backend.review_history.return_value = history
        chat.composer.setPlainText("Check images")
        self.assertTrue(chat.read_only_context.menuAction().isVisible())
        self.assertTrue(chat.read_only_image.isEnabled())
        self.assertTrue(chat.read_only_clipboard.isEnabled())
        self.assertFalse(chat.send_read_only_skill.isVisible())
        self.assertFalse(chat.read_only_reference.isVisible())
        with (
            patch("ui_main.QFileDialog.getOpenFileNames", return_value=([str(self.path)], "")),
            patch("ui_main.load_clipboard_image", return_value=Mock()),
            patch("ui_main.confirm_image", return_value=False) as confirm,
            patch.object(backend, "send") as send,
        ):
            for action in (chat.read_only_image, chat.read_only_clipboard):
                action.trigger()
                confirm.assert_called_once()
                target = confirm.call_args.args[2]
                self.assertTrue(target.read_only)
                self.assertEqual(target.history, history)
                backend.review_history.assert_called_with(cid, "fake", read_only=True)
                confirm.reset_mock()
            send.assert_not_called()
        self.assertEqual(chat.composer.draft_text(), "Check images")
        backend.state["active_writer"] = "other"
        chat.refresh()
        self.assertFalse(chat.read_only_context.menuAction().isVisible())

    def test_read_only_review_stays_read_only_if_writer_finishes(self):
        chat, backend, cid = self.make_chat()
        chat.composer.setPlainText("Describe this image")
        backend.state["active_writer"] = "writer-in-another-chat"
        chat.refresh()
        chat.composer.setPlainText("Describe this image")

        def review(parent, attachment, target, provider):
            self.assertTrue(target.read_only)
            backend.state["active_writer"] = ""
            return True

        with (
            patch("ui_main.QFileDialog.getOpenFileName", return_value=(str(self.path), "")),
            patch("ui_main.confirm_image", side_effect=review),
            patch.object(backend, "send") as send,
        ):
            chat.send_image.trigger()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0], cid)
        self.assertTrue(send.call_args.kwargs["read_only"])

    def test_batch_count_input_bytes_and_decoded_pixels_are_bounded(self):
        self.save_image(self.path, "PNG")
        with self.assertRaisesRegex(ValueError, "one to four"):
            load_images([self.path] * 5)

        data = self.path.read_bytes()
        self.path.write_bytes(data + b"\0" * (MAX_IMAGE_BYTES // 2))
        with self.assertRaisesRegex(ValueError, "files must total 512 KiB"):
            load_images([self.path, self.path])

        self.path.write_bytes(data)
        with patch("ui_image.MAX_IMAGE_PIXELS", 431):
            with self.assertRaisesRegex(ValueError, "must total 16,777,216 pixels"):
                load_images([self.path, self.path])

    def test_batch_prepared_bytes_share_the_same_limit(self):
        source = QImage(128, 128, QImage.Format.Format_RGB888)
        for row in range(source.height()):
            for column in range(source.width()):
                level = (row * column) % 256
                source.setPixelColor(column, row, QColor(level, level, level))
        self.assertTrue(source.save(str(self.path), "JPEG", 1))
        prepared_limit = 2 * len(load_image(self.path).data) - 1
        self.assertLess(2 * self.path.stat().st_size, prepared_limit)
        with patch("ui_image.MAX_IMAGE_BYTES", prepared_limit):
            with self.assertRaisesRegex(ValueError, "Prepared images exceed"):
                load_images([self.path, self.path])

    def test_fitted_preview_never_requires_scrolling_after_resize_or_actual_size(self):
        image = QPixmap(720, 1080)
        image.fill(QColor("teal"))
        preview = ImagePreview(image, "Fixture")
        self.addCleanup(preview.close)
        preview.resize(300, 220)
        preview.show()
        self.app.processEvents()
        preview.set_actual_size(True)
        self.app.processEvents()
        self.assertEqual(preview.widget().pixmap().size(), image.size())
        self.assertGreater(preview.verticalScrollBar().maximum(), 0)
        preview.set_actual_size(False)
        for width, height in ((300, 220), (200, 500), (480, 175)):
            preview.resize(width, height)
            self.app.processEvents()
            fitted = preview.widget().pixmap()
            self.assertFalse(fitted.isNull())
            self.assertLessEqual(fitted.width(), preview.viewport().width())
            self.assertLessEqual(fitted.height(), preview.viewport().height())
            self.assertEqual(preview.verticalScrollBar().maximum(), 0)
            self.assertEqual(preview.horizontalScrollBar().maximum(), 0)

    def test_multi_review_displays_every_image_in_send_order(self):
        self.save_image(self.path, "PNG")
        jpeg_path = self.path.with_suffix(".jpg")
        self.save_image(jpeg_path, "JPEG")
        attachments = load_images([jpeg_path, self.path])
        target = ImageSendTarget(
            "chat", "fake", "Compare the images", "", "", False,
            ReviewHistory("chat", "fake", "", ""), False,
            Path("/workspaces/sample"), Path("/history/provider-fake"),
        )
        reviewed = []

        def inspect_dialog():
            dialog = self.app.activeModalWidget()
            try:
                tabs = dialog.findChild(QTabWidget)
                for index in range(tabs.count()):
                    contents = [label.text() for label in tabs.widget(index).findChildren(QLabel) if label.text()]
                    reviewed.append((tabs.tabText(index), contents))
            finally:
                dialog.reject()

        QTimer.singleShot(0, inspect_dialog)
        self.assertFalse(confirm_images(None, attachments, target, "Fake provider"))
        self.assertEqual(reviewed, [("Image 1", ["JPEG · 18 × 12"]), ("Image 2", ["PNG · 18 × 12"])])

    def test_image_order_follows_tab_moves_and_keyboard_controls(self):
        self.save_image(self.path, "PNG")
        attachments = load_images([self.path] * 3)
        target = ImageSendTarget(
            "chat", "fake", "Compare", "", "", False, ReviewHistory("chat", "fake", "", ""), False,
            Path("/workspaces/sample"), Path("/history/provider-fake"),
        )
        observed = []

        def reorder():
            dialog = self.app.activeModalWidget()
            try:
                tabs = dialog.findChild(QTabWidget)
                buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
                earlier = buttons["Move earlier"]
                later = buttons["Move later"]
                observed.append((earlier.isEnabled(), later.isEnabled()))
                tabs.tabBar().moveTab(2, 0)
                tabs.setCurrentIndex(2)
                observed.append((earlier.isEnabled(), later.isEnabled()))
                QTest.keyClick(earlier, Qt.Key.Key_Space)
                observed.append([tabs.tabText(index) for index in range(3)])
                buttons["Send images and message"].click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, reorder)
        ordered = confirm_images(None, attachments, target, "Fake provider")
        self.assertEqual(observed, [(False, True), (True, False), ["Image 3", "Image 2", "Image 1"]])
        self.assertEqual(len(ordered), 3)
        for actual, expected in zip(ordered, reversed(attachments)):
            self.assertIs(actual, expected)

    def test_send_press_expires_when_image_order_changes(self):
        self.save_image(self.path, "PNG")
        attachments = load_images([self.path] * 3)
        target = ImageSendTarget(
            "chat", "fake", "Compare", "", "", False, ReviewHistory("chat", "fake", "", ""), False,
            Path("/workspaces/sample"), Path("/history/provider-fake"),
        )
        observed = []

        def change_order():
            dialog = self.app.activeModalWidget()
            try:
                tabs = dialog.findChild(QTabWidget)
                send = next(b for b in dialog.findChildren(QPushButton) if b.text() == "Send images and message")
                QTest.mousePress(send, Qt.MouseButton.LeftButton)
                tabs.tabBar().moveTab(2, 1)
                QTest.mouseRelease(send, Qt.MouseButton.LeftButton)
                observed.append(dialog.isVisible())
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, change_order)
        self.assertEqual(confirm_images(None, attachments, target, "Fake provider"), ())
        self.assertEqual(observed, [True])

    def test_remove_image_after_reordering_sends_only_the_remaining_prepared_file(self):
        chat, backend, cid = self.make_chat(multiple=True)
        chat.composer.setPlainText("Review one file")
        jpeg_path = self.path.with_suffix(".jpg")
        self.save_image(jpeg_path, "JPEG")
        expected = load_image(jpeg_path).data_url
        observed = []

        def trim():
            dialog = self.app.activeModalWidget()
            try:
                tabs = dialog.findChild(QTabWidget)
                buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
                remove = buttons["Remove image"]
                tabs.tabBar().moveTab(1, 0)
                tabs.setCurrentIndex(1)
                QTest.mousePress(remove, Qt.MouseButton.LeftButton)
                tabs.setCurrentIndex(0)
                QTest.mouseRelease(remove, Qt.MouseButton.LeftButton)
                observed.append(tabs.count())
                tabs.setCurrentIndex(1)
                QTest.keyClick(remove, Qt.Key.Key_Space)
                observed.append((tabs.count(), tabs.tabText(0), remove.isEnabled()))
                observed.append(buttons["Send images and message"].text())
                observed.append(any("this image and message" in label.text() for label in dialog.findChildren(QLabel)))
                jpeg_path.write_bytes(b"replaced")
                buttons["Send images and message"].click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        with (
            patch("ui_main.QFileDialog.getOpenFileNames", return_value=([str(self.path), str(jpeg_path)], "")),
            patch.object(backend, "send") as send,
        ):
            QTimer.singleShot(0, trim)
            chat.send_image.trigger()
        self.assertEqual(observed, [2, (1, "Image 2", False), "Send image and message", True])
        send.assert_called_once_with(
            cid, "Review one file", model="review-model", broadcast=False, read_only=False,
            image=expected, expected_image_route=self.reviewed_target(cid, "Review one file"),
        )

    def test_multi_action_requires_both_capabilities(self):
        unsupported, _, _ = self.make_chat(image=False, multiple=True)
        self.assertFalse(unsupported.send_image.isVisible())
        single, _, _ = self.make_chat()
        self.assertEqual(single.send_image.text(), "Send image…")
        multiple, _, _ = self.make_chat(multiple=True)
        multiple.composer.setPlainText("Describe these images")
        self.assertEqual(multiple.send_image.text(), "Send images…")
        self.assertTrue(multiple.send_image.isVisible())
        self.assertTrue(multiple.send_image.isEnabled())

    def test_multi_picker_sends_ordered_batch_and_uses_single_api_for_one_file(self):
        chat, backend, cid = self.make_chat(multiple=True)
        chat.composer.setPlainText("Describe these images")
        jpeg_path = self.path.with_suffix(".jpg")
        self.save_image(jpeg_path, "JPEG")
        files = [str(jpeg_path), str(self.path)]
        reviewed = []

        def review(parent, attachments, target, provider):
            reviewed.extend(attachment.data_url for attachment in attachments)
            return tuple(reversed(attachments))

        with (
            patch("ui_main.QFileDialog.getOpenFileNames", return_value=(files, "")),
            patch("ui_main.confirm_images", side_effect=review),
            patch.object(backend, "send") as send,
        ):
            chat.send_image.trigger()
        self.assertTrue(reviewed[0].startswith("data:image/jpeg;"))
        self.assertTrue(reviewed[1].startswith("data:image/png;"))
        send.assert_called_once_with(
            cid, "Describe these images", model="review-model", broadcast=False, read_only=False,
            images=reviewed[::-1], expected_image_route=self.reviewed_target(cid, "Describe these images"),
        )

        chat.composer.setPlainText("Describe this image")
        with (
            patch("ui_main.QFileDialog.getOpenFileNames", return_value=(files[:1], "")),
            patch("ui_main.confirm_image", return_value=True),
            patch.object(backend, "send") as send,
        ):
            chat.send_image.trigger()
        send.assert_called_once_with(
            cid, "Describe this image", model="review-model", broadcast=False, read_only=False,
            image=reviewed[0], expected_image_route=self.reviewed_target(cid, "Describe this image"),
        )

    def test_multi_review_cancels_and_rechecks_capability_without_clearing_draft(self):
        chat, backend, _ = self.make_chat(multiple=True)
        chat.composer.setPlainText("Keep this draft")
        files = [str(self.path), str(self.path)]

        def lose_capability(parent, attachments, target, provider):
            backend.state["providers"][0]["capabilities"].remove("images")
            return attachments

        with (
            patch("ui_main.QFileDialog.getOpenFileNames", return_value=(files, "")),
            patch.object(backend, "send") as send,
        ):
            with patch("ui_main.confirm_images", return_value=False):
                chat.send_image.trigger()
            with patch("ui_main.confirm_images", side_effect=lose_capability):
                chat.send_image.trigger()
        send.assert_not_called()
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertIn("settings changed", chat.flash.text())
