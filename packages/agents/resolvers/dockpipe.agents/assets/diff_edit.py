"""Plan one file change and publish it through Dockpipe's Files service."""

import base64
from dataclasses import dataclass, replace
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
NO_NEWLINE = r"\ No newline at end of file"
HEADER = re.compile(r"@@ -(\d{1,8})(?:,(\d{1,8}))? \+(\d{1,8})(?:,(\d{1,8}))? @@(?: .*)?", re.ASCII)
INDEX = re.compile(r"index ([0-9a-f]{4,64})\.\.([0-9a-f]{4,64})(?: (100644|100755))?")
INVALID = "Select a complete text diff for one file. Mode changes are unsupported."
EMPTY_BLOBS = (
    hashlib.sha1(b"blob 0\0", usedforsecurity=False).hexdigest(),
    hashlib.sha256(b"blob 0\0").hexdigest(),
)


@dataclass(frozen=True)
class FileSection:
    path: str
    lines: list[str]
    action: str = "write"
    destination: str = ""
    blobs: tuple[str, str] | None = None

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


@dataclass(frozen=True)
class DiffReview:
    edit: DiffEdit
    generation: str
    conversation: str
    run: str
    section: int
    hunk: int | None = None
    workspace_path: str | None = None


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
    # Git supplies no ---/+++ pair. Require exactly two copies of the path,
    # even when its name contains spaces or the literal separator.
    names = heading.removeprefix("diff --git a/")
    path = names[:(len(names) - len(" b/")) // 2]
    _check_path(path)
    if heading != f"diff --git a/{path} b/{path}":
        raise ValueError(INVALID)
    return FileSection(path, [], action)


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
    normalize_git_headers(lines)
    if len(lines) == 4 and lines[1] == "similarity index 100%":
        return _rename_section(lines)
    if len(lines) >= 8 and re.fullmatch(r"similarity index [0-9]{1,2}%", lines[1]):
        rename = _rename_section(lines[:4])
        if lines[5:7] != [f"--- a/{rename.path}", f"+++ b/{rename.destination}"]:
            raise ValueError(INVALID)
        index = INDEX.fullmatch(lines[4])
        if not index or not index.group(3):
            raise ValueError(INVALID)
        blobs = _complete_blobs(index)
        if not blobs:
            raise ValueError(INVALID)
        return FileSection(rename.path, lines[7:], "move_edit", rename.destination, blobs)
    if len(lines) == 3:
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
    if lines[0] == "new file mode 100644":
        action = "create"
        lines.pop(0)
    elif lines[0] == "deleted file mode 100644":
        action = "delete"
        lines.pop(0)
    blobs = None
    index = INDEX.fullmatch(lines[0])
    if index:
        lines.pop(0)
        if action == "write":
            blobs = _complete_blobs(index)
        else:
            old, new = index.group(1, 2)
            absent, present = (old, new) if action == "create" else (new, old)
            if index.group(3) or absent.strip("0") or not present.strip("0"):
                raise ValueError(INVALID)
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
    return FileSection(path, lines[2:], action, blobs=blobs)


def _hunks(lines, *, full_index=False):
    position = 0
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
                raise ValueError("Select the whole file with complete Git blob IDs for a context-free change.")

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
        yield start, before, destination, after, display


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
    }
    descriptions = []
    sections = re.split(r"(?m)(?=^diff --git )", body, maxsplit=17)[1:]
    for raw in sections[:16]:
        try:
            section = selected_section(raw, 1)
            if section.lines:
                # Exhaust the parser to catch a partial final hunk.
                for _ in _hunks(section.lines, full_index=section.blobs is not None):
                    pass
        except ValueError:
            descriptions.append(unavailable)
            continue
        line = f"{labels[section.action]} · {section.path}"
        if section.destination:
            line += f" → {section.destination}"
        descriptions.append(line)
    if len(sections) > 16:
        descriptions.append("More than 16 file sections. Check the full diff update.")
    return tuple(descriptions)


def _matches_block(source, position, block):
    end = position + len(block)
    return end <= len(source) and source[position:end] == block


def _single_hunk(lines, source, number):
    """Validate the whole section and locate one change without fuzzy matching."""
    selected = None
    old_end = 0
    new_end = 0
    offset = 0
    for index, change in enumerate(_hunks(lines), 1):
        start, before, destination, after, display = change
        if start < old_end or start - old_end != destination - new_end:
            raise ValueError(INVALID)
        old_end = start + len(before)
        new_end = destination + len(after)
        position = start + offset
        if index == number:
            selected = position, before, position, after, display
        elif index < number and len(before) != len(after):
            # An earlier edit may already be applied. Only shift the target
            # when the file identifies exactly one side of that earlier edit.
            original = _matches_block(source, position, before)
            updated = _matches_block(source, position, after)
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


def plan_edit(section, content, reverse, *, hunk=None, verify_blobs=False):
    path, destination_path = section.paths(reverse)
    lines = section.lines
    action = section.operation(reverse)
    if action == "move_edit" and hunk is not None:
        raise ValueError("Select the complete file to move it and apply all its changes.")
    if len(content) > LIMIT or b"\0" in content:
        raise ValueError("Select a UTF-8 text file of at most 1 MiB.")
    text = content.decode("utf-8")
    if not lines:
        if hunk is not None:
            raise ValueError("Select the complete file for this operation.")
        revision = hashlib.sha256(content).hexdigest()
        if action == "rename":
            preview = f"rename from {path}\nrename to {destination_path}\n\n{len(content)} bytes\nSHA-256 {revision}"
        elif action in ("create", "delete") and not content:
            preview = f"{action.capitalize()} empty file {path} (0 bytes)"
        else:
            raise ValueError(INVALID)
        return DiffEdit(path, revision, content, preview, reverse, action, destination_path)
    parts = text.split("\n")
    source = [line + "\n" for line in parts[:-1]]
    if parts[-1]:
        source.append(parts[-1])
    output = []
    preview = [
        "--- /dev/null" if action == "create" else f"--- a/{path}",
        "+++ /dev/null" if action == "delete" else f"+++ b/{destination_path or path}",
    ]
    cursor = 0
    full_index = section.blobs is not None and hunk is None
    check_blobs = verify_blobs or action == "move_edit"
    if hunk is None:
        changes = _hunks(lines, full_index=full_index)
    else:
        changes = [_single_hunk(lines, source, hunk)]
    for start, before, destination, after, display in changes:
        if reverse:
            start, destination = destination, start
            before, after = after, before
        end = start + len(before)
        if start < cursor or end > len(source) or destination != len(output) + start - cursor:
            raise ValueError("The selected change does not match the current file positions.")
        if full_index and (not before or not after):
            check_blobs = True
            if not before and start and not source[start - 1].endswith("\n"):
                raise ValueError("An insertion must start at a line boundary.")
        if end != len(source) and not full_index and (not before or not after):
            raise ValueError("The selected change requires the end of the file.")
        if end != len(source) and after and not after[-1].endswith("\n"):
            raise ValueError("The selected change requires the end of the file.")
        if not _matches_block(source, start, before):
            raise ValueError("The current file does not match this change. Check the direction and review again.")
        if before and len(after) > len(before) and _matches_block(source, start, after):
            raise ValueError("This change already appears in the file.")
        output.extend(source[cursor:start])
        output.extend(after)
        cursor = end
        old_line = start + 1 if before else start
        new_line = destination + 1 if after else destination
        preview.append(f"@@ -{old_line},{len(before)} +{new_line},{len(after)} @@")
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
    if check_blobs:
        original, updated = (result, content) if reverse else (content, result)
        sha256 = section.blobs is not None and len(section.blobs[0]) == 64
        if section.blobs != (_blob_id(original, sha256=sha256), _blob_id(updated, sha256=sha256)):
            if action == "move_edit":
                raise ValueError("The complete file or result differs from the recorded move. Check both paths.")
            raise ValueError("The complete file or result differs from the recorded diff. Review the current file.")
    revision = hashlib.sha256(content).hexdigest()
    return DiffEdit(path, revision, result, "\n".join(preview), reverse, action, destination_path)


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
        raise ValueError("Dockpipe Files could not confirm the operation. Check the file before retrying.") from error
    expected = fields["destination"] if action == "rename" else path
    if not isinstance(record, dict) or record.get("schema") != SCHEMA or record.get("path") != expected:
        raise ValueError("Dockpipe returned an unexpected file response. Check the workspace.")
    return record


def prepare_edit(workspace, body, number, reverse, *, hunk=None, workspace_path=None):
    section = selected_section(body, number)
    if workspace_path is not None:
        if hunk is not None or workspace_path != workspace_candidate(workspace, section):
            raise ValueError("Select a complete indexed edit and confirm its workspace path again.")
        section = replace(section, path=workspace_path)

    if section.operation(reverse) == "create":
        # Only the exclusive create can determine absence at publication time.
        return plan_edit(section, b"", reverse, hunk=hunk)
    source, _ = section.paths(reverse)
    record = _files(workspace, "read", source)
    content = record.get("content", "")
    if not isinstance(content, str):
        raise ValueError("Invalid file contents.")
    edit = plan_edit(
        section, base64.b64decode(content, validate=True), reverse,
        hunk=hunk, verify_blobs=workspace_path is not None,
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
                raise ValueError(
                    f"Moved {edit.path} to {edit.destination}, but the content update was not confirmed. "
                    "Inspect the destination in Files before making further changes."
                ) from error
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
    result = _files(workspace, action, path, **fields)
    if result.get("revision") != hashlib.sha256(edit.result).hexdigest():
        raise ValueError("Could not confirm the saved revision. Check the file before retrying.")
