"""Check the open chat notification lifecycle without a platform tray."""

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

from test_ui_surfaces import FakeBackend
from PySide6.QtWidgets import QApplication

from ui_main import create_window


class NotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.chat_id = self.backend.create()
        self.run = self.backend.add_run(self.chat_id, status="approval", approval_id="private")
        self.chat = create_window(self.backend, "chat", self.chat_id)
        self.addCleanup(self.chat.close)
        self.chat.show()
        self.app.processEvents()
        tray_patch = patch("ui_notifications.QSystemTrayIcon")
        self.tray_type = tray_patch.start()
        self.addCleanup(tray_patch.stop)
        self.tray = self.tray_type.return_value
        self.tray.isVisible.side_effect = lambda: self.chat.notify_action.isChecked()

    def test_enable_seeds_pending_and_only_new_questions_or_decisions_alert(self):
        self.chat.refresh()
        self.tray_type.assert_not_called()
        self.chat.notify_action.trigger()
        self.chat.refresh()
        self.tray.showMessage.assert_not_called()
        self.run.update(approval_id="more private")
        self.chat.refresh()
        self.run.update(status="question", question_id="secret", question_text="secret text")
        self.chat.refresh()
        self.chat.refresh()
        request = call("Dockpipe Agents", "Open Agents to review a pending request.")
        self.assertEqual(self.tray.showMessage.call_args_list, [request, request])

    def test_reused_request_id_alerts_once_per_worker_revision(self):
        worker = self.backend.add_run(
            self.chat_id, parent=self.run["id"], status="question",
            question_id="reused", question_text="Private question",
        )
        self.chat.notify_action.trigger()
        self.chat.refresh()
        self.tray.showMessage.assert_not_called()

        # The worker resumed and asked another question between refreshes.
        worker.update(status_revision=2, question_text="Replacement question")
        self.chat.refresh()
        self.chat.refresh()
        self.tray.showMessage.assert_called_once_with(
            "Dockpipe Agents", "Open Agents to review a pending request."
        )

        self.run.update(status_revision=2)
        self.chat.refresh()
        self.chat.refresh()
        self.assertEqual(self.tray.showMessage.call_count, 2)

    def test_incomplete_question_waits_for_an_actionable_request(self):
        self.chat.notify_action.trigger()
        self.run.update(status="question", question_id="")
        self.chat.refresh()
        self.tray.showMessage.assert_not_called()
        self.run.update(question_id="available")
        self.chat.refresh()
        self.tray.showMessage.assert_called_once_with(
            "Dockpipe Agents", "Open Agents to review a pending request."
        )

    def test_short_runs_between_refreshes_coalesce_and_skip_pre_enable_activity(self):
        from backend import Backend

        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "project"
            workspace.mkdir()
            with closing(Backend(workspace, root / "state", {})) as backend:
                cid = backend.create()
                with closing(create_window(backend, "chat", cid)) as chat:
                    chat.show()
                    self.app.processEvents()
                    self.tray.isVisible.side_effect = lambda: chat.notify_action.isChecked()
                    with backend.db:
                        earlier = backend.add_run(cid, "fake", "Earlier")
                        backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (earlier,))
                    chat.notify_action.trigger()
                    chat.refresh()
                    self.tray.showMessage.assert_not_called()

                    with backend.db:
                        for index in range(101):
                            run = backend.add_run(cid, "fake", f"Private objective {index}")
                            backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (run,))
                    chat.refresh()
                    chat.refresh()
                    self.assertEqual(len(chat._snapshot["runs"]), 100)
                    self.assertEqual(chat._snapshot["run_end_revision"], 102)
                    self.tray.showMessage.assert_called_once_with(
                        "Dockpipe Agents", "A run ended. Open Agents to check the result."
                    )

            with closing(Backend(workspace, root / "state", {})) as reopened:
                self.assertEqual(reopened.snapshot()["run_end_revision"], 0)

    def test_rolled_back_completion_and_nonterminal_transitions_do_not_count(self):
        from backend import Backend

        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "project"
            workspace.mkdir()
            with closing(Backend(workspace, root / "state", {})) as backend:
                cid = backend.create()
                with backend.db:
                    run = backend.add_run(cid, "fake", "Private objective")
                    backend.db.execute("UPDATE runs SET status='question' WHERE id=?", (run,))
                    backend.db.execute("UPDATE runs SET status='cancelling' WHERE id=?", (run,))
                backend.db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (run,))
                backend.db.rollback()
                self.assertEqual(backend.snapshot()["run_end_revision"], 0)

                with backend.db:
                    backend.db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (run,))
                    backend.db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (run,))
                self.assertEqual(backend.snapshot()["run_end_revision"], 1)

    def test_unavailable_baseline_leaves_notifications_disabled(self):
        with patch.object(self.backend, "snapshot", side_effect=ValueError("History unavailable")):
            with patch.object(self.chat, "_show_error") as error:
                self.chat.notify_action.trigger()
                error.assert_called_once_with("History unavailable")
        self.assertFalse(self.chat.notify_action.isChecked())
        self.tray_type.assert_not_called()

    def test_limit_alert_once_even_when_run_ends_in_same_refresh(self):
        self.chat.notify_action.trigger()
        self.run.update(status="failure", rate_limit_reached=True)
        self.chat.refresh()
        self.chat.refresh()
        self.tray.showMessage.assert_called_once_with(
            "Dockpipe Agents", "Provider reported an account limit. Open Agents for details."
        )

    def test_finish_once_and_do_not_infer_completion_from_disappearance(self):
        self.chat.notify_action.trigger()
        other = self.backend.add_run(self.chat_id)
        self.chat.refresh()
        self.backend.state["runs"].remove(other)
        self.chat.refresh()
        self.tray.showMessage.assert_not_called()
        self.run.update(status="failure")
        self.chat.refresh()
        self.chat.refresh()
        self.tray.showMessage.assert_called_once_with(
            "Dockpipe Agents", "A run ended. Open Agents to check the result."
        )

    def test_requests_win_over_simultaneous_completion_and_hide_resets(self):
        self.chat.notify_action.trigger()
        self.run.update(status="success")
        self.backend.add_run(self.chat_id, status="approval", approval_id="new")
        self.chat.refresh()
        self.tray.showMessage.assert_called_once_with(
            "Dockpipe Agents", "Open Agents to review a pending request."
        )
        self.chat.hide()
        self.tray.hide.assert_called_once()
        self.assertFalse(self.chat.notify_action.isChecked())
        self.assertFalse(self.chat._poll.isActive())

    def test_unsupported_tray_and_lost_message_support(self):
        self.tray_type.isSystemTrayAvailable.return_value = False
        with patch.object(self.chat, "_show_error") as error:
            self.chat.notify_action.trigger()
            error.assert_called_once()
        self.assertFalse(self.chat.notify_action.isChecked())
        self.tray_type.assert_not_called()
        self.tray_type.isSystemTrayAvailable.return_value = True
        self.chat.notify_action.trigger()
        self.tray_type.supportsMessages.return_value = False
        self.run.update(status="success")
        self.chat.refresh()
        self.tray_type.supportsMessages.return_value = True
        self.chat.refresh()
        self.tray.showMessage.assert_not_called()
        self.chat.notify_action.trigger()
        self.tray.hide.assert_called_once()
