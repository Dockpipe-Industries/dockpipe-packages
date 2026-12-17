"""Plan one file change and publish it through Dockpipe's Files service."""

import base64
from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from workspace_files import DIRECTIONAL_MARKS, relative_parts


SCHEMA = "dockpipe.files/v1"
LIMIT = 1 << 20
REPORT_DIFF_BYTES = 8192
REPORT_DIFF_FILES = 16
MAX_PARTIAL_LAYOUTS = 32
NO_NEWLINE = r"\ No newline at end of file"
HEADER = re.compile(r"@@ -(\d{1,8})(?:,(\d{1,8}))? \+(\d{1,8})(?:,(\d{1,8}))? @@(?: .*)?", re.ASCII)
INDEX = re.compile(r"index ([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})(?: (100644|100755))?")
EDITED_RENAME = re.compile(r"similarity index [0-9]{1,2}%")
INVALID = "Select a complete text diff for one file. Mode changes are unsupported."
EMPTY_BLOBS = (
    hashlib.sha1(b"blob 0\0", usedforsecurity=False).hexdigest(),
    hashlib.sha256(b"blob 0\0").hexdigest(),
)


class ReviewReadError(ValueError):
    """The source could not be read before submitting a file change."""


class MoveContentError(ValueError):
    """Files confirmed the move but could not confirm the following write."""

    def __init__(self, edit):
        super().__init__(
            f"Moved {edit.path} to {edit.destination}, but the content update was not confirmed. "
            "Inspect the destination in Files before making further changes."
        )
        self.recovery = "Move confirmed. Check both paths in Files."
        if not edit.abbreviated_review:
            self.recovery += " If the original text remains, review Destination text only."


class ReviewHistoryError(ValueError):
    """Explain which part of a reviewed edit survived a history failure."""

    def __init__(self, message, recovery):
        super().__init__(message)
        self.recovery = recovery


@dataclass(frozen=True)
class FileSection:
    path: str
    lines: list[str]
    action: str = "write"
    destination: str = ""
    blobs: tuple[str, str] | None = None
    content_blob: str | None = None
    blob_prefixes: tuple[str, str] | None = None
    skipped_modes: tuple[str, str] | None = None

    def line_counts(self, hunk: int | None = None) -> tuple[int, int] | None:
        """Count additions and deletions in validated hunk bodies, in patch order."""
        number = 0
        added = 0
        removed = 0
        for line in self.lines:
            if line.startswith("@@ "):
                number += 1
                if hunk is not None and number > hunk:
                    break
            elif hunk is None or number == hunk:
                if line.startswith("+"):
                    added += 1
                elif line.startswith("-"):
                    removed += 1
        if not added and not removed:
            return None
        return added, removed

    def operation(self, reverse):
        if reverse and self.action in ("create", "delete"):
            return "delete" if self.action == "create" else "create"
        return self.action

    def paths(self, reverse):
        if reverse and self.action in ("rename", "move_edit"):
            return self.destination, self.path
        return self.path, self.destination


@dataclass(frozen=True)
class DiffEdit:
    path: str
    revision: str
    result: bytes
    preview: str
    reverse: bool
    action: str
    destination: str = ""
    skipped_modes: tuple[str, str] | None = None
    ambiguous_starts: tuple[int, ...] = ()
    remaining_hunks: tuple[int, ...] = ()
    abbreviated_review: bool = False
    result_lines: tuple[int, ...] = ()
    source_content: bytes | None = field(default=None, repr=False)
    source_lines: tuple[int, ...] = ()
    destination_only: bool = False


@dataclass(frozen=True)
class DiffReview:
    edit: DiffEdit
    generation: str
    conversation: str
    run: str
    section: int
    hunk: int | None = None
    workspace_path: str | None = None
    sequence: int | None = None
    session: object | None = field(default=None, repr=False)


def workspace_candidate(workspace, section):
    """Offer one exact workspace prefix removal for a fully indexed text edit."""
    if not workspace.is_absolute() or section.action != "write" or not section.blobs:
        return None

    parts = relative_parts(section.path)
    root = workspace.parts[1:]
    matches = [
        count for count in range(1, min(len(root), len(parts) - 1) + 1)
        if tuple(parts[:count]) == root[-count:]
    ]
    if len(matches) != 1:
        return None

    candidate = "/".join(parts[matches[0]:])
    try:
        _check_path(candidate)
    except ValueError:
        return None
    return candidate


def _check_path(path):
    parts = relative_parts(path)
    if any(part.casefold() == ".git" for part in parts) or path.strip() != path:
        raise ValueError(INVALID)


@dataclass(frozen=True)
class GitPath:
    header: str
    rename: str
    path: str


def _git_path(name, prefix):
    if name.startswith('"'):
        match = re.fullmatch(r'"' + prefix + r'/((?:[^"\\]|\\[23][0-7]{2})+)"', name)
        if not match:
            raise ValueError(INVALID)
        encoded = match.group(1).encode("utf-8")
        decoded = re.sub(rb"\\([23][0-7]{2})", lambda part: bytes([int(part[1], 8)]), encoded)
        path = decoded.decode("utf-8")
        rename = f'"{match.group(1)}"'
    else:
        if not name.startswith(prefix + "/") or '"' in name:
            raise ValueError(INVALID)
        path = name[2:]
        rename = path
    _check_path(path)
    return GitPath(name, rename, path)


def quoted_git_paths(heading):
    """Split only when a quoted side identifies the boundary unambiguously."""
    names = heading.removeprefix("diff --git ")
    if names.startswith('"'):
        source, separator, destination = names.partition('" ')
        if not separator:
            raise ValueError(INVALID)
        source += '"'
    elif ' "b/' in names:
        source, _, destination = names.partition(' "b/')
        destination = '"b/' + destination
    else:
        return None
    return _git_path(source, "a"), _git_path(destination, "b")


def normalize_git_headers(lines):
    """Check raw names before normalizing headers. Never unescape patch contents."""
    quoted = quoted_git_paths(lines[0])
    if quoted:
        source, destination = quoted
        lines[0] = f"diff --git a/{source.path} b/{destination.path}"
        if len(lines) >= 4 and lines[1].startswith("similarity index "):
            if lines[2:4] != [f"rename from {source.rename}", f"rename to {destination.rename}"]:
                raise ValueError(INVALID)
            lines[2:4] = [f"rename from {source.path}", f"rename to {destination.path}"]

    for index, line in enumerate(lines[1:], 1):
        if line.startswith(("@@", "diff ")):
            break
        if not line.startswith("--- "):
            continue
        if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
            raise ValueError(INVALID)
        for offset, prefix in enumerate(("a", "b")):
            field = lines[index + offset]
            name = field[4:]
            if " " in name:
                name = name.removesuffix("\t")
            if quoted and name != "/dev/null":
                if name != quoted[offset].header:
                    raise ValueError(INVALID)
                name = f"{prefix}/{quoted[offset].path}"
            lines[index + offset] = field[:4] + name
        break


def _rename_section(lines):
    heading, _, old, new = lines
    if not old.startswith("rename from ") or not new.startswith("rename to "):
        raise ValueError(INVALID)
    source = old.removeprefix("rename from ")
    destination = new.removeprefix("rename to ")
    _check_path(source)
    _check_path(destination)
    if source == destination or heading != f"diff --git a/{source} b/{destination}":
        raise ValueError(INVALID)
    return FileSection(source, [], "rename", destination)


def _metadata_path(heading):
    # Without ---/+++ headers, require two identical paths even if the
    # name contains spaces or the literal separator.
    names = heading.removeprefix("diff --git a/")
    path = names[:(len(names) - len(" b/")) // 2]
    _check_path(path)
    if heading != f"diff --git a/{path} b/{path}":
        raise ValueError(INVALID)
    return path


def _mode_transition(old, new):
    if (old, new) not in (
        ("old mode 100644", "new mode 100755"),
        ("old mode 100755", "new mode 100644"),
    ):
        raise ValueError(INVALID)
    return old.removeprefix("old mode "), new.removeprefix("new mode ")


def _empty_section(lines):
    heading, mode, index = lines
    if mode == "new file mode 100644":
        action = "create"
    elif mode == "deleted file mode 100644":
        action = "delete"
    else:
        raise ValueError(INVALID)
    match = re.fullmatch(r"index ([0-9a-f]{7,64})\.\.([0-9a-f]{7,64})", index)
    if not match:
        raise ValueError(INVALID)
    old, new = match.groups()
    absent, present = (old, new) if action == "create" else (new, old)
    if absent != "0" * len(present) or not any(blob.startswith(present) for blob in EMPTY_BLOBS):
        raise ValueError(INVALID)
    return FileSection(_metadata_path(heading), [], action, content_blob=present)


def _complete_blobs(index):
    old, new = index.group(1, 2)
    if len(old) == len(new) and len(old) in (40, 64):
        return old, new
    return None


def _moved_edit(lines, blobs):
    source = lines[2].removeprefix("--- a/")
    destination = lines[3].removeprefix("+++ b/")
    _check_path(source)
    _check_path(destination)
    if lines[0] != f"diff --git a/{source} b/{destination}":
        raise ValueError(INVALID)
    return FileSection(source, lines[4:], "move_edit", destination, blobs)


def selected_section(body, number):
    # Use original provider bytes. QTextDocument normalizes line separators.
    if not body.startswith("diff --git ") or DIRECTIONAL_MARKS.search(body):
        raise ValueError(INVALID)
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]|\r(?!\n)", body):
        raise ValueError(INVALID)
    sections = re.split(r"(?m)(?=^diff --git )", body)[1:]
    if not 1 <= number <= len(sections):
        raise ValueError(INVALID)
    lines = sections[number - 1].removesuffix("\n").split("\n")
    move_modes = None
    if len(lines) >= 6 and lines[1].startswith("old mode ") and lines[3].startswith("similarity index "):
        move_modes = _mode_transition(lines[1], lines[2])
        # Quoted rename headers must still match the raw paths before decoding.
        del lines[1:3]
    normalize_git_headers(lines)
    if len(lines) == 4 and lines[1] == "similarity index 100%":
        return replace(_rename_section(lines), skipped_modes=move_modes)
    if len(lines) >= 8 and EDITED_RENAME.fullmatch(lines[1]):
        rename = _rename_section(lines[:4])
        if lines[5:7] != [f"--- a/{rename.path}", f"+++ b/{rename.destination}"]:
            raise ValueError(INVALID)
        index = INDEX.fullmatch(lines[4])
        if not index:
            raise ValueError(INVALID)
        # Git puts the mode on the index line only when it is unchanged.
        if bool(index.group(3)) == bool(move_modes):
            raise ValueError(INVALID)
        blobs = _complete_blobs(index)
        prefixes = None
        if not blobs:
            # Git's rename headers independently identify both paths. The
            # Codex format below has no such headers and still needs full IDs.
            prefixes = index.group(1, 2)
            if not all(7 <= len(prefix) < 40 for prefix in prefixes):
                raise ValueError(INVALID)
        return FileSection(
            rename.path, lines[7:], "move_edit", rename.destination, blobs,
            blob_prefixes=prefixes, skipped_modes=move_modes,
        )
    if move_modes:
        raise ValueError(INVALID)
    if len(lines) == 3:
        if lines[1].startswith("old mode "):
            modes = _mode_transition(lines[1], lines[2])
            return FileSection(_metadata_path(lines[0]), [], "mode", skipped_modes=modes)
        return _empty_section(lines)
    if len(lines) < 5:
        raise ValueError(INVALID)
    move_index = INDEX.fullmatch(lines[1])
    if (
        move_index and lines[2].startswith("--- a/") and lines[3].startswith("+++ b/")
        and lines[2][6:] != lines[3][6:]
    ):
        blobs = _complete_blobs(move_index)
        if not blobs or move_index.group(3):
            raise ValueError(INVALID)
        return _moved_edit(lines, blobs)
    heading = lines.pop(0)
    action = "write"
    skipped_modes = None
    if lines[0].startswith("old mode "):
        if len(lines) < 6:
            raise ValueError(INVALID)
        skipped_modes = _mode_transition(lines[0], lines[1])
        mixed_index = INDEX.fullmatch(lines[2])
        if not mixed_index or mixed_index.group(3):
            raise ValueError(INVALID)
        old, new = mixed_index.group(1, 2)
        if min(len(old), len(new)) < 7 or not old.strip("0") or not new.strip("0") or old == new:
            raise ValueError(INVALID)
        del lines[:2]
    elif lines[0] == "new file mode 100644":
        action = "create"
        lines.pop(0)
    elif lines[0] == "deleted file mode 100644":
        action = "delete"
        lines.pop(0)
    blobs = None
    blob_prefixes = None
    content_blob = None
    index = INDEX.fullmatch(lines[0])
    if index:
        lines.pop(0)
        if action == "write":
            blobs = _complete_blobs(index)
            if blobs is None:
                blob_prefixes = index.group(1, 2)
        else:
            old, new = index.group(1, 2)
            absent, present = (old, new) if action == "create" else (new, old)
            if index.group(3) or absent.strip("0") or not present.strip("0"):
                raise ValueError(INVALID)
            content_blob = present
    path = lines[0][6:] if action == "delete" else lines[1][6:]
    _check_path(path)
    old_path = "/dev/null" if action == "create" else f"a/{path}"
    new_path = "/dev/null" if action == "delete" else f"b/{path}"
    if heading != f"diff --git a/{path} b/{path}" or lines[:2] != [f"--- {old_path}", f"+++ {new_path}"]:
        raise ValueError(INVALID)
    if action != "write":
        if len(lines) < 4:
            raise ValueError(INVALID)
        header = HEADER.fullmatch(lines[2])
        empty_side = (1, 2) if action == "create" else (3, 4)
        if not header or header.group(*empty_side) != ("0", "0"):
            raise ValueError(INVALID)
    return FileSection(
        path, lines[2:], action, blobs=blobs, content_blob=content_blob, blob_prefixes=blob_prefixes,
        skipped_modes=skipped_modes,
    )


def _hunks(lines, *, full_index=False):
    position = 0
    old_end = 0
    new_end = 0
    while position < len(lines):
        match = HEADER.fullmatch(lines[position])
        if not match:
            raise ValueError(INVALID)
        position += 1
        old_start, removed, new_start, added = map(int, match.groups("1"))
        if (removed and not old_start) or (added and not new_start):
            raise ValueError(INVALID)
        if not full_index and (not removed or not added):
            expected = (1, 0) if removed else (0, 1)
            if position != 1 or (old_start, new_start) != expected:
                raise ValueError("A context-free change requires both complete Git blob IDs.")

        before = []
        after = []
        display = []
        while position < len(lines) and not lines[position].startswith("@@ "):
            line = lines[position]
            position += 1
            if not line or line[0] not in " +-":
                raise ValueError(INVALID)
            display.append(line)
            value = line[1:] + "\n"
            if position < len(lines) and lines[position] == NO_NEWLINE:
                value = line[1:]
                if not value:
                    raise ValueError(INVALID)
                display.append(NO_NEWLINE)
                position += 1
            for side, excluded in ((before, "+"), (after, "-")):
                if line[0] == excluded:
                    continue
                if side and not side[-1].endswith("\n"):
                    raise ValueError(INVALID)
                side.append(value)
        if len(before) != removed or len(after) != added or before == after:
            raise ValueError(INVALID)
        if position < len(lines) and (NO_NEWLINE in display or (not full_index and (not before or not after))):
            raise ValueError(INVALID)
        # A zero-length range names the gap after the numbered line.
        start = old_start - 1 if removed else old_start
        destination = new_start - 1 if added else new_start
        # Unchanged lines between hunks occupy the same space on both sides.
        if start < old_end or start - old_end != destination - new_end:
            raise ValueError(INVALID)
        old_end = start + removed
        new_end = destination + added
        yield start, before, destination, after, display


def review_section(body, number):
    """Check the entire section's syntax before offering a review or describing a worker edit."""
    section = selected_section(body, number)
    # A complete first hunk does not establish that the last one arrived.
    for _ in _hunks(section.lines, full_index=section.blobs is not None):
        pass
    return section


def _executable_report(raw):
    """Validate the regular-file layout for display without returning an editable section."""
    heading, _, remainder = raw.partition("\n")
    mode, _, content = remainder.partition("\n")
    if mode == "new file mode 100755":
        label = "Create"
    elif mode == "deleted file mode 100755":
        label = "Delete"
    else:
        return None

    # Only the exact mode header differs from the supported text format.
    regular_mode = mode.removesuffix("100755") + "100644"
    section = review_section(f"{heading}\n{regular_mode}\n{content}", 1)
    return f"{label} · {section.path} · mode 100755 · preview only"


def reported_files(body):
    """Describe bounded, structured diff sections without reading the workspace."""
    unavailable = "Could not identify all files. Check the worker's diff update."
    if not body.startswith("diff --git ") or len(body.encode("utf-8")) > REPORT_DIFF_BYTES:
        return (unavailable,)
    labels = {
        "write": "Edit",
        "create": "Create",
        "delete": "Delete",
        "rename": "Rename",
        "move_edit": "Move and edit",
        "mode": "Permissions",
    }
    descriptions = []
    sections = re.split(r"(?m)(?=^diff --git )", body, maxsplit=REPORT_DIFF_FILES + 1)[1:]
    for raw in sections[:REPORT_DIFF_FILES]:
        try:
            preview = _executable_report(raw)
            if preview:
                descriptions.append(preview)
                continue
            section = review_section(raw, 1)
        except ValueError:
            descriptions.append(unavailable)
            continue
        line = f"{labels[section.action]} · {section.path}"
        if section.destination:
            line += f" → {section.destination}"
        if section.skipped_modes:
            old_mode, new_mode = section.skipped_modes
            scope = "preview only" if section.action == "mode" else "text only in Agents"
            if section.action == "move_edit":
                scope = "move and text only in Agents"
            elif section.action == "rename":
                scope = "rename only in Agents"
            line += f" · mode {old_mode} → {new_mode} · {scope}"
        descriptions.append(line)
    if len(sections) > REPORT_DIFF_FILES:
        descriptions.append(f"More than {REPORT_DIFF_FILES} file sections. Check the full diff update.")
    return tuple(descriptions)


def _git_lines(text):
    """Keep LF on each line without copying every fragment to append it."""
    lines = text.splitlines(keepends=True)
    expected = text.count("\n")
    if text and not text.endswith("\n"):
        expected += 1
    if len(lines) == expected:
        return lines

    # Python also splits at bare CR and Unicode separators. Git treats
    # those as line content, so only LF can advance a hunk coordinate.
    return re.findall(r"[^\n]*\n|[^\n]+\Z", text)


def _matches_block(source, position, block):
    end = position + len(block)
    return end <= len(source) and source[position:end] == block


def _single_hunk(section, content, source, number, reverse):
    """Validate the whole section and locate one change without fuzzy matching."""
    selected = None
    offset = 0
    for index, change in enumerate(_hunks(section.lines), 1):
        start, before, _, after, display = change
        position = start + offset
        if index == number:
            expected = after if reverse else before
            if offset and _matches_block(source, start, expected) and _matches_block(source, position, expected):
                raise ValueError("The hunk matches both positions. Review the complete file.")
            selected = position, before, position, after, display
        elif index < number and len(before) != len(after):
            # An earlier edit may already be applied. Only shift the target
            # when the file identifies exactly one side of that earlier edit.
            original = _matches_block(source, position, before)
            updated = _matches_block(source, position, after)
            if original and updated and section.blobs:
                # Repeated context can hide an earlier line-count change.
                # Require both complete versions before moving the selected hunk.
                return _indexed_hunk(section, content, source, reverse, number, verify_blobs=True)
            if original == updated:
                raise ValueError("An earlier change makes the selected hunk's position uncertain. Review the file.")
            if updated:
                offset += len(after) - len(before)
    if selected is None:
        raise ValueError("Select an existing hunk in this file.")
    return selected


def _blob_id(content, *, sha256=False):
    header = f"blob {len(content)}\0".encode("ascii")
    if sha256:
        return hashlib.sha256(header + content).hexdigest()
    return hashlib.sha1(header + content, usedforsecurity=False).hexdigest()


def _matching_blob_id(content, recorded):
    # An abbreviated Git index does not identify the repository's hash algorithm.
    if len(recorded) <= 40:
        sha1 = _blob_id(content)
        if sha1.startswith(recorded):
            return sha1
    sha256 = _blob_id(content, sha256=True)
    if sha256.startswith(recorded):
        return sha256
    return None


def _matches_content_blob(content, recorded):
    return _matching_blob_id(content, recorded) is not None


def _review_content_blob(content, recorded):
    """Check the present side of a creation or deletion and flag prefix-only verification."""
    if not recorded:
        return False
    matched = _matching_blob_id(content, recorded)
    if matched is None:
        raise ValueError("File contents differ from the recorded Git blob. Review the complete diff.")
    return matched != recorded


def _matches_versions(section, original, updated):
    if section.blobs:
        sha256 = len(section.blobs[0]) == 64
        return section.blobs == (_blob_id(original, sha256=sha256), _blob_id(updated, sha256=sha256))
    if not section.blob_prefixes:
        return False
    # Both prefixes must describe objects in the same Git object format.
    old, new = section.blob_prefixes
    for sha256 in (False, True):
        if not _blob_id(original, sha256=sha256).startswith(old):
            continue
        if _blob_id(updated, sha256=sha256).startswith(new):
            return True
    return False


def _shares_prefix(before, after):
    """One version can still match at the same position after the edit."""
    return before[:len(after)] == after or after[:len(before)] == before


def _partial_layout(section, changes, source):
    """Return the unique hunk layout and both reconstructed file versions."""
    # Empty blocks and repeated lines can match both ways. Replay only the
    # ambiguous decisions, keeping one pair of file versions in memory.
    pending = [()]
    verified = None
    attempts = 0
    while pending:
        attempts += 1
        choices = pending.pop()
        decision = 0
        original = []
        updated = []
        cursor = 0
        layout = []
        for start, before, destination, after, _ in changes:
            gap = start - len(original)
            if gap < 0 or gap != destination - len(updated):
                raise ValueError(INVALID)
            position = cursor + gap
            old_matches = _matches_block(source, position, before)
            new_matches = _matches_block(source, position, after)
            if not old_matches and not new_matches:
                break
            if old_matches and new_matches:
                if decision == len(choices):
                    if attempts + len(pending) >= MAX_PARTIAL_LAYOUTS:
                        raise ValueError("Too many possible hunk positions. Review the complete file.")
                    pending.append(choices + (True,))
                    choices += (False,)
                applied = choices[decision]
                decision += 1
            else:
                applied = new_matches
            layout.append((position, applied))

            unchanged = source[cursor:position]
            original.extend(unchanged)
            original.extend(before)
            updated.extend(unchanged)
            updated.extend(after)
            cursor = position + len(after if applied else before)
        else:
            tail = source[cursor:]
            original.extend(tail)
            updated.extend(tail)
            old_bytes = "".join(original).encode("utf-8")
            new_bytes = "".join(updated).encode("utf-8")
            if not _matches_versions(section, old_bytes, new_bytes):
                continue
            if verified is not None:
                raise ValueError("The current file matches multiple hunk layouts. Review the complete file.")
            # Enforce the same line boundaries and size limits as a full edit.
            plan_edit(section, old_bytes, False, verify_blobs=True)
            verified = layout, old_bytes, new_bytes
    return verified


def _partial_hunk_position(section, changes, source, number, reverse):
    verified = _partial_layout(section, changes, source)
    if verified is None:
        raise ValueError("The selected hunk does not match the recorded file versions.")
    layout, _, _ = verified
    position, applied = layout[number - 1]
    if applied != reverse:
        raise ValueError("The selected hunk already appears in the file.")
    return position


def _can_finish_partial(section, changes, content):
    if section.blobs:
        return True
    old, new = section.blob_prefixes
    if min(len(old), len(new)) < 7 or old == new or not old.strip("0") or not new.strip("0"):
        return False
    # Short IDs can confirm a reconstruction but cannot choose between
    # possible layouts. Every hunk must identify its own side by its lines.
    if any(_shares_prefix(before, after) for _, before, _, after, _ in changes):
        return False
    return not _matches_content_blob(content, old) and not _matches_content_blob(content, new)


def _remaining_changes(changes, layout, reverse):
    """Keep target coordinates and measure the source side in the current file."""
    pending = []
    numbers = []
    for number, (change, state) in enumerate(zip(changes, layout), 1):
        position, applied = state
        if applied != reverse:
            continue
        start, before, destination, after, display = change
        if reverse:
            destination = position
        else:
            start = position
        pending.append((start, before, destination, after, display))
        numbers.append(number)
    return pending, tuple(numbers)


def _indexed_hunk(section, content, source, reverse, number, *, verify_blobs):
    """Verify both versions for a shorter path, ambiguous lines or an excluded mode change."""
    changes = list(_hunks(section.lines, full_index=section.blobs is not None))
    if not 1 <= number <= len(changes):
        raise ValueError("Select an existing hunk in this file.")

    start, before, destination, after, display = changes[number - 1]
    context_free = any(not old or not new for _, old, _, new, _ in changes)
    if context_free and not section.blobs:
        return None
    # With repeated lines, a deletion can match again after it was applied.
    # Other hunks in the same file do not disambiguate the selected change.
    if not verify_blobs and not section.skipped_modes and not context_free and not _shares_prefix(before, after):
        # Ordinary contextual hunks can coexist with unrelated local edits.
        return None

    original, updated = section.blobs or section.blob_prefixes
    expected, target = (updated, original) if reverse else (original, updated)
    if _matches_content_blob(content, target):
        raise ValueError("The selected hunk already appears in the file.")
    if _matches_content_blob(content, expected):
        # Check every hunk and the opposite blob before using this endpoint.
        plan_edit(section, content, reverse, verify_blobs=True)
        position = destination if reverse else start
    elif len(changes) > 1 and (
        section.blobs or all(not _shares_prefix(old, new) for _, old, _, new, _ in changes)
    ):
        # With short IDs, require every block to identify its own side.
        # Only complete IDs can disambiguate competing layouts.
        position = _partial_hunk_position(section, changes, source, number, reverse)
    else:
        # One change may already have been applied or reverted. Accept the
        # opposite direction only if it reconstructs the exact other endpoint.
        position = start if reverse else destination
        remove, insert = (after, before) if reverse else (before, after)
        if not _matches_block(source, position, remove):
            raise ValueError("The selected hunk does not match the recorded file versions.")
        candidate = source[:position] + insert + source[position + len(remove):]
        restored = "".join(candidate).encode("utf-8")
        if not _matches_content_blob(restored, target):
            raise ValueError("The selected hunk does not restore the recorded file version.")
        plan_edit(section, restored, not reverse, verify_blobs=True)

    return position, before, position, after, display


def _rename_preview_content(content):
    """Allow text review without excluding binary files from rename operations."""
    if b"\0" in content:
        return None
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return content


def plan_edit(section, content, reverse, *, hunk=None, verify_blobs=False, destination_only=False):
    path, destination_path = section.paths(reverse)
    lines = section.lines
    action = section.operation(reverse)
    if action == "move_edit" and hunk is not None:
        raise ValueError("Select the complete file to move it and apply all its changes.")
    if destination_only:
        if action != "move_edit" or not section.blobs:
            raise ValueError("Choose a move with both complete Git blob IDs.")
        # Keep full move verification. Only the preview and final write target change.
        path = destination_path
        destination_path = ""
    if len(content) > LIMIT:
        raise ValueError("Select a file of at most 1 MiB.")
    if not lines:
        if hunk is not None:
            raise ValueError("Select the complete file for this operation.")
        revision = hashlib.sha256(content).hexdigest()
        if action == "rename":
            preview = f"rename from {path}\nrename to {destination_path}\n\n{len(content)} bytes\nSHA-256 {revision}"
            source_content = _rename_preview_content(content)
        elif action in ("create", "delete") and not content:
            preview = f"{action.capitalize()} empty file {path} (0 bytes)"
            source_content = content if action == "delete" else None
        else:
            raise ValueError(INVALID)
        return DiffEdit(
            path, revision, content, preview, reverse, action, destination_path, section.skipped_modes,
            source_content=source_content,
            abbreviated_review=_review_content_blob(content, section.content_blob),
        )
    if b"\0" in content:
        raise ValueError("Select a UTF-8 text file of at most 1 MiB.")
    source = _git_lines(content.decode("utf-8"))
    output = []
    preview = [
        "--- /dev/null" if action == "create" else f"--- a/{path}",
        "+++ /dev/null" if action == "delete" else f"+++ b/{destination_path or path}",
    ]
    cursor = 0
    ambiguous_starts = []
    result_lines = []
    source_lines = []
    full_index = section.blobs is not None and hunk is None
    check_blobs = action == "move_edit" or (hunk is None and (verify_blobs or section.skipped_modes is not None))
    remaining_hunks = ()
    if full_index:
        target = section.blobs[0] if reverse else section.blobs[1]
        current_blob = _blob_id(content, sha256=len(target) == 64)
        if current_blob == target:
            raise ValueError("This change already appears in the file.")

    indexed_hunk = None
    if hunk is not None and (section.blobs or section.blob_prefixes):
        indexed_hunk = _indexed_hunk(section, content, source, reverse, hunk, verify_blobs=verify_blobs)

    if hunk is None:
        changes = _hunks(lines, full_index=full_index)
        if action == "write" and (section.blob_prefixes or (full_index and current_blob not in section.blobs)):
            changes = list(changes)
            if len(changes) > 1 and _can_finish_partial(section, changes, content):
                verified = _partial_layout(section, changes, source)
                if verified is not None:
                    layout, original_bytes, updated_bytes = verified
                    expected_result = original_bytes if reverse else updated_bytes
                    changes, remaining_hunks = _remaining_changes(changes, layout, reverse)
    elif indexed_hunk is not None:
        changes = [indexed_hunk]
    elif verify_blobs:
        raise ValueError("The selected hunk requires both recorded file versions.")
    elif section.skipped_modes:
        # A single hunk need not produce the complete target blob. Require
        # _indexed_hunk to verify the full patch before allowing a partial edit.
        raise ValueError("Select the whole file to verify the text separately from the permission change.")
    else:
        changes = [_single_hunk(section, content, source, hunk, reverse)]
    for start, before, destination, after, display in changes:
        if reverse:
            start, destination = destination, start
            before, after = after, before
        end = start + len(before)
        if start < cursor or end > len(source) or destination != len(output) + start - cursor:
            raise ValueError("The selected change does not match the current file positions.")
        indexed_context = hunk is None and section.blob_prefixes is not None and bool(before and after)
        if (full_index or indexed_context) and _shares_prefix(before, after):
            # A later unrelated edit can mask an already applied deletion
            # by changing the file hash while leaving a duplicate in place.
            if indexed_context and not check_blobs:
                target = section.blob_prefixes[0] if reverse else section.blob_prefixes[1]
                if _matches_content_blob(content, target):
                    raise ValueError("This change already appears in the file.")
            check_blobs = True
            if not before and start and not source[start - 1].endswith("\n"):
                raise ValueError("An insertion must start at a line boundary.")
        if not full_index and indexed_hunk is None and end != len(source) and (not before or not after):
            raise ValueError("The selected change requires the end of the file.")
        if end != len(source) and after and not after[-1].endswith("\n"):
            raise ValueError("The selected change requires the end of the file.")
        if not _matches_block(source, start, before):
            raise ValueError("The current file does not match this change. Check the direction and review again.")
        # A shorter prefix matches even if the provider already removed a
        # copy. Without blob IDs the reviewer must distinguish those states.
        if (
            not section.blobs and not section.blob_prefixes
            and 0 < len(after) < len(before) and _shares_prefix(before, after)
        ):
            ambiguous_starts.append(start + 1)
        if (
            not full_index and not indexed_context and indexed_hunk is None and before
            and len(after) > len(before) and _matches_block(source, start, after)
        ):
            raise ValueError("This change already appears in the file.")
        output.extend(source[cursor:start])
        output.extend(after)
        cursor = end
        old_line = start + 1 if before else start
        new_line = destination + 1 if after else destination
        preview.append(f"@@ -{old_line},{len(before)} +{new_line},{len(after)} @@")
        # Point at the first change after leading context, in the prepared
        # direction. A pure removal points to the gap it leaves behind.
        leading = 0
        for line in display:
            if not line.startswith(" "):
                break
            leading += 1
        source_lines.append(start + leading + 1)
        result_lines.append(destination + leading + 1)
        for line in display:
            if reverse and line[0] in "+-":
                line = ("+" if line[0] == "-" else "-") + line[1:]
            preview.append(line)
    output.extend(source[cursor:])
    result = "".join(output).encode("utf-8")
    if result == content or len(result) > LIMIT:
        raise ValueError("No change or the result exceeds the 1 MiB editor limit.")
    if (action == "delete" and result) or (action == "create" and content):
        raise ValueError(INVALID)
    present = result if action == "create" else content
    abbreviated_content = _review_content_blob(present, section.content_blob)
    if remaining_hunks:
        # The current bytes are a mixture. Both complete versions were
        # verified by _partial_layout. Check the actual planned output too.
        if result != expected_result:
            raise ValueError("The remaining changes do not reproduce the recorded file.")
    elif check_blobs:
        original, updated = (result, content) if reverse else (content, result)
        if not _matches_versions(section, original, updated):
            if action == "move_edit":
                raise ValueError("The complete file or result differs from the recorded move. Check both paths.")
            raise ValueError("The complete file or result differs from the recorded diff. Review the current file.")
    revision = hashlib.sha256(content).hexdigest()
    return DiffEdit(
        path, revision, result, "\n".join(preview), reverse, "write" if destination_only else action, destination_path,
        section.skipped_modes, ambiguous_starts=tuple(ambiguous_starts), remaining_hunks=remaining_hunks,
        destination_only=destination_only,
        result_lines=tuple(result_lines),
        source_content=content if action != "create" else None,
        source_lines=tuple(source_lines),
        abbreviated_review=abbreviated_content or bool(
            section.blob_prefixes and (remaining_hunks or check_blobs or indexed_hunk is not None)
        ),
    )


def _files(workspace, action, path, **fields):
    binary = Path(os.environ.get("DOCKPIPE_BIN", ""))
    if not binary.is_absolute() or not workspace.is_absolute():
        raise ValueError("Open the workspace through Dockpipe to edit files.")
    request = {"schema": SCHEMA, "action": action, "path": path, **fields}
    data = json.dumps({"root": str(workspace), "request": request}).encode()
    try:
        response = subprocess.run(
            [str(binary), "files", "--request", "-"], input=data, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=True, timeout=27,
        )
        record = json.loads(response.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as error:
        if action == "read":
            raise ReviewReadError(
                "Dockpipe Files could not read the file. Check that it still exists at the reviewed path."
            ) from error
        raise ValueError("Dockpipe Files could not confirm the operation. Check the file before retrying.") from error
    expected = fields["destination"] if action == "rename" else path
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or record.get("path") != expected:
        raise ValueError("Dockpipe returned an unexpected file response. Check the workspace.")
    return record


def prepare_edit(workspace, body, number, reverse, *, hunk=None, workspace_path=None):
    section = selected_section(body, number)
    if section.action == "mode":
        raise ValueError("Permission changes can only be previewed.")
    destination_only = section.action == "move_edit" and workspace_path is not None
    if destination_only:
        _, destination = section.paths(reverse)
        if workspace_path != destination or not section.blobs or hunk is not None:
            raise ValueError("Select the whole move with both complete Git blob IDs and confirm its destination.")
    elif workspace_path is not None:
        if workspace_path != workspace_candidate(workspace, section):
            raise ValueError("Select a complete indexed edit and confirm its workspace path again.")
        section = replace(section, path=workspace_path)

    if section.operation(reverse) == "create":
        # Only the exclusive create can determine absence at publication time.
        return plan_edit(section, b"", reverse, hunk=hunk)
    source, destination = section.paths(reverse)
    record = _files(workspace, "read", destination if destination_only else source)
    content = record.get("content", "")
    if not isinstance(content, str):
        raise ValueError("Invalid file contents.")
    edit = plan_edit(
        section, base64.b64decode(content, validate=True), reverse,
        hunk=hunk, verify_blobs=workspace_path is not None, destination_only=destination_only,
    )
    if record.get("revision") != edit.revision:
        raise ValueError("The file revision did not match the read. Reopen the preview.")
    return edit


def _move_file(workspace, edit):
    try:
        result = _files(workspace, "rename", edit.path, revision=edit.revision, destination=edit.destination)
    except ValueError as error:
        raise ValueError("Dockpipe Files could not confirm the move. Check both paths before retrying.") from error
    if result.get("revision") != edit.revision:
        raise ValueError("Could not confirm the renamed file revision. Check both paths before retrying.")


def publish_edit(workspace, edit):
    if edit.action in ("rename", "move_edit"):
        _move_file(workspace, edit)
        if edit.action == "move_edit":
            try:
                _save_contents(workspace, "write", edit.destination, edit)
            except ValueError as error:
                # A lost reply can mean the write succeeded. An automatic
                # rollback could move a different writer's changes.
                raise MoveContentError(edit) from error
        return
    if edit.action == "delete":
        _files(workspace, "delete", edit.path, revision=edit.revision)
        return
    _save_contents(workspace, edit.action, edit.path, edit)


def _save_contents(workspace, action, path, edit):
    fields = {"content": base64.b64encode(edit.result).decode("ascii")}
    if action == "write":
        fields["revision"] = edit.revision
    elif action != "create":
        raise ValueError(INVALID)
    try:
        result = _files(workspace, action, path, **fields)
    except ValueError as error:
        if action != "create":
            raise
        raise ValueError(
            "Dockpipe Files could not confirm file creation. A file may already exist at this path. "
            "Check its contents in Files before retrying."
        ) from error
    if result.get("revision") != hashlib.sha256(edit.result).hexdigest():
        raise ValueError("Could not confirm the saved revision. Check the file before retrying.")
