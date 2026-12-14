"""Check request identity, scope, and expiry across live Activity updates."""

import sqlite3
import unittest
from unittest.mock import patch

from test_ui_surfaces import QApplication, FakeBackend, create_window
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

    def test_another_request_cannot_redirect_review(self):
        def allow(dialog):
            self.assertEqual(dialog.heading.text(), "Apply workspace changes once")
            self.assertIn("Fake provider · Lead", dialog.source.text())
            self.assertIn(self.run["id"], dialog.origin.text())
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
            self.assertIn("workspace write", dialog.heading.text())
            text = dialog.details.toPlainText()
            self.assertIn("edit the shared workspace", text)
            self.assertIn("inherits no lead approvals", text)
            self.assertNotIn("Tools are disabled", text)
            return ApprovalDialog.DialogCode.Rejected

        self.assertEqual(self.review(check_scope), [])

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

    def test_legacy_request_keeps_literal_text_without_inventing_scope(self):
        self.run.pop("approval_kind")
        self.run.pop("denial_ends_turn")
        self.run.update(parent="parent-id", approval_text="Run this command once in /tmp")
        self.chat.refresh()

        def review_later(dialog):
            self.assertEqual(dialog.heading.text(), "Review a one-time request")
            self.assertIn("Worker", dialog.source.text())
            self.assertIn("Parent run parent-id", dialog.origin.text())
            self.assertNotIn("Deny ends", dialog.notice.text())
            return ApprovalDialog.DialogCode.Rejected

        self.assertEqual(self.review(review_later), [])
