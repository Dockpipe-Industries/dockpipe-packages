"""Verify explicit recovery when a provider drops capabilities."""

from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_ui_surfaces import QApplication, create_window

from backend import Backend
from providers import Provider


class SavedSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        adapter = Path(__file__).with_name("worker.py").resolve()
        self.providers = {
            "claude": Provider("claude", "Claude", ("model", "reasoning"), adapter),
            "peer": Provider("peer", "Peer", ("model", "reasoning"), adapter),
        }
        self.backend = Backend(workspace, root / "state", self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.backend.edit(
            self.cid, lead="claude", draft="Saved draft",
            models={"claude": "previous-model", "peer": "other-model"},
            reasoning={"claude": "medium", "peer": "high"},
        )

    def window(self):
        chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(chat.close)
        chat.show()
        return chat

    def saved(self):
        return next(chat for chat in self.backend.snapshot()["conversations"] if chat["id"] == self.cid)

    def provider_caps(self, capabilities):
        self.providers["claude"] = replace(self.providers["claude"], capabilities=capabilities)

    def test_reset_is_explicit_and_preserves_supported_options_and_draft(self):
        chat = self.window()
        self.assertTrue(chat.send.isEnabled())
        self.assertFalse(chat.reset_unsupported.isVisible())
        chat.composer.setPlainText("Pending draft")
        self.provider_caps(("reasoning",))
        chat.refresh()
        self.assertFalse(chat.model.isVisible())
        self.assertFalse(chat.send.isEnabled())
        self.assertIn("Reset unsupported settings", chat.setup.text())
        self.assertTrue(chat.reset_unsupported.isEnabled())

        with patch.object(chat, "_confirm", return_value=False) as confirm:
            chat.reset_unsupported.trigger()
        self.assertIn("previous-model", confirm.call_args.args[1])
        self.assertNotIn("medium", confirm.call_args.args[1])
        self.assertEqual(self.saved()["models"]["claude"], "previous-model")

        with patch.object(chat, "_confirm", return_value=True):
            chat.reset_unsupported.trigger()
        saved = self.saved()
        self.assertEqual(saved["models"], {"peer": "other-model"})
        self.assertEqual(saved["reasoning"], {"claude": "medium", "peer": "high"})
        self.assertEqual(saved["lead"], "claude")
        self.assertEqual(saved["draft"], "Saved draft")
        self.assertEqual(chat.composer.draft_text(), "Pending draft")
        self.assertFalse(chat.reset_unsupported.isVisible())
        self.assertTrue(chat.send.isEnabled())

        with patch.object(self.backend, "_start") as start:
            chat.send.click()
        start.assert_called_once()
        request = start.call_args.args[0][0][1].request
        self.assertNotIn("model", request)
        self.assertEqual(request["reasoning"], "medium")

    def test_reset_handles_saved_reasoning_without_changing_supported_model(self):
        self.provider_caps(("model",))
        chat = self.window()
        self.assertFalse(chat.reasoning_menu.menuAction().isVisible())
        with patch.object(chat, "_confirm", return_value=True):
            chat.reset_unsupported.trigger()
        saved = self.saved()
        self.assertEqual(saved["models"], {"claude": "previous-model", "peer": "other-model"})
        self.assertEqual(saved["reasoning"], {"peer": "high"})
        self.assertTrue(chat.send.isEnabled())

    def test_capability_restored_during_confirmation_preserves_both_settings(self):
        self.provider_caps(())
        chat = self.window()

        def restore_support(*_):
            self.provider_caps(("reasoning",))
            return True

        with patch.object(chat, "_confirm", side_effect=restore_support):
            chat.reset_unsupported.trigger()
        self.assertIn("capabilities changed", chat.flash.text())
        self.assertEqual(self.saved()["models"]["claude"], "previous-model")
        self.assertEqual(self.saved()["reasoning"]["claude"], "medium")

    def test_bound_codex_settings_cannot_be_reset(self):
        self.providers["codex"] = replace(self.providers["claude"], id="codex", name="Codex", capabilities=())
        self.backend.edit(self.cid, lead="codex", models={"codex": "pinned-model"}, reasoning={"codex": "high"})
        with self.backend.db:
            self.backend.db.execute(
                "INSERT INTO threads (conversation,provider,read_only,thread) VALUES (?,'codex',0,'thread-one')",
                (self.cid,),
            )
        chat = self.window()
        self.assertFalse(chat.reset_unsupported.isVisible())
        self.assertFalse(chat.send.isEnabled())
        self.assertIn("Start a new chat", chat.setup.text())
        with self.assertRaisesRegex(ValueError, "bound Codex"):
            self.backend.reset_unsupported_settings(
                self.cid, "codex", {"models": "pinned-model", "reasoning": "high"},
            )
        self.assertEqual(self.saved()["models"], {"codex": "pinned-model"})
        self.assertEqual(self.saved()["reasoning"], {"codex": "high"})
        with closing(self.backend.db.execute("SELECT thread FROM threads WHERE conversation=?", (self.cid,))) as rows:
            self.assertEqual(rows.fetchone()[0], "thread-one")

    def enable_comparison(self):
        for identifier, provider in self.providers.items():
            self.providers[identifier] = replace(provider, capabilities=(*provider.capabilities, "read_only"))
        self.backend.edit(self.cid, both=True)

    def drop_peer_model_capability(self):
        self.providers["peer"] = replace(self.providers["peer"], capabilities=("reasoning", "read_only"))

    def test_peer_reset_unblocks_comparison_and_workers_without_changing_lead(self):
        self.enable_comparison()
        self.drop_peer_model_capability()
        chat = self.window()
        self.assertTrue(chat.send.isEnabled())
        self.assertFalse(chat.broadcast.isEnabled())
        self.assertIn("Peer no longer supports its saved model", chat.broadcast.toolTip())
        self.assertIn("Peer no longer supports its saved model", chat.setup.text())
        self.assertEqual(self.backend.worker_options(self.cid), ["claude"])
        self.assertTrue(chat.reset_unsupported.isEnabled())
        with patch.object(chat, "_confirm", return_value=True) as confirm:
            chat.reset_unsupported.trigger()

        self.assertIn("Peer", confirm.call_args.args[1])
        self.assertIn("other-model", confirm.call_args.args[1])
        saved = self.saved()
        self.assertEqual(saved["lead"], "claude")
        self.assertEqual(saved["models"], {"claude": "previous-model"})
        self.assertEqual(saved["reasoning"], {"claude": "medium", "peer": "high"})
        self.assertEqual(saved["draft"], "Saved draft")
        self.assertEqual(set(self.backend.worker_options(self.cid)), {"claude", "peer"})
        self.assertTrue(chat.send.isEnabled())
        self.assertTrue(chat.broadcast.isEnabled())

    def test_comparison_reviews_pending_lead_model_and_rechecks_peer_afterward(self):
        self.enable_comparison()
        chat = self.window()
        chat.model.setText("edited-model")
        chat._mark_model_dirty("edited-model")

        def lose_support(*_):
            self.drop_peer_model_capability()
            return True

        with (
            patch("ui_main.confirm_text", side_effect=lose_support) as confirm,
            patch.object(self.backend, "send") as send,
        ):
            chat._broadcast()
        confirm.assert_called_once()
        self.assertIn("Claude · Model edited-model", confirm.call_args.args[2])
        self.assertIn("Peer · Model other-model", confirm.call_args.args[2])
        send.assert_not_called()
        self.assertIn("Peer no longer supports its saved model", chat.flash.text())
        self.assertEqual(chat.composer.draft_text(), "Saved draft")
        self.assertTrue(chat.send.isEnabled())
        self.assertFalse(chat.broadcast.isEnabled())

    def test_comparison_rechecks_lost_peer_capability_before_review(self):
        self.enable_comparison()
        chat = self.window()
        self.assertTrue(chat.broadcast.isEnabled())
        self.drop_peer_model_capability()

        with (
            patch("ui_main.confirm_text") as confirm,
            patch.object(self.backend, "send") as send,
        ):
            chat._broadcast()
        confirm.assert_not_called()
        send.assert_not_called()
        self.assertIn("Peer no longer supports its saved model", chat.flash.text())

    def test_delegation_rechecks_peer_when_capability_changes_during_review(self):
        self.enable_comparison()
        with self.backend.db:
            lead = self.backend.add_run(self.cid, "claude", "Lead prompt")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (lead,))
        chat = self.window()
        self.assertIn("peer", self.backend.worker_options(self.cid))

        def lose_support(*_, **kwargs):
            self.drop_peer_model_capability()
            return True

        objective = nullcontext(lambda: ("Worker objective", False, None))
        with (
            patch.object(chat, "_pick_provider", return_value="peer"),
            patch.object(chat, "_worker_objective", return_value=objective),
            patch("ui_main.confirm_text", side_effect=lose_support) as confirm,
            patch.object(self.backend, "delegate") as delegate,
        ):
            chat._delegate()
        confirm.assert_called_once()
        delegate.assert_not_called()
        self.assertIn("Peer no longer supports its saved model", chat.flash.text())
        self.assertNotIn("peer", self.backend.worker_options(self.cid))

    def test_bound_codex_peer_settings_cannot_be_reset(self):
        peer = self.providers.pop("peer")
        self.providers["codex"] = replace(peer, id="codex", name="Codex", capabilities=("read_only",))
        lead = self.providers["claude"]
        self.providers["claude"] = replace(lead, capabilities=(*lead.capabilities, "read_only"))
        self.backend.edit(self.cid, both=True, models={"claude": "lead-model", "codex": "bound-model"})
        with self.backend.db:
            self.backend.db.execute(
                "INSERT INTO threads (conversation,provider,read_only,thread) VALUES (?,'codex',1,'peer-thread')",
                (self.cid,),
            )
        chat = self.window()
        self.assertTrue(chat.send.isEnabled())
        self.assertFalse(chat.broadcast.isEnabled())
        self.assertFalse(chat.reset_unsupported.isVisible())
        self.assertIn("Codex no longer supports its saved model", chat.broadcast.toolTip())
        self.assertIn("Start a new chat", chat.broadcast.toolTip())
        with self.assertRaisesRegex(ValueError, "bound Codex"):
            self.backend.reset_unsupported_settings(
                self.cid, "codex", {"models": "bound-model"}, expected_lead="claude",
            )
        self.assertEqual(self.saved()["models"], {"claude": "lead-model", "codex": "bound-model"})
