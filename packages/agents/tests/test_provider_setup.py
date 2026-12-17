"""Verify user-requested local setup checks without launching providers."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
PACKAGES = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACKAGES / "agents/resolvers/dockpipe.agents/assets"))

from backend import Backend
from providers import Provider, check_setup, discover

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
    from ui_provider_setup import ProviderSetupDialog, setup_report


CATALOG = json.dumps({"resolver_details": [{"capability": "agents.chat", "name": "codex-app-server"}]})


class SetupTests(unittest.TestCase):
    def test_older_python_gets_guidance_before_loading_the_backend(self):
        entry = PACKAGES / "agents/resolvers/dockpipe.agents/assets/desktop.py"
        with patch.object(sys, "version_info", (3, 9, 18)), patch.dict(sys.modules, backend=None):
            with self.assertRaisesRegex(SystemExit, r"Python 3\.10"):
                runpy.run_path(str(entry), run_name="__main__")

    def test_desktop_checks_qt_before_loading_workspace_or_providers(self):
        import desktop

        modules = {
            "PySide6.QtCore": SimpleNamespace(QLockFile=object, QTimer=object),
            "PySide6.QtWidgets": SimpleNamespace(QApplication=object),
            "ui_main": None,
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(desktop.os, "umask"),
            patch.object(desktop, "package_state") as state,
            patch.object(desktop, "discover") as discover_providers,
        ):
            for view in desktop.VIEWS:
                for version, reason in (
                    (None, "Install PySide6 Essentials 6.8"),
                    ((6, 7, 3), "older PySide6"),
                    ((6, 8, 0), "interface"),
                ):
                    with self.subTest(view=view, version=version):
                        sys.modules["PySide6"] = SimpleNamespace(__version_info__=version) if version else None
                        with self.assertRaisesRegex(ValueError, reason):
                            desktop.main(view)
            state.assert_not_called()
            discover_providers.assert_not_called()

    def test_chat_catalog_timeout_discards_partial_routes_but_keeps_local_drafts(self):
        catalog = json.loads(CATALOG)
        catalog["resolver_details"].append({"capability": "agents.chat", "name": "claude-cli"})
        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"
        with (
            patch("providers.dockpipe", side_effect=[
                json.dumps(catalog), str(assets), subprocess.TimeoutExpired("private location", 3),
            ]) as lookup,
            patch("providers.shutil.which", return_value="/fixture/tool"),
            patch("providers.subprocess.run") as launch,
        ):
            installed = discover(allow_local_chat=True)
            self.assertEqual(list(installed), ["diagnostic:catalog"])
            self.assertIn("Claude resolver lookup timed out", installed["diagnostic:catalog"].error)
            self.assertNotIn("private location", repr(installed))
            self.assertEqual(lookup.call_count, 3)
            for call in lookup.call_args_list:
                self.assertTrue(0 < call.kwargs["timeout"] <= 3)

            with TemporaryDirectory() as folder:
                root = Path(folder)
                workspace = root / "workspace"
                workspace.mkdir()
                backend = Backend(workspace, root / "state", installed)
                try:
                    cid = backend.create()
                    backend.edit(cid, draft="Local only")
                    self.assertEqual(backend.conversation(cid)["lead"], "")
                    with self.assertRaises(ValueError):
                        backend.send(cid, "Local only")
                    self.assertEqual(backend.conversation(cid)["draft"], "Local only")
                    self.assertFalse(backend.snapshot()["runs"])
                finally:
                    backend.close()
                    backend.wait_closed()
            launch.assert_not_called()

    def test_resolver_timeout_identifies_only_known_packages_in_startup_and_recheck(self):
        for name, label in (
            ("codex-app-server", "Codex resolver"),
            ("claude-cli", "Claude resolver"),
            ("private-package", "Resolver"),
        ):
            catalog = CATALOG.replace("codex-app-server", name)
            timeout = subprocess.TimeoutExpired("private path", 3)
            with self.subTest(name=name), patch("providers.dockpipe", side_effect=[catalog, timeout] * 2):
                installed = discover(allow_local_chat=True)
                with self.assertRaises(ValueError) as issue:
                    check_setup(installed, Event())
                for message in (installed["diagnostic:catalog"].error, str(issue.exception)):
                    self.assertIn(f"{label} lookup timed out", message)
                    self.assertNotIn("private", message)

    def test_broken_resolver_leaves_verified_peer_available_when_lookup_finishes(self):
        catalog = json.loads(CATALOG)
        catalog["resolver_details"].append({"capability": "agents.chat", "name": "claude-cli"})
        assets = PACKAGES / "claude-cli/resolvers/claude-cli/assets"
        with (
            patch("providers.dockpipe", side_effect=[
                json.dumps(catalog), subprocess.CalledProcessError(1, "private command"), str(assets),
            ]),
            patch("providers.shutil.which", return_value="/fixture/tool"),
        ):
            installed = discover(allow_local_chat=True)
        self.assertEqual([item.id for item in installed.values() if not item.error], ["claude"])
        self.assertNotIn("private command", repr(installed))

    def test_conflicting_resolvers_keep_chat_local_and_explain_how_to_recover(self):
        catalog = json.loads(CATALOG)
        catalog["resolver_details"].append({"capability": "agents.chat", "name": "private-copy"})
        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"
        results = [json.dumps(catalog), str(assets), str(assets)]
        with patch("providers.dockpipe", side_effect=results * 2):
            installed = discover(allow_local_chat=True)
            self.assertEqual(list(installed), ["diagnostic:catalog"])
            with self.assertRaises(ValueError) as issue:
                check_setup(installed, Event())
            for message in (installed["diagnostic:catalog"].error, str(issue.exception)):
                self.assertIn("same provider ID", message)
                self.assertNotIn("private-copy", message)

    def test_local_chat_fallback_does_not_change_strict_catalog_discovery(self):
        with patch("providers.dockpipe", return_value="private malformed catalog"):
            with self.assertRaises(ValueError):
                discover()
            installed = discover(allow_local_chat=True)
            self.assertEqual(list(installed), ["diagnostic:catalog"])
            self.assertNotIn("private malformed catalog", repr(installed))
        with patch("providers.dockpipe", return_value='{"resolver_details": []}'):
            self.assertEqual(discover(allow_local_chat=True), {})

    def test_startup_recovery_requires_reopening_before_the_resolver_is_bound(self):
        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"
        with (
            patch("providers.dockpipe", side_effect=[
                subprocess.CalledProcessError(1, "private command"),
                CATALOG, str(assets), CATALOG, str(assets),
            ]),
            patch("providers.shutil.which", return_value="/fixture/tool"),
        ):
            original = discover(allow_local_chat=True)
            rows, changed = check_setup(original, Event())
            self.assertTrue(changed)
            self.assertEqual(rows[0]["id"], "codex")
            self.assertEqual(rows[0]["setup_change"], "added")
            self.assertEqual(list(original), ["diagnostic:catalog"])
            reopened = discover(allow_local_chat=True)
            self.assertEqual(list(reopened), ["codex"])
            self.assertFalse(reopened["codex"].error)

    @unittest.skipUnless(os.name == "posix", "POSIX resolver PATH lookup")
    def test_workspace_tools_do_not_count_until_an_external_copy_is_available(self):
        catalog = json.loads(CATALOG)
        catalog["resolver_details"].append({"capability": "agents.chat", "name": "claude-cli"})
        results = [
            json.dumps(catalog),
            str(PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"),
            str(PACKAGES / "claude-cli/resolvers/claude-cli/assets"),
        ]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = root / "project"
            aliases = root / "aliases"
            external = root / "tools"
            for directory in (workspace, aliases, external):
                directory.mkdir()
            for tool in ("codex", "go", "claude"):
                (workspace / tool).touch(mode=0o700)
                (aliases / tool).symlink_to(workspace / tool)

            environment = {
                "DOCKPIPE_WORKDIR": str(workspace),
                "PATH": os.pathsep.join(map(str, (workspace, aliases, external))),
                "CLAUDE_CLI_BIN": "",
            }
            with (
                patch.dict(os.environ, environment),
                patch("providers.dockpipe", side_effect=results * 4),
                patch("providers.subprocess.run") as launch,
            ):
                current = discover()
                rows, changed = check_setup(current, Event())
                self.assertFalse(changed)
                self.assertNotIn(str(root), repr(rows))
                errors = {row["id"]: row["error"] for row in rows}
                self.assertIn("outside the workspace", errors["codex"])
                self.assertIn("codex, go", errors["codex"])
                self.assertIn("claude", errors["claude"])

                for tool in ("codex", "claude"):
                    (external / tool).symlink_to(sys.executable)
                rows, _ = check_setup(current, Event())
                errors = {row["id"]: row["error"] for row in rows}
                self.assertEqual(errors["claude"], "")
                self.assertTrue(errors["codex"].endswith(": go"))

                (external / "go").symlink_to(sys.executable)
                rows, _ = check_setup(current, Event())
                self.assertTrue(all(not row["error"] for row in rows))
                launch.assert_not_called()

    def test_claude_override_check_is_private_and_does_not_rebind_or_launch(self):
        assets = PACKAGES / "claude-cli/resolvers/claude-cli/assets"
        catalog = CATALOG.replace("codex-app-server", "claude-cli")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            workspace = root / "workspace"
            workspace.mkdir()
            local = workspace / "private.exe"
            local.touch(mode=0o700)
            cases = [
                ("private.exe", "absolute"),
                (str(root / "missing-private.exe"), "executable"),
                (str(root), "executable"),
                (str(local), "outside the workspace"),
                (sys.executable, ""),
            ]
            if os.name == "posix":
                link = root / "alias"
                link.symlink_to(local)
                cases.append((str(link), "outside the workspace"))
                document = root / "document"
                document.touch(mode=0o600)
                cases.append((str(document), "executable"))
            for override, problem in cases:
                with (
                    self.subTest(problem=problem),
                    patch.dict(os.environ, {"DOCKPIPE_WORKDIR": str(workspace), "CLAUDE_CLI_BIN": override}),
                    patch("providers.dockpipe", side_effect=[catalog, str(assets), catalog, str(assets)]),
                    patch("providers.subprocess.run") as launch,
                ):
                    current = discover()
                    rows, changed = check_setup(current, Event())
                    self.assertFalse(changed)
                    self.assertEqual(current["claude"].error, "")
                    if problem:
                        self.assertIn("CLAUDE_CLI_BIN", rows[0]["error"])
                        self.assertIn(problem, rows[0]["error"])
                    else:
                        self.assertEqual(rows[0]["error"], "")
                    self.assertNotIn(override, repr(rows))
                    launch.assert_not_called()

    def test_catalog_version_change_is_visible_without_rebinding_or_starting_the_provider(self):
        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"

        def catalog(version):
            record = json.loads(CATALOG)
            record["resolver_details"][0]["version"] = version
            return json.dumps(record)

        initial = "0.1.0"
        updated = "0.2.0-rc.1+local"
        with (
            patch("providers.dockpipe", side_effect=[
                catalog(initial), str(assets), catalog(initial), str(assets), catalog(updated), str(assets),
            ]),
            patch("providers.shutil.which", return_value=None),
            patch("providers.subprocess.run") as launch,
        ):
            current = discover()
            rows, changed = check_setup(current, Event())
            self.assertFalse(changed)
            self.assertEqual(rows[0]["resolver_name"], "codex-app-server")
            self.assertEqual(rows[0]["resolver_version"], initial)
            rows, changed = check_setup(current, Event())
            self.assertTrue(changed)
            self.assertEqual(rows[0]["resolver_version"], updated)
            self.assertEqual(rows[0]["setup_change"], "version")
            self.assertEqual(current["codex"].describe()["resolver_version"], initial)
            launch.assert_not_called()

    def test_setup_distinguishes_missing_tools_from_changed_capabilities(self):
        from dataclasses import replace

        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"
        with (
            patch("providers.dockpipe", side_effect=[CATALOG, str(assets)] * 3),
            patch("providers.shutil.which", return_value="/fixture/tool") as lookup,
        ):
            current = discover()
            original = current["codex"]
            changed = replace(original, capabilities=("read_only",))
            rows, different = check_setup({"codex": changed}, Event())
            self.assertTrue(different)
            self.assertEqual(rows[0]["setup_change"], "descriptor")
            lookup.return_value = None
            rows, different = check_setup(current, Event())
            self.assertTrue(different)
            self.assertEqual(rows[0]["setup_change"], "tools")
            self.assertEqual(original.error, "")

    def test_setup_excludes_unusable_catalog_versions_without_hiding_the_provider(self):
        assets = PACKAGES / "codex-app-server/resolvers/codex-app-server/assets"
        for version in (True, None, 1, [], "1\nPrivate", "/private/path", "1" * 200):
            catalog = json.loads(CATALOG)
            catalog["resolver_details"][0]["version"] = version
            with self.subTest(version=version), patch("providers.dockpipe", side_effect=[json.dumps(catalog), str(assets)]):
                rows, _ = check_setup({}, Event())
                self.assertEqual(rows[0]["id"], "codex")
                self.assertEqual(rows[0]["resolver_version"], "")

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
        self.assertEqual(providers[0]["setup_change"], "added")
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

    def test_startup_timeout_is_distinct_from_an_empty_provider_store(self):
        with patch("providers.dockpipe", side_effect=subprocess.TimeoutExpired("private location", 3)):
            installed = discover(allow_local_chat=True)
        report = setup_report([provider.describe() for provider in installed.values()])
        self.assertIn("Provider discovery timed out", report)
        self.assertNotIn("Resolver not detected", report)
        self.assertNotIn("private location", report)

    def test_setup_explains_comparison_requirements_using_only_available_resolvers(self):
        codex = {"id": "codex", "capabilities": ["read_only"]}
        claude = {"id": "claude", "capabilities": []}
        missing = dict(codex, error="Missing tools: codex")
        extra = {"id": "extra", "capabilities": ["read_only"]}
        compatible = dict(claude, capabilities=["read_only"])
        cases = (
            ([missing], "needs two available providers"),
            ([missing, claude], "a second provider. Claude also needs read-only support."),
            ([codex, claude], "needs read-only support from Claude."),
            ([dict(codex, capabilities=[]), claude], "needs read-only support from Codex and Claude."),
            ([codex, compatible], "Both resolvers advertise read-only support."),
            ([codex, compatible, extra], "exactly two available providers. There are 3."),
        )
        for providers, explanation in cases:
            with self.subTest(explanation=explanation):
                self.assertIn(explanation, setup_report(providers).splitlines()[0])

    def test_same_version_change_names_only_the_affected_provider_until_restored(self):
        codex = {"id": "codex", "capabilities": ["read_only"]}
        claude = {
            "id": "claude", "resolver_name": "claude-cli", "resolver_version": "0.1.0",
            "capabilities": ["read_only"],
        }
        reports = iter((
            ([codex, dict(claude, setup_change="assets")], True),
            ([codex, claude], False),
        ))
        dialog = ProviderSetupDialog(None, [codex, claude], lambda _: next(reports))
        self.addCleanup(dialog.reject)
        original = dialog.report.toPlainText()
        dialog.check_button.click()
        self.wait_for_check(dialog)
        text = dialog.report.toPlainText()
        self.assertIn("claude · Dockpipe selected a different copy of this resolver", text)
        self.assertNotIn("codex · Dockpipe", text)
        self.assertIn("claude-cli 0.1.0", text)
        self.assertIn("Reopen Agents", dialog.status.text())
        dialog.check_button.click()
        self.wait_for_check(dialog)
        self.assertEqual(dialog.report.toPlainText(), original)

    def test_setup_shows_installed_resolver_version_even_with_missing_cli(self):
        row = {
            "id": "claude", "resolver_name": "claude-cli", "resolver_version": "0.1.0",
            "error": "Missing tools: claude",
        }
        dialog = ProviderSetupDialog(None, [row], lambda _: ([dict(row, resolver_version="0.2.0")], True))
        self.addCleanup(dialog.reject)
        self.assertIn("Claude · Missing tools: claude", dialog.report.toPlainText())
        self.assertIn("claude-cli 0.1.0", dialog.report.toPlainText())
        dialog.check_button.click()
        self.wait_for_check(dialog)
        self.assertIn("claude-cli 0.2.0", dialog.report.toPlainText())
        self.assertNotIn("0.1.0", dialog.report.toPlainText())
        self.assertIn("Reopen Agents", dialog.status.text())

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
                self.assertIn("claude · No longer detected", dialog.report.toPlainText())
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

    def test_setup_on_welcome_tracks_the_default_without_creating_a_chat(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        claude = Provider("claude", "Claude", (), root / "adapter.py")
        backend = Backend(workspace, root / "state", {"claude": claude})
        self.addCleanup(backend.close)
        with backend.db:
            backend.set_preference("default", "codex")
        window = ConversationWindow(backend)
        self.addCleanup(window.close)
        before = list(backend.db.iterdump())

        def inspect(dialog):
            initial = dialog.report.toPlainText()
            self.assertIn("Default lead when setup opened · Codex · Unavailable", initial)
            self.assertIn("Select Claude as lead", initial)
            dialog.check_button.click()
            self.wait_for_check(dialog)
            refreshed = dialog.report.toPlainText()
            self.assertIn("Default lead when setup opened · Codex · Reopen Agents", refreshed)
            self.assertNotIn("Select Codex as lead", refreshed)
            dialog.reject()
            return 0

        restored = {"id": "codex", "setup_change": "added"}
        with patch.object(backend, "check_provider_setup", return_value=([restored], True)):
            with patch.object(ProviderSetupDialog, "exec", inspect):
                window._open_provider_setup()
        self.assertEqual(before, list(backend.db.iterdump()))

    def test_check_distinguishes_selected_lead_from_available_peer(self):
        codex = {"id": "codex", "capabilities": ["read_only"]}
        claude = {"id": "claude", "capabilities": ["read_only"]}
        results = iter((
            ([dict(codex, error="Missing tools: go"), dict(claude, setup_change="added")], True),
            ([dict(codex, setup_change="assets")], True),
            ([codex], False),
        ))
        dialog = ProviderSetupDialog(None, [codex], lambda _: next(results), lead="codex")
        self.addCleanup(dialog.reject)
        original = dialog.report.toPlainText()
        self.assertIn("Lead when setup opened · Codex · Resolver detected", original)
        self.assertNotIn("Select Codex", original)

        dialog.check_button.click()
        self.wait_for_check(dialog)
        unavailable = dialog.report.toPlainText()
        self.assertIn("Codex · Unavailable", unavailable)
        self.assertIn("Reopen Agents to select Claude as lead", unavailable)

        dialog.check_button.click()
        self.wait_for_check(dialog)
        self.assertIn("Codex · Reopen Agents before sending", dialog.report.toPlainText())
        dialog.check_button.click()
        self.wait_for_check(dialog)
        self.assertEqual(dialog.report.toPlainText(), original)

    def test_empty_and_broken_catalogs_explain_draft_access(self):
        broken = {"id": "codex", "error": "Missing tools: go"}
        results = iter((([], False), ([broken], True)))
        dialog = ProviderSetupDialog(None, [], lambda _: next(results))
        self.addCleanup(dialog.reject)
        for reason in ("No chat resolver detected", "No provider passed"):
            dialog.check_button.click()
            self.wait_for_check(dialog)
            self.assertIn(reason, dialog.status.text())
            self.assertIn("save drafts", dialog.status.text())
            self.assertNotIn("as lead", dialog.report.toPlainText())

    def test_unusable_override_updates_comparison_without_claiming_catalog_change(self):
        codex = {"id": "codex", "capabilities": ["read_only"]}
        claude = {"id": "claude", "capabilities": ["read_only"]}

        def check(cancelled):
            return [codex, dict(claude, error="CLAUDE_CLI_BIN needs an absolute path.")], False

        dialog = ProviderSetupDialog(None, [codex, claude], check)
        self.addCleanup(dialog.reject)
        self.assertIn("Both resolvers", dialog.report.toPlainText())
        dialog.check_button.click()
        self.wait_for_check(dialog)
        self.assertIn("needs a second provider", dialog.report.toPlainText())
        self.assertIn("CLAUDE_CLI_BIN needs", dialog.report.toPlainText())
        self.assertIn("Select Codex as lead", dialog.report.toPlainText())
        self.assertIn("provider issues", dialog.status.text())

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

    def test_lookup_timeout_keeps_old_report_and_identifies_the_affected_resolver(self):
        original = {"id": "codex", "capabilities": ["read_only"]}
        dialog = ProviderSetupDialog(None, [original], lambda cancelled: check_setup({}, cancelled))
        self.addCleanup(dialog.reject)
        before = dialog.report.toPlainText()
        with patch("providers.dockpipe", side_effect=[CATALOG, subprocess.TimeoutExpired("private path", 3)]):
            dialog.check_button.click()
            self.wait_for_check(dialog)
        self.assertEqual(dialog.report.toPlainText(), before)
        self.assertIn("Codex resolver lookup timed out", dialog.status.text())
        self.assertIn("not been refreshed", dialog.status.text())
        self.assertNotIn("private path", dialog.status.text())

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
