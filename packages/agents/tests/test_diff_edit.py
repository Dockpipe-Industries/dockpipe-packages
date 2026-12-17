"""Check exact file review, reversal and the Dockpipe Files handoff."""

from itertools import permutations
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"))

from backend import Backend
import diff_edit
from diff_edit import FileSection, plan_edit, prepare_edit, publish_edit, selected_section


BODY = """diff --git a/note.txt b/note.txt
index 1234567..abcdef0 100644
--- a/note.txt
+++ b/note.txt
@@ -2 +2,2 @@
-old
+new
+café
@@ -4 +5 @@
-last
+done
"""
# Git diff --no-index --no-prefix on two directories with core.quotePath=true.
QUOTED = r'''diff --git "a/caf\303\251 notes.txt" "b/caf\303\251 notes.txt"
index 7898192..6178079 100644
--- "a/caf\303\251 notes.txt"\t
+++ "b/caf\303\251 notes.txt"\t
@@ -1 +1 @@
-a
+b
'''.replace(r'\t', '\t')
WORKSPACE_EDIT = """diff --git a/project/note.txt b/project/note.txt
index 3367afdbbf91e638efe983616377c60477cc6612..3e757656cf36eca53338e520d134963a44f793f8
--- a/project/note.txt
+++ b/project/note.txt
@@ -1 +1 @@
-old
+new
"""
INDEXED_LINES = """diff --git a/note.txt b/note.txt
index 8b05eaec0a58845cf3ade46832033cb5bf618b99..19885a5b6468e74537b3f959f0ea35e24f9a6100 100644
--- a/note.txt
+++ b/note.txt
@@ -1,0 +2 @@
+added
@@ -3 +3,0 @@
-charlie
"""
BEFORE = b"keep\nold\nuntouched\nlast\nno newline"
# Codex 0.144.1 turn_diff_tracker accumulates_move_and_update, with
# independently computed Git blob IDs for the two file versions.
MOVE_EDIT = """diff --git a/src.txt b/dst.txt
index a999a0c211215fd28e77d6a7c66ade6ec76ccbcb..8a6a2d098ecaf90105f1cf2fa90fc4608bb08067
--- a/src.txt
+++ b/dst.txt
@@ -1 +1 @@
-line
+line2
"""
QUOTED_MOVE = r'''diff --git a/before file.txt "b/caf\303\251 notes.txt"
similarity index 70%
rename from before file.txt
rename to "caf\303\251 notes.txt"
index aa591b87ed4efecd18a3f8990ac144c94ff96d69..74583fe8ec3f6fe87b5eb8c953f170bbde4dcd6d 100644
--- a/before file.txt\t
+++ "b/caf\303\251 notes.txt"\t
@@ -1,2 +1,2 @@
 common unchanged line
-original
+updated
'''.replace(r'\t', '\t')
# Full IDs from git hash-object in a SHA-256 fixture repository.
MOVE_EDIT_SHA256 = MOVE_EDIT.replace(
    "a999a0c211215fd28e77d6a7c66ade6ec76ccbcb..8a6a2d098ecaf90105f1cf2fa90fc4608bb08067",
    "0524a2466fc6cba3ba8d084bcdfe538095d398137d59dc166408effe87350353.."
    "7fcad2c41d7fafb9a268e301c28dc3e40fefd524d1b1f0997a0ce16af68aae47",
)
QUOTED_MOVE_SHA256 = QUOTED_MOVE.replace(
    "aa591b87ed4efecd18a3f8990ac144c94ff96d69..74583fe8ec3f6fe87b5eb8c953f170bbde4dcd6d",
    "93f949a7bc76380a89680d63041a8c48a40a76bde19258ee7c5e17f07fc62379.."
    "c3bc3265138df2133e88d0007273ab54331ed1ba54404ed4e0fc307eb272959a",
)
QUOTED_RENAME = r'''diff --git "a/caf\303\251 notes.txt" "b/apr\303\250s.txt"
similarity index 100%
rename from "caf\303\251 notes.txt"
rename to "apr\303\250s.txt"
'''
RENAME = """diff --git a/note.txt b/docs/new name.txt
similarity index 100%
rename from note.txt
rename to docs/new name.txt
"""
EMPTY = """diff --git a/empty b/file b/empty b/file
new file mode 100644
index 0000000..e69de29
"""
NEW_FILE = """diff --git a/new.txt b/new.txt
new file mode 100644
index 0000000..0bfc124
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,2 @@
+first
+second
\\ No newline at end of file
"""
DELETED_FILE = """diff --git a/new.txt b/new.txt
deleted file mode 100644
index 0bfc124..0000000
--- a/new.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-first
-second
\\ No newline at end of file
"""
AFTER = "keep\nnew\ncafé\nuntouched\ndone\nno newline".encode()


MIXED_MODE = WORKSPACE_EDIT.replace("project/", "").replace(
    "\nindex ", "\nold mode 100644\nnew mode 100755\nindex ",
)


def repeated_context_diff(*, sha256=False):
    original = diff_edit._blob_id(b"first\nsame\nsame\nsame\nkeep\nold\n", sha256=sha256)
    updated = diff_edit._blob_id(b"first\nsame\nsame\nkeep\nnew\n", sha256=sha256)
    return (
        "diff --git a/note.txt b/note.txt\n"
        f"index {original}..{updated} 100644\n"
        "--- a/note.txt\n+++ b/note.txt\n"
        "@@ -1,3 +1,2 @@\n first\n-same\n same\n"
        "@@ -6 +5 @@\n-old\n+new\n"
    )


MODE_RENAME = QUOTED_RENAME.replace(
    "similarity index", "old mode 100755\nnew mode 100644\nsimilarity index",
)
MIXED_MOVE = QUOTED_MOVE.replace(
    "similarity index", "old mode 100644\nnew mode 100755\nsimilarity index",
).replace(" 100644\n--- ", "\n--- ")
MOVE_IDS = "aa591b87ed4efecd18a3f8990ac144c94ff96d69..74583fe8ec3f6fe87b5eb8c953f170bbde4dcd6d"
SHORT_MOVE = QUOTED_MOVE.replace(MOVE_IDS, "aa591b8..74583fe")
SHORT_MIXED_MOVE = MIXED_MOVE.replace(MOVE_IDS, "aa591b8..74583fe")


class DiffPlanTests(unittest.TestCase):
    def test_review_counts_follow_file_and_hunk_selection(self):
        section = diff_edit.review_section(QUOTED_MOVE + BODY, 2)
        self.assertEqual(section.line_counts(), (3, 2))
        self.assertEqual(section.line_counts(1), (2, 1))
        self.assertEqual(section.line_counts(2), (1, 1))
        self.assertIsNone(section.line_counts(3))

    def test_review_counts_exclude_metadata_context_and_newline_markers(self):
        for body, expected in (
            (QUOTED_MOVE, (1, 1)),
            (repeated_context_diff(), (1, 2)),
            (NEW_FILE, (2, 0)),
            (DELETED_FILE, (0, 2)),
            (QUOTED_RENAME, None),
            (EMPTY, None),
            (BODY.replace("-old\n+new", "--- old\n+++ new"), (3, 2)),
        ):
            with self.subTest(body=body):
                self.assertEqual(diff_edit.review_section(body, 1).line_counts(), expected)

    def test_review_preserves_git_line_numbers_across_other_text_separators(self):
        section = FileSection("example", ["@@ -2 +2 @@", "-old", "+new"])
        for separator in ("\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
            with self.subTest(separator=repr(separator)):
                prefix = f"left{separator}right\r\n".encode("utf-8")
                suffix = f"end{separator}".encode("utf-8")
                original = prefix + b"old\n" + suffix
                updated = prefix + b"new\n" + suffix
                self.assertEqual(plan_edit(section, original, False).result, updated)
                self.assertEqual(plan_edit(section, updated, True).result, original)

    def test_rename_preview_uses_only_complete_workspace_text_in_either_direction(self):
        for body in (RENAME, MODE_RENAME):
            section = selected_section(body, 1)
            for reverse in (False, True):
                for content in (b"", "café\r\nprivate text".encode(), b"x" * diff_edit.LIMIT):
                    edit = plan_edit(section, content, reverse)
                    self.assertEqual(edit.source_content, content)
                    self.assertEqual(edit.result, content)
                    self.assertNotIn("private text", edit.preview)
                for content in (b"private\0text", b"private\xff", b"x" * (diff_edit.LIMIT - 1) + b"\xc3"):
                    edit = plan_edit(section, content, reverse)
                    self.assertIsNone(edit.source_content)
                    self.assertEqual(edit.result, content)

    def test_binary_rename_accepts_only_the_exact_metadata_and_no_hunks(self):
        content = b"\x00\xffprivate bytes"
        self.assertEqual(diff_edit.reported_files(MODE_RENAME), (
            "Rename · café notes.txt → après.txt · mode 100755 → 100644 · rename only in Agents",
        ))
        for body in (MODE_RENAME, QUOTED_RENAME):
            section = selected_section(body, 1)
            for reverse in (False, True):
                edit = plan_edit(section, content, reverse)
                self.assertIn(f"{len(content)} bytes", edit.preview)
                self.assertIn(edit.revision, edit.preview)
                self.assertNotIn("private bytes", edit.preview)
                self.assertEqual(edit.action, "rename")
                self.assertEqual(edit.result, content)
                with self.assertRaises(ValueError):
                    plan_edit(section, content, reverse, hunk=1)
                with self.assertRaises(ValueError):
                    plan_edit(section, b"\0" * (diff_edit.LIMIT + 1), reverse)
        for invalid in (
            MODE_RENAME.replace("100%", "99%"),
            MODE_RENAME.replace("100755", "120000"),
            MODE_RENAME.replace("100644", "100755"),
            MODE_RENAME.replace("new mode 100644\n", ""),
            MODE_RENAME.replace('rename to "apr', 'rename to "other'),
            MODE_RENAME + "Binary files differ\n",
            MODE_RENAME + "@@ -1 +1 @@\n-original\n+new\n",
        ):
            with self.subTest(body=invalid), self.assertRaises(ValueError):
                selected_section(invalid, 1)
        for body in (BODY, MOVE_EDIT, MIXED_MOVE):
            for invalid in (b"\xff", b"\0"):
                with self.assertRaises(ValueError):
                    plan_edit(selected_section(body, 1), invalid, False)

    def test_move_with_mode_change_requires_complete_matching_versions_and_headers(self):
        self.assertEqual(diff_edit.reported_files(MIXED_MOVE), (
            "Move and edit · before file.txt → café notes.txt · mode 100644 → 100755 · move and text only in Agents",
        ))
        for invalid in (
            MIXED_MOVE.replace("100755", "120000"),
            MIXED_MOVE.replace("100755", "100644"),
            MIXED_MOVE.replace("new mode 100755\n", ""),
            MIXED_MOVE.replace("\n--- ", " 100644\n--- "),
            MIXED_MOVE.replace("aa591b87", "aa"),
            MIXED_MOVE.replace("rename from before", "rename from other"),
            MIXED_MOVE.replace('rename to "caf', 'rename to "other'),
            MIXED_MOVE.replace("70%", "100%"),
        ):
            with self.subTest(body=invalid), self.assertRaises(ValueError):
                selected_section(invalid, 1)
        for reverse, text in ((False, b"original\n"), (True, b"updated\n")):
            content = b"common unchanged line\n" + text
            with self.assertRaisesRegex(ValueError, "complete file"):
                plan_edit(selected_section(MIXED_MOVE, 1), content, reverse, hunk=1)
            for prefix in ("aa591b87", "74583fe8"):
                changed = selected_section(MIXED_MOVE.replace(prefix, "deadbeef"), 1)
                with self.assertRaisesRegex(ValueError, "recorded move"):
                    plan_edit(changed, content, reverse)

    def test_mixed_mode_text_requires_matching_original_and_result(self):
        for body in (
            MIXED_MODE,
            MIXED_MODE.replace("100644", "100755").replace("new mode 100755", "new mode 100644"),
            MIXED_MODE.replace("3367afdbbf91e638efe983616377c60477cc6612", "3367afd")
                      .replace("3e757656cf36eca53338e520d134963a44f793f8", "3e75765"),
        ):
            with self.subTest(body=body):
                section = selected_section(body, 1)
                self.assertIn("text only", diff_edit.reported_files(body)[0])
                for reverse, source, result in ((False, b"old\n", b"new\n"), (True, b"new\n", b"old\n")):
                    edit = plan_edit(section, source, reverse)
                    self.assertEqual(edit.result, result)
                    self.assertEqual(edit.action, "write")
                    self.assertEqual(edit.abbreviated_review, bool(section.blob_prefixes))
                    with self.assertRaises(ValueError):
                        plan_edit(section, source + b"local\n", reverse)
                    partial = plan_edit(section, source, reverse, hunk=1)
                    self.assertEqual(partial.result, result)
                    self.assertEqual(partial.abbreviated_review, bool(section.blob_prefixes))
                    self.assertEqual(partial.skipped_modes, section.skipped_modes)
                    with self.assertRaises(ValueError):
                        plan_edit(section, source + b"local\n", reverse, hunk=1)
        with self.assertRaises(ValueError):
            plan_edit(selected_section(MIXED_MODE.replace("+new", "+other"), 1), b"old\n", False)

    def test_mixed_mode_hunk_verifies_both_versions_and_preserves_other_text(self):
        old = "7084ede6781d8a627f87ace39622ceade65b7c76"
        new = "21263db62e50f5faf5cacc5fdc3d0a15f1055287"
        original = b"alpha\nold\nthird\nlast\n"
        updated = b"alpha\nnew\nextra\nthird\ndone\n"
        for width in (7, 40):
            body = BODY.replace(
                "index 1234567..abcdef0 100644",
                f"old mode 100644\nnew mode 100755\nindex {old[:width]}..{new[:width]}",
            ).replace("+café", "+extra")
            section = selected_section(body, 1)
            for reverse, start, offset in ((False, original, 4), (True, updated, 5)):
                with self.subTest(width=width, reverse=reverse):
                    edit = plan_edit(section, start, reverse, hunk=2)
                    self.assertEqual(edit.skipped_modes, ("100644", "100755"))
                    self.assertIn(f"@@ -{offset},1 +{offset},1 @@", edit.preview)
                    self.assertNotIn("extra", edit.preview)
                    expected = start.replace(b"done", b"last") if reverse else start.replace(b"last", b"done")
                    self.assertEqual(edit.result, expected)
                    undo = plan_edit(section, edit.result, not reverse, hunk=2)
                    self.assertEqual(undo.result, start)
                    with self.assertRaises(ValueError):
                        plan_edit(section, edit.result, reverse, hunk=2)
                    with self.assertRaises(ValueError):
                        plan_edit(section, start.replace(b"alpha", b"local"), reverse, hunk=2)
                    changed = body.replace("+extra", "+other") if not reverse else body.replace("-old", "-other")
                    with self.assertRaises(ValueError):
                        plan_edit(selected_section(changed, 1), start, reverse, hunk=2)

    def test_mixed_mode_abbreviated_index_allows_three_text_hunks_in_any_order(self):
        original = b"first\nkeep\nsecond\nstay\nthird\n"
        updated = b"one\nextra\nkeep\ntwo\nstay\nthree\n"
        changes = ((b"first\n", b"one\nextra\n"), (b"second\n", b"two\n"), (b"third\n", b"three\n"))
        for sha256 in (False, True):
            old = diff_edit._blob_id(original, sha256=sha256)[:7]
            new = diff_edit._blob_id(updated, sha256=sha256)[:7]
            body = (
                "diff --git a/note.txt b/note.txt\n"
                "old mode 100644\nnew mode 100755\n"
                f"index {old}..{new}\n"
                "--- a/note.txt\n+++ b/note.txt\n"
                "@@ -1 +1,2 @@\n-first\n+one\n+extra\n"
                "@@ -3 +4 @@\n-second\n+two\n"
                "@@ -5 +6 @@\n-third\n+three\n"
            )
            section = selected_section(body, 1)
            for reverse, start, target in ((False, original, updated), (True, updated, original)):
                for order in permutations((1, 2, 3)):
                    with self.subTest(sha256=sha256, reverse=reverse, order=order):
                        current = start
                        for index, number in enumerate(order):
                            before, after = changes[number - 1]
                            if reverse:
                                before, after = after, before
                            edit = plan_edit(section, current, reverse, hunk=number)
                            self.assertEqual(edit.result, current.replace(before, after))
                            self.assertEqual(edit.skipped_modes, ("100644", "100755"))
                            undo = plan_edit(section, edit.result, not reverse, hunk=number)
                            self.assertEqual(undo.result, current)
                            with self.assertRaises(ValueError):
                                plan_edit(section, edit.result, reverse, hunk=number)
                            with self.assertRaises(ValueError):
                                plan_edit(section, current.replace(b"keep", b"local"), reverse, hunk=number)
                            current = edit.result
                            if current != target:
                                remainder = plan_edit(section, current, reverse)
                                self.assertEqual(remainder.result, target)
                                self.assertEqual(remainder.remaining_hunks, tuple(sorted(order[index + 1:])))
                                self.assertEqual(remainder.skipped_modes, ("100644", "100755"))
                                self.assertEqual(plan_edit(section, current, not reverse).result, start)
                                with self.assertRaises(ValueError):
                                    plan_edit(section, current.replace(b"keep", b"local"), reverse)
                        self.assertEqual(current, target)

    def test_remaining_text_requires_consistent_unambiguous_abbreviated_ids(self):
        original = b"alpha\nold\nthird\nlast\n"
        updated = b"alpha\nnew\ncaf\xc3\xa9\nthird\ndone\n"
        partial = original.replace(b"last", b"done")
        old = diff_edit._blob_id(original)[:7]
        new = diff_edit._blob_id(updated)[:7]
        sha256_new = diff_edit._blob_id(updated, sha256=True)[:7]
        for reverse in (False, True):
            body = BODY.replace("1234567..abcdef0", f"{old}..{new}")
            edit = plan_edit(selected_section(body, 1), partial, reverse)
            self.assertEqual(edit.result, original if reverse else updated)
            self.assertEqual(edit.remaining_hunks, (2,) if reverse else (1,))
            for invalid in (f"{old}..{sha256_new}", f"{old[:6]}..{new}", f"{old}..{old}"):
                section = selected_section(BODY.replace("1234567..abcdef0", invalid), 1)
                with self.assertRaises(ValueError):
                    plan_edit(section, partial, reverse)

    def test_permission_only_sections_are_reported_without_workspace_edits(self):
        body = MIXED_MODE.split("index ")[0]
        self.assertEqual(diff_edit.reported_files(body), ("Permissions · note.txt · mode 100644 → 100755 · preview only",))
        with patch.object(diff_edit, "_files") as service:
            for reverse in (False, True):
                with self.assertRaisesRegex(ValueError, "previewed"):
                    prepare_edit(Path.cwd(), body, 1, reverse)
            service.assert_not_called()

    def test_mixed_mode_rejects_incomplete_or_inconsistent_metadata(self):
        for body in (
            MIXED_MODE.split("index ")[0].replace("b/note.txt", "b/other.txt"),
            MIXED_MODE.replace("100755", "120000"),
            MIXED_MODE.replace("100644", "160000"),
            MIXED_MODE.replace("100755", "100644"),
            MIXED_MODE.replace("new mode 100755\n", ""),
            MIXED_MODE.replace("\n---", " 100644\n---"),
            MIXED_MODE.replace("3367afdbbf91e638efe983616377c60477cc6612", "0000000"),
            MIXED_MODE.replace("+++ b/note.txt", "+++ b/another.txt"),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                selected_section(body, 1)

    def test_workspace_prefix_must_match_exactly_once_and_keep_the_remaining_path(self):
        root = Path.cwd().anchor
        workspace = Path(root) / "outer" / "project"
        for prefix, expected in (
            ("project", "notes/note.txt"),
            ("outer/project", "notes/note.txt"),
            ("other/project", None),
            ("project-two", None),
            ("outer", None),
        ):
            body = WORKSPACE_EDIT.replace("project/note.txt", f"{prefix}/notes/note.txt")
            self.assertEqual(diff_edit.workspace_candidate(workspace, selected_section(body, 1)), expected)

        ambiguous = selected_section(WORKSPACE_EDIT.replace("project/", "project/project/"), 1)
        self.assertIsNone(diff_edit.workspace_candidate(workspace / "project", ambiguous))
        unindexed = selected_section(BODY.replace("note.txt", "project/note.txt"), 1)
        self.assertIsNone(diff_edit.workspace_candidate(workspace, unindexed))
        move = selected_section(MOVE_EDIT.replace("src.txt", "project/src.txt"), 1)
        self.assertIsNone(diff_edit.workspace_candidate(workspace, move))

    def test_quoted_file_headers_require_matching_utf8_and_preserve_patch_bytes(self):
        body = QUOTED.replace("+b\n", r"+\303\251" + "\n")
        self.assertEqual(diff_edit.reported_files(body), ("Edit · café notes.txt",))
        edit = plan_edit(selected_section(body, 1), b"a\n", False)
        self.assertEqual(edit.result, b"\\303\\251\n")
        for invalid in (
            QUOTED.replace(r"\303\251", r"\377"),
            QUOTED.replace(r"\303\251", r"\057"),
            QUOTED.replace(r"\303\251", r"\342\200\256"),
            QUOTED.replace("caf", "../caf"),
            QUOTED.replace("caf", ".git/caf"),
            QUOTED.replace('+++ "b/caf', '+++ "b/other'),
            QUOTED.replace('--- "a/caf', '--- "a/other'),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                selected_section(invalid, 1)

    def test_reported_files_show_actions_and_paths_without_patch_contents(self):
        body = BODY + MOVE_EDIT + RENAME + EMPTY + NEW_FILE + DELETED_FILE
        self.assertEqual(diff_edit.reported_files(body), (
            "Edit · note.txt",
            "Move and edit · src.txt → dst.txt",
            "Rename · note.txt → docs/new name.txt",
            "Create · empty b/file",
            "Create · new.txt",
            "Delete · new.txt",
        ))

    def test_worker_report_identifies_executable_files_without_enabling_edits(self):
        for patch_text, label in (
            (NEW_FILE, "Create · new.txt"),
            (DELETED_FILE, "Delete · new.txt"),
            (EMPTY, "Create · empty b/file"),
        ):
            body = patch_text.replace("100644", "100755")
            with self.subTest(label=label):
                self.assertEqual(diff_edit.reported_files(body + BODY), (
                    label + " · mode 100755 · preview only",
                    "Edit · note.txt",
                ))
                with self.assertRaises(ValueError):
                    diff_edit.review_section(body, 1)

    def test_executable_report_checks_paths_headers_and_complete_hunks(self):
        creation = NEW_FILE.replace("100644", "100755")
        for body in (
            creation.replace("new.txt", "../new.txt"),
            creation.replace("+++ b/new.txt", "+++ b/elsewhere"),
            creation.replace("+1,2", "+1,3"),
            creation.replace("100755", "120000"),
            creation.replace("100755", "100755 extra"),
            creation.replace("0000000", "1111111"),
        ):
            with self.subTest(body=body):
                rejected, accepted = diff_edit.reported_files(body + BODY)
                self.assertTrue(rejected.startswith("Could not identify"))
                self.assertEqual(accepted, "Edit · note.txt")

    def test_worker_review_rejects_inconsistent_positions_only_in_the_affected_file(self):
        other = BODY.replace("note.txt", "other.txt")
        for body in (
            BODY.replace("-4 +5", "-2 +3"),
            BODY.replace("-4 +5", "-4 +6"),
            BODY.replace("-2 +2,2", "-2 +3,2"),
        ):
            with self.subTest(body=body):
                rejected, accepted = diff_edit.reported_files(body + other)
                self.assertTrue(rejected.startswith("Could not identify"))
                self.assertEqual(accepted, "Edit · other.txt")
                with self.assertRaises(ValueError):
                    diff_edit.review_section(body + other, 1)
                self.assertEqual(diff_edit.review_section(body + other, 2).path, "other.txt")

    def test_reported_files_bound_sections_and_reject_bad_or_incomplete_paths(self):
        for body in (
            BODY.replace("note.txt", "../private"),
            BODY.replace("note.txt", ".git/config"),
            BODY.replace("note.txt", "bad\u202ename"),
            BODY.removesuffix("+done\n"),
            BODY + "x" * 8192,
            "unstructured private text",
        ):
            with self.subTest(size=len(body)):
                message, = diff_edit.reported_files(body)
                self.assertTrue(message.startswith("Could not identify"))
        entries = diff_edit.reported_files(EMPTY * 17)
        self.assertEqual(len(entries), 17)
        self.assertIn("More than 16", entries[-1])

    def test_quoted_moves_require_consistent_names_and_full_blob_ids_for_edits(self):
        self.assertEqual(diff_edit.reported_files(QUOTED_MOVE + QUOTED_RENAME), (
            "Move and edit · before file.txt → café notes.txt",
            "Rename · café notes.txt → après.txt",
        ))
        source_only = QUOTED_RENAME.replace(r'"b/apr\303\250s.txt"', "b/plain").replace(
            r'"apr\303\250s.txt"', "plain"
        )
        self.assertEqual(selected_section(source_only, 1).destination, "plain")
        for body in (
            QUOTED_MOVE.replace("before file", "../before file"),
            QUOTED_MOVE.replace("rename from before", "rename from other"),
            QUOTED_MOVE.replace('rename to "caf', 'rename to "other'),
            QUOTED_MOVE.replace('+++ "b/caf', '+++ "b/different'),
            QUOTED_MOVE.replace("aa591b87", "aa"),
            QUOTED_MOVE.replace("100644", "120000"),
            QUOTED_RENAME.replace("apr", ".git/apr"),
            QUOTED_RENAME.replace('rename from "caf', 'rename from "other'),
            QUOTED_RENAME.replace(r"\303\250", r"\377"),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                selected_section(body, 1)

    def test_sha256_move_validates_both_blob_ids_in_either_direction(self):
        section = selected_section(MOVE_EDIT_SHA256, 1)
        self.assertEqual(plan_edit(section, b"line\n", False).result, b"line2\n")
        self.assertEqual(plan_edit(section, b"line2\n", True).result, b"line\n")
        for marker in ("0524a246", "7fcad2c4"):
            changed = selected_section(MOVE_EDIT_SHA256.replace(marker, "deadbeef"), 1)
            for reverse, content in ((False, b"line\n"), (True, b"line2\n")):
                with self.subTest(marker=marker, reverse=reverse), self.assertRaisesRegex(ValueError, "recorded move"):
                    plan_edit(changed, content, reverse)

    def test_git_move_checks_both_abbreviated_ids_in_one_object_format(self):
        original = b"common unchanged line\noriginal\n"
        updated = b"common unchanged line\nupdated\n"
        for reverse, before, after in ((False, original, updated), (True, updated, original)):
            for ids in ("aa591b8..74583fe", "93f949a7..c3bc326"):
                section = selected_section(SHORT_MOVE.replace("aa591b8..74583fe", ids), 1)
                edit = plan_edit(section, before, reverse)
                self.assertEqual(edit.result, after)
                self.assertTrue(edit.abbreviated_review)
                with self.assertRaisesRegex(ValueError, "complete file"):
                    plan_edit(section, before, reverse, hunk=1)
                with self.assertRaisesRegex(ValueError, "recorded move"):
                    plan_edit(section, before + b"external\n", reverse)
            for ids in ("aa591b8..c3bc326", "aa591b9..74583fe", "aa591b8..74583ff"):
                section = selected_section(SHORT_MOVE.replace("aa591b8..74583fe", ids), 1)
                with self.assertRaisesRegex(ValueError, "recorded move"):
                    plan_edit(section, before, reverse)
        for ids in ("aa591b..74583fe", "aa591b8..74583f"):
            with self.assertRaises(ValueError):
                selected_section(SHORT_MOVE.replace("aa591b8..74583fe", ids), 1)

    def test_moves_reject_mixed_hashes_truncation_and_invalid_modes(self):
        for body in (MOVE_EDIT_SHA256, QUOTED_MOVE_SHA256):
            index = next(line for line in body.splitlines() if line.startswith("index "))
            old, new = index.split()[1].split("..")
            for malformed in (
                body.replace(old, old[:40]),
                body.replace(new, new[:40]),
                body.replace(old, old[:-1]).replace(new, new[:-1]),
                body.replace(index, index + " 100755"),
                body.replace(index, index.removesuffix(" 100644") + " 120000"),
            ):
                with self.subTest(index=index, malformed=malformed), self.assertRaises(ValueError):
                    selected_section(malformed, 1)

    def test_move_requires_whole_section_and_matching_blob_ids(self):
        for body, content in (
            (MOVE_EDIT, b"line\nunreviewed\n"),
            (MOVE_EDIT.replace("+line2", "+other"), b"line\n"),
            (MOVE_EDIT.replace("a999a0", "a999a1"), b"line\n"),
            (MOVE_EDIT.replace("8a6a2d", "8a6a"), b"line\n"),
            (MOVE_EDIT.replace("+++ b/dst", "+++ b/other"), b"line\n"),
            (MOVE_EDIT.replace("dst.txt", ".git/config"), b"line\n"),
            (MOVE_EDIT.replace("src.txt", "../file"), b"line\n"),
        ):
            with self.subTest(body=body, content=content), self.assertRaises(ValueError):
                plan_edit(selected_section(body, 1), content, False)
        with self.assertRaisesRegex(ValueError, "complete file"):
            plan_edit(selected_section(MOVE_EDIT, 1), b"line\n", False, hunk=1)

    def test_rename_and_empty_file_headers_must_be_exact(self):
        for body in (
            RENAME.replace("100%", "90%"),
            RENAME.replace("note.txt", "../note.txt"),
            RENAME.replace("docs/new name.txt", ".git/config"),
            RENAME.replace("docs/new name.txt", "note.txt"),
            RENAME.replace("rename to docs", "rename to elsewhere"),
            RENAME.replace("rename from", "copy from"),
            RENAME + "@@ -1 +1 @@\n-x\n+y\n",
            EMPTY.replace("e69de29", "1234567"),
            EMPTY.replace("0000000", "e69de29"),
            EMPTY.replace("b/empty", "b/other"),
            EMPTY.replace("100644", "100755"),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                selected_section(body, 1)
        for body in (RENAME, EMPTY):
            with self.subTest(body=body), self.assertRaises(ValueError):
                plan_edit(selected_section(body, 1), b"", False, hunk=1)

    def test_file_operations_require_complete_and_consistent_headers(self):
        for body in (
            NEW_FILE.replace("100644", "100755"),
            NEW_FILE.replace("100644", "120000"),
            NEW_FILE.replace("0000000", "1111111"),
            NEW_FILE.replace("/dev/null", "a/new.txt"),
            NEW_FILE.replace("-0,0", "-1"),
            NEW_FILE.replace("new.txt", ".git/config"),
            DELETED_FILE.replace("+++ /dev/null", "+++ b/new.txt"),
            DELETED_FILE.replace("+0,0", "+1"),
            DELETED_FILE.replace("deleted file mode 100644\n", ""),
            DELETED_FILE.replace("0bfc124", "0000000"),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                selected_section(body, 1)

    def test_create_and_delete_check_git_blob_in_both_directions(self):
        content = b"first\nsecond"
        # Git object names for the two lines without a trailing newline.
        for blob, abbreviated in (
            ("0bfc124", True),
            ("4ed59cb3c3", True),
            ("4ed59cb3c3b5946f2eca18c4490cc9db7b62aefd", True),
            ("0bfc124e7004685394b308b9f6c70ed4f750d546", False),
            ("4ed59cb3c3b5946f2eca18c4490cc9db7b62aefd1152a53a17b02bd9b7cbcff1", False),
        ):
            for body, create_first in ((NEW_FILE, True), (DELETED_FILE, False)):
                indexed = body.replace("0000000", "0" * len(blob)).replace("0bfc124", blob)
                with self.subTest(blob=blob, create_first=create_first):
                    section = selected_section(indexed, 1)
                    creation = plan_edit(section, b"", not create_first)
                    deletion = plan_edit(section, content, create_first)
                    self.assertEqual(creation.result, content)
                    self.assertEqual(deletion.result, b"")
                    self.assertEqual(creation.abbreviated_review, abbreviated)
                    self.assertEqual(deletion.abbreviated_review, abbreviated)
                    wrong = selected_section(indexed.replace(blob, "f" * len(blob)), 1)
                    for hunk in (None, 1):
                        with self.assertRaisesRegex(ValueError, "blob"):
                            plan_edit(wrong, b"", not create_first, hunk=hunk)
                        with self.assertRaisesRegex(ValueError, "blob"):
                            plan_edit(wrong, content, create_first, hunk=hunk)

    def test_apply_and_reverse_without_normalizing_other_bytes(self):
        parsed = selected_section(BODY, 1)
        change = plan_edit(parsed, BEFORE, False)
        self.assertEqual(change.result, AFTER)
        undo = plan_edit(parsed, AFTER, True)
        self.assertEqual(undo.result, BEFORE)
        self.assertIn("@@ -4", change.preview)
        self.assertIn("@@ -5", undo.preview)
        self.assertIn("+old\n-new", undo.preview)

    def test_one_hunk_round_trips_with_an_earlier_change_present_or_absent(self):
        parsed = selected_section(BODY, 1)
        first = BEFORE.replace(b"old\n", "new\ncafé\n".encode())
        second = BEFORE.replace(b"last\n", b"done\n")
        for original, expected, line in ((BEFORE, second, 4), (first, AFTER, 5)):
            with self.subTest(line=line):
                edit = plan_edit(parsed, original, False, hunk=2)
                self.assertEqual(edit.result, expected)
                self.assertIn(f"@@ -{line},1 +{line},1 @@", edit.preview)
                self.assertNotIn("café", edit.preview)
                self.assertEqual(plan_edit(parsed, expected, True, hunk=2).result, original)
        self.assertEqual(plan_edit(parsed, second, False, hunk=1).result, AFTER)
        self.assertEqual(plan_edit(parsed, AFTER, True, hunk=1).result, second)

    def test_shifted_hunk_must_not_also_match_its_original_position(self):
        lines = ["@@ -1 +1,2 @@", "-old", "+new", "+extra", "@@ -3 +4 @@", "-repeat", "+changed"]
        section = FileSection("note", lines)
        for reverse, repeated in ((False, b"repeat\n"), (True, b"changed\n")):
            content = b"new\nextra\n" + repeated * 2
            with self.subTest(reverse=reverse), self.assertRaisesRegex(ValueError, "both positions"):
                plan_edit(section, content, reverse, hunk=2)

    def test_hunk_review_rejects_missing_ambiguous_and_malformed_sections(self):
        for number in (0, -1, 3):
            with self.subTest(number=number), self.assertRaises(ValueError):
                plan_edit(selected_section(BODY, 1), BEFORE, False, hunk=number)
        for body in (BODY[:-7], BODY.replace("-4 +5", "-4 +4"), BODY.replace("-4 +5", "-2 +3")):
            with self.subTest(body=body), self.assertRaises(ValueError):
                plan_edit(selected_section(body, 1), BEFORE, False, hunk=1)
        for content in (b"first\nadded\nlast\n", b"other\nlast\n"):
            lines = ["@@ -1 +1,2 @@", " first", "+added", "@@ -2 +3 @@", "-last", "+done"]
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, "uncertain"):
                plan_edit(FileSection("note", lines), content, False, hunk=2)

    def test_multifile_selection_preserves_crlf(self):
        section = BODY.replace("note.txt", "other.txt").replace("old\n", "old\r\n").replace("new\n", "new\r\n")
        parsed = selected_section(BODY + section, 2)
        self.assertEqual(parsed.path, "other.txt")
        result = plan_edit(parsed, BEFORE.replace(b"old\n", b"old\r\n"), False)
        self.assertEqual(result.result, AFTER.replace(b"new\n", b"new\r\n"))

    def test_invalid_sections_never_choose_a_different_file(self):
        for path in ("../other", ".git/config", "/tmp/other", "x\\y", "a\u202eb"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                selected_section(BODY.replace("note.txt", path), 1)
        with self.assertRaises(ValueError):
            selected_section(BODY.replace("+++ b/note.txt", "+++ b/other"), 1)

    def test_truncated_wrong_or_overlapping_hunks_never_apply(self):
        for body in (BODY[:-7], BODY.replace("-old", "-wrong"), BODY.replace("-4 +5", "-2 +3"),
                     BODY.replace("-4 +5", "-4 +6"), BODY + "extra\n"):
            with self.subTest(body=body), self.assertRaises(ValueError):
                plan_edit(selected_section(body, 1), BEFORE, False)

    def test_final_line_markers_round_trip_on_either_side(self):
        marker = r"\ No newline at end of file"
        cases = [
            (["-old", marker, "+new"], b"old", b"new\n"),
            (["-old", "+new", marker], b"old\n", b"new"),
            (["-old", marker, "+new", marker], b"old", b"new"),
            (["-old", "+new", " tail", marker], b"old\ntail", b"new\ntail"),
        ]
        prefix = "keep\r\none\u2028line\n".encode()
        for body, before, after in cases:
            header = "@@ -3,2 +3,2 @@" if b"tail" in before else "@@ -3 +3 @@"
            for hunk in (None, 1):
                with self.subTest(body=body, hunk=hunk):
                    lines = [header, *body]
                    edit = plan_edit(FileSection("note", lines), prefix + before, False, hunk=hunk)
                    self.assertEqual(edit.result, prefix + after)
                    undo = plan_edit(FileSection("note", lines), edit.result, True, hunk=hunk)
                    self.assertEqual(undo.result, prefix + before)
                    self.assertEqual(undo.preview.count(marker), body.count(marker))

    def test_invalid_end_of_file_claims_are_refused(self):
        marker = r"\ No newline at end of file"
        for lines in (
            ["@@ -1 +1 @@", "-old", "+new", marker],
            ["@@ -1 +1 @@", "-old", marker, "+new"],
            ["@@ -1 +1 @@", "-old", "+new", marker, marker],
            ["@@ -1 +1,2 @@", "-old", "+new", marker, "+more"],
            ["@@ -1 +1 @@", marker, "-old", "+new"],
            ["@@ -1 +1 @@", "-old", "+new", marker, "@@ -2 +2 @@", "-tail", "+done"],
            ["@@ -1 +0,0 @@", "-old"],
            ["@@ -0,0 +1 @@", "+new"],
            ["@@ -1,0 +1 @@", "+new"],
        ):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                plan_edit(FileSection("note", lines), b"old\ntail\n", False)

    def test_three_indexed_hunks_can_be_reviewed_in_any_order(self):
        for sha256 in (False, True):
            def version(applied):
                lines = ["a", "b", "c", "d", "e"]
                if 1 in applied:
                    lines.insert(1, "x")
                if 2 in applied:
                    lines.remove("c")
                if 3 in applied:
                    lines.insert(-1, "y")
                return ("\n".join(lines) + "\n").encode()

            original = diff_edit._blob_id(version(set()), sha256=sha256)
            updated = diff_edit._blob_id(version({1, 2, 3}), sha256=sha256)
            body = (
                "diff --git a/note.txt b/note.txt\n"
                f"index {original}..{updated} 100644\n"
                "--- a/note.txt\n+++ b/note.txt\n"
                "@@ -1,0 +2 @@\n+x\n@@ -3 +3,0 @@\n-c\n@@ -4,0 +5 @@\n+y\n"
            )
            section = selected_section(body, 1)
            for order in permutations((1, 2, 3)):
                applied = set()
                for reverse in (False, True):
                    for number in order:
                        with self.subTest(sha256=sha256, order=order, reverse=reverse, hunk=number):
                            current = version(applied)
                            edit = plan_edit(section, current, reverse, hunk=number)
                            applied.symmetric_difference_update({number})
                            self.assertEqual(edit.result, version(applied))
                            self.assertEqual(edit.preview.count("@@ "), 1)
                            if 0 < len(applied) < 3:
                                for undo in (False, True):
                                    remainder = plan_edit(section, edit.result, undo)
                                    target = set() if undo else {1, 2, 3}
                                    pending = applied ^ target
                                    self.assertEqual(remainder.result, version(target))
                                    self.assertEqual(remainder.remaining_hunks, tuple(sorted(pending)))
                                    self.assertEqual(remainder.preview.count("@@ "), len(pending))
                                    with self.assertRaises(ValueError):
                                        plan_edit(section, edit.result + b"external\n", undo)
                            with self.assertRaises(ValueError):
                                plan_edit(section, edit.result, reverse, hunk=number)
                            with self.assertRaises(ValueError):
                                plan_edit(section, current + b"external\n", reverse, hunk=number)

    def test_later_hunk_uses_full_versions_when_earlier_context_matches_both_sides(self):
        for sha256 in (False, True):
            section = selected_section(repeated_context_diff(sha256=sha256), 1)
            for repeats in (2, 3):
                prefix = b"first\n" + b"same\n" * repeats + b"keep\n"
                for reverse in (False, True):
                    with self.subTest(sha256=sha256, repeats=repeats, reverse=reverse):
                        source = prefix + (b"new\n" if reverse else b"old\n")
                        expected = prefix + (b"old\n" if reverse else b"new\n")
                        edit = plan_edit(section, source, reverse, hunk=2)
                        self.assertEqual(edit.result, expected)
                        line = repeats + 3
                        self.assertIn(f"@@ -{line},1 +{line},1 @@", edit.preview)
                        self.assertNotIn("same", edit.preview)
                        with self.assertRaises(ValueError):
                            plan_edit(section, expected, reverse, hunk=2)
                        with self.assertRaises(ValueError):
                            plan_edit(section, source + b"external\n", reverse, hunk=2)

    def test_later_hunk_refuses_short_ids_and_indistinguishable_earlier_edits(self):
        section = selected_section(repeated_context_diff(), 1)
        short_ids = tuple(value[:7] for value in section.blobs)
        abbreviated = FileSection("note.txt", section.lines, blob_prefixes=short_ids)
        with self.assertRaisesRegex(ValueError, "uncertain"):
            plan_edit(abbreviated, b"first\nsame\nsame\nkeep\nold\n", False, hunk=2)

        # Either insertion could be the one already present in the workspace.
        repeated = FileSection(
            "note.txt",
            [
                "@@ -1 +1,2 @@", " same", "+same",
                "@@ -3 +4,2 @@", " same", "+same",
                "@@ -5 +7 @@", "-old", "+new",
            ],
            blobs=(
                diff_edit._blob_id(b"same\n" * 4 + b"old\n"),
                diff_edit._blob_id(b"same\n" * 6 + b"new\n"),
            ),
        )
        with self.assertRaisesRegex(ValueError, "multiple hunk layouts"):
            plan_edit(repeated, b"same\n" * 5 + b"old\n", False, hunk=3)

    def test_partial_index_refuses_ambiguous_repeated_insertions_and_bounds_search(self):
        section = FileSection(
            "note.txt", ["@@ -0,0 +1 @@", "+a", "@@ -1,0 +3 @@", "+a"],
            blobs=(diff_edit._blob_id(b"a\n"), diff_edit._blob_id(b"a\na\na\n")),
        )
        for reverse in (False, True):
            with self.assertRaisesRegex(ValueError, "multiple hunk layouts"):
                plan_edit(section, b"a\na\n", reverse, hunk=1)
            with self.assertRaisesRegex(ValueError, "multiple hunk layouts"):
                plan_edit(section, b"a\na\n", reverse)
        with patch.object(diff_edit, "MAX_PARTIAL_LAYOUTS", 1):
            with self.assertRaisesRegex(ValueError, "Too many"):
                plan_edit(section, b"a\na\n", False, hunk=1)

    def test_zero_context_positions_require_both_complete_versions(self):
        source = b"alpha\nbravo\ncharlie\n"
        result = b"alpha\nadded\nbravo\n"
        sha256 = INDEXED_LINES.replace(
            "8b05eaec0a58845cf3ade46832033cb5bf618b99..19885a5b6468e74537b3f959f0ea35e24f9a6100",
            "cd783b167729339d1eeeef6362e38a77120fdcd9c8588064423692344a5d71ab"
            "..2cb86ae969d60ec98b8462535858c79a8f005a870a7d9755400624b3b25748f1",
        )
        for body in (INDEXED_LINES, sha256):
            self.assertEqual(diff_edit.reported_files(body), ("Edit · note.txt",))
            section = selected_section(body, 1)
            forward = plan_edit(section, source, False)
            self.assertEqual(forward.result, result)
            self.assertIn("@@ -1,0 +2,1 @@", forward.preview)
            self.assertIn("@@ -3,1 +3,0 @@", forward.preview)
            reverse = plan_edit(section, result, True)
            self.assertEqual(reverse.result, source)
            self.assertIn("@@ -2,1 +1,0 @@", reverse.preview)
            self.assertIn("@@ -3,0 +3,1 @@", reverse.preview)
            inserted = b"alpha\nadded\nbravo\ncharlie\n"
            deleted = b"alpha\nbravo\n"
            for hunk, applied, reverted in ((1, inserted, deleted), (2, deleted, inserted)):
                with self.subTest(hunk=hunk, blobs=section.blobs):
                    edit = plan_edit(section, source, False, hunk=hunk)
                    self.assertEqual(edit.result, applied)
                    self.assertEqual(edit.preview.count("@@ "), 1)
                    self.assertEqual(plan_edit(section, applied, True, hunk=hunk).result, source)

                    undo = plan_edit(section, result, True, hunk=hunk)
                    self.assertEqual(undo.result, reverted)
                    self.assertEqual(plan_edit(section, reverted, False, hunk=hunk).result, result)
                    with self.assertRaises(ValueError):
                        plan_edit(section, applied, False, hunk=hunk)
                    with self.assertRaises(ValueError):
                        plan_edit(section, reverted, True, hunk=hunk)
                    with self.assertRaises(ValueError):
                        plan_edit(section, source + b"extra\n", False, hunk=hunk)
            with self.assertRaises(ValueError):
                plan_edit(section, result, False)
            with self.assertRaises(ValueError):
                plan_edit(section, source.replace(b"alpha", b"other"), False)
            with self.assertRaises(ValueError):
                plan_edit(section, result.replace(b"alpha", b"other"), True)

        for invalid in (
            INDEXED_LINES.replace("8b05e", "7b05e"),
            INDEXED_LINES.replace("19885", "19886"),
            INDEXED_LINES.replace("8b05e", "8"),
            INDEXED_LINES.replace("+added", "+different"),
            INDEXED_LINES.replace("-1,0 +2", "-2,0 +2"),
            INDEXED_LINES.split("@@ -3")[0],
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                plan_edit(selected_section(invalid, 1), source, False)
            with self.subTest(invalid=invalid, hunk=1), self.assertRaises(ValueError):
                plan_edit(selected_section(invalid, 1), source, False, hunk=1)

    def test_zero_context_insertions_at_first_and_last_line_boundaries(self):
        source = b"alpha\nbravo\ncharlie\n"
        for header, blob, result in (
            ("-0,0 +1", "23d65ee9c028600de2d48385bf5e9075e996c6ad", b"added\n" + source),
            ("-3,0 +4", "94706b545817e3f08e945892487d4e6468e434b7", source + b"added\n"),
        ):
            body = INDEXED_LINES.split("@@")[0].replace("19885a5b6468e74537b3f959f0ea35e24f9a6100", blob)
            section = selected_section(body + f"@@ {header} @@\n+added\n", 1)
            self.assertEqual(plan_edit(section, source, False).result, result)
            self.assertEqual(plan_edit(section, result, True).result, source)

    def test_full_blob_ids_disambiguate_repeated_lines_without_allowing_a_second_apply(self):
        source = b"first\nsecond\n"
        result = source + b"second\n"
        section = FileSection(
            "note",
            ["@@ -1 +1,2 @@", " first", "+second"],
            blobs=("66a52ee7a1d803dc57859c3e95ac9dcdc87c0164", "53421da44c994da95f90896a8284358505b80eb7"),
        )
        for hunk in (None, 1):
            self.assertEqual(plan_edit(section, source, False, hunk=hunk).result, result)
            self.assertEqual(plan_edit(section, result, True, hunk=hunk).result, source)
            with self.assertRaises(ValueError):
                plan_edit(section, result, False, hunk=hunk)
            with self.assertRaises(ValueError):
                plan_edit(section, source, True, hunk=hunk)

    def test_abbreviated_index_checks_both_versions_of_repeated_lines(self):
        longer = b"first\nsecond\nsecond\n"
        shorter = b"first\nsecond\n"
        body = (
            "diff --git a/note.txt b/note.txt\n"
            "index {}..{} 100644\n"
            "--- a/note.txt\n+++ b/note.txt\n"
            "@@ -1,2 +1 @@\n first\n-second\n"
        )
        for old, new in (("53421da", "66a52ee"), ("a2fd9a4997d9", "fdf2fd32de1d")):
            section = selected_section(body.format(old, new), 1)
            for hunk in (None, 1):
                with self.subTest(old=old, hunk=hunk):
                    self.assertEqual(plan_edit(section, longer, False, hunk=hunk).result, shorter)
                    for data in (shorter, shorter + b"external\n"):
                        with self.assertRaises(ValueError):
                            plan_edit(section, data, False, hunk=hunk)
                    self.assertEqual(plan_edit(section, shorter, True, hunk=hunk).result, longer)
                    with self.assertRaises(ValueError):
                        plan_edit(section, longer, True, hunk=hunk)

        mixed = selected_section(body.format("53421da", "fdf2fd3"), 1)
        for hunk in (None, 1):
            with self.assertRaises(ValueError):
                plan_edit(mixed, longer, False, hunk=hunk)
            with self.assertRaises(ValueError):
                plan_edit(mixed, shorter, True, hunk=hunk)

    def test_abbreviated_index_verifies_selected_hunk_against_complete_patch(self):
        section = selected_section(
            "diff --git a/note.txt b/note.txt\n"
            "index 5e16afd..bb465af 100644\n"
            "--- a/note.txt\n+++ b/note.txt\n"
            "@@ -1,2 +1 @@\n first\n-second\n"
            "@@ -5 +4 @@\n-old\n+new\n", 1,
        )
        original = b"first\nsecond\nsecond\nkeep\nold\n"
        partial = b"first\nsecond\nkeep\nold\n"
        self.assertEqual(plan_edit(section, original, False, hunk=1).result, partial)
        with self.assertRaises(ValueError):
            plan_edit(section, partial, False, hunk=1)
        self.assertEqual(plan_edit(section, partial, True, hunk=1).result, original)

    def test_unindexed_removal_locations_follow_the_current_file_and_selected_hunk(self):
        section = FileSection("note", [
            "@@ -1,2 +1 @@", " first", "-second",
            "@@ -4,2 +3 @@", " third", "-fourth",
        ])
        original = b"first\nsecond\nmiddle\nthird\nfourth\n"
        self.assertEqual(plan_edit(section, original, False).ambiguous_starts, (1, 4))
        with self.assertRaisesRegex(ValueError, "position uncertain"):
            plan_edit(section, original, False, hunk=2)
        first = plan_edit(section, original, False, hunk=1)
        self.assertEqual(first.ambiguous_starts, (1,))
        shifted = plan_edit(section, first.result, False, hunk=2)
        self.assertEqual(shifted.ambiguous_starts, (3,))
        self.assertEqual(shifted.result, b"first\nmiddle\nthird\n")
        self.assertEqual(plan_edit(section, shifted.result, True).ambiguous_starts, ())

    def test_verified_or_distinct_removal_does_not_warn_about_repeated_lines(self):
        source = b"first\nsecond\nsecond\n"
        indexed = FileSection(
            "note", ["@@ -1,2 +1 @@", " first", "-second"],
            blob_prefixes=("53421da", "66a52ee"),
        )
        distinct = FileSection("note", ["@@ -1,2 +1 @@", "-first", " second"])
        for section in (indexed, distinct):
            for hunk in (None, 1):
                edit = plan_edit(section, source, False, hunk=hunk)
                self.assertEqual(edit.ambiguous_starts, ())

    def test_append_cannot_be_applied_twice(self):
        lines = ["@@ -1 +1,2 @@", " first", "+second"]
        edit = plan_edit(FileSection("note", lines), b"first\n", False)
        with self.assertRaisesRegex(ValueError, "already"):
            plan_edit(FileSection("note", lines), edit.result, False)


@unittest.skipUnless(os.environ.get("DOCKPIPE_BIN"), "Requires the pinned CLI")
class DiffWorkspaceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.file = self.workspace / "note.txt"
        self.file.write_bytes(BEFORE)
        self.backend = Backend(self.workspace, root / "history", {})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        with self.backend.db:
            self.rid = self.backend.add_run(self.cid, "codex", "edit")
            self.backend.append(self.rid, "tool", "Diff update\n" + BODY)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (self.rid,))
        self.target = (self.cid, self.rid, BODY)

    def test_workspace_prefix_choice_is_bound_to_both_versions_and_rechecked_on_save(self):
        reported = self.workspace / "project" / "note.txt"
        reported.parent.mkdir()
        reported.write_bytes(b"old\n")
        self.file.write_bytes(b"old\n")
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + WORKSPACE_EDIT)
        args = self.cid, self.rid, WORKSPACE_EDIT
        original = self.backend.review_diff(*args, 1, False)
        self.assertEqual(original.edit.path, "project/note.txt")

        reviewed = self.backend.review_diff(*args, 1, False, workspace_path="note.txt")
        self.assertEqual(reviewed.edit.path, "note.txt")
        self.assertIn("+++ b/note.txt", reviewed.edit.preview)
        self.file.write_bytes(b"old\nextra\n")
        with self.assertRaisesRegex(ValueError, "complete file"):
            self.backend.save_diff(*args, reviewed)
        self.assertEqual(self.file.read_bytes(), b"old\nextra\n")
        self.file.write_bytes(b"old\n")
        for reverse, expected in ((False, b"new\n"), (True, b"old\n")):
            review = self.backend.review_diff(*args, 1, reverse, workspace_path="note.txt")
            self.backend.save_diff(*args, review)
            self.assertEqual(self.file.read_bytes(), expected)
            self.assertEqual(reported.read_bytes(), b"old\n")

    def test_workspace_prefix_hunk_rechecks_unselected_lines_and_both_blob_ids(self):
        body = (
            "diff --git a/project/note.txt b/project/note.txt\n"
            "index 169474018275a20ee6f9c11d857b496ff595c63f..2fd64f84306fa5124e478c695f64cbd930c23bc3\n"
            "--- a/project/note.txt\n+++ b/project/note.txt\n"
            "@@ -2 +2,2 @@\n-old\n+new\n+extra\n"
            "@@ -4 +5 @@\n-last\n+done\n"
        )
        original = b"first\nold\nthird\nlast\n"
        self.file.write_bytes(original)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + body)
        args = self.cid, self.rid, body
        review = self.backend.review_diff(*args, 1, False, hunk=1, workspace_path="note.txt")
        self.assertEqual(review.edit.result, b"first\nnew\nextra\nthird\nlast\n")
        self.assertNotIn("+done", review.edit.preview)
        changed = original.replace(b"third", b"unrelated")
        self.file.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "recorded file version"):
            self.backend.save_diff(*args, review)
        self.assertEqual(self.file.read_bytes(), changed)
        self.assertFalse(self.backend.snapshot()["active_writer"])
        self.file.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "complete file"):
            prepare_edit(self.workspace, body.replace("+done", "+wrong"), 1, False, hunk=1, workspace_path="note.txt")
        self.assertEqual(self.file.read_bytes(), original)

    def test_workspace_prefix_choice_rejects_other_targets_and_wrong_output(self):
        with patch.object(diff_edit, "_files") as read:
            for target, hunk in (("other.txt", None), ("../note.txt", None), ("other.txt", 1)):
                with self.assertRaises(ValueError):
                    prepare_edit(self.workspace, WORKSPACE_EDIT, 1, False, hunk=hunk, workspace_path=target)
            abbreviated = WORKSPACE_EDIT.replace(
                "3367afdbbf91e638efe983616377c60477cc6612..3e757656cf36eca53338e520d134963a44f793f8",
                "3367afd..3e75765",
            )
            with self.assertRaises(ValueError):
                prepare_edit(self.workspace, abbreviated, 1, False, hunk=1, workspace_path="note.txt")
            read.assert_not_called()

        self.file.write_bytes(b"old\n")
        with self.assertRaisesRegex(ValueError, "complete file"):
            prepare_edit(self.workspace, WORKSPACE_EDIT.replace("+new", "+different"), 1, False, workspace_path="note.txt")
        self.assertEqual(self.file.read_bytes(), b"old\n")

    def test_quoted_move_edit_and_rename_round_trip_refuse_occupied_destinations(self):
        source = self.workspace / "before file.txt"
        updated = self.workspace / "café notes.txt"
        renamed = self.workspace / "après.txt"
        original = b"common unchanged line\noriginal\n"
        result = b"common unchanged line\nupdated\n"
        source.write_bytes(original)
        for body, reverse, start, end, expected in (
            (QUOTED_MOVE, False, source, updated, result),
            (QUOTED_RENAME, False, updated, renamed, result),
            (QUOTED_RENAME, True, renamed, updated, result),
            (QUOTED_MOVE, True, updated, source, original),
            (SHORT_MOVE, False, source, updated, result),
            (SHORT_MOVE, True, updated, source, original),
        ):
            before = start.read_bytes()
            edit = prepare_edit(self.workspace, body, 1, reverse)
            end.write_bytes(b"external")
            with self.assertRaises(ValueError):
                publish_edit(self.workspace, edit)
            self.assertEqual(end.read_bytes(), b"external")
            self.assertEqual(start.read_bytes(), before)
            end.unlink()
            publish_edit(self.workspace, prepare_edit(self.workspace, body, 1, reverse))
            self.assertFalse(start.exists())
            self.assertEqual(end.read_bytes(), expected)

    @unittest.skipUnless(os.name == "posix", "POSIX execute bits")
    def test_move_and_edit_keeps_existing_permissions_in_both_directions(self):
        source = self.workspace / "before file.txt"
        target = self.workspace / "café notes.txt"
        original = b"common unchanged line\noriginal\n"
        updated = b"common unchanged line\nupdated\n"
        source.write_bytes(original)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + MIXED_MOVE)
        args = self.cid, self.rid, MIXED_MOVE
        for mode in (0o640, 0o750):
            source.chmod(mode)
            for reverse, start, end, expected in (
                (False, source, target, updated),
                (True, target, source, original),
            ):
                review = self.backend.review_diff(*args, 1, reverse)
                self.assertEqual(review.edit.skipped_modes, ("100644", "100755"))
                self.backend.save_diff(*args, review)
                self.assertFalse(start.exists())
                self.assertEqual(end.read_bytes(), expected)
                self.assertEqual(end.stat().st_mode & 0o777, mode)
                self.assertFalse(self.backend.preference("workspace_writer"))

    def test_quoted_sha256_move_and_edit_round_trips_through_chat(self):
        source = self.workspace / "before file.txt"
        target = self.workspace / "café notes.txt"
        original = b"common unchanged line\noriginal\n"
        result = b"common unchanged line\nupdated\n"
        source.write_bytes(original)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + QUOTED_MOVE_SHA256)
        args = self.cid, self.rid, QUOTED_MOVE_SHA256
        for reverse, start, end, expected in (
            (False, source, target, result),
            (True, target, source, original),
        ):
            review = self.backend.review_diff(*args, 1, reverse)
            self.backend.save_diff(*args, review)
            self.assertFalse(start.exists())
            self.assertEqual(end.read_bytes(), expected)
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_codex_move_and_edit_round_trips_through_chat(self):
        source = self.workspace / "src.txt"
        target = self.workspace / "dst.txt"
        source.write_bytes(b"line\n")
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + MOVE_EDIT)
        args = self.cid, self.rid, MOVE_EDIT
        move = self.backend.review_diff(*args, 1, False)
        self.assertIn("--- a/src.txt\n+++ b/dst.txt", move.edit.preview)
        self.backend.save_diff(*args, move)
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"line2\n")
        undo = self.backend.review_diff(*args, 1, True)
        self.assertIn("--- a/dst.txt\n+++ b/src.txt", undo.edit.preview)
        self.backend.save_diff(*args, undo)
        self.assertFalse(target.exists())
        self.assertEqual(source.read_bytes(), b"line\n")
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_concurrent_edit_after_short_id_move_does_not_offer_destination_only(self):
        source = self.workspace / "before file.txt"
        destination = self.workspace / "café notes.txt"
        source.write_bytes(b"common unchanged line\noriginal\n")
        edit = prepare_edit(self.workspace, SHORT_MOVE, 1, False)
        move = diff_edit._move_file

        def change_after_move(workspace, reviewed):
            move(workspace, reviewed)
            destination.write_bytes(b"edited after the move\n")

        with patch.object(diff_edit, "_move_file", side_effect=change_after_move):
            with self.assertRaises(diff_edit.MoveContentError) as failure:
                publish_edit(self.workspace, edit)
        self.assertIn("Move confirmed", failure.exception.recovery)
        self.assertNotIn("Destination text only", failure.exception.recovery)
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), b"edited after the move\n")

    def test_finish_move_text_after_unconfirmed_write_in_both_directions(self):
        source = self.workspace / "src.txt"
        target = self.workspace / "dst.txt"
        source.write_bytes(b"line\n")
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + MOVE_EDIT)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        args = self.cid, worker, MOVE_EDIT
        for reverse, start, end, expected in (
            (False, source, target, b"line2\n"),
            (True, target, source, b"line\n"),
        ):
            original = start.read_bytes()
            move = self.backend.review_diff(*args, 1, reverse)
            with patch.object(diff_edit, "_save_contents", side_effect=ValueError("unconfirmed")):
                with self.assertRaisesRegex(diff_edit.MoveContentError, "content update was not confirmed") as failure:
                    self.backend.save_diff(*args, move)
            self.assertIn("Move confirmed", failure.exception.recovery)
            self.assertIn("Destination text only", failure.exception.recovery)
            self.assertFalse(start.exists())
            self.assertEqual(end.read_bytes(), original)
            review = self.backend.review_diff(*args, 1, reverse, workspace_path=end.name)
            self.assertTrue(review.edit.destination_only)
            self.assertEqual(review.edit.action, "write")
            self.assertEqual(review.edit.source_content, original)
            self.assertIn(f"--- a/{end.name}\n+++ b/{end.name}", review.edit.preview)
            start.write_bytes(b"another file")
            with patch.object(diff_edit, "_files", wraps=diff_edit._files) as files:
                self.backend.save_diff(*args, review)
                self.assertEqual([call.args[1:] for call in files.call_args_list], [
                    ("read", end.name), ("write", end.name),
                ])
            self.assertEqual(end.read_bytes(), expected)
            self.assertEqual(start.read_bytes(), b"another file")
            start.unlink()
            receipt = self.backend.worker_reports_for_run(self.cid, worker).evidence[0].patch_confirmation
            self.assertTrue(receipt.destination_only)
            self.assertEqual(receipt.reverse, reverse)
            with self.assertRaisesRegex(ValueError, "already appears"):
                self.backend.review_diff(*args, 1, reverse, workspace_path=end.name)

    def test_move_text_requires_exact_destination_and_complete_versions(self):
        with patch.object(diff_edit, "_files") as files:
            for body, path, hunk in (
                (MOVE_EDIT, "src.txt", None),
                (MOVE_EDIT, "other.txt", None),
                (MOVE_EDIT, "dst.txt", 1),
                (SHORT_MOVE, "café notes.txt", None),
                (RENAME, "docs/new name.txt", None),
            ):
                with self.assertRaises(ValueError):
                    prepare_edit(self.workspace, body, 1, False, workspace_path=path, hunk=hunk)
            files.assert_not_called()
        target = self.workspace / "dst.txt"
        target.write_bytes(b"line\n")
        with self.assertRaisesRegex(ValueError, "recorded move"):
            prepare_edit(self.workspace, MOVE_EDIT.replace("+line2", "+other"), 1, False, workspace_path=target.name)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + MOVE_EDIT_SHA256)
        args = self.cid, self.rid, MOVE_EDIT_SHA256
        review = self.backend.review_diff(*args, 1, False, workspace_path=target.name)
        target.write_bytes(b"line\nexternal\n")
        with self.assertRaisesRegex(ValueError, "recorded move"):
            self.backend.save_diff(*args, review)
        self.assertEqual(target.read_bytes(), b"line\nexternal\n")
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_external_edit_between_move_and_write_is_not_overwritten_or_moved_back(self):
        source = self.workspace / "src.txt"
        target = self.workspace / "dst.txt"
        source.write_bytes(b"line\n")
        move = prepare_edit(self.workspace, MOVE_EDIT, 1, False)
        files = diff_edit._files

        def concurrent_write(workspace, action, path, **fields):
            if action == "write":
                target.write_bytes(b"external")
            return files(workspace, action, path, **fields)

        with patch.object(diff_edit, "_files", concurrent_write):
            with self.assertRaisesRegex(ValueError, "Moved src.txt to dst.txt"):
                publish_edit(self.workspace, move)
        self.assertFalse(source.exists())
        self.assertEqual(target.read_bytes(), b"external")

    def test_failed_move_does_not_write_destination(self):
        source = self.workspace / "src.txt"
        target = self.workspace / "dst.txt"
        source.write_bytes(b"line\n")
        target.write_bytes(b"line\n")
        move = prepare_edit(self.workspace, MOVE_EDIT, 1, False)
        with self.assertRaisesRegex(ValueError, "confirm the move"):
            publish_edit(self.workspace, move)
        self.assertEqual(target.read_bytes(), b"line\n")
        self.assertEqual(source.read_bytes(), b"line\n")

    def test_rename_and_reverse_recheck_both_paths_and_preserve_bytes(self):
        target = self.workspace / "docs/new name.txt"
        target.parent.mkdir()
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + BODY + RENAME)
        args = self.cid, self.rid, BODY + RENAME
        move = self.backend.review_diff(*args, 2, False)
        self.assertIn("rename from note.txt\nrename to docs/new name.txt", move.edit.preview)
        self.assertIn(move.edit.revision, move.edit.preview)
        self.assertFalse(target.exists())
        self.backend.save_diff(*args, move)
        self.assertFalse(self.file.exists())
        self.assertEqual(target.read_bytes(), BEFORE)
        undo = self.backend.review_diff(*args, 2, True)
        self.assertIn("rename from docs/new name.txt\nrename to note.txt", undo.edit.preview)
        self.backend.save_diff(*args, undo)
        self.assertFalse(target.exists())
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertFalse(self.backend.preference("workspace_writer"))

    @unittest.skipUnless(os.name == "posix", "POSIX execute bits")
    def test_binary_rename_checks_revision_and_preserves_bytes_and_mode(self):
        source = self.workspace / "café notes.txt"
        target = self.workspace / "après.txt"
        content = b"\x89PNG\r\n\x1a\n\x00\xffprivate bytes"
        source.write_bytes(content)
        source.chmod(0o750)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + MODE_RENAME)
        args = self.cid, self.rid, MODE_RENAME
        for reverse, start, end in ((False, source, target), (True, target, source)):
            stale = self.backend.review_diff(*args, 1, reverse)
            start.write_bytes(content + b"changed")
            with self.assertRaisesRegex(ValueError, "file changed"):
                self.backend.save_diff(*args, stale)
            self.assertEqual(start.read_bytes(), content + b"changed")
            self.assertFalse(end.exists())
            start.write_bytes(content)
            end.write_bytes(b"unrelated")
            occupied = self.backend.review_diff(*args, 1, reverse)
            with self.assertRaises(ValueError):
                self.backend.save_diff(*args, occupied)
            self.assertEqual(end.read_bytes(), b"unrelated")
            self.assertEqual(start.read_bytes(), content)
            end.unlink()
            review = self.backend.review_diff(*args, 1, reverse)
            self.assertEqual(review.edit.skipped_modes, ("100755", "100644"))
            self.backend.save_diff(*args, review)
            self.assertFalse(start.exists())
            self.assertEqual(end.read_bytes(), content)
            self.assertEqual(end.stat().st_mode & 0o777, 0o750)
            self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertNotIn("private bytes", "\n".join(self.backend.db.iterdump()))

    def test_rename_refuses_stale_bytes_or_existing_target(self):
        target = self.workspace / "docs/new name.txt"
        target.parent.mkdir()
        move = prepare_edit(self.workspace, RENAME, 1, False)
        self.file.write_bytes(AFTER)
        with self.assertRaises(ValueError):
            publish_edit(self.workspace, move)
        self.assertFalse(target.exists())
        latest = prepare_edit(self.workspace, RENAME, 1, False)
        target.write_bytes(b"external")
        with self.assertRaises(ValueError):
            publish_edit(self.workspace, latest)
        self.assertEqual(target.read_bytes(), b"external")
        self.assertEqual(self.file.read_bytes(), AFTER)

    def test_empty_file_metadata_only_round_trip_and_nonempty_refusal(self):
        target = self.workspace / "empty b/file"
        target.parent.mkdir()
        deleted = EMPTY.replace("new file", "deleted file").replace("0000000..e69de29", "e69de29..0000000")
        for body, reverse in ((EMPTY, False), (deleted, True)):
            creation = prepare_edit(self.workspace, body, 1, reverse)
            self.assertIn("0 bytes", creation.preview)
            publish_edit(self.workspace, creation)
            self.assertEqual(target.read_bytes(), b"")
            publish_edit(self.workspace, prepare_edit(self.workspace, body, 1, not reverse))
            self.assertFalse(target.exists())
        target.write_bytes(b"external")
        with self.assertRaises(ValueError):
            prepare_edit(self.workspace, deleted, 1, False)
        self.assertEqual(target.read_bytes(), b"external")

    def test_file_creation_and_deletion_both_reverse_through_chat(self):
        target = self.workspace / "new.txt"
        for body, create_first in ((NEW_FILE, True), (DELETED_FILE, False)):
            with self.backend.db:
                self.backend.append(self.rid, "tool", "Diff update\n" + body)
            args = self.cid, self.rid, body
            create = self.backend.review_diff(*args, 1, not create_first, hunk=1)
            self.assertEqual(create.edit.action, "create")
            self.assertTrue(create.edit.preview.startswith("--- /dev/null\n+++ b/new.txt"))
            self.assertFalse(target.exists())
            self.backend.save_diff(*args, create)
            self.assertEqual(target.read_bytes(), b"first\nsecond")
            remove = self.backend.review_diff(*args, 1, create_first)
            self.assertEqual(remove.edit.action, "delete")
            self.assertIn("+++ /dev/null", remove.edit.preview)
            self.backend.save_diff(*args, remove)
            self.assertFalse(target.exists())
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_review_refuses_removal_when_patch_misses_recorded_final_newline(self):
        target = self.workspace / "new.txt"
        target.write_bytes(b"first\nsecond")
        for body, reverse in ((NEW_FILE, True), (DELETED_FILE, False)):
            # The patch matches the workspace, but Git recorded a final newline.
            wrong = body.replace("0bfc124", "66a52ee")
            with self.backend.db:
                self.backend.append(self.rid, "tool", "Diff update\n" + wrong)
            with self.assertRaisesRegex(ValueError, "blob"):
                self.backend.review_diff(self.cid, self.rid, wrong, 1, reverse)
            self.assertEqual(target.read_bytes(), b"first\nsecond")
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_publication_refuses_collision_and_stale_removal(self):
        target = self.workspace / "new.txt"
        edit = prepare_edit(self.workspace, NEW_FILE, 1, False)
        target.write_bytes(b"first\nsecond")
        with self.assertRaises(ValueError):
            publish_edit(self.workspace, edit)
        remove = prepare_edit(self.workspace, NEW_FILE, 1, True)
        target.write_bytes(b"first\nsecond\nexternal")
        with self.assertRaises(ValueError):
            publish_edit(self.workspace, remove)
        with self.assertRaises(ValueError):
            prepare_edit(self.workspace, DELETED_FILE, 1, False)
        self.assertEqual(target.read_bytes(), b"first\nsecond\nexternal")

    def test_partial_deletion_never_removes_a_longer_file(self):
        target = self.workspace / "new.txt"
        target.write_bytes(b"first\nsecond\nthird\n")
        partial = DELETED_FILE.split("\\ No newline")[0]
        with self.assertRaises(ValueError):
            prepare_edit(self.workspace, partial, 1, False, hunk=1)
        self.assertEqual(target.read_bytes(), b"first\nsecond\nthird\n")

    def test_indexed_line_edits_use_reviewed_revision_for_apply_and_revert(self):
        source = b"alpha\nbravo\ncharlie\n"
        result = b"alpha\nadded\nbravo\n"
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + INDEXED_LINES)
        args = self.cid, self.rid, INDEXED_LINES
        self.file.write_bytes(source)
        for reverse, expected in ((False, result), (True, source)):
            reviewed = self.backend.review_diff(*args, 1, reverse)
            previous = self.file.read_bytes()
            self.file.write_bytes(b"external edit\n")
            with self.assertRaises(ValueError):
                self.backend.save_diff(*args, reviewed)
            self.assertEqual(self.file.read_bytes(), b"external edit\n")
            self.file.write_bytes(previous)
            self.backend.save_diff(*args, self.backend.review_diff(*args, 1, reverse))
            self.assertEqual(self.file.read_bytes(), expected)
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_whole_file_retry_cannot_remove_a_duplicate_after_an_external_edit(self):
        shorter = b"first\nsecond\n"
        longer = shorter + b"second\n"
        short_id = "66a52ee7a1d803dc57859c3e95ac9dcdc87c0164"
        long_id = "53421da44c994da95f90896a8284358505b80eb7"
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                original, updated = (short_id, long_id) if reverse else (long_id, short_id)
                hunk = "@@ -1 +1,2 @@\n first\n+second\n" if reverse else "@@ -1,2 +1 @@\n first\n-second\n"
                body = (
                    "diff --git a/note.txt b/note.txt\n"
                    f"index {original}..{updated} 100644\n"
                    "--- a/note.txt\n+++ b/note.txt\n"
                    f"{hunk}"
                )
                with self.backend.db:
                    self.backend.append(self.rid, "tool", "Diff update\n" + body)
                args = self.cid, self.rid, body
                self.file.write_bytes(longer)
                review = self.backend.review_diff(*args, 1, reverse)
                self.backend.save_diff(*args, review)
                self.assertEqual(self.file.read_bytes(), shorter)

                external = shorter + b"local work\n"
                self.file.write_bytes(external)
                with self.assertRaisesRegex(ValueError, "recorded diff"):
                    self.backend.review_diff(*args, 1, reverse)
                self.assertEqual(self.file.read_bytes(), external)
                self.assertFalse(self.backend.preference("workspace_writer"))

    def test_indexed_hunk_cannot_delete_a_second_identical_line_on_retry(self):
        body = (
            "diff --git a/note.txt b/note.txt\n"
            "index 5e16afdb97c52d7fd2ca3df730e341c3609d50bc..bb465af4cb4f24950263bf990619ecdc0e12bd59 100644\n"
            "--- a/note.txt\n+++ b/note.txt\n"
            "@@ -1,2 +1 @@\n first\n-second\n"
            "@@ -5 +4 @@\n-old\n+new\n"
        )
        original = b"first\nsecond\nsecond\nkeep\nold\n"
        partial = b"first\nsecond\nkeep\nold\n"
        self.file.write_bytes(original)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + body)
        args = self.cid, self.rid, body

        review = self.backend.review_diff(*args, 1, False, hunk=1)
        self.backend.save_diff(*args, review)
        self.assertEqual(self.file.read_bytes(), partial)
        with self.assertRaises(ValueError):
            self.backend.review_diff(*args, 1, False, hunk=1)
        self.assertEqual(self.file.read_bytes(), partial)

        undo = self.backend.review_diff(*args, 1, True, hunk=1)
        self.backend.save_diff(*args, undo)
        self.assertEqual(self.file.read_bytes(), original)
        with self.assertRaises(ValueError):
            self.backend.review_diff(*args, 1, True, hunk=1)
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_later_hunk_after_repeated_context_rechecks_workspace_revision(self):
        body = repeated_context_diff()
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + body)
        args = self.cid, self.rid, body
        original = b"first\nsame\nsame\nsame\nkeep\nold\n"
        self.file.write_bytes(original)
        first = self.backend.review_diff(*args, 1, False, hunk=1)
        self.backend.save_diff(*args, first)
        partial = b"first\nsame\nsame\nkeep\nold\n"
        self.assertEqual(self.file.read_bytes(), partial)
        second = self.backend.review_diff(*args, 1, False, hunk=2)
        self.assertIn("@@ -5,1 +5,1 @@", second.edit.preview)
        self.file.write_bytes(partial + b"external\n")
        with self.assertRaises(ValueError):
            self.backend.save_diff(*args, second)
        self.assertEqual(self.file.read_bytes(), partial + b"external\n")
        self.file.write_bytes(partial)
        for reverse, hunk, expected in (
            (False, 2, b"first\nsame\nsame\nkeep\nnew\n"),
            (True, 1, b"first\nsame\nsame\nsame\nkeep\nnew\n"),
            (True, 2, original),
        ):
            review = self.backend.review_diff(*args, 1, reverse, hunk=hunk)
            self.backend.save_diff(*args, review)
            self.assertEqual(self.file.read_bytes(), expected)
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_indexed_hunk_rechecks_revision_and_saves_only_the_selected_lines(self):
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + INDEXED_LINES)
        args = self.cid, self.rid, INDEXED_LINES
        original = b"alpha\nbravo\ncharlie\n"
        self.file.write_bytes(original)
        review = self.backend.review_diff(*args, 1, False, hunk=2)
        self.assertNotIn("+added", review.edit.preview)
        self.assertIn("@@ -3,1 +2,0 @@", review.edit.preview)
        self.file.write_bytes(original + b"external\n")
        with self.assertRaises(ValueError):
            self.backend.save_diff(*args, review)
        self.assertEqual(self.file.read_bytes(), original + b"external\n")

        self.file.write_bytes(original)
        self.backend.save_diff(*args, self.backend.review_diff(*args, 1, False, hunk=2))
        self.assertEqual(self.file.read_bytes(), b"alpha\nbravo\n")
        self.backend.save_diff(*args, self.backend.review_diff(*args, 1, True, hunk=2))
        self.assertEqual(self.file.read_bytes(), original)

    def test_complete_partial_file_reviews_only_outstanding_changes_and_rechecks_before_save(self):
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + INDEXED_LINES)
        args = self.cid, self.rid, INDEXED_LINES
        original = b"alpha\nbravo\ncharlie\n"
        updated = b"alpha\nadded\nbravo\n"
        for reverse in (False, True):
            self.file.write_bytes(updated if reverse else original)
            first = self.backend.review_diff(*args, 1, reverse, hunk=1)
            self.backend.save_diff(*args, first)
            partial = self.file.read_bytes()
            review = self.backend.review_diff(*args, 1, reverse)
            self.assertEqual(review.edit.remaining_hunks, (2,))
            self.assertNotIn("added", review.edit.preview)
            expected = "@@ -2,0 +3,1 @@\n+charlie" if reverse else "@@ -4,1 +3,0 @@\n-charlie"
            self.assertIn(expected, review.edit.preview)
            self.file.write_bytes(partial + b"external\n")
            with self.assertRaises(ValueError):
                self.backend.save_diff(*args, review)
            self.assertEqual(self.file.read_bytes(), partial + b"external\n")
            self.file.write_bytes(partial)
            self.backend.save_diff(*args, self.backend.review_diff(*args, 1, reverse))
            self.assertEqual(self.file.read_bytes(), original if reverse else updated)
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_fill_and_clear_existing_file_through_files_service(self):
        self.file.write_bytes(b"")
        body = BODY.split("@@")[0] + "@@ -0,0 +1 @@\n+text\n\\ No newline at end of file\n"
        edit = prepare_edit(self.workspace, body, 1, False, hunk=1)
        self.assertIn("@@ -0,0 +1,1 @@", edit.preview)
        publish_edit(self.workspace, edit)
        self.assertEqual(self.file.read_bytes(), b"text")
        undo = prepare_edit(self.workspace, body, 1, True)
        self.assertIn("@@ -1,1 +0,0 @@", undo.preview)
        publish_edit(self.workspace, undo)
        self.assertEqual(self.file.read_bytes(), b"")

    @unittest.skipUnless(os.name == "posix", "POSIX execute bits")
    def test_apply_and_revert_quoted_git_path_preserve_executable_permissions(self):
        target = self.workspace / "café notes.txt"
        target.write_bytes(b"a\n")
        target.chmod(0o750)
        patch_text = QUOTED.replace("100644", "100755")
        for reverse, result in ((False, b"b\n"), (True, b"a\n")):
            edit = prepare_edit(self.workspace, patch_text, 1, reverse)
            self.assertEqual(edit.path, target.name)
            publish_edit(self.workspace, edit)
            self.assertEqual(target.read_bytes(), result)
            self.assertEqual(target.stat().st_mode & 0o777, 0o750)

    def test_latest_chat_diff_skips_unrelated_output_and_never_revives_a_retired_patch(self):
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + BODY)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
            other = self.backend.add_run(self.cid, "claude", "peer")
            self.backend.append(other, "tool", "Diff update\n+wrong provider")
            self.backend.append(worker, "assistant", "Diff update\n+wrong role")
            for _ in range(4001):
                self.backend.append(worker, "tool", "Progress")
        self.backend.db.set_progress_handler(lambda: 1, 1000)
        try:
            diff = self.backend.latest_chat_diff(self.cid)
        finally:
            self.backend.db.set_progress_handler(None, 0)
        self.assertEqual((diff["run"], diff["worker_number"], diff["status"]), (worker, 1, "success"))
        self.assertEqual(diff["text"], "Diff update\n" + BODY)
        self.assertIsNone(self.backend.latest_chat_diff("missing"))
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n")
        self.assertIsNone(self.backend.latest_chat_diff(self.cid))

    def test_review_and_save_seek_the_selected_workers_patch_after_long_tool_output(self):
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            sibling = self.backend.add_run(self.cid, "codex", "other", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + BODY)
            for _ in range(4001):
                self.backend.append(worker, "tool", "Progress")
            self.backend.append(sibling, "tool", "Diff update\n" + BODY.replace("+new", "+other"))
            self.backend.db.execute("UPDATE runs SET status='success'")

        target = self.cid, worker, BODY
        # Bound the SQLite work independently of later progress messages.
        self.backend.db.set_progress_handler(lambda: 1, 5000)
        try:
            task = self.backend.run(worker)
            sequence, body = self.backend._worker_diff(task)
            self.assertEqual(body, BODY)
            review = self.backend.review_diff(*target, 1, False)
            self.assertEqual(sequence, review.sequence)
            with self.assertRaisesRegex(ValueError, "reviewed turn changed"):
                self.backend.save_diff(self.cid, sibling, BODY, review)
            self.assertEqual(self.file.read_bytes(), BEFORE)
            self.backend.save_diff(*target, review)
        finally:
            self.backend.db.set_progress_handler(None, 0)
        self.assertEqual(self.file.read_bytes(), AFTER)
        undo = self.backend.review_diff(*target, 1, True)
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n")
        with self.assertRaisesRegex(ValueError, "last diff"):
            self.backend.save_diff(*target, undo)
        self.assertEqual(self.file.read_bytes(), AFTER)
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_worker_save_keeps_identical_files_distinct_across_review_and_restart(self):
        second = self.workspace / "second.txt"
        second.write_bytes(BEFORE)
        body = BODY + BODY.replace("note.txt", second.name).replace("+done", "+second")
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit both", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + body)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))

        target = self.cid, worker, body
        first_review = self.backend.review_diff(*target, 1, False)
        second_review = self.backend.review_diff(*target, 2, False)
        self.backend.save_diff(*target, second_review)
        with self.assertRaisesRegex(ValueError, "Workspace activity changed"):
            self.backend.save_diff(*target, first_review)
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertEqual(second.read_bytes(), AFTER.replace(b"done", b"second"))

        self.backend.close()
        self.backend.wait_closed()
        reopened = Backend(self.workspace, self.workspace.parent / "history", {})
        self.addCleanup(reopened.close)

        def evidence():
            return reopened.worker_reports_for_run(self.cid, worker).evidence[0]

        confirmation = evidence().patch_confirmation
        self.assertEqual(confirmation.section, 2)
        self.assertFalse(confirmation.reverse)
        self.assertIsNone(confirmation.hunk)

        # Both files change outside Agents while the second file is under review.
        revert = reopened.review_diff(*target, 2, True)
        self.file.write_bytes(b"independent edit\n")
        edited = second.read_bytes() + b" elsewhere"
        second.write_bytes(edited)
        with self.assertRaisesRegex(ValueError, "file changed"):
            reopened.save_diff(*target, revert)
        self.assertEqual(second.read_bytes(), edited)
        self.assertEqual(self.file.read_bytes(), b"independent edit\n")
        self.assertTrue(evidence().patch_save_attempted)
        self.assertIsNone(evidence().patch_confirmation)
        self.assertFalse(reopened.preference("workspace_writer"))

        fresh = reopened.review_diff(*target, 2, True)
        reopened.save_diff(*target, fresh)
        self.assertEqual(second.read_bytes(), BEFORE + b" elsewhere")
        self.assertEqual(self.file.read_bytes(), b"independent edit\n")
        confirmation = evidence().patch_confirmation
        self.assertEqual(confirmation.section, 2)
        self.assertTrue(confirmation.reverse)
        self.assertFalse(reopened.run(self.rid)["patch_save_attempted"])

        # A later hunk save must replace the previous file's confirmation.
        self.file.write_bytes(BEFORE + b" first edit")
        first_hunk = reopened.review_diff(*target, 1, False, hunk=2)
        self.file.write_bytes(BEFORE + b" newer edit")
        with self.assertRaisesRegex(ValueError, "file changed"):
            reopened.save_diff(*target, first_hunk)
        self.assertIsNone(evidence().patch_confirmation)
        self.assertEqual(self.file.read_bytes(), BEFORE + b" newer edit")

        fresh_hunk = reopened.review_diff(*target, 1, False, hunk=2)
        reopened.save_diff(*target, fresh_hunk)
        self.assertEqual(self.file.read_bytes(), BEFORE.replace(b"last", b"done") + b" newer edit")
        self.assertEqual(second.read_bytes(), BEFORE + b" elsewhere")
        confirmation = evidence().patch_confirmation
        self.assertEqual((confirmation.section, confirmation.hunk), (1, 2))
        self.assertFalse(confirmation.reverse)

    def test_worker_patch_confirmation_is_local_to_one_diff_and_one_reservation(self):
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + BODY)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))

        def evidence():
            return self.backend.worker_reports_for_run(self.cid, worker).evidence[0]

        target = self.cid, worker, BODY
        review = self.backend.review_diff(*target, 1, False, hunk=2)
        self.assertIsNone(evidence().patch_confirmation)
        self.backend.save_diff(*target, review)
        confirmed = evidence().patch_confirmation
        self.assertEqual((confirmed.section, confirmed.hunk, confirmed.reverse), (1, 2, False))
        self.assertIsNone(self.backend.run(self.rid)["patch_confirmation"])

        undo = self.backend.review_diff(*target, 1, True, hunk=2)
        with patch("backend.publish_edit", side_effect=ValueError("Unconfirmed")):
            with self.assertRaisesRegex(ValueError, "Unconfirmed"):
                self.backend.save_diff(*target, undo)
        self.assertTrue(evidence().patch_save_attempted)
        self.assertIsNone(evidence().patch_confirmation)
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.backend.save_diff(*target, self.backend.review_diff(*target, 1, True, hunk=2))
        self.assertTrue(evidence().patch_confirmation.reverse)
        self.assertEqual(self.file.read_bytes(), BEFORE)

        # A replacement can have identical text but a different message sequence.
        with self.backend.db:
            self.backend.append(worker, "tool", "Diff update\n" + BODY)
        self.assertIsNone(evidence().patch_confirmation)
        self.backend.save_diff(*target, self.backend.review_diff(*target, 1, False))
        self.assertIsNone(evidence().patch_confirmation.hunk)
        with self.backend.db:
            # A previous version can update the attempt flag without knowing the new column.
            self.backend.db.execute("UPDATE runs SET patch_save_attempted=1 WHERE id=?", (worker,))
        self.assertIsNone(evidence().patch_confirmation)

    def test_reopened_chat_requires_fresh_confirmation_for_the_same_worker_patch(self):
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + BODY)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        target = self.cid, worker, BODY
        review = self.backend.review_diff(*target, 1, False)
        self.backend.close()
        self.backend.wait_closed()
        reopened = Backend(self.workspace, self.workspace.parent / "history", {})
        self.addCleanup(reopened.close)
        with self.assertRaisesRegex(ValueError, "session"):
            reopened.save_diff(*target, review)
        self.assertFalse(reopened.worker_reports_for_run(self.cid, worker).evidence[0].patch_save_attempted)
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertFalse(reopened.preference("workspace_writer"))
        reopened.save_diff(*target, reopened.review_diff(*target, 1, False))
        self.assertEqual(self.file.read_bytes(), AFTER)
        self.assertTrue(reopened.worker_reports_for_run(self.cid, worker).evidence[0].patch_save_attempted)
        self.assertFalse(reopened.run(self.rid)["patch_save_attempted"])

    def test_identical_replacement_before_preparation_requires_a_new_preview(self):
        original, _ = self.backend.latest_run_diff(self.cid, self.rid)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n" + BODY)
        with self.assertRaisesRegex(ValueError, "diff changed"):
            self.backend.review_diff(*self.target, 1, False, expected_sequence=original)
        self.assertEqual(self.file.read_bytes(), BEFORE)
        current, _ = self.backend.latest_run_diff(self.cid, self.rid)
        review = self.backend.review_diff(*self.target, 1, False, expected_sequence=current)
        self.assertEqual(review.sequence, current)
        self.backend.save_diff(*self.target, review)
        self.assertEqual(self.file.read_bytes(), AFTER)

    def test_replaced_then_restored_patch_cannot_reuse_a_hunk_confirmation(self):
        self.file.write_bytes(AFTER)
        review = self.backend.review_diff(*self.target, 1, True, hunk=2)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n")
            self.backend.append(self.rid, "tool", "Diff update\n" + BODY)
        with self.assertRaisesRegex(ValueError, "diff changed"):
            self.backend.save_diff(*self.target, review)
        self.assertEqual(self.file.read_bytes(), AFTER)
        self.assertFalse(self.backend.preference("workspace_writer"))
        fresh = self.backend.review_diff(*self.target, 1, True, hunk=2)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Progress")
        self.backend.save_diff(*self.target, fresh)
        self.assertEqual(self.file.read_bytes(), AFTER.replace(b"done\n", b"last\n"))

    def test_worker_move_preserves_new_destination_after_review_in_both_directions(self):
        source = self.workspace / "before file.txt"
        destination = self.workspace / "café notes.txt"
        original = b"common unchanged line\noriginal\n"
        updated = b"common unchanged line\nupdated\n"
        source.write_bytes(original)
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + SHORT_MOVE)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        target = self.cid, worker, SHORT_MOVE

        for reverse, start, end, before, after in (
            (False, source, destination, original, updated),
            (True, destination, source, updated, original),
        ):
            with self.subTest(reverse=reverse):
                stale = self.backend.review_diff(*target, 1, reverse)
                self.backend.close()
                self.backend = Backend(self.workspace, self.workspace.parent / "history", {})
                self.addCleanup(self.backend.close)
                with self.assertRaisesRegex(ValueError, "session changed"):
                    self.backend.save_diff(*target, stale)

                review = self.backend.review_diff(*target, 1, reverse)
                self.assertTrue(review.edit.abbreviated_review)
                self.assertEqual(review.edit.destination, end.name)
                end.write_bytes(b"saved in another editor\n")
                with self.assertRaises(ValueError):
                    self.backend.save_diff(*target, review)
                self.assertEqual(start.read_bytes(), before)
                self.assertEqual(end.read_bytes(), b"saved in another editor\n")
                self.assertFalse(self.backend.preference("workspace_writer"))

                end.rename(end.with_suffix(".backup"))
                fresh = self.backend.review_diff(*target, 1, reverse)
                self.backend.save_diff(*target, fresh)
                self.assertFalse(start.exists())
                self.assertEqual(end.read_bytes(), after)
                self.assertFalse(self.backend.preference("workspace_writer"))

    def test_worker_partial_save_rechecks_final_newline_after_reopening_history(self):
        original = b"top\r\nkeep\r\nlast"
        updated = b"top\r\nadded\nkeep\r\nlast\n"
        marker = r"\ No newline at end of file"
        body = (
            "diff --git a/note.txt b/note.txt\n"
            f"index {diff_edit._blob_id(original)}..{diff_edit._blob_id(updated)} 100644\n"
            "--- a/note.txt\n+++ b/note.txt\n"
            "@@ -1,0 +2 @@\n+added\n"
            f"@@ -3 +4 @@\n-last\n{marker}\n+last\n"
        )
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + body)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        target = self.cid, worker, body
        self.file.write_bytes(original)
        for reverse, partial, result in (
            (False, b"top\r\nadded\nkeep\r\nlast", updated),
            (True, b"top\r\nkeep\r\nlast\n", original),
        ):
            with self.subTest(reverse=reverse):
                first = self.backend.review_diff(*target, 1, reverse, hunk=1)
                self.backend.save_diff(*target, first)
                self.assertEqual(self.file.read_bytes(), partial)
                stale = self.backend.review_diff(*target, 1, reverse)
                self.backend.close()
                self.backend = Backend(self.workspace, self.workspace.parent / "history", {})
                self.addCleanup(self.backend.close)
                with self.assertRaisesRegex(ValueError, "session changed"):
                    self.backend.save_diff(*target, stale)

                review = self.backend.review_diff(*target, 1, reverse)
                self.assertEqual(review.edit.remaining_hunks, (2,))
                self.assertEqual(review.edit.preview.count(marker), 1)
                self.assertEqual(review.edit.result, result)
                external = partial.removesuffix(b"\n") + b"\r\n"
                self.file.write_bytes(external)
                with self.assertRaises(ValueError):
                    self.backend.save_diff(*target, review)
                self.assertEqual(self.file.read_bytes(), external)
                self.assertFalse(self.backend.preference("workspace_writer"))

                self.file.write_bytes(partial)
                fresh = self.backend.review_diff(*target, 1, reverse)
                self.backend.save_diff(*target, fresh)
                self.assertEqual(self.file.read_bytes(), result)

    def test_worker_review_is_scoped_to_one_file_when_another_changes(self):
        other = self.workspace / "other.txt"
        other.write_bytes(BEFORE)
        body = BODY + BODY.replace("note.txt", "other.txt")
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + body)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        target = self.cid, worker, body
        stale = self.backend.review_diff(*target, 1, False)
        external = BEFORE + b"external\n"
        self.file.write_bytes(external)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.save_diff(*target, stale)
        self.assertEqual(other.read_bytes(), BEFORE)
        for reverse, expected in ((False, AFTER), (True, BEFORE)):
            review = self.backend.review_diff(*target, 2, reverse)
            self.backend.save_diff(*target, review)
            self.assertEqual(other.read_bytes(), expected)
            self.assertEqual(self.file.read_bytes(), external)
            self.assertFalse(self.backend.preference("workspace_writer"))

    def test_save_and_revert_with_no_provider(self):
        review = self.backend.review_diff(*self.target, 1, False)
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.backend.save_diff(*self.target, review)
        self.assertEqual(self.file.read_bytes(), AFTER)
        with self.assertRaisesRegex(ValueError, "activity changed"):
            self.backend.save_diff(*self.target, review)
        self.backend.save_diff(*self.target, self.backend.review_diff(*self.target, 1, True))
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_hunk_save_binds_review_and_preserves_unrelated_changes(self):
        review = self.backend.review_diff(*self.target, 1, False, hunk=2)
        self.assertEqual(review.hunk, 2)
        self.backend.save_diff(*self.target, review)
        expected = BEFORE.replace(b"last\n", b"done\n")
        self.assertEqual(self.file.read_bytes(), expected)

        undo = self.backend.review_diff(*self.target, 1, True, hunk=2)
        self.file.write_bytes(expected + b" external")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.backend.save_diff(*self.target, undo)
        self.assertEqual(self.file.read_bytes(), expected + b" external")
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.backend.save_diff(*self.target, self.backend.review_diff(*self.target, 1, True, hunk=2))
        self.assertEqual(self.file.read_bytes(), BEFORE + b" external")

    def test_service_refuses_a_stale_revision_and_preserves_new_bytes(self):
        change = prepare_edit(self.workspace, BODY, 1, False)
        self.file.write_bytes(BEFORE + b" external")
        with self.assertRaises(ValueError):
            publish_edit(self.workspace, change)
        self.assertEqual(self.file.read_bytes(), BEFORE + b" external")

    def test_empty_replacement_invalidates_review_and_save(self):
        review = self.backend.review_diff(*self.target, 1, False)
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\n")
        with self.assertRaises(ValueError):
            self.backend.review_diff(*self.target, 1, False)
        with self.assertRaises(ValueError):
            self.backend.save_diff(*self.target, review)
        self.assertEqual(self.file.read_bytes(), BEFORE)

    def test_refuse_newer_diff_or_read_only_turn(self):
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\nchanged")
        with self.assertRaisesRegex(ValueError, "last diff"):
            self.backend.review_diff(*self.target, 1, False)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET read_only=1 WHERE id=?", (self.rid,))
        with self.assertRaisesRegex(ValueError, "writable"):
            self.backend.review_diff(*self.target, 1, False)

    def test_unavailable_review_history_does_not_read_the_file(self):
        with patch.object(self.backend, "latest_run_diff", side_effect=sqlite3.OperationalError("locked")):
            with patch("backend.prepare_edit") as prepare:
                with self.assertRaisesRegex(diff_edit.ReviewHistoryError, "No change was sent"):
                    self.backend.review_diff(*self.target, 1, False)
                prepare.assert_not_called()

    def test_locked_history_before_reservation_never_sends_the_edit(self):
        review = self.backend.review_diff(*self.target, 1, False)
        observer = Backend(self.workspace, self.workspace.parent / "history", {}, owner=False)
        self.addCleanup(observer.close)
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with observer.db, patch("backend.publish_edit") as publish:
            observer.db.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(diff_edit.ReviewHistoryError, "No change was sent"):
                self.backend.save_diff(*self.target, review)
            publish.assert_not_called()
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertFalse(self.backend.preference("workspace_writer"))

    def test_locked_history_after_worker_save_keeps_reservation_without_retry(self):
        with self.backend.db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + BODY)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        target = self.cid, worker, BODY
        review = self.backend.review_diff(*target, 1, False)
        observer = Backend(self.workspace, self.workspace.parent / "history", {}, owner=False)
        self.addCleanup(observer.close)
        self.backend.db.execute("PRAGMA busy_timeout=0")

        def publish_then_lock(workspace, edit):
            publish_edit(workspace, edit)
            observer.db.execute("BEGIN IMMEDIATE")

        with observer.db, patch("backend.publish_edit", side_effect=publish_then_lock) as publish:
            with self.assertRaisesRegex(diff_edit.ReviewHistoryError, "Dockpipe Files confirmed") as caught:
                self.backend.save_diff(*target, review)
            publish.assert_called_once()
        self.assertIn("Workspace settings", caught.exception.recovery)
        self.assertEqual(self.file.read_bytes(), AFTER)
        evidence = self.backend.worker_reports_for_run(self.cid, worker).evidence[0]
        self.assertTrue(evidence.patch_save_attempted)
        self.assertIsNone(evidence.patch_confirmation)
        reservation = self.backend.snapshot()["uncertain_writer"]
        self.assertTrue(reservation)
        with self.assertRaisesRegex(ValueError, "Another task"):
            self.backend.review_diff(*target, 1, True)
        self.backend.confirm_writer_stopped(reservation)
        self.assertEqual(self.file.read_bytes(), AFTER)
        self.backend.save_diff(*target, self.backend.review_diff(*target, 1, True))
        self.assertEqual(self.file.read_bytes(), BEFORE)

    def test_history_lock_reports_partial_move_and_keeps_reservation_across_restart(self):
        source = self.workspace / "src.txt"
        destination = self.workspace / "dst.txt"
        source.write_bytes(b"line\n")
        with self.backend.db as db:
            worker = self.backend.add_run(self.cid, "codex", "edit", self.rid, "worker")
            self.backend.append(worker, "tool", "Diff update\n" + MOVE_EDIT)
            db.execute("UPDATE runs SET status='success' WHERE id=?", (worker,))
        target = self.cid, worker, MOVE_EDIT
        review = self.backend.review_diff(*target, 1, False)
        observer = Backend(self.workspace, self.backend.state, {}, owner=False)
        self.addCleanup(observer.close)
        self.backend.db.execute("PRAGMA busy_timeout=0")
        move = diff_edit._move_file

        def edit_then_lock(workspace, edit):
            move(workspace, edit)
            destination.write_bytes(b"external change\n")
            observer.db.execute("BEGIN IMMEDIATE")

        with observer.db, patch.object(diff_edit, "_move_file", side_effect=edit_then_lock) as moved:
            with self.assertRaises(diff_edit.ReviewHistoryError) as caught:
                self.backend.save_diff(*target, review)
            moved.assert_called_once()
        self.assertIn("Moved src.txt to dst.txt", str(caught.exception))
        self.assertIn("content update was not confirmed", str(caught.exception))
        self.assertIn("history could not record", str(caught.exception))
        self.assertIn("Workspace settings", caught.exception.recovery)
        self.assertIn("both paths", caught.exception.recovery)
        self.backend.close()
        reopened = Backend(self.workspace, self.workspace.parent / "history", {})
        self.addCleanup(reopened.close)
        snapshot = reopened.snapshot()
        self.assertEqual(snapshot["writer_details"]["source_run"], worker)
        evidence = reopened.worker_reports_for_run(self.cid, worker).evidence[0]
        self.assertTrue(evidence.patch_save_attempted)
        self.assertIsNone(evidence.patch_confirmation)
        reopened.confirm_writer_stopped(snapshot["uncertain_writer"])
        self.assertFalse(source.exists())
        self.assertEqual(destination.read_bytes(), b"external change\n")

    def test_locked_history_after_unconfirmed_save_does_not_claim_success(self):
        review = self.backend.review_diff(*self.target, 1, False)
        observer = Backend(self.workspace, self.workspace.parent / "history", {}, owner=False)
        self.addCleanup(observer.close)
        self.backend.db.execute("PRAGMA busy_timeout=0")

        def interrupt_save(workspace, edit):
            observer.db.execute("BEGIN IMMEDIATE")
            raise ValueError("Files did not respond")

        with observer.db, patch("backend.publish_edit", side_effect=interrupt_save) as publish:
            with self.assertRaisesRegex(diff_edit.ReviewHistoryError, "not confirmed") as caught:
                self.backend.save_diff(*self.target, review)
            publish.assert_called_once()
        self.assertIn("Inspect the affected paths", caught.exception.recovery)
        self.assertEqual(self.file.read_bytes(), BEFORE)
        self.assertTrue(self.backend.snapshot()["uncertain_writer"])

    def test_interrupted_diff_save_keeps_source_and_reservation_distinct_after_restart(self):
        review = self.backend.review_diff(*self.target, 1, False)
        with patch.object(self.backend, "_release_writer", side_effect=RuntimeError("interrupted cleanup")):
            with self.assertRaisesRegex(RuntimeError, "interrupted cleanup"):
                self.backend.save_diff(*self.target, review)
        self.backend.close()

        reopened = Backend(self.workspace, self.workspace.parent / "history", {})
        self.addCleanup(reopened.close)
        snapshot = reopened.snapshot()
        reservation = snapshot["uncertain_writer"]
        self.assertTrue(reservation)
        self.assertNotEqual(reservation, self.rid)
        details = snapshot["writer_details"]
        self.assertEqual(details["kind"], "file_edit")
        self.assertEqual(details["source_run"], self.rid)
        self.assertEqual(details["conversation"], self.cid)
        self.assertNotIn(self.file.name, str(details))

        with self.assertRaises(ValueError):
            reopened.confirm_writer_stopped(self.rid)
        reopened.confirm_writer_stopped(reservation)
        self.assertFalse(reopened.snapshot()["writer_details"])
        self.assertEqual(self.file.read_bytes(), AFTER)

    def test_diff_checks_and_writer_reservation_share_one_transaction(self):
        review = self.backend.review_diff(*self.target, 1, False)
        observer = Backend(self.workspace, self.workspace.parent / "history", {}, owner=False)
        self.addCleanup(observer.wait_closed)
        self.addCleanup(observer.close)
        observer.db.execute("PRAGMA busy_timeout=0")
        reserve = self.backend._reserve_writer

        def race_archive(rid, *, file_token):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                observer.edit(self.cid, archived=True)
            reserve(rid, file_token=file_token)

        with patch.object(self.backend, "_reserve_writer", side_effect=race_archive):
            self.backend.save_diff(*self.target, review)
        self.assertEqual(self.file.read_bytes(), AFTER)
        observer.edit(self.cid, archived=True)
        self.assertTrue(self.backend.conversation(self.cid)["archived"])

    def test_writer_reserved_only_during_publication(self):
        review = self.backend.review_diff(*self.target, 1, False)

        def check_writer(workspace, edit):
            with self.assertRaisesRegex(ValueError, "editing"):
                self.backend._reserve_writer(self.rid)
            self.assertFalse(self.backend._uncertain_writer())
            raise ValueError("rejected")

        with patch("backend.publish_edit", side_effect=check_writer):
            with self.assertRaisesRegex(ValueError, "rejected"):
                self.backend.save_diff(*self.target, review)
        self.assertFalse(self.backend.preference("workspace_writer"))
        self.assertEqual(self.file.read_bytes(), BEFORE)
