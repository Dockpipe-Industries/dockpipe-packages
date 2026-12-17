"""Offscreen tests for read-only plan and diff previews."""

from concurrent.futures import Future
import unittest

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui_activity_preview import ActivityPreviewDialog, activity_previews
from diff_edit import DiffReview, plan_edit, selected_section
from ui_diff_edit import DiffEditDialog
from ui_diff_file import comparison_path
from ui_main import create_window
from workspace_files import WorkspacePage


class ActivityPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_only_codex_tool_update_frames_are_classified(self):
        messages = [
            {"role": "assistant", "provider": "codex", "text": "Diff update\n+Assistant"},
            {"role": "tool", "provider": "other", "text": "Diff update\n+Other provider"},
            {"role": "tool", "provider": "codex", "text": "Plan update\nUnstructured tool text"},
            {"role": "tool", "provider": "codex", "text": "Command execution"},
            {"role": "tool", "provider": "codex", "text": "Diff update\n+Supported"},
        ]
        previews = activity_previews(messages, {})
        self.assertEqual(
            [(preview.kind, preview.body) for preview in previews],
            [("diff", "+Supported"), ("plan", "Unstructured tool text")],
        )

    def test_worker_origin_follows_the_update_and_its_write_scope(self):
        worker = {
            "role": "tool",
            "provider": "codex",
            "parent": "lead",
            "worker_number": 2,
            "run": "worker",
            "read_only": False,
        }
        messages = [
            {"role": "tool", "provider": "codex", "text": "Diff update\n+Lead"},
            {**worker, "text": "Plan update\nCheck changes"},
            {**worker, "text": "Diff update\n+Worker"},
        ]
        diff, plan, lead = activity_previews(messages, {"codex": {"name": "Codex"}})
        self.assertEqual(diff.title, "Diff update 2 · Codex · Worker 2")
        self.assertEqual(diff.writable_run, "worker")
        self.assertEqual(plan.title, "Plan update 1 · Codex · Worker 2")
        self.assertEqual(plan.writable_run, "")
        self.assertEqual(lead.title, "Diff update 1 · Codex")
        self.assertEqual(lead.writable_run, "")

    def test_versioned_plans_keep_explanation_separate_from_steps(self):
        explanation = "Earlier work:\n- [completed] Build\nExplanation\n- [inProgress] Another example"
        messages = [
            {"role": "tool", "provider": "codex", "text": f"Plan update\n{explanation}\n- [pending] Test"},
            {"role": "tool", "provider": "codex", "text": f"Plan update v1\n- [pending] Test\nExplanation\n{explanation}"},
            {"role": "tool", "provider": "codex", "text": "Plan update v1\n- [completed] Done"},
            {"role": "tool", "provider": "codex", "text": "Plan update v1\n- [pending] Test\nUnexpected step continuation"},
        ]

        providers = {"codex": {"name": "Codex"}}
        malformed, no_explanation, versioned, legacy = activity_previews(messages, providers)
        self.assertEqual(malformed.body, "- [pending] Test\nUnexpected step continuation")
        self.assertEqual(malformed.steps, ())
        self.assertEqual(no_explanation.body, "")
        self.assertEqual(no_explanation.steps, (("Completed", "Done"),))
        self.assertEqual(versioned.title, "Plan update 2 · Codex")
        self.assertEqual(versioned.body, explanation)
        self.assertEqual(versioned.steps, (("Pending", "Test"),))
        self.assertEqual(legacy.body, f"{explanation}\n- [pending] Test")
        self.assertEqual(legacy.steps, ())

    def test_chat_menu_opens_keyboard_accessible_read_only_previews(self):
        backend = FakeBackend()
        conversation_id = backend.create()
        chat = create_window(backend, "chat", conversation_id)
        self.addCleanup(chat.close)
        chat.show()
        self.app.processEvents()
        self.assertFalse(chat.review_updates.isEnabled())

        patch = "--- a/example.txt\n+++ b/example.txt\n@@ -1 +1 @@\n-old\n+<img src='file:///secret'>"
        backend.history[conversation_id] = [
            {
                "role": "tool",
                "provider": "codex",
                "text": (
                    "Plan update v1\n- [inProgress] Check <input>\n- [pending] Verify"
                    "\nExplanation\n<Keep literal>\n- [completed] Build"
                ),
            },
            {"role": "tool", "provider": "codex", "text": f"Diff update\n{patch}"},
        ]
        chat.refresh()
        self.assertTrue(chat.review_updates.isEnabled())
        results = {}

        def inspect_dialog():
            dialog = QApplication.activeModalWidget()
            if not isinstance(dialog, ActivityPreviewDialog):
                if dialog:
                    dialog.reject()
                return

            try:
                results["diff"] = (dialog.diff.toPlainText(), dialog.diff.isReadOnly())
                dialog.selector.setFocus()
                QTest.keyClick(dialog.selector, Qt.Key.Key_Down)
                results["selector_name"] = dialog.selector.accessibleName()
                results["active_view"] = dialog.views.currentWidget() is dialog.plan
                results["plan"] = dialog.plan.toPlainText()
                results["plan_read_only"] = dialog.plan.isReadOnly()
                results["links"] = dialog.plan.openLinks()
            finally:
                dialog.reject()

        QTimer.singleShot(0, inspect_dialog)
        chat.review_updates.trigger()
        self.assertEqual(results["diff"], (patch, True))
        self.assertEqual(results["selector_name"], "Choose a plan or diff update")
        self.assertTrue(results["active_view"])
        self.assertTrue(results["plan_read_only"])
        self.assertFalse(results["links"])
        self.assertIn("<Keep literal>", results["plan"])
        self.assertIn("- [completed] Build", results["plan"])
        self.assertIn("Step 1 · In progress\nCheck <input>", results["plan"])
        self.assertIn("Step 2 · Pending\nVerify", results["plan"])
        self.assertNotIn("Step 3", results["plan"])
        self.assertEqual(chat.composer.toPlainText(), "")
        self.assertEqual(backend.calls, [])
        self.assertEqual(backend.inspections, [])

    def test_hunk_selection_uses_document_positions_and_stops_at_file_boundaries(self):
        patch = (
            "diff --git a/a b/a\n@@ -1 +1 @@\n-🌱\n+🌲\n"
            "@@ -8,2 +8,2 @@\n 中\n--- é\n+++ 中\n"
            "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -2 +2 @@\n-old\n+new"
        )
        previews = activity_previews([{"role": "tool", "provider": "codex", "text": "Diff update\n" + patch}], {})
        dialog = ActivityPreviewDialog(previews, None)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.passages.count(), 4)
        for index, expected in enumerate((
            "@@ -1 +1 @@\n-🌱\n+🌲",
            "@@ -8,2 +8,2 @@\n 中\n--- é\n+++ 中",
            "@@ -2 +2 @@\n-old\n+new",
        ), 1):
            dialog.passages.setCurrentIndex(index)
            dialog.passages.activated.emit(index)
            self.assertEqual(dialog.diff.textCursor().selectedText().replace("\u2029", "\n"), expected)

    def test_file_section_quote_keeps_multiple_hunks_and_excludes_next_file(self):
        first = (
            "diff --git a/tree b/tree\n--- a/tree\n+++ b/tree\n"
            "@@ -1 +1 @@\n-🌱\n+🌲\n@@ -8 +8 @@\n--- old\n+++ new"
        )
        second = "diff --git a/old b/new\nrename from old\nrename to new"
        patch = f"{first}\n{second}\n"
        previews = activity_previews([{"role": "tool", "provider": "codex", "text": "Diff update\n" + patch}], {})
        quotes = []
        dialog = ActivityPreviewDialog(previews, None, add_quote=lambda _, text: quotes.append(text))
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.files.count(), 3)
        dialog.files.setCurrentIndex(2)
        dialog.files.activated.emit(2)
        self.assertEqual(dialog.diff.textCursor().selectedText().replace("\u2029", "\n"), second)
        dialog.passages.setCurrentIndex(2)
        dialog.passages.activated.emit(2)
        self.assertEqual(dialog.files.currentIndex(), 0)
        dialog.files.setCurrentIndex(1)
        dialog.files.activated.emit(1)
        self.assertEqual(dialog.passages.currentIndex(), 0)
        dialog.quote_button.click()
        self.assertEqual(quotes, ["\n".join("> " + line for line in first.split("\n"))])

    def test_unified_files_handle_deletion_truncation_and_switch_to_plan(self):
        first = "--- a/old\tdate\n+++ /dev/null\n@@ -1 +0,0 @@\n-old"
        second = "--- /dev/null\n+++ b/new file\tdate\n@@ -0,0 +1,5 @@\n+partial"
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Plan update\nA plan"},
            {"role": "tool", "provider": "codex", "text": f"Diff update\n{first}\n{second}"},
        ], {})
        dialog = ActivityPreviewDialog(previews, None)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.files.itemText(1), "File 1 · a/old")
        self.assertEqual(dialog.files.itemText(2), "File 2 · b/new file")
        dialog.files.setCurrentIndex(2)
        dialog.files.activated.emit(2)
        self.assertEqual(dialog.diff.textCursor().selectedText().replace("\u2029", "\n"), second)
        dialog.selector.setCurrentIndex(1)
        self.assertTrue(dialog.files.isHidden())
        self.assertEqual(dialog.files.count(), 1)
        self.assertFalse(dialog.quote_button.isEnabled())

    def test_file_lifecycle_consent_names_actual_operation_in_both_directions(self):
        body = "diff --git a/a b/a\nnew file mode 100644\n--- /dev/null\n+++ b/a\n@@ -0,0 +1 @@\n+x\n"
        for reverse, content, label in ((False, b"", "Create"), (True, b"x\n", "Delete")):
            edit = plan_edit(selected_section(body, 1), content, reverse, hunk=1)
            review = DiffReview(edit, "", "chat", "run", 1, 1)
            written = []
            title = "Diff update 1 · Codex · Worker 2"
            dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin=title)
            self.assertEqual(dialog.origin.text(), title)
            self.addCleanup(dialog.close)
            dialog.show()
            for _ in range(100):
                if dialog.consent.isEnabled():
                    break
                QTest.qWait(10)
            self.assertTrue(dialog.consent.isEnabled())
            self.assertIn(label, dialog.consent.text())
            self.assertEqual(dialog.commit.text(), label + " file")
            self.assertIn(label + " a ", dialog.status.text())
            self.assertFalse(dialog.commit.isEnabled())
            dialog.reject()
            self.assertFalse(written)

    def test_workspace_edit_requires_checked_consent_and_uses_reviewed_bytes(self):
        body = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y"
        review = DiffReview(plan_edit(selected_section(body, 1), b"x\n", False), "", "chat", "run", 1)
        written = []
        dialog = DiffEditDialog(None, False, lambda _: review, lambda: written.append, origin="Diff update 1 · Codex")
        self.addCleanup(dialog.close)
        dialog.show()
        for _ in range(100):
            if dialog.consent.isEnabled():
                break
            QTest.qWait(10)
        self.assertTrue(dialog.consent.isEnabled())
        self.assertIn("-x\n+y", dialog.diff.toPlainText())
        self.assertFalse(dialog.commit.isEnabled())
        self.assertFalse(written)
        dialog.consent.click()
        dialog.commit.click()
        for _ in range(100):
            if not dialog.isVisible():
                break
            QTest.qWait(10)
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        self.assertEqual(written, [review])

    def test_read_only_run_cannot_offer_editing(self):
        messages = [
            {"role": "tool", "provider": "codex", "text": "Diff update\ndiff --git a/x b/x\n",
             "read_only": mode, "run": "fixture"}
            for mode in (True, False)
        ]
        dialog = ActivityPreviewDialog(activity_previews(messages, {}), None, edit_file=lambda *_: None)
        self.addCleanup(dialog.close)
        dialog.files.setCurrentIndex(1)
        self.assertFalse(dialog.apply_file.isHidden())
        self.assertFalse(dialog.revert_file.isHidden())
        dialog.selector.setCurrentIndex(1)
        dialog.files.setCurrentIndex(1)
        self.assertTrue(dialog.apply_file.isHidden())
        self.assertTrue(dialog.revert_file.isHidden())

    def test_move_hunk_is_quote_only(self):
        from test_diff_edit import MOVE_EDIT

        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + MOVE_EDIT,
            "read_only": False, "run": "fixture",
        }]
        dialog = ActivityPreviewDialog(activity_previews(messages, {}), None, edit_file=self.fail)
        self.addCleanup(dialog.close)
        dialog.passages.setCurrentIndex(1)
        dialog.passages.activated.emit(1)
        self.assertTrue(dialog.quote_button.isEnabled())
        self.assertTrue(dialog.apply_file.isHidden())
        self.assertTrue(dialog.revert_file.isHidden())
        dialog.files.setCurrentIndex(1)
        dialog.files.activated.emit(1)
        self.assertFalse(dialog.apply_file.isHidden())

    def test_hunk_edit_tracks_file_and_resets_on_manual_selection(self):
        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b\n"
            "@@ -3 +3 @@\n-🌱\n+🌲\n"
            "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -1 +1 @@\n-c\n+d\n"
        )
        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + body,
            "read_only": False, "run": "fixture",
        }]
        edits = []

        def record(preview, number, reverse, hunk):
            edits.append((number, reverse, hunk))
            raise ValueError("Preview stopped")

        dialog = ActivityPreviewDialog(activity_previews(messages, {}), None, edit_file=record)
        self.addCleanup(dialog.close)
        for index in (2, 3):
            dialog.passages.setCurrentIndex(index)
            dialog.passages.activated.emit(index)
            self.assertFalse(dialog.apply_file.isHidden())
            self.assertEqual(dialog.apply_file.text(), "Apply hunk…")
            dialog.apply_file.click()
            dialog.revert_file.click()
        self.assertEqual(edits, [(1, False, 2), (1, True, 2), (2, False, 1), (2, True, 1)])
        cursor = dialog.diff.textCursor()
        cursor.clearSelection()
        dialog.diff.setTextCursor(cursor)
        self.assertTrue(dialog.apply_file.isHidden())
        dialog.files.setCurrentIndex(1)
        dialog.files.activated.emit(1)
        self.assertEqual(dialog.apply_file.text(), "Apply file…")
        dialog.apply_file.click()
        self.assertEqual(edits[-1], (1, False, None))

    def test_quoted_rename_selector_shows_both_names_and_keeps_raw_diff(self):
        from test_diff_edit import QUOTED_RENAME

        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + QUOTED_RENAME,
            "read_only": False, "run": "fixture",
        }]
        dialog = ActivityPreviewDialog(activity_previews(messages, {}), None)
        self.addCleanup(dialog.close)
        self.assertIn("café notes.txt → après.txt", dialog.files.itemText(1))
        self.assertIn(r'from "caf\303\251 notes.txt"', dialog.diff.toPlainText())

    def test_deleted_and_empty_file_comparison_reads_only_on_request(self):
        from test_diff_edit import DELETED_FILE, EMPTY

        deleted_empty = EMPTY.replace("new file", "deleted file").replace("0000000..e69de29", "e69de29..0000000")
        updates = "Diff update\n" + DELETED_FILE + EMPTY + deleted_empty
        previews = activity_previews([{"role": "tool", "provider": "codex", "text": updates}], {})
        reads = []

        def read(path, index, version):
            reads.append(path)
            response = Future()
            if len(reads) == 3:
                response.set_exception(ValueError("The selected path was not found in the workspace."))
            else:
                text = "first\nsecond" if path == "new.txt" else ""
                response.set_result(WorkspacePage(text, index, 1, (1,)))
            return response

        dialog = ActivityPreviewDialog(previews, None, read_file=read, check_file=lambda preview: None)
        self.addCleanup(dialog.close)
        view = dialog.comparison
        for index, path in enumerate(("new.txt", "empty b/file", "empty b/file"), 1):
            dialog.files.setCurrentIndex(index)
            self.assertFalse(view.isHidden())
            self.assertTrue(view.side.isHidden())
            self.assertEqual(view.path.text(), path)
            self.assertEqual(view.text.toPlainText(), "")
            self.assertEqual(len(reads), index - 1)
            view.open_button.click()
            view._finish()
            self.assertEqual(reads[-1], path)
            if index == 1:
                self.assertEqual(view.text.toPlainText(), "first\nsecond")
            elif index == 2:
                self.assertEqual(view.status.text(), "Current file is empty.")
            else:
                self.assertIn("not found", view.status.text())
                self.assertTrue(view.text.isHidden())

        view.select(EMPTY.replace("e69de29", "1234567"))
        self.assertTrue(view.isHidden())
        view.select(DELETED_FILE.replace("--- a/new.txt", "--- a/other.txt"))
        self.assertTrue(view.isHidden())

    def test_move_comparison_requires_explicit_read_for_each_path(self):
        from test_diff_edit import MOVE_EDIT, QUOTED_MOVE, QUOTED_RENAME

        reads = []

        def read(path, index, version):
            self.assertEqual((index, version), (0, None))
            pending = Future()
            reads.append((path, pending))
            return pending

        messages = [{"role": "tool", "provider": "codex", "text": "Diff update\n" + QUOTED_MOVE}]
        dialog = ActivityPreviewDialog(
            activity_previews(messages, {}), None, read_file=read, check_file=lambda preview: None,
        )
        self.addCleanup(dialog.close)
        dialog.files.setCurrentIndex(1)
        view = dialog.comparison
        self.assertFalse(view.side.isHidden())
        self.assertEqual(view.path.text(), "café notes.txt")
        self.assertEqual(reads, [])
        view.open_button.click()
        view.side.setCurrentIndex(0)
        self.assertEqual(view.path.text(), "before file.txt")
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0][0], "café notes.txt")
        view.open_button.click()
        self.assertEqual(reads[1][0], "before file.txt")
        reads[0][1].set_result(WorkspacePage("late", 0, 1, (1,)))
        view._finish()
        self.assertEqual(view.text.toPlainText(), "")
        reads[1][1].set_result(WorkspacePage("original", 0, 2, (2,)))
        view._finish()
        self.assertEqual(view.text.toPlainText(), "original")
        view.side.setCurrentIndex(1)
        self.assertEqual(view.text.toPlainText(), "")
        self.assertTrue(view.next_page.isHidden())
        view.open_button.click()
        reads[2][1].set_exception(OSError())
        view._finish()
        self.assertIn("Could not read", view.status.text())
        self.assertEqual(len(reads), 3)

        view.side.setCurrentIndex(0)
        view.select(QUOTED_RENAME)
        self.assertEqual(view.path.text(), "après.txt")
        view.select(MOVE_EDIT)
        self.assertEqual(view.path.text(), "dst.txt")
        view.select(MOVE_EDIT.replace("+++ b/dst.txt", "+++ b/unexpected"))
        self.assertTrue(view.isHidden())
        self.assertEqual(len(reads), 3)

    def test_comparison_decodes_matching_git_headers_with_space_delimiters(self):
        from test_diff_edit import QUOTED

        self.assertEqual(comparison_path(QUOTED), "café notes.txt")
        plain = QUOTED.replace('"', '').replace(r"caf\303\251", "plain")
        self.assertEqual(comparison_path(plain), "plain notes.txt")
        self.assertIsNone(comparison_path(QUOTED.replace('+++ "b/caf', '+++ "b/other')))
        self.assertIsNone(comparison_path(QUOTED.replace(r"\303\251", r"\377")))

    def test_current_file_requires_matching_workspace_headers(self):
        def section(path):
            return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}"

        self.assertEqual(comparison_path(section("src/🌱 notes")), "src/🌱 notes")
        # Git terminates unquoted file names containing spaces with one tab.
        spaced = (
            "diff --git a/src/my file.py b/src/my file.py\n"
            "--- a/src/my file.py\t\n+++ b/src/my file.py\t\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        self.assertEqual(comparison_path(spaced), "src/my file.py")
        self.assertIsNone(comparison_path(spaced.replace("\t\n", "\t\t\n")))
        self.assertEqual(comparison_path(section("added").replace("--- a/added", "--- /dev/null")), "added")
        for path in ("../secret", "/absolute", "dir\\name", "a//b", "a\u202eb", "a\tb", "C:/file"):
            with self.subTest(path=path):
                self.assertIsNone(comparison_path(section(path)))
        for patch in (
            section("a").replace("+++ b/a", "+++ b/b"),
            section("a").replace("--- a/a", "--- a/b"),
            section("a").replace("+++ b/a", "+++ /dev/null"),
            "diff --git a/a b/a\n@@ -1 +1 @@\n--- a/a\n+++ b/a",
            "--- a/a\n+++ b/a",
        ):
            with self.subTest(patch=patch):
                self.assertIsNone(comparison_path(patch))

    def test_comparison_divider_keeps_both_panes_and_the_selected_file(self):
        patch = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y"
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch},
        ], {})
        read = Future()
        read.set_result(WorkspacePage("local text", 0, 1, (12,)))
        dialog = ActivityPreviewDialog(
            previews, None, read_file=lambda *args: read, check_file=lambda preview: None,
        )
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.files.setCurrentIndex(1)
        dialog.comparison.open_button.click()
        dialog.comparison._finish()
        self.app.processEvents()
        dialog.panes.setSizes([1, 500])
        compact, expanded = dialog.panes.sizes()
        self.assertGreater(compact, 0)
        dialog.panes.setSizes([500, 1])
        diff_size, current_size = dialog.panes.sizes()
        self.assertGreater(diff_size, compact)
        self.assertGreater(current_size, 0)
        self.assertLess(current_size, expanded)
        self.assertEqual(dialog.files.currentIndex(), 1)
        self.assertEqual(dialog.comparison.text.toPlainText(), "local text")
        self.assertEqual(dialog.diff.toPlainText(), patch)

    def test_page_jump_reads_only_the_requested_page_and_checks_the_snapshot(self):
        patch = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y"
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch},
        ], {})
        requests = []

        def read(path, index, version):
            pending = Future()
            requests.append((path, index, version, pending))
            return pending

        dialog = ActivityPreviewDialog(previews, None, read_file=read, check_file=lambda _: None)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        dialog.files.setCurrentIndex(1)
        view = dialog.comparison
        view.open_button.click()
        requests[0][-1].set_result(WorkspacePage("first", 0, 90, (42,)))
        view._finish()
        self.assertFalse(view.jump.isHidden())
        for invalid in ("", "0", "-1", "91", "1.5", "4x", "²"):
            view.jump.setText(invalid)
            QTest.keyClick(view.jump, Qt.Key.Key_Return)
            self.assertIn("1 to 90", view.status.text())
            self.assertEqual(view.text.toPlainText(), "first")
            self.assertEqual(len(requests), 1)

        view.jump.setText("90")
        QTest.keyClick(view.jump, Qt.Key.Key_Return)
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[-1][:3], ("a", 89, (42,)))
        self.assertTrue(view.jump.isHidden())
        requests[-1][-1].set_result(WorkspacePage("last", 89, 90, (42,)))
        view._finish()
        self.assertEqual(view.text.toPlainText(), "last")
        self.assertEqual(view.jump.text(), "")
        self.assertFalse(view.next_page.isEnabled())

        view.jump.setText("14")
        QTest.keyClick(view.jump, Qt.Key.Key_Enter)
        self.assertEqual(requests[-1][:3], ("a", 13, (42,)))
        requests[-1][-1].set_exception(ValueError("File changed"))
        view._finish()
        self.assertEqual(view.status.text(), "File changed")
        self.assertEqual(view.text.toPlainText(), "")
        self.assertTrue(view.jump.isHidden())

    def test_file_read_is_explicit_and_late_or_stale_results_are_discarded(self):
        patch = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y"
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Plan update\nPlan"},
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch},
        ], {})
        reads = []
        requests = []
        available = True

        def read(path, index, version):
            self.assertEqual(path, "a")
            requests.append((index, version))
            reads.append(Future())
            return reads[-1]

        def check(preview):
            if not available:
                raise ValueError("Changed provider")

        dialog = ActivityPreviewDialog(previews, None, read_file=read, check_file=check)
        self.addCleanup(dialog.close)
        view = dialog.comparison
        dialog.files.setCurrentIndex(1)
        self.assertFalse(view.isHidden())
        self.assertEqual(reads, [])
        view.open_button.click()
        self.assertFalse(view.open_button.isEnabled())
        dialog.selector.setCurrentIndex(1)
        reads[0].set_result("late")
        view._finish()
        self.assertTrue(view.isHidden())
        self.assertEqual(view.text.toPlainText(), "")

        dialog.selector.setCurrentIndex(0)
        dialog.files.setCurrentIndex(1)
        view.open_button.click()
        available = False
        reads[1].set_result("stale")
        view._finish()
        self.assertEqual(view.status.text(), "Changed provider")
        self.assertEqual(view.text.toPlainText(), "")
        view.open_button.click()
        self.assertEqual(len(reads), 2)
        available = True
        view.open_button.click()
        reads[2].set_result(WorkspacePage("<literal> 🌱", 0, 2, (12,)))
        view._finish()
        self.assertTrue(view.text.isReadOnly())
        self.assertEqual(view.text.toPlainText(), "<literal> 🌱")
        self.assertFalse(view.previous.isEnabled())
        view.next_page.click()
        self.assertEqual(view.text.toPlainText(), "")
        reads[3].set_result(WorkspacePage("second", 1, 2, (12,)))
        view._finish()
        self.assertFalse(view.next_page.isEnabled())
        self.assertTrue(view.previous.isEnabled())
        self.assertEqual(view.text.toPlainText(), "second")
        view.previous.click()
        self.assertEqual(requests, [(0, None)] * 3 + [(1, (12,)), (0, (12,))])
        reads[4].set_exception(ValueError("File changed"))
        view._finish()
        self.assertEqual(view.status.text(), "File changed")
        self.assertTrue(view.next_page.isHidden())
        dialog.files.setCurrentIndex(0)
        self.assertEqual(view.text.toPlainText(), "")

    def test_plan_quote_rechecks_target_and_draft_before_editing(self):
        for change in ("archived", "lead", "draft", "oversized", "removed", "unavailable"):
            with self.subTest(change=change):
                backend = FakeBackend()
                identity = backend.create()
                draft = "é" * 50000 if change == "oversized" else "Keep me"
                backend.edit(identity, draft=draft)
                backend.history[identity] = [{
                    "role": "tool", "provider": "codex",
                    "text": "Plan update v1\n- [completed] 🌱\n- [pending] Next",
                }]
                chat = create_window(backend, "chat", identity)
                self.addCleanup(chat.close)
                chat.show()
                self.app.processEvents()
                results = {}

                def try_quote():
                    dialog = QApplication.activeModalWidget()
                    try:
                        dialog.passages.setCurrentIndex(2)
                        dialog.passages.activated.emit(2)
                        results["selection"] = dialog.plan.textCursor().selectedText()
                        if change == "archived":
                            backend.edit(identity, archived=True)
                        elif change == "lead":
                            backend.edit(identity, lead="peer")
                        elif change == "draft":
                            chat.composer.setPlainText("Edited")
                        elif change == "removed":
                            backend.history[identity] = []
                        elif change == "unavailable":
                            def unavailable(conversation):
                                raise ValueError("Transcript unavailable")
                            backend.messages = unavailable

                        dialog.quote_button.click()
                        results["visible"] = dialog.isVisible()
                        results["notice"] = dialog.notice.text()
                    finally:
                        dialog.reject()

                QTimer.singleShot(0, try_quote)
                chat.review_updates.trigger()
                self.assertEqual(results["selection"], "Step 2 · Pending\u2029Next")
                self.assertTrue(results["visible"])
                self.assertNotIn("Select text", results["notice"])
                self.assertEqual(chat.composer.draft_text(), "Edited" if change == "draft" else draft)
                chat.close()
