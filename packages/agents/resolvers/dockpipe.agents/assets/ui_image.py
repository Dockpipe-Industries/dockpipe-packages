"""Read, sanitize, and review a single local image for the lead agent."""

import base64
from dataclasses import dataclass
import os
import stat

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, Qt
from PySide6.QtGui import QImage, QImageReader, QPixmap
from PySide6.QtWidgets import QCheckBox, QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QScrollArea, QVBoxLayout

from ui_common import plain_label


MAX_IMAGE_BYTES = 512 * 1024
MAX_IMAGE_DIMENSION = 4096
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True)
class ReviewedImage:
    data: bytes
    media_subtype: str

    @property
    def data_url(self):
        contents = base64.b64encode(self.data).decode("ascii")
        return f"data:image/{self.media_subtype};base64,{contents}"


@dataclass(frozen=True)
class ImageSendTarget:
    conversation: str
    lead: str
    draft: str
    model: str
    reasoning: str
    read_only: bool

    @property
    def expected_route(self):
        return self.lead, self.model, self.reasoning


def load_image(path):
    """Read one stable regular file and return a metadata-free PNG or JPEG."""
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
            if opened.st_size > MAX_IMAGE_BYTES:
                raise ValueError("Choose an image no larger than 512 KiB.")
            # Read from the checked descriptor. The selected path is never reopened.
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                encoded = stream.read(MAX_IMAGE_BYTES + 1)
            after = os.fstat(descriptor)
            if (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError("The selected file changed. Select it again.")
        finally:
            os.close(descriptor)
    except OSError as error:
        raise ValueError("The selected image could not be read.") from error

    if len(encoded) > MAX_IMAGE_BYTES:
        raise ValueError("Choose an image no larger than 512 KiB.")
    return _sanitize(encoded)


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


def _sanitize(encoded):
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

    decoded = reader.read()
    if decoded.isNull() or not _supported_size(decoded.width(), decoded.height()):
        raise ValueError("The selected image could not be decoded.")

    # Create a view of only the pixel buffer so the encoder sees no source metadata.
    pixels = decoded.convertToFormat(QImage.Format.Format_RGBA8888)
    clean = QImage(pixels.constBits(), pixels.width(), pixels.height(), pixels.bytesPerLine(), pixels.format())
    result = QBuffer()
    result.open(QIODevice.OpenModeFlag.WriteOnly)
    if not clean.save(result, image_format.decode("ascii"), 85 if image_format == b"jpeg" else -1):
        raise ValueError("The selected image could not be prepared.")
    if result.size() > MAX_IMAGE_BYTES:
        raise ValueError("The prepared image exceeds 512 KiB. Choose a smaller image.")
    return ReviewedImage(bytes(result.data()), image_format.decode("ascii"))


def _supported_size(width, height):
    return 1 <= width <= MAX_IMAGE_DIMENSION and 1 <= height <= MAX_IMAGE_DIMENSION


def confirm_image(parent, attachment, target, provider):
    """Preview the exact transmitted image and message. Cancel is the default."""
    dialog = QDialog(parent)
    dialog.setWindowTitle("Review image and message")
    dialog.resize(660, 620)
    try:
        layout = QVBoxLayout(dialog)
        mode = "in read-only mode" if target.read_only else "with workspace write access"
        description = plain_label(f"{provider} will receive this image and message {mode}. This starts a provider call.")
        description.setWordWrap(True)
        layout.addWidget(description)

        image = QPixmap()
        if not image.loadFromData(attachment.data):
            raise ValueError("The prepared image could not be previewed.")
        size = plain_label(f"{attachment.media_subtype.upper()} · {image.width()} × {image.height()}", "muted")
        layout.addWidget(size)
        preview = QLabel()
        preview.setAccessibleName("Image to send")
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        fit = image.scaled(540, 300, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        preview.setPixmap(fit)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(preview)
        layout.addWidget(scroll, 1)
        actual_size = QCheckBox("Show at actual size")
        actual_size.toggled.connect(lambda enabled: preview.setPixmap(image if enabled else fit))
        layout.addWidget(actual_size)

        model = target.model or "Provider default model"
        if target.reasoning:
            model += f" · {target.reasoning} reasoning"
        model_label = plain_label(model, "muted")
        model_label.setWordWrap(True)
        layout.addWidget(model_label)
        layout.addWidget(plain_label("Message"))
        prompt = QPlainTextEdit(target.draft.strip())
        prompt.setAccessibleName("Message to send")
        prompt.setReadOnly(True)
        prompt.setMaximumHeight(110)
        layout.addWidget(prompt)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        send = buttons.addButton("Send image and message", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        send.setAutoDefault(False)
        cancel.setDefault(True)
        cancel.setFocus()
        send.clicked.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()
