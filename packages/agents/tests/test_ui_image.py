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
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QColor, QImage, QPixmap
    from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QPlainTextEdit, QTabWidget
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("PySide6 is required for Qt surface tests.") from error

from backend import ImageSteerTarget
from test_ui_surfaces import FakeBackend
from ui_image import ImagePreview, ImageSendTarget, MAX_IMAGE_BYTES, PNG_SIGNATURE, confirm_image, confirm_images, load_image, load_images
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
        target = ImageSendTarget("chat", "fake", "  Describe this image  ", "", "", True)
        seen = []

        def inspect_dialog():
            dialog = self.app.activeModalWidget()
            try:
                labels = dialog.findChildren(QLabel)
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
        self.assertEqual(seen, [(
            "Fake provider will receive this image and message in read-only mode. This starts a provider call.",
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
        backend.edit(cid, models={"fake": "review-model"}, reasoning={"fake": "medium"})
        chat = ConversationWindow(backend, cid)
        self.addCleanup(chat.close)
        chat.show()
        return chat, backend, cid

    def test_image_steer_reviews_exact_worker_and_sends_only_prepared_bytes(self):
        chat, backend, cid = self.make_chat()
        chat.composer.setPlainText("Keep the draft")
        target = ImageSteerTarget("worker-id", cid, "peer", "Peer", True, True, "model", "high", "Look")
        backend.image_steer_target = Mock(return_value=target)
        backend.steer_images = Mock()
        prepared = load_image(self.path)

        def review(parent, attachments, destination, name):
            self.assertEqual(name, "Peer")
            self.assertEqual(destination, target)
            self.assertEqual(attachments, (prepared,))
            self.path.write_bytes(b"changed after review")
            return True

        with patch("ui_main.QFileDialog.getOpenFileNames", return_value=([str(self.path)], "")):
            with patch("ui_main.confirm_images", return_value=False):
                chat._run_action("steer_images", ("worker-id", "Look"))
            backend.steer_images.assert_not_called()
            with patch("ui_main.confirm_images", side_effect=review):
                chat._run_action("steer_images", ("worker-id", "Look"))
        backend.steer_images.assert_called_once_with(target, [prepared.data_url])
        self.assertEqual(chat.composer.toPlainText(), "Keep the draft")
        self.assertEqual(backend.calls, [])

    def test_only_image_capable_lead_offers_action_for_nonempty_draft(self):
        chat, _, _ = self.make_chat(image=False)
        chat.composer.setPlainText("Describe this image")
        self.assertFalse(chat.send_image.isVisible())

        supported, _, _ = self.make_chat()
        self.assertTrue(supported.send_image.isVisible())
        self.assertFalse(supported.send_image.isEnabled())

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
            image=observed[0], expected_image_route=("fake", "review-model", "medium"),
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
        target = ImageSendTarget("chat", "fake", "Compare the images", "", "", False)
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
            return True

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
            images=reviewed, expected_image_route=("fake", "review-model", "medium"),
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
            image=reviewed[0], expected_image_route=("fake", "review-model", "medium"),
        )

    def test_multi_review_cancels_and_rechecks_capability_without_clearing_draft(self):
        chat, backend, _ = self.make_chat(multiple=True)
        chat.composer.setPlainText("Keep this draft")
        files = [str(self.path), str(self.path)]

        def lose_capability(*_):
            backend.state["providers"][0]["capabilities"].remove("images")
            return True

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
