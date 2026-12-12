"""Verify explicit recovery when a provider drops capabilities."""

from contextlib import closing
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
