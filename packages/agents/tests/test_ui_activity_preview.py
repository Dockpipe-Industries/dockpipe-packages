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
            dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append)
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
        dialog = DiffEditDialog(None, False, lambda _: review, lambda: written.append)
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
