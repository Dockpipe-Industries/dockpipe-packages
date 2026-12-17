"""Validate provider file names and read only explicitly requested workspace text."""

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import PureWindowsPath
import re
import stat
import unicodedata


MAX_FILE_BYTES = 32 * 1024
MAX_RESULTS = 64
DIRECTIONAL_MARKS = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def relative_parts(value):
    """Validate the wire spelling before any path normalization takes place."""
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 4096:
        raise ValueError("Invalid workspace file name.")
    if "\\" in value or ":" in value or DIRECTIONAL_MARKS.search(value):
        raise ValueError("Invalid workspace file name.")
    if any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in value):
        raise ValueError("Invalid workspace file name.")
    parts = value.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError("Expected a relative workspace file name.")
        if os.name == "nt":
            if hasattr(os.path, "isreserved"):
                reserved = os.path.isreserved(part)
            else:
                reserved = part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
            if reserved:
                raise ValueError("Unsupported Windows workspace file name.")
    return parts


def file_option(event, paths):
    """Keep only the result rank and relative name. Never open a result here."""
    path = event.get("text")
    relative_parts(path)
    rank = len(paths) + 1
    if rank > MAX_RESULTS or event.get("id") != f"file-{rank}" or path in paths:
        raise ValueError("Invalid workspace file search result.")
    paths.add(path)
    return {"id": event["id"], "text": path}


@contextmanager
def _open_posix(workspace, parts):
    """Walk from the workspace using directory handles without following links."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(workspace, directory_flags)
    try:
        for component in parts[:-1]:
            child = os.open(component, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        metadata = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Select a regular workspace text file.")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(parts[-1], flags, dir_fd=parent)
        try:
            if not os.path.samestat(metadata, os.fstat(descriptor)):
                raise ValueError("The selected file changed. Search again.")
            yield descriptor
        finally:
            os.close(descriptor)
    finally:
        os.close(parent)


def _windows_file_info(workspace, parts):
    path = workspace
    for part in parts:
        path = path / part
        if path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Select a file without links or junctions.")
    if not path.resolve(strict=True).is_relative_to(workspace):
        raise ValueError("Select a file inside this workspace.")
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode) or not metadata.st_ino:
        raise ValueError("Select a regular workspace text file.")
    return metadata


@contextmanager
def _open_windows(workspace, parts):
    """Check the resolved path and handle identity before consuming any bytes."""
    before = _windows_file_info(workspace, parts)
    descriptor = os.open(workspace.joinpath(*parts), os.O_RDONLY | os.O_BINARY)
    try:
        opened = os.fstat(descriptor)
        if not os.path.samestat(before, opened) or not os.path.samestat(opened, _windows_file_info(workspace, parts)):
            raise ValueError("The selected file changed. Search again.")
        yield descriptor
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class WorkspacePage:
    text: str
    index: int
    count: int
    version: tuple


def _version(descriptor):
    info = os.fstat(descriptor)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _page_boundary(data, offset):
    # Move the boundary to the start of the character or CRLF spanning it.
    if data[offset - 1:offset + 1] == b"\r\n":
        return offset - 1
    for back in range(4):
        if data[offset - back] & 0xC0 != 0x80:
            return offset - back
    raise ValueError("Choose a UTF-8 text file.")


def read_workspace_page(workspace, relative_path, index=0, version=None):
    """Read one local comparison page without increasing the attachment limit."""
    parts = relative_parts(relative_path)
    open_selected = _open_windows if os.name == "nt" else _open_posix
    changed = "The workspace file changed. Choose View current file to restart."
    try:
        with open_selected(workspace, parts) as descriptor:
            current = _version(descriptor)
            if version is not None and current != version:
                raise ValueError(changed)
            size = current[2]
            count = max(1, (size + MAX_FILE_BYTES - 1) // MAX_FILE_BYTES)
            if type(index) is not int or not 0 <= index < count:
                raise ValueError("Invalid workspace file page.")

            start = index * MAX_FILE_BYTES
            end = min(size, start + MAX_FILE_BYTES)
            # Three preceding bytes cover the longest UTF-8 prefix. One
            # following byte distinguishes a split character from an exact cut.
            origin = max(0, start - 3)
            length = min(size, end + 1) - origin
            with os.fdopen(descriptor, "rb", buffering=0, closefd=False) as stream:
                stream.seek(origin)
                data = stream.read(length)
            if len(data) != length or _version(descriptor) != current:
                raise ValueError(changed)

        left = _page_boundary(data, start - origin) if start else 0
        right = _page_boundary(data, end - origin) if end < size else len(data)
        page = data[left:right]
        if b"\0" in page:
            raise ValueError("Choose a UTF-8 text file.")
        return WorkspacePage(page.decode("utf-8"), index, count, current)
    except UnicodeDecodeError:
        raise ValueError("Choose a UTF-8 text file.") from None
    except FileNotFoundError:
        if version is not None:
            raise ValueError(changed) from None
        raise ValueError("The selected path was not found in the workspace.") from None
    except (OSError, RuntimeError):
        raise ValueError("Could not read this workspace file. Check the selection and try again.") from None


def read_workspace_text(workspace, relative_path):
    parts = relative_parts(relative_path)
    open_selected = _open_windows if os.name == "nt" else _open_posix
    try:
        with open_selected(workspace, parts) as descriptor:
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("Choose a workspace text file up to 32 KiB.")
        if b"\0" in data:
            raise ValueError("Choose a UTF-8 text file.")
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("Choose a UTF-8 text file.") from None
    except (OSError, RuntimeError):
        raise ValueError("Could not read this workspace file. Check the selection and search again.") from None
