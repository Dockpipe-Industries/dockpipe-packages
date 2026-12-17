"""Compile isolated source packages and inspect their installed contribution matrix."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch


PACKAGES = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACKAGES / "agents/resolvers/dockpipe.agents/assets"))
import providers
from turn import Turn
CLI = os.environ.get("DOCKPIPE_BIN")
RESOLVERS = ("codex-app-server", "claude-cli")
VIEWS = {"agents.chat", "agents.active", "agents.attention", "agents.recent"}


@unittest.skipUnless(CLI and Path(CLI).is_absolute(), "Run through the Dockpipe package hook")
class CatalogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.store = root / "store"
        self.store.mkdir()
        self.environment = dict(
            os.environ,
            HOME=str(root / "home"),
            USERPROFILE=str(root / "home"),
            LOCALAPPDATA=str(root / "local"),
            APPDATA=str(root / "roaming"),
            DOCKPIPE_PACKAGES_ROOT=str(self.store),
            DOCKPIPE_GLOBAL_ROOT=str(root / "global"),
            XDG_STATE_HOME=str(root / "state"),
            DOCKPIPE_WORKDIR=str(self.workspace),
        )
        for name in ("DOCKPIPE_PACKAGE_STATE_DIR", "DOCKPIPE_PACKAGE_ROOT", "DOCKPIPE_PACKAGE_MANIFEST"):
            self.environment.pop(name, None)

    def cli(self, *arguments):
        result = subprocess.run(
            [CLI, *arguments, "--workdir", str(self.workspace)],
            cwd=self.workspace,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            timeout=45,
            check=True,
        )
        return result.stdout.strip()

    def compile(self, name, kind="resolvers"):
        self.cli("package", "compile", kind, "--from", str(PACKAGES / name), "--force")

    def verify_catalog(self, expected, enabled=True):
        catalog = json.loads(self.cli("catalog", "list", "--format", "json"))
        resolvers = catalog.get("resolver_details", [])
        installed = {r["name"] for r in resolvers if r.get("capability") == "agents.chat"}
        self.assertEqual(installed, expected)
        pages = [r["surface"] for r in resolvers if r.get("name") == "dockpipe.agents"]
        if not enabled:
            self.assertEqual(pages, [])
            return
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]["title"], "Agents")
        primary = pages[0]["actions"][0]
        self.assertEqual(primary["id"], "open-on-navigation.chat")
        self.assertEqual(primary["workflow_id"], "agents.chat")
        self.assertEqual({action["workflow_id"] for action in pages[0]["actions"]}, VIEWS)
        self.assertTrue(Path(pages[0]["snapshot"]).is_file())
        for name in expected:
            assets = Path(self.cli("scope", "resolver", name, "assets-dir"))
            self.assertFalse(assets.is_relative_to(PACKAGES))
            self.assertTrue((assets / "adapter.py").is_file())
            metadata = json.loads((assets / "agents-provider.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["command"], ["python3", "adapter.py"])
            provider = providers.load_provider(assets)
            browsing = {"threads", "archived_threads", "thread_messages"}
            if name == "codex-app-server":
                self.assertEqual(provider.read_only_tools, "workspace_read")
                self.assertTrue(browsing.issubset(provider.inspection))
                self.assertIn("thread_pages", provider.capabilities)
                self.assertIn("account_tokens", provider.capabilities)
                self.assertIn("thread_goal", provider.capabilities)
                self.assertIn("model_provider_capabilities", provider.capabilities)
                self.assertIn("config_requirements", provider.capabilities)
                self.assertIn("permission_profiles", provider.capabilities)
                self.assertIn("windows_readiness", provider.capabilities)
                self.assertIn("rate_limit_alert", provider.capabilities)
                self.assertIn("feature_flags", provider.capabilities)
                self.assertIn("hooks", provider.capabilities)
                self.assertIn("mcp_status", provider.capabilities)
                self.assertIn("mcp_resources", provider.capabilities)
                self.assertIn("skill_settings", provider.capabilities)
                self.assertTrue({"image", "images"}.issubset(provider.capabilities))
            elif name == "claude-cli":
                self.assertEqual(provider.read_only_tools, "disabled")
                self.assertIn("reasoning", provider.capabilities)
                self.assertEqual(provider.reasoning_efforts, ("low", "medium", "high", "xhigh", "max"))
                self.assertTrue(browsing.isdisjoint(provider.inspection))
                self.assertNotIn("thread_pages", provider.capabilities)
                self.assertNotIn("account_tokens", provider.capabilities)
                self.assertNotIn("thread_goal", provider.capabilities)
                self.assertNotIn("model_provider_capabilities", provider.capabilities)
                self.assertNotIn("config_requirements", provider.capabilities)
                self.assertNotIn("permission_profiles", provider.capabilities)
                self.assertNotIn("windows_readiness", provider.capabilities)
                self.assertNotIn("rate_limit_alert", provider.capabilities)
                self.assertNotIn("feature_flags", provider.capabilities)
                self.assertNotIn("hooks", provider.capabilities)
                self.assertNotIn("mcp_status", provider.capabilities)
                self.assertNotIn("mcp_resources", provider.capabilities)
                self.assertNotIn("skill_settings", provider.capabilities)
                self.assertNotIn("images", provider.capabilities)

    def test_independent_archives(self):
        self.verify_catalog(set(), enabled=False)
        self.compile("agents")
        self.compile("agents", "workflows")
        self.verify_catalog(set())
        for name in RESOLVERS:
            self.compile(name)
            self.verify_catalog({name})
            archive = next((self.store / "resolvers").glob(f"*-{name}-*.tar.gz"))
            archive.rename(self.store.parent / archive.name)
        for archive in self.store.parent.glob("*.tar.gz"):
            shutil.move(str(archive), self.store / "resolvers")
        self.verify_catalog(set(RESOLVERS))

        for archive in self.store.rglob("*.tar.gz"):
            with tarfile.open(archive) as content:
                for member in content:
                    if member.isdir():
                        continue
                    self.assertTrue(member.isfile(), member.name)
                    self.assertIn(Path(member.name).suffix, {"", ".py", ".go", ".mod", ".json", ".yml", ".sh", ".md"})
                    source = content.extractfile(member).read()
                    self.assertNotIn(b"\0", source, member.name)
                    text = source.decode("utf-8")
                    if member.name.endswith("/dockpipe.agents/package.yml"):
                        self.assertIn("namespace: dockpipeproject", text)

        page = next((self.store / "resolvers").glob("*-dockpipe.agents-*.tar.gz"))
        page.rename(self.store.parent / page.name)
        self.verify_catalog(set(RESOLVERS), enabled=False)

    def test_user_store_uninstall_preserves_state(self):
        user_root = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"])
        self.store = user_root / "packages"
        self.store.mkdir(parents=True)
        self.environment["DOCKPIPE_PACKAGES_ROOT"] = str(self.store)
        for name in ("agents", *RESOLVERS):
            self.compile(name)
        self.compile("agents", "workflows")
        self.verify_catalog(set(RESOLVERS))

        scope = json.loads(self.cli("scope", "--package", "dockpipe.agents"))
        state = Path(scope["state_root"])
        self.assertTrue(state.resolve().is_relative_to(self.workspace.parent.resolve()))
        state.mkdir(parents=True, exist_ok=True)
        marker = state / "retention-probe"
        marker.write_text("preserved", encoding="utf-8")

        remaining = set(RESOLVERS)
        for name in RESOLVERS:
            archive = next((self.store / "resolvers").glob(f"*-{name}-*.tar.gz"))
            self.uninstall(archive)
            remaining.remove(name)
            self.verify_catalog(remaining)
        for archive in sorted(self.store.rglob("*.tar.gz")):
            self.uninstall(archive)
        self.verify_catalog(set(), enabled=False)
        self.assertEqual(marker.read_text(encoding="utf-8"), "preserved")

    def test_open_chat_rejects_cached_adapter_after_user_uninstall(self):
        self.store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        self.store.mkdir(parents=True)
        self.environment["DOCKPIPE_PACKAGES_ROOT"] = str(self.store)
        self.environment["CLAUDE_CLI_BIN"] = sys.executable
        self.compile("claude-cli")
        archive = next((self.store / "resolvers").glob("*-claude-cli-*.tar.gz"))

        with patch.dict(os.environ, self.environment, clear=True):
            provider = providers.discover()["claude"]
            events = []
            request = {"v": 1, "op": "start", "prompt": "Do not dispatch"}
            turn = Turn(self.workspace, provider, request, events.append)
            self.uninstall(archive)
            self.assertNotIn("claude", providers.discover())
            with patch.object(turn, "_spawn", side_effect=OSError("Unexpected launch")) as spawn:
                turn.worker.start()
                turn.worker.join(timeout=10)
                self.assertFalse(turn.worker.is_alive())
                spawn.assert_not_called()

        self.assertEqual([event["status"] for event in events], ["failure"])
        self.assertTrue(turn.launch_failed)
        self.assertFalse(turn.dispatch_started)
        self.assertIn("Reopen Agents", events[0]["text"])

    def uninstall(self, archive):
        subprocess.run(
            [CLI, "package", "uninstall", "--path", str(archive)],
            cwd=self.workspace,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            timeout=45,
            check=True,
        )
        self.assertFalse(archive.exists())


class ProviderDescriptorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def provider_assets(self, directory="assets", **overrides):
        assets = self.root / directory
        assets.mkdir()
        (assets / "adapter.py").write_text("# Offline provider fixture.\n", encoding="utf-8")
        document = {
            "v": 1, "id": "claude", "name": "Claude",
            "command": ["python3", "adapter.py"],
            "requires": ["python3", "claude"],
            "capabilities": ["resume", "reasoning"],
            **overrides,
        }
        (assets / "agents-provider.json").write_text(json.dumps(document), encoding="utf-8")
        return assets

    def test_worker_tool_policy_is_optional_and_cannot_grant_read_only_access(self):
        self.assertEqual(providers.load_provider(self.provider_assets()).read_only_tools, "")
        for index, overrides in enumerate((
            {"read_only_tools": "workspace_read"},
            {"read_only_tools": "write", "capabilities": ["read_only"]},
            {"read_only_tools": None, "capabilities": ["read_only"]},
        )):
            assets = self.provider_assets(directory=f"invalid-policy-{index}", **overrides)
            with self.assertRaisesRegex(ValueError, "read-only"):
                providers.load_provider(assets)

    def test_invalid_utf8_display_name_is_rejected(self):
        # JSON escaping can encode a surrogate even though UTF-8 display cannot.
        assets = self.provider_assets(name="invalid\ud800name")
        with self.assertRaisesRegex(ValueError, "Invalid provider name"):
            providers.load_provider(assets)

    def test_claude_override_leaves_executable_validation_to_the_adapter(self):
        assets = self.provider_assets()
        with patch.object(providers.shutil, "which", return_value=None):
            with patch.dict(os.environ, {"CLAUDE_CLI_BIN": str(self.root / "installed-outside-path")}):
                self.assertEqual(providers.load_provider(assets).error, "")
            with patch.dict(os.environ, {"CLAUDE_CLI_BIN": ""}):
                self.assertIn("claude", providers.load_provider(assets).error)

    def test_reasoning_choices_must_match_the_descriptor(self):
        assets = self.provider_assets(reasoning_efforts=["low", "max"])
        self.assertEqual(providers.load_provider(assets).describe()["reasoning_efforts"], ["low", "max"])
        for index, invalid in enumerate((
            {"reasoning_efforts": None}, {"reasoning_efforts": []}, {"reasoning_efforts": "high"},
            {"reasoning_efforts": ["low", "low"]}, {"reasoning_efforts": ["invalid"]},
            {"reasoning_efforts": ["medium"], "default_effort": "high"},
            {"reasoning_efforts": ["high"], "capabilities": []},
        )):
            assets = self.provider_assets(directory=f"effort-{index}", **invalid)
            with self.assertRaisesRegex(ValueError, "Invalid provider reasoning efforts"):
                providers.load_provider(assets)

    def test_default_effort_is_optional_validated_and_described_as_text(self):
        for default in (None, "high"):
            with self.subTest(default=default):
                overrides = {} if default is None else {"default_effort": default}
                assets = self.provider_assets(directory="default-" + str(default), **overrides)
                with patch.object(providers.shutil, "which", return_value="/installed/claude"):
                    provider = providers.load_provider(assets)
                expected = "" if default is None else default
                self.assertEqual(provider.default_effort, expected)
                self.assertEqual(provider.describe()["default_effort"], expected)
        for index, invalid in enumerate((None, 1, [], "unsupported")):
            assets = self.provider_assets(directory=f"invalid-{index}", default_effort=invalid)
            with self.assertRaisesRegex(ValueError, "Invalid default reasoning effort"):
                providers.load_provider(assets)

    def catalog_source(self, resolvers, locations):
        def invoke(*arguments):
            if arguments[0] == "catalog":
                return json.dumps({"resolver_details": [
                    {"name": name, "capability": "agents.chat"} for name in resolvers
                ]})
            name = arguments[2]
            if name not in locations:
                raise FileNotFoundError("offline missing resolver")
            return str(locations[name])
        return invoke

    def test_installed_route_rejects_adapter_replaced_in_place(self):
        assets = self.provider_assets()
        with patch.object(providers.shutil, "which", return_value="/installed/claude"):
            provider = providers.load_provider(assets, "claude-cli")
            with patch.object(providers, "dockpipe", return_value=str(assets)):
                self.assertTrue(provider.installation_current())
                adapter = assets / "adapter.py"
                adapter.write_bytes(adapter.read_bytes().replace(b"Offline", b"Changed"))
                self.assertFalse(provider.installation_current())

    def test_installed_route_rejects_replacement_and_changed_descriptor(self):
        assets = self.provider_assets()
        replacement = self.provider_assets(directory="replacement")
        with patch.object(providers.shutil, "which", return_value="/installed/claude"):
            provider = providers.load_provider(assets, "claude-cli")
            with patch.object(providers, "dockpipe", return_value=str(assets)) as scope:
                self.assertTrue(provider.installation_current())
                scope.assert_called_once_with("scope", "resolver", "claude-cli", "assets-dir", timeout=3)
                scope.return_value = str(replacement)
                self.assertFalse(provider.installation_current())

                scope.return_value = str(assets)
                path = assets / "agents-provider.json"
                descriptor = json.loads(path.read_text(encoding="utf-8"))
                descriptor["capabilities"] = ["resume"]
                path.write_text(json.dumps(descriptor), encoding="utf-8")
                self.assertFalse(provider.installation_current())

    def test_scope_timeout_prevents_inspection_launch(self):
        assets = self.provider_assets(requires=["python3"])
        provider = providers.load_provider(assets, "claude-cli")
        events = []
        turn = Turn(self.root, provider, {"op": "inspect"}, events.append)
        timeout = subprocess.TimeoutExpired("dockpipe", 3)
        with patch.object(providers, "dockpipe", side_effect=timeout):
            with patch.object(turn, "_spawn") as spawn:
                turn.worker.start()
                turn.worker.join(timeout=5)
                self.assertFalse(turn.worker.is_alive())
                spawn.assert_not_called()
        self.assertEqual([event["status"] for event in events], ["failure"])

    def test_cancellation_during_scope_check_prevents_launch(self):
        assets = self.provider_assets(requires=["python3"])
        provider = providers.load_provider(assets, "claude-cli")
        started = threading.Event()
        release = threading.Event()

        def wait_for_scope(*arguments, timeout):
            started.set()
            if not release.wait(timeout):
                raise subprocess.TimeoutExpired("dockpipe", timeout)
            return str(assets)

        request = {"op": "start", "prompt": "Do not dispatch"}
        events = []
        turn = Turn(self.root, provider, request, events.append)
        with patch.object(providers, "dockpipe", side_effect=wait_for_scope):
            with patch.object(turn, "_spawn") as spawn:
                turn.worker.start()
                try:
                    self.assertTrue(started.wait(2))
                    turn.cancel()
                finally:
                    release.set()
                    turn.worker.join(timeout=5)
                self.assertFalse(turn.worker.is_alive())
                spawn.assert_not_called()
        self.assertEqual([event["status"] for event in events], ["cancelled"])
        self.assertFalse(turn.dispatch_started)

    def test_invalid_resolver_diagnostic_cannot_collide_with_valid_provider_identity(self):
        assets = self.provider_assets()
        source = self.catalog_source(("claude", "claude-cli"), {"claude-cli": assets})
        with patch.object(providers, "dockpipe", side_effect=source):
            with patch.object(providers.shutil, "which", return_value="/installed/claude"):
                discovered = providers.discover()
        self.assertEqual(discovered["claude"].adapter, assets / "adapter.py")
        self.assertEqual(discovered["claude"].error, "")
        diagnostics = [item for item in discovered.values() if item.id != "claude"]
        self.assertEqual(len(diagnostics), 1)
        self.assertTrue(diagnostics[0].id.startswith("diagnostic:resolver:"))
        with self.assertRaises(ValueError):
            diagnostics[0].command()

    def test_duplicate_valid_provider_id_remains_an_ambiguous_route(self):
        first = self.provider_assets(directory="first")
        second = self.provider_assets(directory="second")
        source = self.catalog_source(("first", "second"), {"first": first, "second": second})
        with patch.object(providers, "dockpipe", side_effect=source):
            with patch.object(providers.shutil, "which", return_value="/installed/claude"):
                with self.assertRaisesRegex(ValueError, "Conflicting providers for claude"):
                    providers.discover()
