"""Read, sanitize, and review local images for the lead agent."""

import base64
from dataclasses import dataclass
import os
import stat

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from backend import ImageSteerTarget, MAX_IMAGE_BYTES, MAX_IMAGES
from ui_common import plain_label, workspace_review_label


MAX_IMAGE_DIMENSION = 4096
MAX_IMAGE_PIXELS = 16_777_216
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class ReviewedImage:
    data: bytes
    media_subtype: str
    pixel_count: int

    @property
    def data_url(self):
        contents = base64.b64encode(self.data).decode("ascii")
        return f"data:image/{self.media_subtype};base64,{contents}"


def load_clipboard_image():
    """Prefer encoded PNG or JPEG, then accept a native Qt pixel snapshot."""
    try:
        mime = QApplication.clipboard().mimeData()
        if mime is not None:
            for media_type in ("image/png", "image/jpeg"):
                if not mime.hasFormat(media_type):
                    continue
                encoded = mime.data(media_type)
                if encoded.size() > MAX_IMAGE_BYTES:
                    raise ValueError("Clipboard images must be 512 KiB or less.")
                if encoded.isEmpty():
                    raise ValueError("The clipboard image could not be read. Copy the image again.")
                return _sanitize(bytes(encoded), MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS)

            # Ask for native pixels only when there is no encoded image.
            # A rejected or unsupported file format must not trigger a second decoder.
            if mime.hasFormat("application/x-qt-image") and not any(
                kind.startswith("image/") for kind in mime.formats()
            ):
                snapshot = mime.imageData()
                if not isinstance(snapshot, (QImage, QPixmap)) or snapshot.isNull():
                    raise ValueError("The clipboard image could not be read. Copy the image again.")
                if not _supported_size(snapshot.width(), snapshot.height()):
                    raise ValueError("Choose an image with dimensions no larger than 4096 × 4096.")
                if isinstance(snapshot, QPixmap):
                    snapshot = snapshot.toImage()
                    if snapshot.isNull():
                        raise ValueError("The clipboard image could not be read. Copy the image again.")
                return _prepare_pixels(snapshot, b"png", MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS)
    except RuntimeError as error:
        raise ValueError("The clipboard changed. Copy the image again.") from error
    raise ValueError("Copy a PNG or JPEG image, or choose an image file instead.")


def load_image(path):
    """Read one stable regular file and return a metadata-free PNG or JPEG."""
    return load_images((path,))[0]


def load_images(paths):
    """Prepare up to four images within a shared encoded and decoded budget."""
    if not 1 <= len(paths) <= MAX_IMAGES:
        raise ValueError("Choose one to four PNG or JPEG images.")

    input_remaining = MAX_IMAGE_BYTES
    output_remaining = MAX_IMAGE_BYTES
    pixels_remaining = MAX_IMAGE_PIXELS
    attachments = []
    for path in paths:
        encoded = _read_image(path, input_remaining)
        attachment = _sanitize(encoded, output_remaining, pixels_remaining)
        attachments.append(attachment)
        input_remaining -= len(encoded)
        output_remaining -= len(attachment.data)
        pixels_remaining -= attachment.pixel_count
    return tuple(attachments)


def _read_image(path, bytes_available):
    try:
        selected = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(selected.st_mode):
            raise ValueError("Select a regular PNG or JPEG file.")

        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(selected, opened):
                raise ValueError("The selected file changed. Select it again.")
            if opened.st_size > bytes_available:
                raise ValueError("Selected image files must total 512 KiB or less.")
            # Read from the checked descriptor. The selected path is never reopened.
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                encoded = stream.read(bytes_available + 1)
            after = os.fstat(descriptor)
            if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("The selected file changed. Select it again.")
        finally:
            os.close(descriptor)
    except OSError as error:
        raise ValueError("The selected image could not be read.") from error

    if len(encoded) > bytes_available:
        raise ValueError("Selected image files must total 512 KiB or less.")
    return encoded


def _png_pixels(encoded):
    # Drop text, profiles, and other metadata before decoding. Some ancillary
    # chunks contain separately compressed data with no relation to pixel size.
    retained = [PNG_SIGNATURE]
    offset = len(PNG_SIGNATURE)
    while offset + 12 <= len(encoded):
        length = int.from_bytes(encoded[offset:offset + 4], "big")
        kind = encoded[offset + 4:offset + 8]
        next_offset = offset + 12 + length
        if next_offset > len(encoded):
            break
        if kind in (b"acTL", b"fcTL", b"fdAT"):
            raise ValueError("Choose a still PNG or JPEG image.")
        if not kind[0] & 0x20 or kind == b"tRNS":
            retained.append(encoded[offset:next_offset])
        if kind == b"IEND":
            return b"".join(retained)
        offset = next_offset
    raise ValueError("The selected PNG could not be decoded.")


def _sanitize(encoded, bytes_available, pixels_available):
    if encoded.startswith(PNG_SIGNATURE):
        image_format = b"png"
        encoded = _png_pixels(encoded)
    elif encoded.startswith(b"\xff\xd8\xff"):
        image_format = b"jpeg"
    else:
        raise ValueError("Choose a PNG or JPEG image.")

    source_bytes = QByteArray(encoded)
    source = QBuffer(source_bytes)
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(source, image_format)
    reader.setAutoTransform(True)
    dimensions = reader.size()
    if not dimensions.isValid():
        raise ValueError("The selected image could not be decoded.")
    if not _supported_size(dimensions.width(), dimensions.height()):
        raise ValueError("Choose an image with dimensions no larger than 4096 × 4096.")
    _check_pixels(dimensions.width(), dimensions.height(), pixels_available)

    decoded = reader.read()
    if decoded.isNull() or not _supported_size(decoded.width(), decoded.height()):
        raise ValueError("The selected image could not be decoded.")
    return _prepare_pixels(decoded, image_format, bytes_available, pixels_available)


def _prepare_pixels(decoded, image_format, bytes_available, pixels_available):
    pixel_count = _check_pixels(decoded.width(), decoded.height(), pixels_available)

    # Create a view of only the pixel buffer so the encoder sees no source metadata.
    pixels = decoded.convertToFormat(QImage.Format.Format_RGBA8888)
    clean = QImage(pixels.constBits(), pixels.width(), pixels.height(), pixels.bytesPerLine(), pixels.format())
    result = QBuffer()
    result.open(QIODevice.OpenModeFlag.WriteOnly)
    if not clean.save(result, image_format.decode("ascii"), 85 if image_format == b"jpeg" else -1):
        raise ValueError("The selected image could not be prepared.")
    if result.size() > bytes_available:
        raise ValueError("Prepared images exceed 512 KiB total. Choose smaller images.")
    return ReviewedImage(bytes(result.data()), image_format.decode("ascii"), pixel_count)


def _supported_size(width, height):
    return 1 <= width <= MAX_IMAGE_DIMENSION and 1 <= height <= MAX_IMAGE_DIMENSION


def _check_pixels(width, height, available):
    count = width * height
    if count > available:
        raise ValueError("Selected images must total 16,777,216 pixels or less.")
    return count


def confirm_image(parent, attachment, target, provider):
    """Preview the exact transmitted image and message. Cancel is the default."""
    return bool(confirm_images(parent, (attachment,), target, provider))


def _bind_image_action(button, tabs, action):
    """A press belongs to the reviewed selection and order, even after a round trip."""
    pending = False

    def remember():
        nonlocal pending
        pending = True

    def invalidate():
        nonlocal pending
        pending = False
        button.setDown(False)

    def finish():
        if pending:
            invalidate()
            action()

    button.pressed.connect(remember)
    tabs.currentChanged.connect(invalidate)
    tabs.tabBar().tabMoved.connect(invalidate)
    button.clicked.connect(finish)


def _image_order_controls(tabs, update_count):
    controls = QHBoxLayout()
    earlier = QPushButton("Move earlier")
    later = QPushButton("Move later")
    remove = QPushButton("Remove image")
    for button in (earlier, later, remove):
        button.setAutoDefault(False)
        controls.addWidget(button)

    def update_buttons():
        earlier.setEnabled(tabs.currentIndex() > 0)
        later.setEnabled(tabs.currentIndex() < tabs.count() - 1)
        remove.setEnabled(tabs.count() > 1)
        remove.setAccessibleName("Remove " + tabs.tabText(tabs.currentIndex()))

    def move(offset):
        index = tabs.currentIndex()
        destination = index + offset
        if 0 <= destination < tabs.count():
            tabs.tabBar().moveTab(index, destination)
            if not earlier.isEnabled() or not later.isEnabled():
                tabs.tabBar().setFocus()

    def remove_current():
        if tabs.count() <= 1:
            return
        page = tabs.currentWidget()
        tabs.removeTab(tabs.currentIndex())
        page.deleteLater()
        update_buttons()
        update_count(tabs.count())
        tabs.tabBar().setFocus()

    _bind_image_action(earlier, tabs, lambda: move(-1))
    _bind_image_action(later, tabs, lambda: move(1))
    _bind_image_action(remove, tabs, remove_current)
    tabs.currentChanged.connect(update_buttons)
    update_buttons()
    return controls


def confirm_images(parent, attachments, target, provider):
    """Return the reviewed attachments in send order, or an empty tuple on cancel."""
    dialog = QDialog(parent)
    multiple = len(attachments) > 1
    steering = isinstance(target, ImageSteerTarget)
    provider_id = target.provider if steering else target.lead
    recipient = provider if provider == provider_id else f"{provider} ({provider_id})"
    if steering:
        dialog.setWindowTitle("Review image steering")
    else:
        dialog.setWindowTitle("Review images and message" if multiple else "Review image and message")
    dialog.resize(660, 620)
    try:
        layout = QVBoxLayout(dialog)
        mode = "in read-only mode" if target.read_only else "with workspace write access"
        description = plain_label("")
        description.setWordWrap(True)
        layout.addWidget(description)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        send = buttons.addButton("Send", QDialogButtonBox.ButtonRole.AcceptRole)

        def update_count(count):
            media = f"these {count} images and message" if count > 1 else "this image and message"
            if steering:
                kind = "worker" if target.worker else "turn"
                description.setText(
                    f"Steer {recipient} · {kind} {target.run_id} {mode}. "
                    f"Only this active run receives {media}. The provider may retain the images."
                )
                send.setText("Steer selected run")
            else:
                description.setText(f"{recipient} will receive {media} {mode}. This starts a provider call.")
                send.setText("Send images and message" if count > 1 else "Send image and message")

        update_count(len(attachments))
        if not steering:
            workspace = QTextEdit()
            workspace.setAccessibleName("Image send workspace")
            workspace.setReadOnly(True)
            workspace.setTabChangesFocus(True)
            workspace.setMaximumHeight(workspace.fontMetrics().lineSpacing() * 3 + 12)
            workspace.setPlainText(workspace_review_label(target.workspace))
            layout.addWidget(workspace)
            history = "New thread"
            if target.history.thread:
                history = f"Resume thread {target.history.thread}"
            capture = "Collect command output" if target.capture else "No command output collection"
            route = plain_label(f"{history} · {capture}", "muted")
            route.setWordWrap(True)
            layout.addWidget(route)

        if multiple:
            tabs = QTabWidget()
            tabs.setMovable(True)
            tabs.setAccessibleName("Images in send order")
            for index, attachment in enumerate(attachments, start=1):
                label = f"Image {index}"
                position = tabs.addTab(_image_preview(attachment, f"{label} to send"), label)
                tabs.tabBar().setTabData(position, index - 1)
            layout.addLayout(_image_order_controls(tabs, update_count))
            layout.addWidget(tabs, 1)
            _bind_image_action(send, tabs, dialog.accept)
        else:
            layout.addWidget(_image_preview(attachments[0], "Image to send"), 1)
            send.clicked.connect(dialog.accept)

        model = target.model or "Provider default model"
        if target.reasoning:
            model += f" · {target.reasoning} reasoning"
        model_label = plain_label(model, "muted")
        model_label.setWordWrap(True)
        layout.addWidget(model_label)
        layout.addWidget(plain_label("Message"))
        prompt = QPlainTextEdit(target.draft)
        prompt.setAccessibleName("Message to send")
        prompt.setReadOnly(True)
        prompt.setMaximumHeight(110)
        layout.addWidget(prompt)

        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        send.setAutoDefault(False)
        cancel.setDefault(True)
        cancel.setFocus()
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return ()
        if not multiple:
            return tuple(attachments)
        return tuple(attachments[tabs.tabBar().tabData(index)] for index in range(tabs.count()))
    finally:
        dialog.deleteLater()


class ImagePreview(QScrollArea):
    """Fit the full image into the visible pane unless actual size is selected."""

    def __init__(self, image, accessible_name):
        super().__init__()
        self._image = image
        self._actual_size = False
        preview = QLabel()
        preview.setAccessibleName(accessible_name)
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWidget(preview)
        self._display()

    def set_actual_size(self, enabled):
        self._actual_size = enabled
        self._display()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if not self._actual_size:
            self._display()

    def _display(self):
        available = self.viewport().size()
        if available.isEmpty():
            return
        pixmap = self._image
        if not self._actual_size:
            pixmap = self._image.scaled(
                available, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
            )
        self.widget().setPixmap(pixmap)
        self.widget().resize(pixmap.size())


def _image_preview(attachment, accessible_name):
    image = QPixmap()
    if not image.loadFromData(attachment.data):
        raise ValueError("A prepared image could not be previewed.")

    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 0)
    size = plain_label(f"{attachment.media_subtype.upper()} · {image.width()} × {image.height()}", "muted")
    layout.addWidget(size)
    preview = ImagePreview(image, accessible_name)
    layout.addWidget(preview, 1)
    actual_size = QCheckBox("Show at actual size")
    actual_size.toggled.connect(preview.set_actual_size)
    layout.addWidget(actual_size)
    return page
