"""Check exact file review, reversal and the Dockpipe Files handoff."""

import os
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
index 0000000..1234567
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,2 @@
+first
+second
\\ No newline at end of file
"""
DELETED_FILE = """diff --git a/new.txt b/new.txt
deleted file mode 100644
index 1234567..0000000
--- a/new.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-first
-second
\\ No newline at end of file
"""
AFTER = "keep\nnew\ncafé\nuntouched\ndone\nno newline".encode()


class DiffPlanTests(unittest.TestCase):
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
            DELETED_FILE.replace("1234567", "0000000"),
        ):
            with self.subTest(body=body), self.assertRaises(ValueError):
                selected_section(body, 1)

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
            for hunk in (1, 2):
                with self.assertRaises(ValueError):
                    plan_edit(section, source, False, hunk=hunk)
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

    def test_workspace_prefix_choice_rejects_other_targets_hunks_and_wrong_output(self):
        with patch.object(diff_edit, "_files") as read:
            for target, hunk in (("other.txt", None), ("../note.txt", None), ("note.txt", 1)):
                with self.assertRaises(ValueError):
                    prepare_edit(self.workspace, WORKSPACE_EDIT, 1, False, hunk=hunk, workspace_path=target)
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

    def test_refuse_newer_diff_or_read_only_turn(self):
        with self.backend.db:
            self.backend.append(self.rid, "tool", "Diff update\nchanged")
        with self.assertRaisesRegex(ValueError, "last diff"):
            self.backend.review_diff(*self.target, 1, False)
        with self.backend.db:
            self.backend.db.execute("UPDATE runs SET read_only=1 WHERE id=?", (self.rid,))
        with self.assertRaisesRegex(ValueError, "writable"):
            self.backend.review_diff(*self.target, 1, False)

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
