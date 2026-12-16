"""Check request identity, scope, and expiry across live Activity updates."""

import sqlite3
import unittest
from unittest.mock import patch

from test_ui_surfaces import QApplication, FakeBackend, QTest, Qt, create_window
from ui_approval import ApprovalDialog
from ui_common import worker_scope


class ApprovalDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.cid = self.backend.create()
        self.run = self.backend.add_run(
            self.cid,
            status="approval",
            approval_id="once",
            approval_text="Apply changes once\n\nupdate example.txt\n+<b>literal</b>",
            approval_kind="workspace_change",
            denial_ends_turn=True,
        )
        self.chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(self.chat.deleteLater)
        self.addCleanup(self.chat.close)
        self.chat.show()
        self.app.processEvents()

    def review(self, interact):
        with patch.object(ApprovalDialog, "exec", new=interact):
            panel = self.chat.run_panel
            panel.open_request(panel._request_key(panel._selected_run()))
        return [call for call in self.backend.calls if call[0] == "decide"]

    def test_transcript_reviews_its_own_patch_even_when_a_sibling_has_the_same_id(self):
        self.run.update(parent="lead", worker_number=1)
        self.chat.refresh()
        self.chat._open_run_transcript(self.run["id"])
        transcript = self.chat._run_transcript
        sibling = self.backend.add_run(
            self.cid, parent="lead", worker_number=2, status="approval",
            approval_id="once", approval_text="Sibling change",
        )
        self.chat.refresh()
        self.assertEqual(self.chat.run_panel.selected_run_id(), sibling["id"])
        reviewed = []

        def allow(dialog):
            reviewed.append((dialog.run_id, dialog.details.toPlainText()))
            return ApprovalDialog.DialogCode.Accepted

        with patch.object(ApprovalDialog, "exec", new=allow):
            transcript.request_button.click()
        self.assertEqual(reviewed, [(self.run["id"], self.run["approval_text"])])
        self.assertEqual(self.backend.calls, [("decide", self.run["id"], "once", True)])
        self.assertTrue(transcript.isVisible())

    def test_approval_exposes_nonprinting_characters_until_expiry(self):
        self.run["approval_text"] = "a\r\nb\u00a0c\\d\U000E0001"
        self.chat.refresh()

        def inspect(dialog):
            dialog.show()
            self.assertTrue(dialog.character_notice.isVisible())
            self.assertEqual(dialog.details.toPlainText(), "a\\u000D\n" + r"b\u00A0c\\d\U000E0001")
            dialog.expire()
            self.assertTrue(dialog.character_notice.isHidden())
            self.assertFalse(dialog.details.toPlainText())
            return dialog.result()

        self.assertEqual(self.review(inspect), [])

    def test_tab_reaches_each_decision_and_enter_still_defers(self):
        def inspect(dialog):
            dialog.show()
            self.assertTrue(dialog.character_notice.isHidden())
            dialog.details.setFocus()
            for action in (dialog.later, dialog.deny, dialog.allow):
                QTest.keyClick(dialog.focusWidget(), Qt.Key.Key_Tab)
                self.assertIs(dialog.focusWidget(), action)
            self.assertTrue(dialog.later.isDefault())
            QTest.keyClick(dialog.allow, Qt.Key.Key_Return)
            self.assertFalse(dialog.isVisible())
            return dialog.result()

        self.assertEqual(self.review(inspect), [])

    def test_long_worker_request_keeps_scope_and_decisions_inside_the_dialog(self):
        self.run.update(parent="a" * 32, worker_number=2, approval_id="x" * 512)
        dialog = ApprovalDialog("Codex", self.cid, "W" * 200, self.run, self.chat)
        self.addCleanup(dialog.close)
        dialog.resize(440, 500)
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.width(), 440)
        self.assertTrue(dialog.source.toPlainText().startswith("Codex · Worker 2"))
        self.assertIn("Parent run " + self.run["parent"], dialog.origin.toPlainText())
        self.assertTrue(dialog.origin.toPlainText().endswith(self.run["approval_id"]))
        dialog.source.setFocus()
        QTest.keyClick(dialog.source, Qt.Key.Key_Tab)
        self.assertIs(dialog.focusWidget(), dialog.origin)
        QTest.keyClick(dialog.origin, Qt.Key.Key_PageDown)
        self.assertGreater(dialog.origin.verticalScrollBar().value(), 0)
        self.assertEqual(dialog.origin.horizontalScrollBar().maximum(), 0)
        for control in (dialog.details, dialog.later, dialog.deny, dialog.allow):
            self.assertTrue(dialog.rect().contains(control.geometry()))
        dialog.expire()
        self.assertEqual(dialog.origin.toPlainText(), "")
        self.assertFalse(dialog.allow.isEnabled())

    def test_another_request_cannot_redirect_review(self):
        def allow(dialog):
            self.assertEqual(dialog.heading.text(), "Apply workspace changes once")
            self.assertIn("Fake provider · Lead", dialog.source.toPlainText())
            self.assertIn(self.run["id"], dialog.origin.toPlainText())
            self.assertIn("Deny ends this turn", dialog.notice.text())
            self.assertEqual(dialog.details.toPlainText(), self.run["approval_text"])
            self.assertTrue(dialog.later.isDefault())
            self.backend.add_run(self.cid, status="approval", approval_id="once", approval_text="Another")
            self.chat.refresh()
            self.assertTrue(dialog.allow.isEnabled())
            return ApprovalDialog.DialogCode.Accepted

        self.assertEqual(self.review(allow), [("decide", self.run["id"], "once", True)])

    def test_expired_or_replaced_request_cannot_be_submitted(self):
        original = self.run.copy()
        for change in (
            {"status": "cancelled"},
            {"approval_id": "next"},
            {"status_revision": self.run["status_revision"] + 2},
            {"approval_text": "changed scope"},
            {"approval_kind": "command_execution"},
            {"denial_ends_turn": False},
            {"provider": "peer"},
        ):
            with self.subTest(change=change):
                self.run.update(original)
                self.chat.refresh()

                def expire(dialog):
                    self.run.update(change)
                    self.chat.refresh()
                    self.assertFalse(dialog.allow.isEnabled())
                    self.assertFalse(dialog.deny.isEnabled())
                    self.assertEqual(dialog.details.toPlainText(), "")
                    self.assertEqual(dialog.later.text(), "Close")
                    self.run.update(original)
                    self.chat.refresh()
                    return ApprovalDialog.DialogCode.Accepted

                self.assertEqual(self.review(expire), [])

    def test_failed_refresh_expires_review_until_reopened(self):
        def unavailable(dialog):
            with patch.object(self.backend, "snapshot", side_effect=sqlite3.OperationalError("busy")):
                self.assertFalse(self.chat.refresh())
            self.assertFalse(dialog.deny.isEnabled())
            return ApprovalDialog.DENIED

        self.assertEqual(self.review(unavailable), [])
        self.assertFalse(self.chat.run_panel.review.isEnabled())
        self.chat.refresh()
        self.assertTrue(self.chat.run_panel.review.isEnabled())

    def test_missing_action_can_only_be_denied_or_deferred(self):
        self.run.pop("approval_text")
        self.chat.refresh()

        def attempt_allow(dialog):
            self.assertFalse(dialog.allow.isEnabled())
            self.assertTrue(dialog.deny.isEnabled())
            return ApprovalDialog.DialogCode.Accepted

        self.assertEqual(self.review(attempt_allow), [])
        decisions = self.review(lambda dialog: ApprovalDialog.DENIED)
        self.assertEqual(decisions, [("decide", self.run["id"], "once", False)])

    def test_worker_scope_describes_resolver_access_without_assuming_file_access(self):
        route = {
            "provider": "peer", "provider_name": "Peer provider", "model": "",
            "reasoning": "", "workspace": "/workspace",
        }
        self.assertIn("File access is unspecified", worker_scope(route))
        route["read_only_tools"] = "workspace_read"
        self.assertIn("inspect workspace files", worker_scope(route))
        route["read_only_tools"] = "disabled"
        description = worker_scope(route)
        self.assertIn("Tools are disabled", description)
        self.assertIn("Include the relevant text", description)
        self.assertNotIn("inspect workspace files", description)

    def test_writable_proposal_shows_workspace_access_even_for_a_tool_free_read_only_mode(self):
        self.run.update(
            approval_kind="delegation",
            approval_text="Update the notes.",
            worker_route={
                "provider": "peer", "provider_name": "Peer provider", "model": "", "reasoning": "",
                "workspace": "/workspaces/sample", "read_only_tools": "disabled", "workspace_write": True,
            },
        )
        self.chat.refresh()

        def check_scope(dialog):
            self.assertIsNone(dialog.browse_models)
            self.assertIn("workspace write", dialog.heading.text())
            text = dialog.details.toPlainText()
            self.assertIn("edit the shared workspace", text)
            self.assertIn("inherits no lead approvals", text)
            self.assertNotIn("Tools are disabled", text)
            return ApprovalDialog.DialogCode.Rejected

        self.assertEqual(self.review(check_scope), [])

    def test_capture_changes_cancel_a_held_worker_approval_even_after_switching_back(self):
        self.run.update(
            approval_kind="delegation", approval_text="Check the notes.",
            worker_route={
                "provider": "peer", "provider_name": "Peer provider", "workspace": "/workspaces/sample",
                "model": "reviewed", "reasoning": "high", "workspace_write": True, "can_capture_output": True,
            },
        )
        dialog = ApprovalDialog("Lead", self.cid, "Example", self.run, self.chat)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        accepted = []
        dialog.accepted.connect(lambda: accepted.append(True))
        original = dialog.details.toPlainText()
        for switches in (2, 1):
            QTest.keyPress(dialog.allow, Qt.Key.Key_Space)
            self.assertTrue(dialog.allow.isDown())
            for _ in range(switches):
                dialog.capture_output.click()
            QTest.keyRelease(dialog.allow, Qt.Key.Key_Space)
            self.assertFalse(accepted)
            self.assertTrue(dialog.isVisible())
            if not dialog.capture_output.isChecked():
                self.assertEqual(dialog.details.toPlainText(), original)
        self.assertIn("Capture command output for this worker only", dialog.details.toPlainText())
        self.assertTrue(dialog.details.toPlainText().endswith("Check the notes."))
        QTest.mousePress(dialog.allow, Qt.MouseButton.LeftButton)
        self.assertTrue(dialog.allow.isDown())
        dialog.capture_output.click()
        QTest.mouseRelease(dialog.allow, Qt.MouseButton.LeftButton)
        self.assertFalse(accepted)
        self.assertEqual(dialog.details.toPlainText(), original)
        QTest.keyClick(dialog.allow, Qt.Key.Key_Space)
        self.assertEqual(accepted, [True])

    def test_expired_capture_cannot_restore_the_worker_objective(self):
        self.run.update(
            approval_kind="delegation", approval_text="Private task",
            worker_route={
                "provider": "peer", "provider_name": "Peer provider", "workspace": "/workspaces/sample",
                "model": "", "reasoning": "", "can_capture_output": True,
            },
        )
        dialog = ApprovalDialog("Lead", self.cid, "Example", self.run, self.chat)
        self.addCleanup(dialog.close)
        dialog.capture_output.click()
        self.assertIn("Private task", dialog.details.toPlainText())
        dialog.expire()
        self.assertFalse(dialog.capture_output.isChecked())
        self.assertFalse(dialog.capture_output.isEnabled())
        self.assertFalse(dialog.allow.isEnabled())
        self.assertEqual(dialog.details.toPlainText(), "")

    def test_proposed_worker_shows_scope_and_expires_on_route_change(self):
        self.run.update(
            approval_kind="delegation",
            approval_text="Check <draft> only.",
            denial_ends_turn=False,
            worker_route={
                "provider": "peer", "provider_name": "Peer provider",
                "model": "selected-model", "reasoning": "high", "workspace": "/workspaces/sample",
                "read_only_tools": "disabled",
            },
        )
        self.chat.refresh()

        def change_worker(dialog):
            text = dialog.details.toPlainText()
            self.assertIn("Peer provider (peer)", text)
            self.assertIn("selected-model", text)
            self.assertIn("Reasoning: high", text)
            self.assertIn("/workspaces/sample", text)
            self.assertIn("Read-only", text)
            self.assertIn("Only the objective", text)
            self.assertIn("Tools are disabled", text)
            self.assertIn("Text reply in this chat", text)
            self.assertTrue(text.endswith("Check <draft> only."))
            self.run["worker_route"]["model"] = "new-model"
            self.chat.refresh()
            self.assertFalse(dialog.allow.isEnabled())
            return ApprovalDialog.DialogCode.Accepted

        self.assertEqual(self.review(change_worker), [])

    def test_expiring_a_proposal_closes_effort_only_settings_and_discards_changes(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QComboBox, QLineEdit

        self.backend.edit(self.cid, both=True)
        peer = self.backend.state["providers"][1]
        peer["capabilities"].append("reasoning")
        peer["reasoning_efforts"] = ["medium", "high"]
        self.run.update(
            approval_kind="delegation", approval_text="Inspect only", denial_ends_turn=False,
            worker_route={
                "provider": "peer", "provider_name": "Peer provider",
                "model": "", "reasoning": "medium", "workspace": "/workspaces/sample",
            },
        )
        self.chat.refresh()
        errors = []

        def expire():
            editor = self.app.activeModalWidget()
            try:
                self.assertIsNone(editor.findChild(QLineEdit, "workerModel"))
                effort = editor.findChild(QComboBox, "workerReasoning")
                self.assertEqual([effort.itemData(i) for i in range(effort.count())], ["", "medium", "high"])
                self.assertEqual(effort.currentData(), "medium")
                effort.setCurrentIndex(2)
                self.run["status_revision"] += 2
                self.chat.refresh()
                self.assertFalse(editor.isVisible())
            except Exception as error:
                errors.append(error)
                editor.reject()

        def change_worker(dialog):
            self.assertIsNotNone(dialog.browse_models)
            QTimer.singleShot(0, expire)
            dialog.browse_models.click()
            if errors:
                raise errors[0]
            self.assertFalse(dialog.allow.isEnabled())
            self.assertFalse(dialog.browse_models.isEnabled())
            self.assertIsNone(dialog.worker_settings)
            self.assertEqual(dialog.details.toPlainText(), "")
            return ApprovalDialog.DialogCode.Accepted

        self.assertEqual(self.review(change_worker), [])
        self.assertFalse(self.backend.inspections)

    def test_expired_proposal_cancels_open_worker_model_lookup(self):
        from PySide6.QtCore import QTimer

        self.backend.edit(self.cid, both=True)
        peer = self.backend.state["providers"][1]
        peer["inspect"] = ["models"]
        peer["capabilities"].append("model")
        self.run.update(
            approval_kind="delegation", approval_text="Inspect only", denial_ends_turn=False,
            worker_route={
                "provider": "peer", "provider_name": "Peer provider",
                "model": "", "reasoning": "", "workspace": "/workspaces/sample",
            },
        )
        self.chat.refresh()
        closed = []

        def expire():
            picker = self.app.activeModalWidget()
            self.run["status_revision"] += 2
            self.chat.refresh()
            closed.append(not picker.isVisible())
            if picker.isVisible():
                picker.reject()

        def change_worker(dialog):
            QTimer.singleShot(0, expire)
            dialog.browse_models.click()
            self.assertEqual(closed, [True])
            self.assertTrue(self.backend.inspections[-1][2].cancelled())
            self.assertFalse(dialog.browse_models.isEnabled())
            self.assertFalse(dialog.allow.isEnabled())
            self.assertIsNone(dialog.worker_settings)
            self.assertEqual(dialog.details.toPlainText(), "")
            return ApprovalDialog.DialogCode.Accepted

        self.assertEqual(self.review(change_worker), [])

    def test_legacy_request_keeps_literal_text_without_inventing_scope(self):
        self.run.pop("approval_kind")
        self.run.pop("denial_ends_turn")
        self.run.update(parent="parent-id", approval_text="Run this command once in /tmp")
        self.chat.refresh()

        def review_later(dialog):
            self.assertEqual(dialog.heading.text(), "Review a one-time request")
            self.assertIn("Worker", dialog.source.toPlainText())
            self.assertIn("Parent run parent-id", dialog.origin.toPlainText())
            self.assertNotIn("Deny ends", dialog.notice.text())
            return ApprovalDialog.DialogCode.Rejected

        self.assertEqual(self.review(review_later), [])
