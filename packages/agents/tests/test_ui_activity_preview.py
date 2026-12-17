"""Offscreen tests for read-only plan and diff previews."""

from concurrent.futures import Future
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import FakeBackend
from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QTextCursor, QTextFormat, QTextOption
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui_activity_preview import ActivityPreviewDialog, activity_previews
from diff_edit import DiffEdit, DiffReview, MoveContentError, plan_edit, selected_section
from ui_diff_edit import DiffEditDialog
from ui_diff_file import comparison_path
from ui_main import create_window
from workspace_files import WorkspacePage


def scripted_diff_review(outcome):
    """Simulate review without changing methods on the shared Qt dialog type."""
    class ScriptedDiffReview(DiffEditDialog):
        def _start(self, operation, argument):
            # The preview tests control the outcome without submitting file work.
            pass

        def exec(self):
            return outcome(self)

    return patch("ui_activity_preview.DiffEditDialog", ScriptedDiffReview)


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
            "diff_status": "success",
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

    def test_transcript_links_open_the_exact_worker_update_after_newer_messages(self):
        backend = FakeBackend()
        cid = backend.create(draft="Keep this draft")
        rows = backend.history[cid] = [
            dict(role="assistant", provider="codex", text="Diff update\nLiteral text"),
            dict(role="tool", provider="claude", text="Plan update\nLiteral text"),
        ]
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        self.app.processEvents()
        document = chat.transcript.document()
        self.assertFalse(document.find("Diff update").charFormat().isAnchor())
        self.assertFalse(document.find("Plan update").charFormat().isAnchor())

        worker = dict(role="tool", provider="codex", parent="lead", worker_number=2, run="second")
        rows.append(dict(worker, text="Diff update\n+Worker two"))
        chat.refresh()
        link = document.find("Diff update", document.find("Literal text")).charFormat().anchorHref()
        self.assertTrue(link)
        self.assertFalse(document.find("+Worker two").charFormat().isAnchor())
        rows.extend([
            dict(worker, text="Plan update v1\n- [completed] Test"),
            dict(worker, text="Diff update\n+Later"),
        ])
        chat.refresh()
        opened = []

        def inspect():
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, ActivityPreviewDialog):
                opened.append((dialog.selector.currentText(), dialog.diff.toPlainText()))
                dialog.reject()

        QTimer.singleShot(0, inspect)
        chat.transcript.anchorClicked.emit(QUrl(link))
        self.assertEqual(opened, [("Diff update 1 · codex · Worker 2", "+Worker two")])
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(backend.calls)

    def test_open_diff_tracks_workspace_writers_without_losing_the_selected_file(self):
        backend = FakeBackend()
        cid = backend.create(draft="Private draft")
        worker = backend.add_run(cid, provider="codex", parent="lead", read_only=False, status="success")
        body = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new"
        backend.history[cid] = [dict(worker, role="tool", run=worker["id"], text="Diff update\n" + body)]
        backend.review_diff = Mock()
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()

        def inspect(viewer):
            viewer.files.setCurrentIndex(1)
            self.assertFalse(viewer.apply_file.isHidden())
            backend.state["active_writer"] = "another"
            chat.refresh()
            self.assertIn("in use", viewer.notice.text())
            self.assertTrue(viewer.apply_file.isHidden())
            self.assertTrue(viewer.revert_file.isHidden())
            backend.state["active_writer"] = ""
            backend.state["uncertain_writer"] = "another"
            chat.refresh()
            self.assertIn("Workspace settings", viewer.notice.text())
            self.assertTrue(viewer.apply_file.isHidden())
            viewer._edit(False)
            backend.review_diff.assert_not_called()
            backend.state["uncertain_writer"] = ""
            backend.state["provider_change_active"] = True
            chat.refresh()
            self.assertTrue(viewer.revert_file.isHidden())
            self.assertIn("provider change", viewer.notice.text())
            backend.state["provider_change_active"] = False
            with patch.object(backend, "snapshot", side_effect=ValueError("Storage busy")):
                self.assertFalse(chat.refresh())
            self.assertTrue(viewer.revert_file.isHidden())
            self.assertIn("Could not check", viewer.notice.text())
            chat.refresh()
            self.assertFalse(viewer.revert_file.isHidden())
            self.assertEqual(viewer.files.currentIndex(), 1)
            return viewer.DialogCode.Rejected

        with patch.object(ActivityPreviewDialog, "exec", inspect):
            chat._open_activity_previews()
        self.assertEqual(chat.composer.draft_text(), "Private draft")

    def test_next_edit_rechecks_writer_after_save_before_the_next_timer_tick(self):
        backend = FakeBackend()
        cid = backend.create(draft="Keep my draft")
        worker = backend.add_run(cid, provider="codex", parent="lead", read_only=False, status="success")
        body = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new"
        backend.history[cid] = [dict(worker, role="tool", run=worker["id"], text="Diff update\n" + body)]
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()

        def inspect(viewer):
            for next_writer in ("", "different worker"):
                def finish_save(dialog):
                    backend.state["active_writer"] = "local edit"
                    chat.refresh()
                    backend.state["active_writer"] = next_writer
                    return dialog.DialogCode.Accepted

                viewer.files.setCurrentIndex(1)
                with scripted_diff_review(finish_save):
                    viewer._edit(False)
                self.assertIn("saved", viewer.notice.text())
                viewer.files.setCurrentIndex(1)
                self.assertEqual(viewer.revert_file.isHidden(), bool(next_writer))
                self.assertEqual(viewer.apply_file.isHidden(), bool(next_writer))
            return viewer.DialogCode.Rejected

        with patch.object(ActivityPreviewDialog, "exec", inspect):
            chat._open_activity_previews()
        self.assertEqual(chat.composer.draft_text(), "Keep my draft")

    def test_run_plan_and_diff_shortcuts_open_distinct_earlier_updates(self):
        backend = FakeBackend()
        cid = backend.create(draft="Keep this draft")
        worker = backend.add_run(cid, provider="codex", parent="lead", worker_number=2, status="success")
        first = dict(worker, role="assistant", run=worker["id"], text="Done.", has_earlier=True, first_sequence=42)
        backend.history[cid] = [first]
        plan = dict(first, role="tool", text="Plan update\nInspect labels", first_sequence=12)
        backend.latest_run_plan = Mock(return_value=plan)
        backend.latest_run_diff = Mock(return_value=(15, "+earlier"))
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(worker["id"])
        dialog = chat._run_transcript
        dialog.resize(420, 390)
        self.app.processEvents()
        self.assertEqual(dialog.width(), 420)
        for button in (dialog.review_plan, dialog.review_diff, dialog.worker_reports):
            self.assertTrue(button.isVisible())
            self.assertTrue(dialog.rect().contains(button.geometry()))
        self.assertTrue(dialog.review_plan.isVisible())
        self.assertFalse(dialog.review_plan.autoDefault())
        self.assertNotIn("Inspect labels", dialog.transcript.toPlainText())
        backend.latest_run_plan.assert_called_once_with(cid, worker["id"])
        opened = []

        def capture(viewer):
            opened.append(viewer.previews[viewer.selector.currentIndex()])
            return viewer.DialogCode.Rejected

        with patch.object(ActivityPreviewDialog, "exec", capture):
            dialog.review_plan.click()
            dialog.review_diff.click()
            self.assertEqual([(item.kind, item.sequence) for item in opened], [("plan", 12), ("diff", 15)])
            self.assertIn("Worker 2", opened[0].title)
            dialog.review_plan.pressed.emit()
            backend.latest_run_plan.return_value = dict(plan, first_sequence=52)
            backend.history[cid] = [dict(first, first_sequence=82)]
            chat.refresh()
            dialog.review_plan.clicked.emit()
            self.assertEqual(len(opened), 2)
            self.assertEqual([item.sequence for item in dialog.previews], [52, 15])
            dialog.review_plan.click()
            self.assertEqual(opened[-1].sequence, 52)
        self.assertEqual(chat.composer.draft_text(), "Keep this draft")

    def test_run_plan_waits_for_the_matching_page_before_offering_a_newer_update(self):
        backend = FakeBackend()
        cid = backend.create()
        run = backend.add_run(cid, provider="codex", status="success")
        first = dict(run, role="assistant", run=run["id"], text="Done.", has_earlier=True, first_sequence=42)
        plan = dict(run, role="tool", run=run["id"], text="Plan update v1\n- [pending] Verify", first_sequence=43)
        backend.history[cid] = [first]
        backend.latest_run_plan = Mock(return_value=plan)
        backend.latest_run_diff = Mock(return_value=None)
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(run["id"])
        dialog = chat._run_transcript
        self.assertTrue(dialog.review_plan.isHidden())
        backend.history[cid].append(plan)
        chat.refresh()
        self.assertTrue(dialog.review_plan.isVisible())
        current, = dialog.previews
        self.assertEqual(current.sequence, 43)
        self.assertEqual(current.message_index, 1)
        self.assertTrue(current.steps)
        backend.latest_run_plan.assert_called_once_with(cid, run["id"])

    def test_run_diff_shortcut_keeps_an_earlier_worker_patch_out_of_the_live_page(self):
        backend = FakeBackend()
        cid = backend.create(draft="Keep this draft")
        worker = backend.add_run(
            cid, provider="codex", parent="lead", worker_number=2, read_only=False, status="success",
        )
        row = dict(worker, role="assistant", run=worker["id"], text="Done.", has_earlier=True, first_sequence=42)
        backend.history[cid] = [row]
        body = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new"
        backend.latest_run_diff = Mock(return_value=(15, body))
        backend.review_diff = Mock()
        backend.save_diff = Mock()
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(worker["id"])
        dialog = chat._run_transcript
        self.assertTrue(dialog.review_diff.isVisible())
        self.assertFalse(dialog.review_diff.autoDefault())
        self.assertNotIn(body, dialog.transcript.toPlainText())
        self.assertNotIn(body, chat.transcript.toPlainText())
        self.assertEqual(chat._activity_previews, [])
        chat.refresh()
        backend.latest_run_diff.assert_called_once_with(cid, worker["id"])
        opened = []

        def capture(viewer):
            opened.append(viewer)
            return viewer.DialogCode.Rejected

        with patch.object(ActivityPreviewDialog, "exec", capture):
            dialog.review_diff.click()
            viewer, = opened
            self.addCleanup(viewer.close)
            self.assertIn("Worker 2", viewer.selector.currentText())
            self.assertEqual(viewer.diff.toPlainText(), body)
            backend.review_diff.assert_not_called()
            prepare, save = viewer.edit_file(viewer.previews[0], 1, True, None)
            prepare(None)
            backend.review_diff.assert_called_once_with(
                cid, worker["id"], body, 1, True, hunk=None, workspace_path=None, expected_sequence=15,
            )
            dialog.review_diff.pressed.emit()
            backend.history[cid].append(dict(row, role="tool", text="Diff update\n+newer", first_sequence=43))
            chat.refresh()
            dialog.review_diff.clicked.emit()
            self.assertEqual(opened, [viewer])
            with self.assertRaisesRegex(ValueError, "update changed"):
                save()
            dialog.review_diff.click()
            self.assertEqual(opened[1].diff.toPlainText(), "+newer")
            self.addCleanup(opened[1].close)
            backend.history[cid].clear()
            chat.refresh()
            self.assertTrue(dialog.review_diff.isHidden())
        backend.save_diff.assert_not_called()
        self.assertFalse(backend.calls)
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")

    def test_earlier_chat_diff_tracks_worker_completion_and_orders_updates_by_sequence(self):
        backend = FakeBackend()
        cid = backend.create(draft="Keep this draft")
        worker = backend.add_run(cid, provider="codex", parent="lead", worker_number=2, read_only=False)
        page = [{"role": "assistant", "text": "Progress", "has_earlier": True, "first_sequence": 42}]
        backend.history[cid] = page
        backend.latest_plan = Mock(return_value={
            "run": "lead", "provider": "codex", "role": "tool", "text": "Plan update\nInspect", "first_sequence": 7,
        })
        backend.latest_chat_diff = Mock(side_effect=lambda _: dict(
            worker, run=worker["id"], role="tool", text="Diff update\n+change", first_sequence=12,
        ))
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat.refresh()
        diff, plan = chat._activity_previews
        self.assertEqual((diff.sequence, plan.sequence), (12, 7))
        self.assertIn("Worker 2", diff.title)
        self.assertFalse(diff.writable_run)
        self.assertNotIn("+change", chat.transcript.toPlainText())
        backend.latest_chat_diff.assert_called_once_with(cid)
        worker["status"] = "success"
        chat.refresh()
        updated, _ = chat._activity_previews
        self.assertEqual(updated.writable_run, worker["id"])
        self.assertEqual(updated.message_index, -1)
        page.append(dict(worker, run=worker["id"], role="tool", text="Diff update\n", first_sequence=43))
        chat.refresh()
        self.assertEqual(chat._activity_previews, [plan])
        self.assertEqual(chat.composer.draft_text(), "Keep this draft")

    def test_earlier_read_only_diff_stays_below_newer_plan_and_cannot_edit_files(self):
        backend = FakeBackend()
        cid = backend.create()
        worker = backend.add_run(cid, provider="codex", parent="lead", read_only=True, status="success")
        backend.history[cid] = [
            {"role": "assistant", "text": "Progress", "has_earlier": True, "first_sequence": 42},
        ]
        backend.latest_plan = Mock(return_value={
            "run": "lead", "provider": "codex", "role": "tool", "text": "Plan update\nVerify", "first_sequence": 25,
        })
        backend.latest_chat_diff = Mock(return_value=dict(
            worker, run=worker["id"], role="tool", text="Diff update\n+change", first_sequence=12,
        ))
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        plan, diff = chat._activity_previews
        self.assertEqual((plan.sequence, diff.sequence), (25, 12))
        self.assertFalse(diff.writable_run)
        self.assertIn("read-only", diff.edit_notice)
        self.assertFalse(backend.calls)

    def test_same_patch_on_a_later_page_expires_a_held_worker_shortcut(self):
        backend = FakeBackend()
        cid = backend.create()
        worker = backend.add_run(cid, provider="codex", parent="lead", read_only=False, status="success")
        row = dict(worker, run=worker["id"], role="assistant", text="Done.", has_earlier=True, first_sequence=42)
        backend.history[cid] = [row]
        backend.latest_run_diff = Mock(return_value=(12, "+earlier"))
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(worker["id"])
        dialog = chat._run_transcript
        dialog.review_diff.pressed.emit()
        backend.latest_run_diff.return_value = (52, "+earlier")
        backend.history[cid] = [dict(row, first_sequence=82)]
        chat.refresh()
        with patch.object(chat, "_open_activity_previews") as open_preview:
            dialog.review_diff.clicked.emit()
            open_preview.assert_not_called()
            dialog.review_diff.click()
            open_preview.assert_called_once()

    def test_earlier_worker_diff_becomes_reviewable_only_after_confirmed_success(self):
        backend = FakeBackend()
        cid = backend.create()
        worker = backend.add_run(cid, provider="codex", parent="lead", read_only=False)
        backend.history[cid] = [
            dict(worker, run=worker["id"], role="assistant", text="Progress", has_earlier=True, first_sequence=42)
        ]
        backend.latest_run_diff = Mock(return_value=(12, "+earlier"))
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(worker["id"])
        dialog = chat._run_transcript
        preview, = dialog.previews
        self.assertFalse(preview.writable_run)
        self.assertIn("still active", preview.edit_notice)
        worker["status"] = "success"
        chat.refresh()
        updated, = dialog.previews
        self.assertEqual(updated.writable_run, worker["id"])
        self.assertFalse(updated.edit_notice)
        self.assertFalse(backend.calls)

    def test_replaced_diff_loses_the_run_shortcut_until_a_new_preview_arrives(self):
        backend = FakeBackend()
        cid = backend.create(draft="Unsent")
        run = backend.add_run(cid, provider="codex", read_only=False, status="success")
        tool = dict(run, run=run["id"], role="tool")
        original = dict(tool, text="Diff update\n+first")
        messages = [original]
        backend.history[cid] = messages
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(run["id"])
        dialog = chat._run_transcript
        self.assertTrue(dialog.review_diff.isVisible())
        dialog.review_diff.pressed.emit()
        original["diff_status"] = "superseded"
        messages.append(dict(tool, text="Diff update\n"))
        chat.refresh()
        self.assertFalse(dialog.review_diff.isVisible())
        self.assertIn("Diff update · No preview", chat.transcript.toPlainText())
        self.assertIn("Check the workspace", dialog.transcript.toPlainText())
        earlier, = dialog.previews
        self.assertFalse(earlier.writable_run)
        self.assertNotIn("Open Review diff", earlier.edit_notice)
        with patch.object(chat, "_open_activity_previews") as open_preview:
            dialog.review_diff.clicked.emit()
            open_preview.assert_not_called()

        backend.latest_run_diff = Mock(return_value=(8, ""))
        backend.history[cid] = [
            dict(tool, text="Progress", has_earlier=True, first_sequence=12),
        ]
        chat.refresh()
        self.assertIn("Check the workspace", dialog.scope.text())
        self.assertFalse(dialog.review_diff.isVisible())
        backend.history[cid].append(dict(tool, text="Diff update\n+new"))
        chat.refresh()
        self.assertTrue(dialog.review_diff.isVisible())
        self.assertNotIn("Check the workspace", dialog.scope.text())
        latest, = dialog.previews
        self.assertEqual(latest.body, "+new")
        self.assertEqual(latest.writable_run, run["id"])
        self.assertEqual(chat.composer.toPlainText(), "Unsent")

    def test_run_diff_shortcut_never_offers_a_write_for_an_earlier_read_only_patch(self):
        backend = FakeBackend()
        cid = backend.create()
        run = backend.add_run(cid, provider="codex", read_only=True, status="success")
        row = dict(run, run=run["id"], role="assistant", text="Done.", has_earlier=True, first_sequence=10)
        backend.history[cid] = [row]
        backend.latest_run_diff = Mock(return_value=(11, "+newer than the page"))
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(run["id"])
        dialog = chat._run_transcript
        self.assertTrue(dialog.review_diff.isHidden())
        backend.latest_run_diff.return_value = (5, "+earlier")
        row["first_sequence"] = 12
        chat.refresh()
        self.assertTrue(dialog.review_diff.isVisible())
        preview, = dialog.previews
        self.assertEqual(preview.body, "+earlier")
        self.assertFalse(preview.writable_run)
        self.assertFalse(backend.calls)

    def test_run_transcript_reviews_its_own_patch_outside_the_main_chat_page(self):
        backend = FakeBackend()
        cid = backend.create(draft="Unsent")
        lead = backend.add_run(cid)
        worker = backend.add_run(
            cid, provider="codex", parent=lead["id"], worker_number=1, read_only=False, status="success",
        )
        body = "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+" + "new" * 200
        update = dict(worker, run=worker["id"], role="tool", text="Diff update\n" + body, first_sequence=19)
        main = [dict(role="tool", provider="codex", run=lead["id"], text="Diff update\n+Lead")]
        backend.history[cid] = main + [update]
        backend.review_diff = Mock()
        backend.save_diff = Mock()
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        chat._open_run_transcript(worker["id"])
        run_dialog = chat._run_transcript
        transcript = run_dialog.transcript
        link = transcript.document().find("Diff update").charFormat().anchorHref()
        self.assertTrue(link)
        self.assertIn(body, transcript.toPlainText())

        # The main page has since moved past this worker's update.
        original = backend.messages

        def messages(conversation, *, before=None, run_id=None):
            if run_id is None:
                return main
            return original(conversation, before=before, run_id=run_id)

        backend.messages = messages
        chat.refresh()
        self.assertNotIn(body, chat.transcript.toPlainText())
        opened = []

        def capture(viewer):
            opened.append(viewer)
            return viewer.DialogCode.Rejected

        with patch.object(ActivityPreviewDialog, "exec", capture):
            transcript.anchorClicked.emit(QUrl(link))
            dialog, = opened
            self.addCleanup(dialog.close)
            self.assertEqual(dialog.selector.count(), 1)
            self.assertIn("Worker 1", dialog.selector.currentText())
            self.assertEqual(dialog.diff.toPlainText(), body)
            self.assertIsNone(dialog.add_revision)
            dialog.files.setCurrentIndex(1)
            self.assertFalse(dialog.apply_file.isHidden())
            self.assertFalse(dialog.revert_file.isHidden())
            backend.review_diff.assert_not_called()
            preview = dialog.previews[0]
            prepare, save = dialog.edit_file(preview, 1, True, 1)
            prepare(None)
            backend.review_diff.assert_called_once_with(
                cid, worker["id"], body, 1, True, hunk=1, workspace_path=None, expected_sequence=19,
            )
            update["text"] = "Diff update\n+Replacement"
            with self.assertRaisesRegex(ValueError, "update changed"):
                save()
            backend.save_diff.assert_not_called()
            transcript.anchorClicked.emit(QUrl(link))
            self.assertEqual(opened, [dialog])
            chat._close_run_transcript()
            with self.assertRaisesRegex(ValueError, "update changed"):
                dialog.add_quote(preview, "stale")
        self.assertEqual(chat.composer.toPlainText(), "Unsent")
        self.assertFalse(backend.calls)

    def test_large_diff_collapses_in_chat_but_find_and_review_keep_the_patch(self):
        backend = FakeBackend()
        cid = backend.create(draft="Keep this draft")
        patch = "+detail\n" * 8 + "+last change"
        rows = backend.history[cid] = [
            dict(role="tool", provider="codex", text="Diff update\n" + patch),
            dict(role="assistant", provider="codex", text="Ready for review."),
        ]
        chat = create_window(backend, "chat", cid)
        self.addCleanup(chat.close)
        chat.show()
        self.app.processEvents()
        transcript = chat.transcript
        document = transcript.document()
        label = "Review patch (9 lines)"
        compact_link = document.find(label).charFormat().anchorHref()
        self.assertTrue(compact_link)
        self.assertNotIn("+last change", transcript.toPlainText())
        self.assertEqual(chat._activity_previews[0].body, patch)

        transcript.setTextCursor(document.find("Ready for review"))
        chat.find_transcript.trigger()
        self.assertEqual(transcript.textCursor().selectedText(), "Ready for review")
        self.assertIn(patch, transcript.toPlainText())
        chat.transcript_search.query.setText("last change")
        self.assertEqual(transcript.textCursor().selectedText(), "last change")
        rows.append(dict(role="tool", provider="codex", text="Diff update\n+" + "z" * 480))
        chat.refresh()
        self.assertIn("z" * 480, transcript.toPlainText())
        QTest.keyClick(chat.transcript_search.query, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertNotIn("+last change", transcript.toPlainText())
        self.assertIn("Review patch (1 line)", transcript.toPlainText())
        self.assertNotEqual(document.find(label).charFormat().anchorHref(), compact_link)
        self.assertEqual(chat.composer.toPlainText(), "Keep this draft")
        self.assertFalse(backend.calls)

    def test_find_keeps_a_selected_reply_visible_when_the_patch_above_expands(self):
        from ui_transcript import Transcript

        transcript = Transcript(open_preview=lambda index: None)
        self.addCleanup(transcript.close)
        transcript.resize(530, 380)
        transcript.show()
        rows = [
            dict(role="assistant", text="Before\n" * 60),
            dict(role="tool", provider="codex", text="Diff update\n" + "+line\n" * 75),
            dict(role="assistant", text="Selected reply\n" + "More\n" * 60),
        ]
        transcript.update_messages("chat", rows, {}, set())
        self.app.processEvents()
        match = transcript.document().find("Selected reply")
        transcript.setTextCursor(match)
        scroll = transcript.verticalScrollBar()
        scroll.setValue(scroll.value() + transcript.cursorRect().top() - 280)
        self.app.processEvents()
        self.assertTrue(transcript.viewport().rect().intersects(transcript.cursorRect()))

        for searching in (True, False):
            transcript.set_searching(searching)
            self.app.processEvents()
            self.assertEqual(transcript.textCursor().selectedText(), "Selected reply")
            self.assertTrue(transcript.viewport().rect().intersects(transcript.cursorRect()))

    def test_compact_diff_thresholds_are_limited_to_linked_codex_updates(self):
        from ui_transcript import Transcript

        chat = Transcript(open_preview=lambda index: None)
        full = Transcript()
        self.addCleanup(chat.close)
        self.addCleanup(full.close)
        tool = dict(role="tool", provider="codex")
        boundary = "+line\n" * 8
        long_text = "Diff update\n" + "x" * 481
        rows = [
            dict(tool, text="Diff update\n" + boundary),
            dict(tool, text="Diff update\n" + "y" * 480),
            dict(tool, text=long_text),
            dict(tool, role="assistant", text=long_text),
            dict(tool, provider="claude", text=long_text),
        ]
        for view in (chat, full):
            view.update_messages("chat", rows, {}, set())
            self.assertIn(boundary, view.toPlainText())
            self.assertIn("y" * 480, view.toPlainText())
        self.assertEqual(chat.toPlainText().count(long_text), 2)
        self.assertEqual(full.toPlainText().count(long_text), 3)
        self.assertEqual(chat.toPlainText().count("Review patch"), 1)

    def test_preview_links_expire_on_replacement_and_chat_switch(self):
        from ui_transcript import Transcript

        opened = []
        transcript = Transcript(open_preview=opened.append)
        self.addCleanup(transcript.close)
        message = dict(role="tool", provider="codex", text="Plan update v1\n- [pending] Build")
        transcript.update_messages("first", [message], {}, set())
        document = transcript.document()
        first = document.find("Plan update v1").charFormat().anchorHref()
        self.assertTrue(first)
        transcript.anchorClicked.emit(QUrl(first))
        message["text"] = "Diff update\n+Replaced"
        transcript.update_messages("first", [message], {}, set())
        second = document.find("Diff update").charFormat().anchorHref()
        self.assertNotEqual(first, second)
        transcript.anchorClicked.emit(QUrl(first))
        self.assertEqual(opened, [0])
        transcript.anchorClicked.emit(QUrl(second))
        self.assertEqual(opened, [0, 0])

        literal = f'<a href="{second}">Review</a>'
        transcript.update_messages("second", [dict(message, text=literal)], {}, set())
        self.assertFalse(document.find("Review").charFormat().isAnchor())
        transcript.anchorClicked.emit(QUrl(second))
        self.assertEqual(opened, [0, 0])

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

    def test_section_reuses_success_and_failure_only_for_the_same_file(self):
        body = "Diff update\ndiff --git a/a b/a\n@@ -1 +1 @@\n-old\n+new"
        previews = activity_previews([{"role": "tool", "provider": "codex", "text": body}], {})
        dialog = ActivityPreviewDialog(previews, None)
        self.addCleanup(dialog.close)
        with patch("ui_activity_preview.review_section", side_effect=[ValueError(), "section", "again"]) as parse:
            self.assertIsNone(dialog._edit_section(2))
            self.assertIsNone(dialog._edit_section(2))
            self.assertEqual(dialog._edit_section(1), "section")
            self.assertEqual(dialog._edit_section(1), "section")
            self.assertEqual(dialog._edit_section(2), "again")
            self.assertEqual(parse.call_count, 3)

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

    def test_unindexed_removal_warns_on_first_review_and_retry_in_either_direction(self):
        header = "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
        for reverse, patch_text in (
            (False, "@@ -2,2 +2 @@\n first\n-second\n"),
            (True, "@@ -2 +2,2 @@\n first\n+second\n"),
        ):
            section = selected_section(header + patch_text, 1)
            for hunk in (None, 1):
                for remaining in (1, 0):
                    with self.subTest(reverse=reverse, hunk=hunk, remaining=remaining):
                        content = b"local\nfirst\n" + b"second\n" * (remaining + 1)
                        edit = plan_edit(section, content, reverse, hunk=hunk)
                        review = DiffReview(edit, "", "chat", "run", 1, hunk)
                        written = []
                        dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker 1")
                        self.addCleanup(dialog.close)
                        dialog.show()
                        for _ in range(100):
                            if dialog.consent.isEnabled():
                                break
                            QTest.qWait(10)
                        self.assertTrue(dialog.consent.isEnabled())
                        notice = dialog.consequence.text()
                        self.assertIn("line 2", notice)
                        self.assertIn("already", notice)
                        self.assertEqual(dialog.consent.accessibleDescription(), notice)
                        self.assertIn("checked the current file", dialog.consent.text())
                        self.assertFalse(dialog.commit.isEnabled())
                        dialog.reject()
                        self.assertFalse(written)
                        self.assertEqual(edit.result, b"local\nfirst\n" + b"second\n" * remaining)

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
            self.assertIn(label + " a ", dialog.status.toPlainText())
            self.assertFalse(dialog.commit.isEnabled())
            self.assertTrue(dialog.show_result.isVisible())
            self.assertEqual(dialog.show_result.text(), "Preview before deletion" if reverse else "Preview result")
            dialog.consent.setChecked(True)
            dialog.show_result.click()
            self.assertTrue(dialog.before.isHidden())
            self.assertFalse(dialog.commit.isEnabled())
            self.assertEqual(dialog.result_preview.text.toPlainText(), "x\n")
            self.assertIn("Before save" if reverse else "Result", dialog.result_preview.size_label.text())
            dialog.show_result.click()
            self.assertFalse(dialog.consent.isChecked())
            dialog.reject()
            self.assertEqual(dialog.result_preview.text.toPlainText(), "")
            self.assertFalse(written)

    def test_review_jump_and_directional_totals_preserve_the_whole_edit(self):
        body = (
            "diff --git a/log b/log\n--- a/log\n+++ b/log\n"
            "@@ -1 +1,2 @@\n--- old\n+++ new\n+extra 🧭\n"
            "@@ -3 +4 @@\n-last\n+done\n"
        )
        before = b"-- old\nkeep\nlast\n"
        after = "++ new\nextra 🧭\nkeep\ndone\n".encode()
        for reverse, source, result, added, removed in (
            (False, before, after, 3, 2),
            (True, after, before, 2, 3),
        ):
            with self.subTest(reverse=reverse):
                edit = plan_edit(selected_section(body, 1), source, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                written = []
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)
                self.assertEqual(dialog.summary.text(), f"Lines added · {added}    Lines removed · {removed}")
                self.assertTrue(dialog.jump.isVisible())
                self.assertEqual(dialog.jump.count(), 3)
                dialog.highlighter.rehighlight()
                document = dialog.diff.document()
                for number in (3, 4, 5):
                    block = document.findBlockByNumber(number)
                    style, = block.layout().formats()
                    expected = dialog.highlighter.added if block.text().startswith("+") else dialog.highlighter.removed
                    self.assertEqual(style.format.foreground(), expected.foreground())
                    self.assertEqual(style.length, len(block.text().encode("utf-16-le")) // 2)
                dialog.diff.setFocus()
                QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
                self.assertEqual(dialog.diff.textCursor().blockNumber(), 2)
                QTest.keyClick(dialog.diff, Qt.Key.Key_F7, Qt.KeyboardModifier.ShiftModifier)
                self.assertEqual(dialog.diff.textCursor().blockNumber(), 6)
                self.assertEqual(dialog.diff.toPlainText(), edit.preview)
                self.assertFalse(dialog.consent.isChecked())
                self.assertFalse(dialog.commit.isEnabled())
                self.assertEqual(dialog.review.edit.result, result)
                QTest.keyClick(dialog.consent, Qt.Key.Key_Space)
                self.assertTrue(dialog.commit.isEnabled())
                dialog.commit.setFocus()
                QTest.keyClick(dialog.commit, Qt.Key.Key_Return)
                self.assertFalse(dialog.isVisible())
                self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
                self.assertFalse(written)

    def test_indexed_insertion_review_shows_only_the_selected_reversal(self):
        from test_diff_edit import INDEXED_LINES

        section = selected_section(INDEXED_LINES, 1)
        edit = plan_edit(section, b"alpha\nadded\nbravo\n", True, hunk=1)
        review = DiffReview(edit, "", "chat", "run", 1, 1)
        written = []
        dialog = DiffEditDialog(None, True, lambda _: review, lambda: written.append, origin="Worker 1")
        self.addCleanup(dialog.close)
        dialog.show()
        for _ in range(100):
            if dialog.consent.isEnabled():
                break
            QTest.qWait(10)

        self.assertTrue(dialog.consent.isEnabled())
        self.assertIn("Revert only hunk 1", dialog.status.toPlainText())
        self.assertIn("@@ -2,1 +1,0 @@\n-added", dialog.diff.toPlainText())
        self.assertNotIn("charlie", dialog.diff.toPlainText())
        self.assertEqual(dialog.summary.text(), "Lines added · 0    Lines removed · 1")
        self.assertEqual(dialog.review.edit.result, b"alpha\nbravo\n")
        self.assertFalse(dialog.commit.isEnabled())
        dialog.reject()
        self.assertFalse(written)

    def test_mixed_line_endings_preserve_hunk_navigation_and_final_carriage_return(self):
        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
            "@@ -1,2 +1,2 @@\n keep\r\n-old\n+new\r\n"
            "@@ -4 +4 @@\n-last\r\n\\ No newline at end of file\n"
            "+last\n\\ No newline at end of file\n"
        )
        original = b"keep\r\nold\nunchanged\nlast\r"
        edit = plan_edit(selected_section(body, 1), original, False)
        review = DiffReview(edit, "", "chat", "run", 1)
        written = []
        dialog = DiffEditDialog(None, False, lambda _: review, lambda: written.append, origin="Worker 1")
        self.addCleanup(dialog.close)
        dialog.show()
        for _ in range(100):
            if dialog.consent.isEnabled():
                break
            QTest.qWait(10)

        self.assertTrue(dialog.consent.isEnabled())
        self.assertIn("Bracketed line endings", dialog.status.toPlainText())
        self.assertEqual(dialog.summary.text(), "Lines added · 2    Lines removed · 2")
        self.assertIn("  [CRLF] keep\n- [LF] old\n+ [CRLF] new", dialog.diff.toPlainText())
        self.assertIn("- [CR] last\n\\ No newline", dialog.diff.toPlainText())
        self.assertIn("+ [none] last\n\\ No newline", dialog.diff.toPlainText())
        dialog.jump.activated.emit(2)
        self.assertEqual(dialog.diff.textCursor().block().text(), "@@ -4,1 +4,1 @@")
        self.assertEqual(dialog.review.edit.result, b"keep\r\nnew\r\nunchanged\nlast")
        dialog.reject()
        self.assertFalse(written)

    def test_binary_rename_review_names_excluded_mode_and_shows_only_metadata(self):
        from test_diff_edit import MODE_RENAME

        message = {
            "role": "tool", "provider": "codex", "run": "worker", "parent": "lead",
            "read_only": False, "diff_status": "success", "text": "Diff update\n" + MODE_RENAME,
        }
        preview = ActivityPreviewDialog(activity_previews([message], {}), None, edit_file=self.fail)
        self.addCleanup(preview.close)
        preview.files.setCurrentIndex(1)
        self.assertIn("Contents and permissions stay unchanged", preview.notice.text())
        self.assertEqual(preview.apply_file.text(), "Apply rename only…")
        self.assertEqual(preview.revert_file.text(), "Revert rename only…")
        for reverse in (False, True):
            edit = plan_edit(selected_section(MODE_RENAME, 1), b"\0\xffprivate bytes", reverse)
            review = DiffReview(edit, "", "chat", "run", 1)
            dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: self.fail, origin="Worker 1")
            self.addCleanup(dialog.close)
            dialog.show()
            for _ in range(100):
                if dialog.consent.isEnabled():
                    break
                QTest.qWait(10)
            self.assertTrue(dialog.consent.isEnabled())
            self.assertIn(f"Rename {edit.path} to {edit.destination}?", dialog.status.toPlainText())
            self.assertIn("100755 → 100644", dialog.consequence.text())
            self.assertIn("Leave contents and permissions unchanged", dialog.consent.text())
            self.assertIn(edit.revision, dialog.diff.toPlainText())
            self.assertNotIn("private bytes", dialog.diff.toPlainText())
            self.assertTrue(dialog.show_result.isHidden())
            self.assertFalse(dialog.commit.isEnabled())
            dialog.reject()

    def test_rename_preview_shows_current_text_and_clears_consent(self):
        from test_diff_edit import MODE_RENAME

        for reverse in (False, True):
            edit = plan_edit(selected_section(MODE_RENAME, 1), b"current text", reverse)
            review = DiffReview(edit, "", "chat", "run", 1)
            dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: self.fail, origin="Worker 1")
            self.addCleanup(dialog.close)
            dialog.show()
            for _ in range(100):
                if dialog.consent.isEnabled():
                    break
                QTest.qWait(10)
            self.assertTrue(dialog.show_result.isVisible())
            self.assertEqual(dialog.show_result.text(), "Preview current file")
            dialog.consent.setChecked(True)
            dialog.show_result.click()
            self.assertEqual(dialog.result_preview.text.toPlainText(), "current text")
            self.assertTrue(dialog.before.isHidden())
            self.assertFalse(dialog.commit.isEnabled())
            dialog.show_result.click()
            self.assertEqual(dialog.show_result.text(), "Preview current file")
            self.assertFalse(dialog.consent.isChecked())
            self.assertIn(edit.revision, dialog.diff.toPlainText())
            dialog.reject()

    def test_rename_review_disambiguates_invisible_paths_without_changing_the_operation(self):
        from test_diff_edit import RENAME

        source = "note\u200b.txt"
        destination = "docs/new\u00a0name.txt"
        body = RENAME.replace("note.txt", source).replace("docs/new name.txt", destination)
        visible_source = r"note\u200B.txt"
        visible_destination = r"docs/new\u00A0name.txt"
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                edit = plan_edit(selected_section(body, 1), b"unchanged", reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                written = []
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker")
                self.addCleanup(dialog.close)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)

                before, after = (visible_destination, visible_source) if reverse else (visible_source, visible_destination)
                self.assertIn(f"Rename {before} to {after}?", dialog.status.toPlainText())
                self.assertIn(f"rename from {before}\nrename to {after}", dialog.diff.toPlainText())
                self.assertFalse(dialog.commit.isEnabled())
                dialog.consent.click()
                dialog.commit.click()
                for _ in range(100):
                    if not dialog.isVisible():
                        break
                    QTest.qWait(10)
                self.assertEqual(written, [review])
                self.assertEqual(edit.path, destination if reverse else source)
                self.assertEqual(edit.destination, source if reverse else destination)

    def test_invisible_path_is_explicit_in_selector_and_comparison_but_read_verbatim(self):
        path = "docs/new\u00a0name.txt"
        body = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b\n"
        messages = [{"role": "tool", "provider": "codex", "text": "Diff update\n" + body}]
        read = Mock(return_value=Future())
        dialog = ActivityPreviewDialog(
            activity_previews(messages, {}), None, read_file=read, check_file=lambda preview: None,
        )
        self.addCleanup(dialog.close)
        dialog.files.setCurrentIndex(1)
        self.assertIn(r"docs/new\u00A0name.txt", dialog.files.currentText())
        self.assertEqual(dialog.comparison.path.text(), r"docs/new\u00A0name.txt")
        dialog.comparison.open_button.click()
        read.assert_called_once_with(path, 0, None)

    def test_review_distinguishes_unicode_spaces_and_literal_escapes_in_both_directions(self):
        before = "a b\\u00A0"
        after = "a\u00a0b\u200b"
        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
            f"@@ -1 +1 @@\n-{before}\r\n+{after}\r\n"
            "@@ -3 +3 @@\n-end\n+\ufeffend\n"
        )
        old = f"{before}\r\nkeep\nend\n".encode()
        new = f"{after}\r\nkeep\n\ufeffend\n".encode()
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                edit = plan_edit(selected_section(body, 1), new if reverse else old, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: None, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)

                self.assertTrue(dialog.consent.isEnabled())
                self.assertIn("Unicode", dialog.status.toPlainText())
                preview = dialog.diff.toPlainText()
                removed, added = ("+", "-") if reverse else ("-", "+")
                self.assertIn(removed + r" [CRLF] a b\\u00A0", preview)
                self.assertIn(added + r" [CRLF] a\u00A0b\u200B", preview)
                self.assertIn(added + r" [LF] \uFEFFend", preview)
                dialog.jump.activated.emit(2)
                self.assertEqual(dialog.diff.textCursor().block().text(), "@@ -3,1 +3,1 @@")
                self.assertEqual(dialog.review.edit.result, old if reverse else new)
                self.assertFalse(dialog.commit.isEnabled())
                dialog.reject()

    def test_review_exposes_format_characters_and_tags_without_replacing_tabs_or_file_bytes(self):
        before = "\tleft\\u2062\\U000E0061"
        after = "\tleft\u2062\U000E0061"
        body = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-{before}\n+{after}\n"
        old = (before + "\n").encode()
        new = (after + "\n").encode()
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                edit = plan_edit(selected_section(body, 1), new if reverse else old, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                written = []
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)
                self.assertTrue(dialog.consent.isEnabled())
                preview = dialog.diff.toPlainText()
                removed, added = ("+", "-") if reverse else ("-", "+")
                self.assertIn(removed + "\t" + r"left\\u2062\\U000E0061", preview)
                self.assertIn(added + "\t" + r"left\u2062\U000E0061", preview)
                self.assertTrue(dialog.whitespace.isChecked())
                self.assertEqual(written, [])
                dialog.consent.click()
                dialog.commit.click()
                for _ in range(100):
                    if not dialog.isVisible():
                        break
                    QTest.qWait(10)
                self.assertEqual(written, [review])
                self.assertEqual(written[0].edit.result, old if reverse else new)

    def test_whitespace_marks_preserve_apply_and_revert_bytes(self):
        for reverse, replacement in ((False, "x "), (True, "\tx")):
            with self.subTest(reverse=reverse):
                body = f"diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+{replacement}\n"
                changed = (replacement + "\n").encode()
                original = changed if reverse else b"x\n"
                edit = plan_edit(selected_section(body, 1), original, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                written = []
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)

                self.assertTrue(dialog.whitespace.isVisible())
                marker = QTextOption.Flag.ShowTabsAndSpaces
                document = dialog.diff.document()
                self.assertTrue(document.defaultTextOption().flags() & marker)
                dialog.consent.click()
                dialog.show_result.click()
                preview = dialog.result_preview.text
                self.assertTrue(dialog.whitespace.isVisible())
                self.assertTrue(preview.document().defaultTextOption().flags() & marker)
                self.assertEqual(preview.toPlainText().encode(), edit.result)
                dialog.before.click()
                self.assertTrue(preview.document().defaultTextOption().flags() & marker)
                self.assertEqual(preview.toPlainText().encode(), original)
                dialog.whitespace.click()
                self.assertFalse(preview.document().defaultTextOption().flags() & marker)
                self.assertFalse(dialog.consent.isEnabled())
                dialog.show_result.click()
                self.assertFalse(dialog.consent.isChecked())
                self.assertFalse(document.defaultTextOption().flags() & marker)
                self.assertEqual(dialog.diff.toPlainText(), edit.preview)
                self.assertFalse(dialog.commit.isEnabled())
                dialog.consent.click()
                dialog.commit.click()
                for _ in range(100):
                    if not dialog.writing:
                        break
                    QTest.qWait(10)
                self.assertEqual(written, [review])
                self.assertEqual(written[0].edit.result, b"x\n" if reverse else changed)

    def test_file_consequences_stay_with_consent_when_paths_scroll(self):
        cases = (
            ("move_edit", "file stays at the destination"),
            ("rename", "without overwriting"),
            ("create", "default permissions"),
            ("delete", "without using the trash"),
            ("write", "100644 → 100755"),
        )
        for action, detail in cases:
            with self.subTest(action=action):
                path = ("folder/" * 100) + "file.txt"
                destination = "new/" + path if action in ("rename", "move_edit") else ""
                modes = ("100644", "100755") if action == "write" else None
                edit = DiffEdit(path, "", b"", "", False, action, destination, modes)
                review = DiffReview(edit, "", "chat", "run", 1)
                dialog = DiffEditDialog(None, False, lambda _: review, lambda: None, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.resize(420, 500)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)
                self.app.processEvents()
                self.assertTrue(dialog.consent.isEnabled())
                self.assertLessEqual(dialog.width(), 420)
                self.assertLessEqual(dialog.height(), 500)
                self.assertIn(path, dialog.status.toPlainText())
                self.assertIn(detail, dialog.consent.accessibleDescription())
                scroll = dialog.status.verticalScrollBar()
                self.assertGreater(scroll.maximum(), 0)
                for position in (0, scroll.maximum()):
                    scroll.setValue(position)
                    self.app.processEvents()
                    notice = dialog.consequence
                    self.assertTrue(notice.isVisible())
                    self.assertIn(detail, notice.text())
                    self.assertGreaterEqual(notice.height(), notice.heightForWidth(notice.width()))
                    self.assertLess(notice.geometry().bottom(), dialog.consent.geometry().top())
                    self.assertFalse(dialog.commit.isEnabled())
                dialog.reject()

    def test_failed_move_keeps_recovery_visible_below_a_long_path(self):
        path = "folder/" * 100 + "file\u200b.txt"
        destination = "new/" + path
        edit = DiffEdit(path, "", b"", "", False, "move_edit", destination)
        review = DiffReview(edit, "", "chat", "run", 1)

        def fail_save(reviewed):
            raise MoveContentError(reviewed.edit)

        dialog = DiffEditDialog(None, False, lambda _: review, lambda: fail_save, origin="Worker 1")
        self.addCleanup(dialog.close)
        dialog.resize(420, 500)
        dialog.show()
        for _ in range(100):
            if dialog.consent.isEnabled():
                break
            QTest.qWait(10)
        dialog.consent.click()
        dialog.commit.click()
        for _ in range(100):
            if dialog.failure_message:
                break
            QTest.qWait(10)
        self.app.processEvents()
        self.assertEqual(dialog.status.toPlainText(), dialog.failure_message)
        self.assertEqual(dialog.failure_message.count(r"file\u200B.txt"), 2)
        self.assertNotIn("\u200b", dialog.failure_message)
        self.assertIn("Move confirmed", dialog.consequence.text())
        self.assertIn("Destination text only", dialog.consequence.text())
        self.assertFalse(dialog.consent.isVisible())
        self.assertTrue(dialog.consequence.isVisible())
        self.assertIn("Check both paths", dialog.consequence.text())
        self.assertTrue(dialog.rect().contains(dialog.consequence.geometry()))
        self.assertTrue(dialog.rect().contains(dialog.buttons.geometry()))

    def test_result_deletion_at_a_page_boundary_or_end_of_file(self):
        from ui_diff_file import ProposedFilePreview
        from workspace_files import MAX_FILE_BYTES

        body = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -2,2 +2 @@\n keep\n-remove\n"
        prefix = b"x" * (MAX_FILE_BYTES - len(b"\nkeep\n")) + b"\nkeep\n"
        preview = ProposedFilePreview()
        self.addCleanup(preview.close)
        for tail in (b"next\n", b""):
            with self.subTest(tail=tail):
                edit = plan_edit(selected_section(body, 1), prefix + b"remove\n" + tail, False)
                preview.display(edit.result, edit.result_lines[0])
                if tail:
                    self.assertEqual(preview.pages.currentIndex(), 1)
                    self.assertEqual(preview.text.textCursor().block().text(), "next")
                    self.assertIn("Line 3", preview.size_label.text())
                else:
                    self.assertEqual(preview.pages.currentIndex(), 0)
                    self.assertTrue(preview.text.textCursor().atEnd())
                    self.assertIn("End of file", preview.size_label.text())
                    self.assertFalse(preview.text.extraSelections())

    def test_result_follows_selected_hunk_across_pages_in_the_save_direction(self):
        from workspace_files import MAX_FILE_BYTES

        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
            "@@ -1 +1,2 @@\n-old\n+new\n+extra\n"
            "@@ -3,2 +4,2 @@\n context\n-before\n+after\n"
        )
        middle = "x" * MAX_FILE_BYTES + "🌱\r\ncontext\n"
        original = ("old\n" + middle + "before\n").encode()
        updated = ("new\nextra\n" + middle + "after\n").encode()
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                edit = plan_edit(selected_section(body, 1), updated if reverse else original, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: self.fail, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.resize(420, 500)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)
                self.assertTrue(dialog.consent.isEnabled())
                QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
                QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
                dialog.show_result.click()
                self.app.processEvents()
                preview = dialog.result_preview
                self.assertEqual(preview.pages.currentIndex(), 1)
                self.assertIn("Line 4" if reverse else "Line 5", preview.size_label.text())
                self.assertIn("Hunk 2 of 2", preview.size_label.text())
                self.assertEqual(preview.text.textCursor().block().text(), "before" if reverse else "after")
                self.assertEqual(len(preview.text.extraSelections()), 1)
                self.assertTrue(dialog.jump.isVisible())
                self.assertTrue(preview.text.hasFocus())
                self.assertTrue(dialog.before.isVisible())
                dialog.before.click()
                self.assertIn("Before save", preview.size_label.text())
                self.assertIn("Line 5" if reverse else "Line 4", preview.size_label.text())
                self.assertIn("Hunk 2 of 2", preview.size_label.text())
                self.assertEqual(preview.text.textCursor().block().text(), "after" if reverse else "before")
                QTest.keyClick(preview.text, Qt.Key.Key_F7)
                self.assertEqual(preview.pages.currentIndex(), 0)
                self.assertEqual(preview.text.textCursor().block().text(), "new" if reverse else "old")
                dialog.jump.activated.emit(2)
                self.assertIn("Before save", preview.size_label.text())
                self.assertFalse(dialog.consent.isEnabled())
                dialog.before.click()
                self.assertIn("Result", preview.size_label.text())
                self.assertEqual(preview.text.textCursor().block().text(), "before" if reverse else "after")
                QTest.keyClick(preview.text, Qt.Key.Key_F7)
                self.assertEqual(preview.pages.currentIndex(), 0)
                self.assertEqual(preview.text.textCursor().block().text(), "old" if reverse else "new")
                self.assertIn("Hunk 1 of 2", preview.size_label.text())
                QTest.keyClick(preview.text, Qt.Key.Key_F7, Qt.KeyboardModifier.ShiftModifier)
                self.assertEqual(preview.pages.currentIndex(), 1)
                dialog.jump.activated.emit(1)
                self.assertEqual(preview.pages.currentIndex(), 0)
                self.assertFalse(dialog.consent.isEnabled())
                self.assertFalse(dialog.commit.isEnabled())
                dialog.jump.activated.emit(2)
                self.assertEqual(preview.pages.currentIndex(), 1)
                preview.pages.setCurrentIndex(0)
                self.assertFalse(preview.text.extraSelections())
                self.assertNotIn("Hunk", preview.size_label.text())
                preview.pages.setCurrentIndex(1)
                self.assertIn("Hunk 2 of 2", preview.size_label.text())
                self.assertEqual(len(preview.text.extraSelections()), 1)
                dialog.show_result.click()
                self.assertEqual(preview.size_label.text(), "")
                self.assertTrue(dialog.diff.hasFocus())
                header = "@@ -4,2 +3,2 @@" if reverse else "@@ -3,2 +4,2 @@"
                self.assertTrue(dialog.diff.textCursor().block().text().startswith(header))
                QTest.keyClick(dialog.diff, Qt.Key.Key_F7, Qt.KeyboardModifier.ShiftModifier)
                dialog.show_result.click()
                self.assertEqual(preview.pages.currentIndex(), 0)
                self.assertIn("Line 1", preview.size_label.text())
                self.assertFalse(dialog.commit.isEnabled())
                self.assertEqual(edit.result, original if reverse else updated)
                dialog.reject()

    def test_preview_keeps_original_number_for_selected_and_last_remaining_hunk(self):
        from test_diff_edit import BODY, repeated_context_diff

        for reverse in (False, True):
            for selected in (True, False):
                with self.subTest(reverse=reverse, selected=selected):
                    if selected:
                        section = selected_section(BODY, 1)
                        prefix = "local edit\nnew\ncafé\nuntouched\n".encode()
                        suffix = b"no newline"
                        hunk = 2
                        source, target = b"last\n", b"done\n"
                    else:
                        section = selected_section(repeated_context_diff(), 1)
                        repeats = 3 if reverse else 2
                        prefix = b"first\n" + b"same\n" * repeats + b"keep\n"
                        suffix = b""
                        hunk = None
                        source, target = b"old\n", b"new\n"
                    if reverse:
                        source, target = target, source
                    content = prefix + source + suffix
                    expected = prefix + target + suffix
                    edit = plan_edit(section, content, reverse, hunk=hunk)
                    self.assertEqual(edit.result, expected)
                    if not selected:
                        self.assertEqual(edit.remaining_hunks, (2,))
                    review = DiffReview(edit, "", "chat", "run", 1, hunk)
                    dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: self.fail, origin="Worker 2")
                    self.addCleanup(dialog.close)
                    dialog.show()
                    for _ in range(100):
                        if dialog.consent.isEnabled():
                            break
                        QTest.qWait(10)
                    self.assertTrue(dialog.consent.isEnabled())
                    dialog.consent.click()
                    dialog.show_result.click()
                    preview = dialog.result_preview
                    self.assertFalse(dialog.jump.isVisible())
                    line = prefix.count(b"\n") + 1
                    for version in (expected, content):
                        self.assertEqual(preview.text.toPlainText().encode(), version)
                        self.assertIn(f"Original hunk 2 · Line {line}", preview.size_label.text())
                        self.assertFalse(dialog.commit.isEnabled())
                        dialog.before.click()
                    dialog.reject()

    def test_prepared_search_visits_overlapping_matches_in_both_directions(self):
        from ui_diff_file import ProposedFilePreview
        from workspace_files import MAX_FILE_BYTES

        preview = ProposedFilePreview()
        self.addCleanup(preview.close)
        preview.resize(420, 320)
        preview.show()
        self.app.processEvents()
        for unit in ("a", "🌱"):
            with self.subTest(unit=unit):
                prefix = b"header\r\n"
                padding = b"x" * (MAX_FILE_BYTES - len(prefix) - len(unit.encode()))
                content = prefix + padding + (unit * 3).encode() + b"\n"
                preview.display(content, 1, "Hunk 1")
                preview.query.setFocus()
                preview.query.setText(unit * 2)
                for backward, page in ((False, 0), (False, 1), (True, 0), (True, 1)):
                    modifier = Qt.KeyboardModifier.ShiftModifier if backward else Qt.KeyboardModifier.NoModifier
                    QTest.keyClick(preview.query, Qt.Key.Key_F3, modifier)
                    self.assertEqual(preview.pages.currentIndex(), page)
                    self.assertEqual(preview.text.textCursor().selectedText(), unit * 2)
                    self.assertEqual(preview.search_status.text(), "Line 2")
                    self.assertTrue(preview.query.hasFocus())
                preview.text.moveCursor(QTextCursor.MoveOperation.Start)
                self.assertEqual(preview.search_status.text(), "")
                self.assertEqual(preview._content, content)

    def test_find_prepared_bytes_across_pages_and_versions_without_saving(self):
        from workspace_files import MAX_FILE_BYTES

        body = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
        prefix = "🌱\u2062\\u2062".encode()
        padding = b"x" * (MAX_FILE_BYTES - len(prefix) - 6)
        tail = prefix + padding + b"needle\nsecond needle\n"
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                first, replacement = ("new", "old") if reverse else ("old", "new")
                content = (first + "\n").encode() + tail
                edit = plan_edit(selected_section(body, 1), content, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: self.fail, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.resize(420, 500)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)
                dialog.consent.click()
                dialog.show_result.click()
                self.app.processEvents()
                preview = dialog.result_preview
                QTest.keyClick(preview.text, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
                self.assertTrue(preview.query.hasFocus())
                preview.query.setText("needle")
                QTest.keyClick(preview.query, Qt.Key.Key_Return)
                self.assertTrue(dialog.isVisible())
                self.assertEqual(preview.pages.currentIndex(), 0)
                self.assertEqual(preview.text.textCursor().selectedText(), "needle")
                self.assertTrue(preview.text.toPlainText().endswith("needle"))
                QTest.keyClick(preview.query, Qt.Key.Key_F3)
                self.assertEqual(preview.pages.currentIndex(), 1)
                self.assertEqual(preview.text.textCursor().selectedText(), "needle")
                QTest.keyClick(preview.query, Qt.Key.Key_F3)
                self.assertEqual(preview.pages.currentIndex(), 0)
                QTest.keyClick(preview.query, Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
                self.assertEqual(preview.pages.currentIndex(), 1)
                preview.query.setText("\u2062")
                QTest.keyClick(preview.query, Qt.Key.Key_Enter)
                self.assertEqual(preview.text.textCursor().selectedText(), r"\u2062")
                preview.query.setText(first)
                QTest.keyClick(preview.query, Qt.Key.Key_Return)
                self.assertEqual(preview.search_status.text(), "No match")
                self.assertFalse(preview.text.textCursor().hasSelection())
                dialog.before.click()
                self.assertEqual(preview.query.text(), first)
                self.assertEqual(preview.search_status.text(), "")
                QTest.keyClick(preview.text, Qt.Key.Key_F3)
                self.assertEqual(preview.text.textCursor().selectedText(), first)
                self.assertEqual(edit.result, (replacement + "\n").encode() + tail)
                self.assertFalse(dialog.commit.isEnabled())
                dialog.show_result.click()
                self.assertEqual(preview.query.text(), "")
                self.assertFalse(dialog.consent.isChecked())
                self.assertFalse(dialog.commit.isEnabled())
                dialog.reject()

    def test_result_preview_pages_show_only_the_proposed_edit_and_clear_consent(self):
        from workspace_files import MAX_FILE_BYTES

        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
            "@@ -1 +1 @@\n-old\n+new\n@@ -3 +3 @@\n-local\n+other\n"
        )
        for reverse in (False, True):
            for boundary in ("🌱", "\r\n"):
                with self.subTest(reverse=reverse, boundary=boundary):
                    first, replacement = ("new", "old") if reverse else ("old", "new")
                    middle = "x" * (MAX_FILE_BYTES - 5) + boundary
                    tail = middle + "\nlocal\n\u2062\\u2062"
                    content = (first + "\n" + tail).encode()
                    edit = plan_edit(selected_section(body, 1), content, reverse, hunk=1)
                    review = DiffReview(edit, "", "chat", "run", 1, 1)
                    written = []
                    dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker 1")
                    self.addCleanup(dialog.close)
                    dialog.resize(420, 500)
                    dialog.show()
                    for _ in range(100):
                        if dialog.consent.isEnabled():
                            break
                        QTest.qWait(10)
                    self.assertTrue(dialog.consent.isEnabled())
                    dialog.consent.click()
                    self.assertTrue(dialog.commit.isEnabled())
                    dialog.show_result.click()
                    self.app.processEvents()
                    preview = dialog.result_preview
                    self.assertTrue(preview.isVisible())
                    self.assertTrue(preview.text.isReadOnly())
                    self.assertFalse(dialog.diff.isVisible())
                    self.assertLessEqual(dialog.width(), 420)
                    self.assertEqual(preview.pages.count(), 2)
                    self.assertEqual(preview.text.toPlainText(), replacement + "\n" + "x" * (MAX_FILE_BYTES - 5))
                    self.assertFalse(dialog.consent.isChecked())
                    self.assertFalse(dialog.consent.isEnabled())
                    self.assertFalse(dialog.commit.isEnabled())
                    preview.pages.setCurrentIndex(1)
                    prefix = "🌱" if boundary == "🌱" else "\\u000D\n"
                    self.assertEqual(preview.text.toPlainText(), prefix + "\nlocal\n" + r"\u2062\\u2062")
                    self.assertIn("escapes", preview.notice.text())
                    self.assertEqual(edit.result, (replacement + "\n" + tail).encode())
                    dialog.before.click()
                    self.assertEqual(preview.text.toPlainText(), first + "\n" + "x" * (MAX_FILE_BYTES - 5))
                    preview.pages.setCurrentIndex(1)
                    self.assertEqual(preview.text.toPlainText(), prefix + "\nlocal\n" + r"\u2062\\u2062")
                    self.assertFalse(dialog.commit.isEnabled())
                    dialog.show_result.click()
                    self.assertEqual(preview.text.toPlainText(), "")
                    self.assertEqual(preview.pages.count(), 0)
                    self.assertTrue(dialog.diff.isVisible())
                    self.assertTrue(dialog.consent.isEnabled())
                    self.assertFalse(dialog.commit.isEnabled())
                    dialog.reject()
                    self.assertFalse(written)

    def test_compact_review_keeps_long_paths_and_both_hunks_reachable(self):
        path = "a" * 180
        body = (
            f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
            "@@ -1 +1 @@\n-x\n+y\n@@ -3 +3 @@\n-z\n+w\n"
        )
        for reverse, source in ((False, b"x\nkeep\nz\n"), (True, b"y\nkeep\nw\n")):
            with self.subTest(reverse=reverse):
                edit = plan_edit(selected_section(body, 1), source, reverse)
                review = DiffReview(edit, "", "chat", "run", 1)
                written = []
                dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: written.append, origin="Worker 1")
                self.addCleanup(dialog.close)
                dialog.resize(420, 500)
                dialog.show()
                for _ in range(100):
                    if dialog.consent.isEnabled():
                        break
                    QTest.qWait(10)
                self.app.processEvents()
                self.assertTrue(dialog.consent.isEnabled())
                self.assertLessEqual(dialog.width(), 420)
                self.assertLessEqual(dialog.height(), 500)
                self.assertIn(path, dialog.status.toPlainText())
                self.assertEqual(dialog.status.horizontalScrollBar().maximum(), 0)
                for control in (dialog.jump, dialog.whitespace, dialog.diff, dialog.consent, dialog.buttons):
                    self.assertTrue(control.isVisible())
                    self.assertTrue(dialog.rect().contains(control.geometry()))
                self.assertFalse(dialog.commit.isEnabled())
                dialog.consent.setFocus()
                QTest.keyClick(dialog.consent, Qt.Key.Key_Space)
                self.assertTrue(dialog.commit.isEnabled())
                dialog.show_result.click()
                self.app.processEvents()
                preview = dialog.result_preview
                self.assertLessEqual(dialog.width(), 420)
                self.assertLessEqual(dialog.height(), 500)
                self.assertTrue(dialog.jump.isVisible())
                self.assertTrue(dialog.rect().contains(dialog.jump.geometry()))
                for control in (dialog.whitespace, dialog.before):
                    self.assertTrue(control.isVisible())
                    self.assertTrue(dialog.rect().contains(control.geometry()))
                self.assertEqual(preview.pages.count(), 1)
                QTest.keyClick(preview.text, Qt.Key.Key_F7)
                self.assertEqual(preview.text.textCursor().block().text(), "z" if reverse else "w")
                self.assertEqual(preview.text.toPlainText().encode(), edit.result)
                dialog.show_result.click()
                self.assertFalse(dialog.consent.isChecked())
                self.assertFalse(dialog.commit.isEnabled())
                self.assertIs(dialog.review, review)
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
        self.assertFalse(dialog.whitespace.isChecked())
        self.assertTrue(dialog.jump.isHidden())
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

    def test_new_diff_review_replaces_the_previous_save_notice(self):
        body = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y"
        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + body,
            "read_only": False, "run": "fixture", "diff_status": "success",
        }]
        edit = Mock(return_value=(self.fail, self.fail))
        pending = Future()
        read = Mock(return_value=pending)
        dialog = ActivityPreviewDialog(
            activity_previews(messages, {}), None, edit_file=edit, read_file=read, check_file=lambda _: None,
        )
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.files.setCurrentIndex(1)
        with scripted_diff_review(lambda review: review.DialogCode.Accepted):
            dialog.revert_file.click()
        self.assertIn("saved", dialog.notice.text())
        self.assertTrue(dialog.notice.isVisible())

        dialog.files.setCurrentIndex(1)
        self.assertNotIn("saved", dialog.notice.text())
        comparison = dialog.comparison
        comparison.open_button.click()
        self.assertIs(comparison.pending, pending)

        def fail_review(review):
            review._stop("The current file changed.")
            return DiffEditDialog.DialogCode.Rejected

        with scripted_diff_review(fail_review):
            dialog.apply_file.click()
        self.assertEqual(dialog.notice.text(), "The current file changed.")
        self.assertTrue(dialog.notice.isVisible())
        self.assertIsNone(comparison.pending)
        self.assertFalse(comparison.timer.isActive())
        self.assertTrue(comparison.open_button.isEnabled())
        self.assertEqual(comparison.path.text(), "a")
        pending.set_result(WorkspacePage("outdated", 0, 1, (42,)))
        comparison._finish()
        self.assertEqual(comparison.text.toPlainText(), "")
        read.assert_called_once_with("a", 0, None)

        edit.return_value = None
        dialog.apply_file.click()
        self.assertNotIn("changed", dialog.notice.text())
        self.assertNotIn("saved", dialog.notice.text())

    def test_workspace_path_prompt_defaults_to_cancel_and_requires_an_explicit_choice(self):
        from PySide6.QtWidgets import QMessageBox

        dialog = ActivityPreviewDialog(activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n+Example"},
        ], {}), None)
        self.addCleanup(dialog.close)
        displayed = []

        def choose():
            prompt = QApplication.activeModalWidget()
            if not isinstance(prompt, QMessageBox):
                return
            displayed.append((prompt.text(), prompt.defaultButton() == prompt.button(QMessageBox.StandardButton.Cancel)))
            for button in prompt.buttons():
                if button.text() == "Remove prefix":
                    button.click()
                    return
            prompt.reject()

        QTimer.singleShot(0, choose)
        self.assertEqual(dialog.choose_file_path("sample/docs/a", "docs/a"), "docs/a")
        text, default_cancel = displayed[0]
        self.assertIn("sample/docs/a", text)
        self.assertIn("Without workspace prefix\ndocs/a", text)
        self.assertTrue(default_cancel)
        QTimer.singleShot(0, choose)
        self.assertEqual(dialog.choose_file_path("sample/docs/a\u200b", "docs/a\u200b"), "docs/a\u200b")
        self.assertIn(r"sample/docs/a\u200B", displayed[-1][0])
        self.assertIn("Without workspace prefix\ndocs/a\\u200B", displayed[-1][0])
        QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
        self.assertIsNone(dialog.choose_file_path("sample/docs/a", "docs/a"))

    def test_move_review_offers_destination_text_only_with_cancel_as_default(self):
        from PySide6.QtWidgets import QMessageBox

        dialog = ActivityPreviewDialog(activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n+Example"},
        ], {}), None)
        self.addCleanup(dialog.close)
        displayed = []

        def choose():
            prompt = QApplication.activeModalWidget()
            displayed.append((prompt.text(), prompt.defaultButton() == prompt.button(QMessageBox.StandardButton.Cancel)))
            for button in prompt.buttons():
                if button.text() == "Destination text only":
                    button.click()
                    return
            prompt.reject()

        QTimer.singleShot(0, choose)
        self.assertEqual(dialog.choose_move_path("src", "dst\u200b"), "dst\u200b")
        self.assertIn(r"dst\u200B", displayed[0][0])
        self.assertTrue(displayed[0][1])
        QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
        self.assertIsNone(dialog.choose_move_path("dst", "src"))

    def test_read_only_run_cannot_offer_editing(self):
        patch_text = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-before\n+after\n"
        messages = [
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch_text,
             "read_only": mode, "run": "fixture", "diff_status": "success"}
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

    def test_permission_only_and_mixed_changes_explain_text_only_scope(self):
        mode = "diff --git a/note.txt b/note.txt\nold mode 100644\nnew mode 100755\n"
        mixed = mode + "index 3367afd..3e75765\n--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-old\n+new\n"
        for body in (mode, mixed):
            message = {
                "role": "tool", "provider": "codex", "run": "worker", "parent": "lead",
                "read_only": False, "diff_status": "success", "text": "Diff update\n" + body,
            }
            dialog = ActivityPreviewDialog(activity_previews([message], {}), None, edit_file=self.fail)
            self.addCleanup(dialog.close)
            dialog.files.setCurrentIndex(1)
            if body == mode:
                self.assertTrue(dialog.apply_file.isHidden())
                self.assertTrue(dialog.revert_file.isHidden())
                self.assertIn("cannot change file permissions", dialog.notice.text())
                dialog._edit(False)
            else:
                self.assertIn("text only", dialog.notice.text())
                self.assertEqual(dialog.apply_file.text(), "Apply text only…")
                self.assertEqual(dialog.revert_file.text(), "Revert text only…")
                self.assertFalse(dialog.apply_file.isHidden())
                dialog.passages.setCurrentIndex(1)
                dialog.passages.activated.emit(1)
                self.assertTrue(dialog.whole_file.isHidden())
                self.assertFalse(dialog.apply_file.isHidden())
                self.assertEqual(dialog.apply_file.text(), "Apply hunk text only…")
                self.assertEqual(dialog.revert_file.text(), "Revert hunk text only…")
                self.assertIn("Permissions stay unchanged", dialog.notice.text())

    def test_ineligible_worker_diffs_explain_why_they_are_preview_only(self):
        for status, explanation in (
            ("superseded", "newer diff"),
            ("cancelled", "Check the workspace"),
            ("failure", "Check the workspace"),
            ("unknown", "Check the workspace"),
            ("approval", "still active"),
            ("cancelling", "still active"),
            (None, "did not confirm success"),
        ):
            with self.subTest(status=status):
                message = {
                    "role": "tool", "provider": "codex", "run": "worker", "parent": "lead",
                    "read_only": False, "diff_status": status,
                    "text": "Diff update\ndiff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b",
                }
                dialog = ActivityPreviewDialog(activity_previews([message], {}), None, edit_file=self.fail)
                self.addCleanup(dialog.close)
                dialog.files.setCurrentIndex(1)
                self.assertIn(explanation, dialog.notice.text())
                self.assertTrue(dialog.apply_file.isHidden())
                self.assertTrue(dialog.revert_file.isHidden())
                self.assertTrue(dialog.whole_file.isHidden())
                dialog._edit(True)
                self.assertIn("+b", dialog.diff.toPlainText())

    def test_find_in_worker_diff_wraps_without_selecting_an_edit_or_reading_files(self):
        from ui_activity_preview import ActivityPreview

        body = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-Old 🔍 value\n+New value"
        preview = ActivityPreview("Worker changes", "diff", body, writable_run="worker")
        dialog = ActivityPreviewDialog(
            [preview], None, edit_file=self.fail, read_file=self.fail, check_file=self.fail,
        )
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertTrue(dialog.apply_file.isVisible())
        QTest.keyClick(dialog.diff, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(dialog.find_query.hasFocus())
        dialog.find_query.setText("VALUE")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_Return)
        self.assertEqual(dialog.diff.textCursor().block().text(), "-Old 🔍 value")
        self.assertEqual(dialog.diff.textCursor().selectedText(), "value")
        self.assertTrue(dialog.apply_file.isHidden())
        self.assertTrue(dialog.revert_file.isHidden())
        self.assertEqual(dialog._edit_target(), (0, None))
        QTest.keyClick(dialog.find_query, Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(dialog.diff.textCursor().block().text(), "+New value")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_F3)
        self.assertEqual(dialog.diff.textCursor().block().text(), "-Old 🔍 value")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_Escape)
        self.assertTrue(dialog.diff.hasFocus())
        self.assertTrue(dialog.isVisible())

    def test_select_match_uses_the_containing_hunk_and_expires_on_navigation(self):
        from ui_activity_preview import ActivityPreview

        body = (
            "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+first\n"
            "diff --git a/y b/y\n--- a/y\n+++ b/y\n@@ -1 +1 @@\n-old\n+second\n"
            "@@ -4 +4 @@\n-before\n+🔍 last"
        )
        preview = ActivityPreview("Worker changes", "diff", body, writable_run="worker")
        dialog = ActivityPreviewDialog([preview], None, edit_file=self.fail, read_file=self.fail)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()

        def find(text):
            dialog.find_query.setText(text)
            QTest.keyClick(dialog.find_query, Qt.Key.Key_Return)

        find("b/y")
        self.assertEqual(dialog.select_match.text(), "Select this file")
        self.assertEqual(dialog._edit_target(), (0, None))
        self.assertTrue(dialog.apply_file.isHidden())
        dialog.select_match.click()
        self.assertEqual(dialog._edit_target(), (2, None))
        self.assertTrue(dialog.apply_file.isVisible())
        self.assertTrue(dialog.revert_file.isVisible())
        selected = dialog.diff.textCursor().selectedText()
        self.assertNotIn("first", selected)
        self.assertIn("second", selected)
        self.assertIn("last", selected)
        find("last")
        self.assertEqual(dialog.select_match.text(), "Select this hunk")
        self.assertTrue(dialog.select_match.isVisible())
        self.assertTrue(dialog.apply_file.isHidden())
        dialog.find_query.setText("second")
        self.assertTrue(dialog.select_match.isHidden())
        find("second")
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertTrue(dialog.select_match.isHidden())
        self.assertEqual(dialog._edit_target(), (2, 2))
        find("second")
        dialog.select_match.click()
        self.assertTrue(dialog.select_match.isHidden())
        self.assertEqual(dialog._edit_target(), (2, 1))
        self.assertTrue(dialog.apply_file.isVisible())
        self.assertNotIn("last", dialog.diff.textCursor().selectedText())

    def test_find_file_header_selects_only_that_section_without_opening_it(self):
        from ui_activity_preview import ActivityPreview

        first = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+🔍"
        second = "diff --git a/script b/script\nold mode 100644\nnew mode 100755"
        last = "diff --git a/y b/y\n--- a/y\n+++ b/y\n@@ -1 +1 @@\n--- a/script\n+++ b/script"
        body = "\n".join((first, second, last))
        preview = ActivityPreview("Worker changes", "diff", body, writable_run="worker")
        dialog = ActivityPreviewDialog([preview], None, edit_file=self.fail, read_file=self.fail)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        dialog.find_query.setText("b/script")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_Return)
        self.assertTrue(dialog.select_match.isVisible())
        self.assertEqual(dialog.select_match.text(), "Select this file")
        self.assertTrue(dialog.apply_file.isHidden())
        QTest.keyClick(dialog.select_match, Qt.Key.Key_Space)
        self.assertEqual(dialog._edit_target(), (2, None))
        self.assertEqual(dialog.diff.textCursor().selection().toPlainText(), second)
        self.assertTrue(dialog.select_match.isHidden())
        self.assertTrue(dialog.apply_file.isHidden())
        self.assertTrue(dialog.revert_file.isHidden())

        QTest.keyClick(dialog.find_query, Qt.Key.Key_F3)
        self.assertEqual(dialog.select_match.text(), "Select this hunk")
        self.assertEqual(dialog._edit_target(), (0, None))
        dialog.select_match.click()
        self.assertEqual(dialog._edit_target(), (3, 1))

    def test_held_match_button_does_not_switch_from_hunk_to_whole_file(self):
        from ui_activity_preview import ActivityPreview

        body = (
            "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+target\n"
            "diff --git a/target b/target\n--- a/target\n+++ b/target\n@@ -1 +1 @@\n-a\n+b"
        )
        preview = ActivityPreview("Changes", "diff", body, writable_run="worker")
        dialog = ActivityPreviewDialog([preview], None, edit_file=self.fail, read_file=self.fail)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        dialog.find_query.setText("target")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_Return)
        self.assertEqual(dialog.select_match.text(), "Select this hunk")
        QTest.keyPress(dialog.select_match, Qt.Key.Key_Space)
        self.assertTrue(dialog.select_match.isDown())
        QTest.keyClick(dialog.find_query, Qt.Key.Key_F3)
        self.assertEqual(dialog.select_match.text(), "Select this file")
        QTest.keyRelease(dialog.select_match, Qt.Key.Key_Space)
        self.assertEqual(dialog._edit_target(), (0, None))
        self.assertTrue(dialog.apply_file.isHidden())
        dialog.select_match.click()
        self.assertEqual(dialog._edit_target(), (2, None))

    def test_find_is_local_to_the_displayed_update(self):
        from ui_activity_preview import ActivityPreview

        previews = [
            ActivityPreview("Plan", "plan", "Check the result"),
            ActivityPreview("Patch", "diff", "+different"),
        ]
        dialog = ActivityPreviewDialog(previews, None)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        dialog.find_query.setText("result")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_Return)
        self.assertEqual(dialog.plan.textCursor().selectedText(), "result")
        dialog.find_query.setText("different")
        QTest.keyClick(dialog.find_query, Qt.Key.Key_Return)
        self.assertEqual(dialog.find_status.text(), "No matches")
        self.assertFalse(dialog.plan.textCursor().hasSelection())
        dialog.selector.setCurrentIndex(1)
        self.assertEqual(dialog.find_query.text(), "")
        self.assertEqual(dialog.find_status.text(), "")

    def test_confirming_an_exact_manual_hunk_selection_exposes_review_without_reading_or_saving(self):
        from ui_activity_preview import ActivityPreview

        body = (
            "diff --git a/note.txt b/note.txt\nold mode 100644\nnew mode 100755\n"
            "index 7084ede..21263db\n--- a/note.txt\n+++ b/note.txt\n@@ -2 +2,2 @@\n-old\n+new\n+extra\n"
        )
        preview = ActivityPreview("Worker changes", "diff", body, writable_run="worker")
        for key in (Qt.Key.Key_Return, Qt.Key.Key_F7):
            with self.subTest(key=key):
                edit = Mock()
                read = Mock()
                dialog = ActivityPreviewDialog(
                    [preview], None, edit_file=edit, read_file=read, check_file=lambda preview: None,
                )
                self.addCleanup(dialog.close)
                dialog.show()
                self.app.processEvents()
                cursor = dialog.diff.textCursor()
                start, end = dialog.passages.itemData(1)
                cursor.setPosition(end)
                cursor.setPosition(start, cursor.MoveMode.KeepAnchor)
                dialog.diff.setTextCursor(cursor)
                self.assertTrue(dialog.apply_file.isHidden())
                self.assertTrue(dialog.comparison.isHidden())

                QTest.keyClick(dialog.diff, key)
                self.assertEqual(dialog._edit_target(), (1, 1))
                self.assertTrue(dialog.apply_file.isVisible())
                self.assertTrue(dialog.revert_file.isVisible())
                self.assertEqual(dialog.apply_file.text(), "Apply hunk text only…")
                self.assertIn("Permissions stay unchanged", dialog.notice.text())
                self.assertTrue(dialog.comparison.isVisible())
                self.assertEqual(dialog.comparison.path.text(), "note.txt")
                read.assert_not_called()
                edit.assert_not_called()

    def test_held_review_buttons_cannot_follow_a_changed_selection(self):
        from ui_activity_preview import ActivityPreview

        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-old\n+new\n"
            "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -1 +1 @@\n-left\n+right\n"
        )
        preview = ActivityPreview("Worker changes", "diff", body, writable_run="worker")
        edit = Mock(return_value=None)
        dialog = ActivityPreviewDialog([preview], None, edit_file=edit)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        dialog.select_reported_file(1)
        for button, reverse in ((dialog.apply_file, False), (dialog.revert_file, True)):
            QTest.mousePress(button, Qt.MouseButton.LeftButton)
            dialog.select_reported_file(2)
            QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
            edit.assert_not_called()
            button.click()
            edit.assert_called_once_with(preview, 2, reverse, None)
            edit.reset_mock()
            button.pressed.emit()
            dialog.select_reported_file(1)
            dialog.select_reported_file(2)
            button.clicked.emit()
            edit.assert_not_called()
            dialog.select_reported_file(1)

    def test_file_shortcuts_include_metadata_and_wrap_from_hunks(self):
        from ui_activity_preview import ActivityPreview

        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-🌱\n+🌲\n"
            "diff --git a/b b/b\nold mode 100644\nnew mode 100755\n"
            "diff --git a/c b/c\n--- a/c\n+++ b/c\n@@ -1 +1 @@\n-old\n+new\n"
        )
        previews = [
            ActivityPreview("Worker changes", "diff", body, writable_run="worker"),
            ActivityPreview("Preview", "diff", "--- a/z\n+++ b/z\n@@ -1 +1 @@\n-up\n+down\n"),
        ]
        dialog = ActivityPreviewDialog(previews, None, edit_file=self.fail)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        viewer = dialog.diff
        QTest.keyClick(viewer, Qt.Key.Key_F8)
        self.assertEqual(dialog._edit_target(), (1, None))
        QTest.keyClick(viewer, Qt.Key.Key_F7)
        self.assertEqual(dialog._edit_target(), (1, 1))
        QTest.keyClick(viewer, Qt.Key.Key_F8)
        self.assertIn("new mode", viewer.textCursor().selectedText())
        self.assertTrue(dialog.apply_file.isHidden())
        QTest.keyClick(viewer, Qt.Key.Key_F8)
        self.assertEqual(dialog._edit_target(), (3, None))
        QTest.keyClick(viewer, Qt.Key.Key_F8)
        self.assertEqual(dialog._edit_target(), (1, None))
        QTest.keyClick(viewer, Qt.Key.Key_F8, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(dialog._edit_target(), (3, None))
        dialog.selector.setCurrentIndex(1)
        QTest.keyClick(viewer, Qt.Key.Key_F8)
        self.assertIn("+down", viewer.textCursor().selectedText())
        self.assertTrue(dialog.apply_file.isHidden())

    def test_keyboard_steps_between_hunks_across_files_and_resets_on_update_change(self):
        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-🌱\n+🌲\n"
            "@@ -5 +5 @@\n-second\n+updated\n"
            "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -3 +3 @@\n-old\n+new\n"
        )
        from ui_activity_preview import ActivityPreview

        edit = Mock()
        previews = [
            ActivityPreview("Worker changes", "diff", body, writable_run="worker"),
            ActivityPreview("Metadata only", "diff", "diff --git a/a b/a\nold mode 100644\nnew mode 100755"),
        ]
        dialog = ActivityPreviewDialog(previews, None, edit_file=edit)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        viewer = dialog.diff
        viewer.setFocus()
        for file, hunk, text in ((1, 1, "+🌲"), (1, 2, "+updated"), (2, 1, "+new"), (1, 1, "+🌲")):
            QTest.keyClick(viewer, Qt.Key.Key_F7)
            self.assertEqual(dialog._edit_target(), (file, hunk))
            self.assertIn(text, viewer.textCursor().selectedText())
            self.assertTrue(viewer.textCursor().block().text().startswith("@@ "))
            self.assertEqual(dialog.apply_file.text(), "Apply hunk…")
            self.assertTrue(viewer.hasFocus())
        QTest.keyClick(viewer, Qt.Key.Key_F7, Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(dialog._edit_target(), (2, 1))
        QTest.keyClick(viewer, Qt.Key.Key_F7, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(dialog._edit_target(), (2, 1))
        dialog.selector.setCurrentIndex(1)
        QTest.keyClick(viewer, Qt.Key.Key_F7)
        self.assertFalse(viewer.textCursor().hasSelection())
        self.assertTrue(dialog.apply_file.isHidden())
        edit.assert_not_called()

    def test_double_click_and_enter_select_indexed_changes_without_saving(self):
        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-🌱\n+🌲\n"
            "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -1 +1 @@\n--- old\n+++ new\n"
        )
        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + body,
            "read_only": False, "run": "fixture", "diff_status": "success",
        }]
        dialog = ActivityPreviewDialog(activity_previews(messages, {}), None, edit_file=self.fail)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        viewer = dialog.diff
        cursor = viewer.textCursor()
        cursor.setPosition(dialog.files.itemData(2)[0])
        point = viewer.cursorRect(cursor).center()
        QTest.mouseDClick(viewer.viewport(), Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(dialog._edit_target(), (2, None))
        self.assertEqual(dialog.apply_file.text(), "Apply file…")
        self.assertTrue(dialog.apply_file.isVisible())
        self.assertNotIn("🌱", viewer.textCursor().selectedText())
        self.assertIn("File diff (+1, −1)", dialog.notice.text())

        cursor.setPosition(dialog.passages.itemData(2)[0])
        viewer.setTextCursor(cursor)
        QTest.keyClick(viewer, Qt.Key.Key_Return)
        self.assertEqual(dialog._edit_target(), (2, 1))
        self.assertEqual(dialog.revert_file.text(), "Revert hunk…")
        self.assertIn("+++ new", viewer.textCursor().selectedText())
        self.assertIn("Hunk diff (+1, −1)", dialog.notice.text())

        cursor.setPosition(viewer.document().find("--- old").selectionStart())
        viewer.setTextCursor(cursor)
        QTest.keyClick(viewer, Qt.Key.Key_Enter)
        self.assertEqual(dialog._edit_target(), (0, None))
        self.assertTrue(dialog.apply_file.isHidden())
        self.assertNotIn("diff (+", dialog.notice.text())
        self.assertTrue(dialog.isVisible())

    def test_unsupported_sections_stay_quotable_without_offering_edits(self):
        body = (
            "diff --git a/image.png b/image.png\nBinary files a/image.png and b/image.png differ\n"
            "diff --git a/note b/note\n--- a/note\n+++ b/note\n@@ -1 +1 @@\n-old\n+new\n"
            "diff --git a/cut b/cut\n--- a/cut\n+++ b/cut\n@@ -1 +1 @@\n-one\n+two\n"
            "@@ -5 +5 @@\n-missing replacement\n"
        )
        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + body,
            "read_only": False, "run": "fixture", "diff_status": "success",
        }]
        edit = Mock()
        read = Mock()
        quote = Mock()
        dialog = ActivityPreviewDialog(
            activity_previews(messages, {}), None, edit_file=edit, read_file=read, add_quote=quote,
        )
        self.addCleanup(dialog.close)
        for selector, index in ((dialog.files, 1), (dialog.passages, 2), (dialog.passages, 3), (dialog.files, 3)):
            with self.subTest(selector=selector.accessibleName(), index=index):
                selector.setCurrentIndex(index)
                selector.activated.emit(index)
                self.assertTrue(dialog.apply_file.isHidden())
                self.assertTrue(dialog.revert_file.isHidden())
                self.assertTrue(dialog.whole_file.isHidden())
                self.assertIn("Preview only", dialog.notice.text())
                self.assertTrue(dialog.quote_button.isEnabled())
                dialog._edit(False)
                dialog._edit(True)
                dialog.files.setCurrentIndex(2)
                dialog.files.activated.emit(2)
                self.assertFalse(dialog.apply_file.isHidden())
                self.assertFalse(dialog.revert_file.isHidden())
                self.assertNotIn("Preview only", dialog.notice.text())
        dialog.files.setCurrentIndex(1)
        dialog.files.activated.emit(1)
        dialog.quote_button.click()
        quote.assert_called_once()
        self.assertIn("> Binary files", quote.call_args.args[1])
        read.assert_not_called()
        edit.assert_not_called()

    def test_create_and_delete_consent_discloses_abbreviated_blob_checks(self):
        from test_diff_edit import EMPTY, NEW_FILE

        unindexed = NEW_FILE.replace("index 0000000..0bfc124\n", "")
        for body, content, abbreviated in (
            (EMPTY, b"", True),
            (NEW_FILE, b"first\nsecond", True),
            (unindexed, b"first\nsecond", False),
        ):
            for reverse in (False, True):
                with self.subTest(empty=not content, abbreviated=abbreviated, reverse=reverse):
                    edit = plan_edit(selected_section(body, 1), content if reverse else b"", reverse)
                    review = DiffReview(edit, "", "chat", "run", 1)
                    dialog = DiffEditDialog(None, reverse, lambda _: review, self.fail, origin="Worker 1")
                    self.addCleanup(dialog.close)
                    dialog.show()
                    for _ in range(100):
                        if dialog.consent.isEnabled():
                            break
                        QTest.qWait(10)
                    self.assertTrue(dialog.consent.isEnabled())
                    warning = "Only the supplied digits were verified."
                    self.assertEqual(warning in dialog.consequence.text(), abbreviated)
                    self.assertEqual(warning in dialog.consent.accessibleDescription(), abbreviated)
                    self.assertFalse(dialog.commit.isEnabled())
                    dialog.reject()

    def test_mixed_move_consent_discloses_both_steps_and_excluded_mode(self):
        from test_diff_edit import MIXED_MOVE, SHORT_MIXED_MOVE

        for body, reverse, text in (
            (MIXED_MOVE, False, b"original\n"),
            (MIXED_MOVE, True, b"updated\n"),
            (SHORT_MIXED_MOVE, False, b"original\n"),
            (SHORT_MIXED_MOVE, True, b"updated\n"),
        ):
            edit = plan_edit(selected_section(body, 1), b"common unchanged line\n" + text, reverse)
            review = DiffReview(edit, "", "chat", "run", 1)
            dialog = DiffEditDialog(None, reverse, lambda _: review, lambda: self.fail, origin="Worker 2")
            self.addCleanup(dialog.close)
            dialog.show()
            for _ in range(100):
                if dialog.consent.isEnabled():
                    break
                QTest.qWait(10)
            self.assertTrue(dialog.consent.isEnabled())
            self.assertIn(f"Move {edit.path} to {edit.destination}", dialog.status.toPlainText())
            self.assertIn("moves first, then writes", dialog.consequence.text())
            self.assertEqual("abbreviated IDs" in dialog.consequence.text(), body == SHORT_MIXED_MOVE)
            self.assertIn("100644 → 100755", dialog.consequence.text())
            self.assertIn("Leave permissions unchanged", dialog.consent.text())
            dialog.show_result.click()
            self.assertTrue(dialog.result_preview.isVisible())
            self.assertEqual(dialog.result_preview.text.toPlainText().encode(), edit.result)
            self.assertFalse(dialog.commit.isEnabled())
            dialog.reject()

    def test_whole_file_changes_never_offer_a_partial_write(self):
        from test_diff_edit import DELETED_FILE, MIXED_MOVE, MOVE_EDIT, NEW_FILE, QUOTED_MOVE

        prefix = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-a\n+b\n"
        for body in (MOVE_EDIT, QUOTED_MOVE, MIXED_MOVE, NEW_FILE, DELETED_FILE):
            with self.subTest(header=body.splitlines()[0]):
                messages = [{
                    "role": "tool", "provider": "codex", "text": "Diff update\n" + prefix + body,
                    "read_only": False, "run": "fixture", "diff_status": "success",
                }]
                requests = []

                def record(preview, number, reverse, hunk):
                    requests.append((number, reverse, hunk))
                    raise ValueError("Stop before reading the workspace")

                dialog = ActivityPreviewDialog(activity_previews(messages, {}), None, edit_file=record)
                self.addCleanup(dialog.close)
                dialog.passages.setCurrentIndex(2)
                dialog.passages.activated.emit(2)
                self.assertFalse(dialog.whole_file.isHidden())
                self.assertTrue(dialog.apply_file.isHidden())
                self.assertTrue(dialog.revert_file.isHidden())
                dialog._edit(False)
                dialog._edit(True)
                dialog.whole_file.click()
                self.assertEqual(requests, [])
                self.assertEqual(dialog._edit_target(), (2, None))
                self.assertEqual(dialog.passages.currentIndex(), 0)
                self.assertTrue(dialog.whole_file.isHidden())
                self.assertFalse(dialog.apply_file.isHidden())
                self.assertFalse(dialog.revert_file.isHidden())
                if body == MIXED_MOVE:
                    self.assertIn("Permissions stay unchanged", dialog.notice.text())
                    self.assertEqual(dialog.apply_file.text(), "Apply move and text…")
                    self.assertEqual(dialog.revert_file.text(), "Revert move and text…")
                dialog.apply_file.click()
                dialog.revert_file.click()
                self.assertEqual(requests, [(2, False, None), (2, True, None)])

    def test_narrow_whole_file_review_returns_to_original_hunk_without_consent(self):
        body = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n"
            "@@ -3 +3 @@\n-z\n+w\n"
        )
        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + body,
            "read_only": False, "run": "fixture", "diff_status": "success",
        }]
        section = selected_section(body, 1)
        for reverse, content in ((False, b"x\nkeep\nz\n"), (True, b"y\nkeep\nw\n")):
            with self.subTest(reverse=reverse):
                calls = []

                def prepare_edit(preview, number, direction, hunk):
                    calls.append((number, direction, hunk))
                    edit = plan_edit(section, content, direction, hunk=hunk)
                    review = DiffReview(edit, "", "chat", "fixture", number, hunk)
                    return lambda _: review, self.fail

                preview = ActivityPreviewDialog(activity_previews(messages, {}), None, edit_file=prepare_edit)
                self.addCleanup(preview.close)
                preview.show()
                preview.files.setCurrentIndex(1)

                def inspect(dialog):
                    dialog.resize(420, 500)
                    dialog.show()
                    for _ in range(100):
                        if dialog.consent.isEnabled():
                            break
                        QTest.qWait(10)
                    self.assertTrue(dialog.consent.isEnabled())
                    self.assertFalse(dialog.consent.isChecked())
                    if dialog.review.hunk is None:
                        dialog.consent.click()
                        dialog.select_hunk.pressed.emit()
                        dialog.jump.activated.emit(2)
                        dialog.select_hunk.clicked.emit()
                        self.assertTrue(dialog.isVisible())
                        self.assertEqual(dialog.select_hunk.text(), "Select hunk 2")
                        self.assertTrue(dialog.rect().contains(dialog.select_hunk.geometry()))
                        dialog.select_hunk.click()
                        self.assertFalse(dialog.consent.isChecked())
                        self.assertFalse(dialog.commit.isEnabled())
                    else:
                        self.assertEqual(dialog.review.hunk, 2)
                        self.assertTrue(dialog.review.edit.result.startswith(b"external change\n"))
                        self.assertTrue(dialog.select_hunk.isHidden())
                        self.assertNotIn("@@ -1", dialog.review.edit.preview)
                        dialog.reject()
                    return dialog.result()

                with patch.object(DiffEditDialog, "exec", inspect):
                    preview._edit(reverse)
                    self.assertEqual(calls, [(1, reverse, None)])
                    self.assertEqual(preview._edit_target(), (1, 2))
                    content = b"external change\n" + content.split(b"\n", 1)[1]
                    preview._edit(reverse)
                    self.assertEqual(calls[-1], (1, reverse, 2))
                preview.hide()
    def test_move_hunk_is_quote_only(self):
        from test_diff_edit import MOVE_EDIT

        messages = [{
            "role": "tool", "provider": "codex", "text": "Diff update\n" + MOVE_EDIT,
            "read_only": False, "run": "fixture", "diff_status": "success",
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
            "read_only": False, "run": "fixture", "diff_status": "success",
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

    def test_hunk_comparison_switches_paths_without_reusing_reads_or_snapshots(self):
        from test_diff_edit import MOVE_EDIT, WORKSPACE_EDIT

        reads = []

        def read(path, index, version):
            pending = Future()
            reads.append((path, index, version, pending))
            return pending

        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + WORKSPACE_EDIT + MOVE_EDIT},
        ], {})
        dialog = ActivityPreviewDialog(
            previews, None, workspace=Path.cwd() / "project", read_file=read, check_file=lambda preview: None,
        )
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.diff.setFocus()
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        view = dialog.comparison
        self.assertTrue(view.isVisible())
        self.assertEqual(view.side.currentText(), "Reported path")
        self.assertEqual(view.path.text(), "project/note.txt")
        self.assertEqual(reads, [])
        view.open_button.click()
        view.side.setCurrentIndex(1)
        self.assertEqual(view.path.text(), "note.txt")
        self.assertEqual(len(reads), 1)
        view.open_button.click()
        self.assertEqual(reads[0][:3], ("project/note.txt", 0, None))
        self.assertEqual(reads[1][:3], ("note.txt", 0, None))
        reads[0][3].set_result(WorkspacePage("late", 0, 1, (1,)))
        view._finish()
        self.assertEqual(view.text.toPlainText(), "")
        reads[1][3].set_result(WorkspacePage("selected", 0, 2, (2,)))
        view._finish()
        self.assertEqual(view.text.toPlainText(), "selected")
        self.assertTrue(view.next_page.isVisible())
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertEqual(view.path.text(), "dst.txt")
        self.assertEqual(view.side.currentText(), "Destination")
        self.assertTrue(view.next_page.isHidden())
        self.assertEqual(view.text.toPlainText(), "")
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertEqual(view.path.text(), "project/note.txt")
        self.assertEqual(len(reads), 2)
        view.select(WORKSPACE_EDIT.replace("index ", "invalid "))
        self.assertTrue(view.side.isHidden())
        self.assertEqual(view.path.text(), "project/note.txt")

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

    def test_hunk_shortcuts_follow_selection_and_reuse_only_the_open_snapshot(self):
        patch = (
            "diff --git a/a b/a\n--- a/a\n+++ b/a\n"
            "@@ -1 +1,2 @@\n-one\n+first\n+extra\n"
            "@@ -4 +5 @@\n-four\n+last\n"
            "@@ -7,0 +9 @@\n+added\n"
            "@@ -10 +11,0 @@\n-deleted"
        )
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch},
        ], {})
        read = Mock(side_effect=lambda *args, **kwargs: Future())
        dialog = ActivityPreviewDialog(previews, None, read_file=read, check_file=lambda _: None)
        self.addCleanup(dialog.close)
        dialog.show()
        view = dialog.comparison
        QTest.keyClick(dialog.diff, Qt.Key.Key_F8)
        read.assert_not_called()
        view.open_button.click()
        view.pending.set_result(WorkspacePage("first\nextra\n2\n3\nlast", 0, 1, (42,)))
        view._finish()
        self.assertTrue(view.old_line.isHidden())
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertTrue(view.old_line.isVisible())
        self.assertEqual(view.old_line.text(), "Hunk L1")
        self.assertTrue(view.new_line.isHidden())
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertEqual(view.old_line.text(), "Old L4")
        self.assertEqual(view.new_line.text(), "New L5")
        self.assertEqual(read.call_count, 1)
        view.new_line.click()
        read.assert_called_with("a", None, (42,), line=5)
        self.assertTrue(view.old_line.isHidden())
        view.pending.set_result(WorkspacePage("first\nextra\n2\n3\nlast", 0, 1, (42,), 5, 16))
        view._finish()
        self.assertEqual(view.text.textCursor().block().text(), "last")
        highlight, = view.text.extraSelections()
        self.assertTrue(highlight.format.property(QTextFormat.Property.FullWidthSelection))
        self.assertEqual(highlight.cursor.position(), view.text.textCursor().position())
        self.assertFalse(view.text.textCursor().hasSelection())
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertTrue(view.old_line.isHidden())
        self.assertEqual(view.new_line.text(), "New L9")
        QTest.keyClick(dialog.diff, Qt.Key.Key_F7)
        self.assertTrue(view.new_line.isHidden())
        self.assertEqual(view.old_line.text(), "Old L10")
        view.old_line.click()
        read.assert_called_with("a", None, (42,), line=10)
        view.pending.set_exception(ValueError("The workspace file changed."))
        view._finish()
        self.assertIn("file changed", view.status.text())
        self.assertTrue(view.old_line.isHidden())
        self.assertFalse(view.text.toPlainText())
        self.assertEqual(view.text.extraSelections(), [])

    def test_workspace_line_jump_positions_keyboard_cursor_after_emoji_and_crlf(self):
        patch = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -2 +2 @@\n-x\n+y"
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch},
        ], {})
        requests = []

        def read(path, index, version, *, line=None):
            requests.append((path, index, version, line))
            pending = Future()
            pending.set_result(WorkspacePage("🌲\r\nx", 0, 1, (42,), line, 3 if line else 0))
            return pending

        dialog = ActivityPreviewDialog(previews, None, read_file=read, check_file=lambda _: None)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.files.setCurrentIndex(1)
        view = dialog.comparison
        view.open_button.click()
        view._finish()
        self.assertFalse(view.jump.isHidden())
        for invalid in ("L", "L-2", "L0", "L²", "L99999999"):
            view.jump.setText(invalid)
            QTest.keyClick(view.jump, Qt.Key.Key_Return)
            self.assertIn("L42", view.status.text())
        self.assertEqual(len(requests), 1)
        view.jump.setText("l2")
        QTest.keyClick(view.jump, Qt.Key.Key_Return)
        view._finish()
        self.assertEqual(requests[-1], ("a", None, (42,), 2))
        self.assertEqual(view.text.textCursor().block().text(), "x")
        self.assertEqual(view.text.textCursor().positionInBlock(), 0)
        self.assertIn("Line 2", view.status.text())
        self.assertEqual(dialog.diff.toPlainText(), patch)

    def test_file_find_repeats_without_selecting_and_discards_pending_matches_on_reset(self):
        patch = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -2 +2 @@\n-x\n+y"
        previews = activity_previews([
            {"role": "tool", "provider": "codex", "text": "Diff update\n" + patch},
        ], {})
        read = Mock(side_effect=lambda *args, **kwargs: Future())
        dialog = ActivityPreviewDialog(previews, None, read_file=read, check_file=lambda _: None)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.files.setCurrentIndex(1)
        view = dialog.comparison
        view.open_button.click()
        view.pending.set_result(WorkspacePage("first", 0, 2, (42,)))
        view._finish()
        view.jump.setText("/🌲x")
        QTest.keyClick(view.jump, Qt.Key.Key_Return)
        read.assert_called_with("a", None, (42,), find="🌲x", after=-1)
        result = WorkspacePage("🌲\r\n🌲x", 1, 2, (42,), 12, 3, "🌲x", 32774)
        view.pending.set_result(result)
        view._finish()
        highlight, = view.text.extraSelections()
        self.assertEqual(highlight.cursor.selectedText(), "🌲x")
        self.assertFalse(view.text.textCursor().hasSelection())
        self.assertIn("Line 12", view.status.text())
        QTest.keyClick(view.jump, Qt.Key.Key_Return)
        read.assert_called_with("a", None, (42,), find="🌲x", after=32774)
        view.pending.set_result(result)
        view._finish()
        view.jump.setText("/absent")
        QTest.keyClick(view.jump, Qt.Key.Key_Return)
        read.assert_called_with("a", None, (42,), find="absent", after=-1)
        view.pending.set_result(None)
        view._finish()
        self.assertIn("No match", view.status.text())
        self.assertEqual(view.text.extraSelections(), [])
        self.assertEqual(view.jump.text(), "/absent")
        self.assertTrue(view.previous.isEnabled())
        view.jump.setText("/🌲x")
        QTest.keyClick(view.jump, Qt.Key.Key_Return)
        pending = view.pending
        view.reset()
        pending.set_result(result)
        view._finish()
        self.assertIsNone(view.search_origin)
        self.assertEqual(view.jump.text(), "")
        self.assertEqual(view.text.toPlainText(), "")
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
