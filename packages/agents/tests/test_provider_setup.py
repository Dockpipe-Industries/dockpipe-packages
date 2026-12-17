"""Verify user-requested local setup checks without launching providers."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PACKAGES = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACKAGES / "agents/resolvers/dockpipe.agents/assets"))

from backend import Backend
from providers import Provider, check_setup

try:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    QApplication = None
else:
    from ui_main import ConversationWindow
    from ui_provider_setup import ProviderSetupDialog


CATALOG = json.dumps({"resolver_details": [{"capability": "agents.chat", "name": "codex-app-server"}]})


class SetupTests(unittest.TestCase):
    def test_local_check_reports_missing_tools_without_starting_a_cli(self):
        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"
        with (
            patch("providers.dockpipe", side_effect=[CATALOG, str(assets)]) as lookup,
            patch("providers.shutil.which", return_value=None),
            patch("providers.subprocess.run") as launch,
        ):
            providers, changed = check_setup({}, Event())
        self.assertTrue(changed)
        self.assertEqual(providers[0]["id"], "codex")
        self.assertEqual(providers[0]["error"], "Missing tools: codex, go")
        self.assertNotIn(str(assets), repr(providers))
        launch.assert_not_called()
        self.assertEqual([call.args for call in lookup.call_args_list], [
            ("catalog", "list", "--format", "json"),
            ("scope", "resolver", "codex-app-server", "assets-dir"),
        ])
        for call in lookup.call_args_list:
            self.assertTrue(0 < call.kwargs["timeout"] <= 3)

    def test_cancelled_and_expired_checks_do_not_report_package_removal(self):
        cancelled = Event()

        def cancel(*arguments, timeout):
            cancelled.set()
            return CATALOG

        with patch("providers.dockpipe", side_effect=cancel) as lookup:
            with self.assertRaises(ValueError):
                check_setup({}, cancelled)
            lookup.assert_called_once()

        timeout = subprocess.TimeoutExpired("private path", 3)
        with patch("providers.dockpipe", side_effect=[CATALOG, timeout]):
            with self.assertRaises(ValueError) as error:
                check_setup({}, Event())
            self.assertNotIn("private path", str(error.exception))

    def test_deadline_spans_every_lookup(self):
        with (
            patch("providers.dockpipe", return_value=CATALOG) as lookup,
            patch("providers.time.monotonic", side_effect=[0, 1, 7]),
            self.assertRaises(ValueError),
        ):
            check_setup({}, Event())
        lookup.assert_called_once()


@unittest.skipIf(QApplication is None, "PySide6 is required for Qt surface tests.")
class ProviderSetupViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for_check(self, dialog):
        for _ in range(100):
            if dialog.check_button.isEnabled():
                return
            QTest.qWait(20)
        self.fail("Provider check did not return")

    def test_empty_setup_and_removal_leave_chat_bindings_intact(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            backend = Backend(workspace, root / "state", {})
            window = ConversationWindow(backend)
            try:
                self.assertIn("Codex", window.setup.text())
                self.assertFalse(window.setup_button.isHidden())
                seen = []

                def inspect(dialog):
                    seen.append(dialog.report.toPlainText())
                    dialog.reject()
                    return 0

                with patch.object(ProviderSetupDialog, "exec", inspect), patch("providers.dockpipe") as lookup:
                    QTest.keyClick(window.setup_button, Qt.Key.Key_Space)
                    window.provider_setup.trigger()
                    lookup.assert_not_called()
                self.assertEqual(len(seen), 2)
                self.assertEqual(seen[0], seen[1])
                self.assertIn("Codex · Resolver not detected", seen[0])
                self.assertIn("Claude · Resolver not detected", seen[0])

                provider = Provider("claude", "Claude", (), root / "adapter.py")
                backend.providers["claude"] = provider
                cid = backend.create()
                backend.edit(cid, draft="Keep this draft")
                before = list(backend.db.iterdump())
                dialog = ProviderSetupDialog(window, [provider.describe()], backend.check_provider_setup)
                self.assertIn("Claude · Resolver detected", dialog.report.toPlainText())
                with patch("providers.dockpipe", return_value='{"resolver_details":[]}'):
                    dialog.check_button.click()
                    self.wait_for_check(dialog)
                self.assertIn("Reopen Agents", dialog.status.text())
                self.assertIn("Claude · Resolver not detected", dialog.report.toPlainText())
                self.assertIs(backend.providers["claude"], provider)
                self.assertEqual(before, list(backend.db.iterdump()))
                dialog.reject()
            finally:
                window.close()
                backend.close()

    def test_setup_button_tracks_provider_availability(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            missing = Provider("claude", "Claude", (), root / "adapter.py", error="Missing tools")
            ready = Provider("codex", "Codex", (), root / "codex.py")
            backend = Backend(workspace, root / "state", {"claude": missing})
            window = ConversationWindow(backend)
            try:
                self.assertFalse(window.setup_button.isHidden())
                self.assertIn("Missing tools", window.setup.text())
                window._providers["codex"] = ready.describe()
                window._refresh_setup({}, {})
                self.assertTrue(window.setup_button.isHidden())
                self.assertTrue(window.provider_setup.isEnabled())
            finally:
                window.close()
                backend.close()

    def test_close_cancels_pending_work_and_drops_late_feedback(self):
        started = Event()
        stopped = Event()

        def check(cancelled):
            started.set()
            if cancelled.wait(2):
                stopped.set()
            return [], True

        dialog = ProviderSetupDialog(None, [], check)
        dialog.check_button.click()
        self.assertTrue(started.wait(2))
        self.assertFalse(dialog.check_button.isEnabled())
        dialog.reject()
        self.assertTrue(stopped.wait(2))
        self.assertIsNone(dialog._pending)
        self.assertNotIn("Reopen Agents", dialog.status.text())

    def test_failed_check_keeps_previous_results_and_hides_diagnostics(self):
        def check(cancelled):
            raise ValueError("private diagnostic")

        dialog = ProviderSetupDialog(None, [], check)
        self.addCleanup(dialog.reject)
        before = dialog.report.toPlainText()
        dialog.check_button.click()
        self.wait_for_check(dialog)
        self.assertIn("unavailable", dialog.status.text())
        self.assertNotIn("private diagnostic", dialog.status.text())
        self.assertEqual(dialog.report.toPlainText(), before)
