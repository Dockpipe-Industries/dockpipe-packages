"""Exercise workspace search projections and explicit file previews without a provider."""

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from workspace_files import file_option, relative_parts


class WorkspaceFileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "project"
        self.folder = self.workspace / "src"
        self.folder.mkdir(parents=True)
        self.adapter = self.root / "adapter.py"
        provider = Provider("fixture", "Fixture", ("workspace_files",), self.adapter)
        self.backend = Backend(self.workspace, self.root / "history", {"fixture": provider})
        self.addCleanup(self.backend.close)

    def test_search_only_returns_paths_and_preview_is_transient(self):
        path = self.folder / "Résumé.txt"
        path.write_bytes(b"\xff")
        self.adapter.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
assert request == {"v": 1, "op": "inspect", "section": "workspace_files", "search": "rsum"}
print(json.dumps({"type": "option", "id": "file-1", "text": "src/Résumé.txt", "efforts": ["low"]}))
print(json.dumps({"type": "done", "status": "success"}))
''', encoding="utf-8")
        before = list(self.backend.db.iterdump())
        with patch("backend.read_workspace_text") as preview:
            rows = self.backend.inspect("fixture", "workspace_files", search="rsum").result(timeout=5)
            self.assertEqual(rows, [{"id": "file-1", "text": "src/Résumé.txt"}])
            preview.assert_not_called()
        name = rows[0]["text"]
        with self.assertRaises(ValueError):
            self.backend.workspace_file_text(name)
        path.write_bytes(("é" * 16384).encode())
        self.assertEqual(self.backend.workspace_file_text(name), "é" * 16384)
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_missing_path_is_distinct_from_empty_file_and_removal_between_pages(self):
        path = self.folder / "text"
        with self.assertRaisesRegex(ValueError, "path was not found"):
            self.backend.workspace_file_page("src/text", index=0, version=None)
        path.write_bytes(b"")
        empty = self.backend.workspace_file_page("src/text", index=0, version=None)
        self.assertEqual((empty.text, empty.count), ("", 1))

        path.write_bytes(b"a" * 40000)
        first = self.backend.workspace_file_page("src/text", index=0, version=None)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "workspace file changed"):
            self.backend.workspace_file_page("src/text", index=1, version=first.version)
        path.write_bytes(b"")
        with patch("workspace_files.os.open", side_effect=PermissionError()):
            with self.assertRaisesRegex(ValueError, "Could not read"):
                self.backend.workspace_file_page("src/text", index=0, version=None)

    def test_comparison_pages_preserve_utf8_and_crlf_without_expanding_attachments(self):
        path = self.folder / "text"
        before = list(self.backend.db.iterdump())
        for char in ("🌱", "中", "é", "\r\n"):
            for split in range(1, len(char.encode())):
                with self.subTest(char=char, split=split):
                    text = "a" * (32768 - split) + char + "b" * 32768
                    path.write_bytes(text.encode())
                    first = self.backend.workspace_file_page("src/text", index=0, version=None)
                    self.assertEqual(first.count, 3)
                    self.assertEqual(first.text, "a" * (32768 - split))
                    pages = [
                        self.backend.workspace_file_page("src/text", index=index, version=first.version)
                        for index in (2, 1, 0)
                    ]
                    self.assertEqual("".join(page.text for page in reversed(pages)), text)
                    with self.assertRaises(ValueError):
                        self.backend.workspace_file_text("src/text")
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_line_start_follows_split_first_character_to_next_page(self):
        from workspace_files import MAX_FILE_BYTES

        for character in ("🌱", "中", "é", "\r\n"):
            for split in range(1, len(character.encode())):
                with self.subTest(character=character, split=split):
                    prefix = b"x" * (MAX_FILE_BYTES - split - 1) + b"\n"
                    (self.folder / "text").write_bytes(prefix + character.encode() + b"next")
                    first = self.backend.workspace_file_page("src/text", index=0, version=None)
                    page = self.backend.workspace_file_page("src/text", index=None, version=first.version, line=2)
                    self.assertEqual((page.index, page.line_offset, page.text), (1, 0, character + "next"))

    def test_line_search_uses_git_lines_and_the_original_snapshot(self):
        path = self.folder / "text"
        path.write_bytes(b"x" * 32767 + b"\r\n" + "🌲\r\nlast\n".encode())
        first = self.backend.workspace_file_page("src/text", index=0, version=None)

        def jump(number):
            return self.backend.workspace_file_page("src/text", index=None, version=first.version, line=number)

        self.assertEqual(jump(1).line_offset, 0)
        second = jump(2)
        self.assertEqual((second.index, second.line_offset), (1, 2))
        last = jump(3)
        self.assertEqual(last.text[last.line_offset:], "last\n")
        for invalid in (0, -1, False, "2", 4, 5):
            with self.subTest(line=invalid), self.assertRaises(ValueError):
                jump(invalid)
        path.write_bytes(b"new\ntext\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            jump(2)

    def test_line_search_limits_scanning_without_limiting_page_access(self):
        path = self.folder / "text"
        path.write_bytes(b"x" * (1 << 20) + b"\nlast")
        read = self.backend.workspace_file_page
        first = read("src/text", index=0, version=None)
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            read("src/text", index=None, version=first.version, line=2)
        self.assertEqual(read("src/text", index=32, version=first.version).text, "\nlast")

    def test_literal_search_wraps_across_page_edges_and_checks_the_snapshot(self):
        path = self.folder / "text"
        before = list(self.backend.db.iterdump())
        needle = "🌲private"
        for split in (1, 4, 8):
            with self.subTest(split=split):
                prefix = b"x" * (32768 - split)
                path.write_bytes(prefix + (needle + "\r\n" + needle).encode())
                read = self.backend.workspace_file_page
                first = read("src/text", index=0, version=None)

                def search(query, after=-1):
                    return read("src/text", index=None, version=first.version, find=query, after=after)

                hit = search(needle)
                self.assertEqual(hit.match_byte, len(prefix))
                self.assertEqual(hit.text[hit.line_offset:][:len(needle)], needle)
                self.assertEqual(hit.line_number, 1)
                second = search(needle, hit.match_byte)
                self.assertEqual(second.text[second.line_offset:], needle)
                self.assertEqual(second.line_number, 2)
                self.assertEqual(search(needle, second.match_byte), hit)
                self.assertIsNone(search("Private"))
                path.write_text("replacement", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "changed"):
                    search(needle, hit.match_byte)
        self.assertEqual(list(self.backend.db.iterdump()), before)

    def test_literal_search_is_bounded_and_requires_an_open_snapshot(self):
        path = self.folder / "text"
        path.write_bytes(b"x" * ((1 << 20) - 1) + "🌲later".encode())
        read = self.backend.workspace_file_page
        first = read("src/text", index=0, version=None)
        self.assertIsNone(read("src/text", index=None, version=first.version, find="later"))
        with self.assertRaisesRegex(ValueError, "snapshot"):
            read("src/text", index=None, version=None, find="x")
        for invalid in ("", "two\nlines", "x" * 129, "\0", False):
            with self.subTest(query=invalid), self.assertRaises(ValueError):
                read("src/text", index=None, version=first.version, find=invalid)

    def test_comparison_rejects_changed_file_and_invalid_pages(self):
        path = self.folder / "text"
        path.write_bytes(b"x" * 32768 + b"end")
        first = self.backend.workspace_file_page("src/text", index=0, version=None)
        self.assertEqual(first.text, "x" * 32768)
        for index in (-1, 2, True, 0.5):
            with self.assertRaises(ValueError):
                self.backend.workspace_file_page("src/text", index=index, version=first.version)
        path.write_bytes(b"x" * 32768 + b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.workspace_file_page("src/text", index=1, version=first.version)
        for suffix in (b"\x00", b"\xff", b"\xf0\x9f", b"\x80" * 4):
            path.write_bytes(b"x" * 32768 + suffix)
            with self.assertRaises(ValueError):
                self.backend.workspace_file_page("src/text", index=1, version=None)
        path.write_bytes(b"")
        empty = self.backend.workspace_file_page("src/text", index=0, version=None)
        self.assertEqual((empty.text, empty.count), ("", 1))

    def test_search_requires_capability_and_only_a_bounded_query(self):
        with patch("backend.Turn") as launch:
            for search in (None, "", " ", "\t", "a\nb", "é" * 129, "\u202equery"):
                with self.subTest(search=search), self.assertRaises(ValueError):
                    self.backend.inspect("fixture", "workspace_files", search=search)
            for fields in ({"thread": "t1"}, {"cursor": "next"}):
                with self.assertRaises(ValueError):
                    self.backend.inspect("fixture", "workspace_files", search="file", **fields)
            self.backend.providers["fixture"] = Provider("fixture", "Fixture", (), self.adapter)
            with self.assertRaises(ValueError):
                self.backend.inspect("fixture", "workspace_files", search="file")
            launch.assert_not_called()

    def test_ranks_are_sequential_bounded_and_unique(self):
        paths = set()
        for rank in range(1, 65):
            event = {"id": f"file-{rank}", "text": f"src/file-{rank}"}
            self.assertEqual(file_option(event, paths), event)
        with self.assertRaises(ValueError):
            file_option({"id": "file-65", "text": "another"}, paths)
        with self.assertRaises(ValueError):
            file_option({"id": "file-2", "text": "same"}, {"same"})
        with self.assertRaises(ValueError):
            file_option({"id": "file-2", "text": "skipped"}, set())

    def test_rejects_ambiguous_and_escaping_paths_before_open(self):
        invalid = [
            "", " ", ".", "..", "./a", "a/../b", "/outside", "a//b", "dir/",
            "C:/Windows", "a:b", "a\\b", "a\0b", "a\nb", "a\u202eb", "é" * 2049,
        ]
        with patch("workspace_files.os.open") as opened:
            for name in invalid:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.backend.workspace_file_text(name)
            opened.assert_not_called()
        self.assertEqual(relative_parts("src/diagram 2.py"), ["src", "diagram 2.py"])

    def test_missing_directory_binary_and_large_files_are_not_attachable(self):
        for path in ("missing", "src"):
            with self.assertRaises(ValueError):
                self.backend.workspace_file_text(path)
        for data in (b"a\0b", b"a" * 32769):
            (self.folder / "bad").write_bytes(data)
            with self.assertRaises(ValueError):
                self.backend.workspace_file_text("src/bad")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Requires POSIX FIFOs")
    def test_named_pipe_is_rejected_without_waiting_for_input(self):
        os.mkfifo(self.folder / "input")
        with self.assertRaises(ValueError):
            self.backend.workspace_file_text("src/input")

    def test_links_cannot_redirect_a_preview_outside_the_workspace(self):
        outside = self.root / "other"
        outside.mkdir()
        (outside / "note").write_text("outside", encoding="utf-8")
        try:
            (self.folder / "linked").symlink_to(outside / "note")
            (self.folder / "directory").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"Cannot create a symbolic link on this host: {error}")
        for name in ("src/linked", "src/directory/note"):
            with self.assertRaises(ValueError):
                self.backend.workspace_file_text(name)
            with self.assertRaises(ValueError):
                self.backend.workspace_file_page(name, index=0, version=None)

    @unittest.skipUnless(os.name == "posix", "Uses directory-relative POSIX opens")
    def test_a_different_file_at_open_is_rejected_before_reading(self):
        target = self.folder / "note.txt"
        target.write_text("first", encoding="utf-8")
        replacement = self.folder / "other.txt"
        replacement.write_text("second", encoding="utf-8")
        original_open = os.open

        def replace_file(name, flags, **kwargs):
            if name == "note.txt":
                replacement.replace(target)
            return original_open(name, flags, **kwargs)

        with patch("workspace_files.os.open", side_effect=replace_file), patch("workspace_files.os.fdopen") as read:
            with self.assertRaisesRegex(ValueError, "changed"):
                self.backend.workspace_file_text("src/note.txt")
            read.assert_not_called()
