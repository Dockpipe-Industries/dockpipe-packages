"""Compile isolated source packages and inspect their installed contribution matrix."""

from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from catalog_archives import catalog_sources, check_manifest, check_store, check_store_export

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

    def cli(self, *arguments, timeout=45, stderr=None):
        result = subprocess.run(
            [CLI, *arguments, "--workdir", str(self.workspace)],
            cwd=self.workspace,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=stderr,
            text=True,
            timeout=timeout,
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
                self.assertIn("workspace_messages", provider.capabilities)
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
                self.assertNotIn("workspace_messages", provider.capabilities)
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

    def test_compiled_dependencies_keep_providers_optional_and_host_tools_explicit(self):
        for name in ("agents", *RESOLVERS):
            self.compile(name)
        self.compile("agents", "workflows")
        sources = catalog_sources(VIEWS)
        manifests = {}
        for archive in self.store.rglob("*.tar.gz"):
            with tarfile.open(archive) as package:
                for root in sources:
                    if f"{root}/package.yml" in package.getnames():
                        manifests[root] = package.extractfile(f"{root}/package.yml").read().decode("utf-8")
        self.assertEqual(manifests.keys(), sources.keys())
        for root, manifest in manifests.items():
            check_manifest(root, sources[root], manifest)

        for root, original, replacement in (
            (
                "workflows/agents.chat",
                "requires_resolvers:\n    - dockpipe.agents",
                "requires_resolvers:\n    - codex-app-server",
            ),
            ("workflows/agents.snapshot", "schema: 1", "schema: 1\nrequires_resolvers:\n    - claude-cli"),
            ("resolvers/dockpipe.agents", "command: python3", "command: codex"),
            ("resolvers/claude-cli", "id: claude", "id: codex"),
            ("resolvers/codex-app-server", "command: go", "command: ../sibling/go"),
            ("resolvers/codex-app-server", "id: go", "id: go\n        - command: extra\n          id: extra"),
            ("resolvers/claude-cli", "capability: agents.chat", "capability: other"),
        ):
            with self.subTest(root=root, change=replacement):
                self.assertIn(original, manifests[root])
                changed = manifests[root].replace(original, replacement)
                with self.assertRaisesRegex(ValueError, "dependency contract"):
                    check_manifest(root, sources[root], changed)

        for name in RESOLVERS:
            with self.subTest(provider=name):
                root = f"resolvers/{name}"
                copy = self.workspace / name
                (copy / "assets").mkdir(parents=True)
                shutil.copyfile(sources[root] / "package.yml", copy / "package.yml")
                descriptor = Path("assets/agents-provider.json")
                metadata = json.loads((sources[root] / descriptor).read_text(encoding="utf-8"))
                metadata["requires"].append("extra")
                (copy / descriptor).write_text(json.dumps(metadata), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "descriptor differs"):
                    check_manifest(root, copy, manifests[root])

    def test_store_export_rejects_drift_from_the_compiled_packages(self):
        self.compile("agents")
        self.compile("agents", "workflows")
        for name in RESOLVERS:
            self.compile(name)
        compiled = check_store(self.store, VIEWS)
        output = self.workspace.parent / "export"
        self.cli("package", "build", "store", "--out", str(output))
        manifest = output / "packages-store-manifest.json"
        original = manifest.read_bytes()
        for field, value, reason in (
            ("version", "9.9.9", "version"),
            ("tarball", "other.tar.gz", "filename"),
            ("size_bytes", 0, "size"),
            ("sha256", "0" * 64, "digest"),
            ("capability", "agents.chat", "capability"),
        ):
            with self.subTest(field=field):
                index = json.loads(original)
                index["packages"]["workflows"][0][field] = value
                manifest.write_text(json.dumps(index), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, reason):
                    check_store_export(output, VIEWS, compiled)

        index = json.loads(original)
        workflows = index["packages"]["workflows"]
        workflows.pop()
        manifest.write_text(json.dumps(index), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Missing store entries"):
            check_store_export(output, VIEWS, compiled)
        workflows.append(workflows[0])
        manifest.write_text(json.dumps(index), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            check_store_export(output, VIEWS, compiled)

        manifest.write_bytes(original)
        archive = output / workflows[0]["tarball"]
        checksum = output / (archive.name + ".sha256")
        checksum.write_text("0" * 64, encoding="ascii")
        with self.assertRaisesRegex(ValueError, "checksum"):
            check_store_export(output, VIEWS, compiled)
        checksum.write_text(workflows[0]["sha256"], encoding="ascii")
        data = archive.read_bytes()
        archive.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        with self.assertRaisesRegex(ValueError, "digest"):
            check_store_export(output, VIEWS, compiled)

    def test_chat_combines_explicit_claude_with_user_codex(self):
        self.check_split_stores("claude-cli", "claude", "codex-app-server", "codex")

    def test_chat_combines_explicit_codex_with_user_claude(self):
        self.check_split_stores("codex-app-server", "codex", "claude-cli", "claude")

    def check_split_stores(self, explicit_package, explicit_id, user_package, user_id):
        user_store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        user_store.mkdir(parents=True)
        self.compile("agents")
        self.compile("agents", "workflows")
        self.compile(explicit_package)
        with patch.dict(self.environment, DOCKPIPE_PACKAGES_ROOT=str(user_store)):
            self.compile(user_package)

        # The explicit store does not hide a provider in the user store.
        self.verify_catalog(set(RESOLVERS))
        with patch.dict(os.environ, self.environment, clear=True):
            installed = providers.discover()
            self.assertEqual(set(installed), {"codex", "claude"})
            for provider in installed.values():
                self.assertTrue(provider.installation_current())
                self.assertTrue(provider.adapter.resolve().is_relative_to(self.workspace.parent))

            # Removing the user package must leave the other provider and
            # the primary chat action available from the explicit store.
            archive, = (user_store / "resolvers").glob(f"*-{user_package}-*.tar.gz")
            with patch.dict(self.environment, DOCKPIPE_PACKAGES_ROOT=str(user_store)):
                self.uninstall(archive)
            self.assertFalse(installed[user_id].installation_current())
            self.assertTrue(installed[explicit_id].installation_current())
            self.assertEqual(set(providers.discover()), {explicit_id})
            self.verify_catalog({explicit_package})

    def test_same_version_store_switch_requires_reopening_before_dispatch(self):
        user_store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        user_store.mkdir(parents=True)
        self.compile("claude-cli")
        alternate = self.workspace.parent / "claude-cli"
        shutil.copytree(PACKAGES / "claude-cli", alternate)
        marker = alternate / "resolvers/claude-cli/assets/store-marker.txt"
        marker.write_text("User copy", encoding="utf-8")
        with patch.dict(self.environment, DOCKPIPE_PACKAGES_ROOT=str(user_store)):
            self.cli("package", "compile", "resolvers", "--from", str(alternate), "--force")

        self.environment["CLAUDE_CLI_BIN"] = sys.executable
        with patch.dict(os.environ, self.environment, clear=True):
            initial = providers.discover()
            original = initial["claude"]
            self.assertFalse((original.adapter.parent / marker.name).exists())
            self.assertTrue(original.installation_current())
            events = []
            request = {"v": 1, "op": "start", "prompt": "Only for the original worker"}
            turn = Turn(self.workspace, original, request, events.append)

            archive, = (self.store / "resolvers").glob("*-claude-cli-*.tar.gz")
            parked = archive.rename(self.workspace.parent / archive.name)
            try:
                replacement = providers.discover()["claude"]
                self.assertTrue((replacement.adapter.parent / marker.name).exists())
                self.assertTrue(replacement.installation_current())
                self.assertFalse(original.installation_current())
                self.assertEqual(original.describe(), replacement.describe())
                rows, changed = providers.check_setup(initial, threading.Event())
                self.assertTrue(changed)
                self.assertEqual(rows, [dict(original.describe(), setup_change="assets")])
                self.assertNotIn(str(self.workspace.parent), repr(rows))
                with patch.object(turn, "_spawn", side_effect=AssertionError("Unexpected launch")) as launch:
                    turn.worker.start()
                    turn.worker.join(timeout=10)
                    self.assertFalse(turn.worker.is_alive())
                    launch.assert_not_called()
                self.assertTrue(turn.launch_failed)
                self.assertFalse(turn.dispatch_started)
                self.assertIn("Reopen Agents", events[0]["text"])
            finally:
                parked.rename(archive)

            rows, changed = providers.check_setup(initial, threading.Event())
            self.assertFalse(changed)
            self.assertEqual(rows, [original.describe()])
            self.assertFalse(replacement.installation_current())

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

        compiled = check_store(self.store, VIEWS)
        output = self.workspace.parent / "export"
        self.cli("package", "build", "store", "--out", str(output))
        check_store_export(output, VIEWS, compiled)

        page = next((self.store / "resolvers").glob("*-dockpipe.agents-*.tar.gz"))
        page.rename(self.store.parent / page.name)
        self.verify_catalog(set(RESOLVERS), enabled=False)

    @unittest.skipUnless(sys.platform == "linux" and find_spec("PySide6"), "Requires Linux offscreen Qt")
    def test_idle_installed_views_never_start_provider_tools(self):
        root = self.workspace.parent
        self.store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        self.store.mkdir(parents=True)
        self.environment["DOCKPIPE_PACKAGES_ROOT"] = str(self.store)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        marker = root / "unexpected-tool"
        for name in ("claude", "codex", "go"):
            tool = tools / name
            tool.write_text('#!/bin/sh\necho "$0" >> "$IDLE_MARKER"\nexit 1\n', encoding="utf-8")
            tool.chmod(0o700)
        environment = {
            key: self.environment[key] for key in (
                "HOME", "DOCKPIPE_BIN", "DOCKPIPE_WORKDIR", "DOCKPIPE_GLOBAL_ROOT",
                "DOCKPIPE_PACKAGES_ROOT", "XDG_STATE_HOME",
            )
        }
        environment.update(
            PATH=str(tools), IDLE_MARKER=str(marker), QT_QPA_PLATFORM="offscreen",
            XDG_CACHE_HOME=str(root / "cache"), XDG_CONFIG_HOME=str(root / "config"),
        )
        self.environment = environment
        self.verify_catalog(set(), enabled=False)
        self.compile("agents")
        self.compile("agents", "workflows")
        assets = Path(self.cli("scope", "resolver", "dockpipe.agents", "assets-dir"))
        self.assertTrue(assets.resolve(strict=True).is_relative_to(root.resolve()))

        def observe(view, expected):
            archive, = (self.store / "workflows").glob(f"*-agents.{view}-*.tar.gz")
            manifest = root / f"agents.{view}.yml"
            with tarfile.open(archive) as package:
                manifest.write_bytes(package.extractfile(f"workflows/agents.{view}/package.yml").read())
            output = subprocess.check_output(
                [sys.executable, "-IB", Path(__file__).with_name("installed_idle.py"), assets, view],
                env=dict(environment, DOCKPIPE_PACKAGE_MANIFEST=str(manifest)),
                cwd=self.workspace, stdin=subprocess.DEVNULL, text=True, timeout=30,
            )
            observed = json.loads(output)
            self.assertEqual(observed["view"], view)
            self.assertTrue(observed["visible"])
            self.assertEqual(observed["providers"], expected)
            self.assertEqual(observed["unavailable"], [])
            self.assertEqual(observed["conversations"], 0)
            self.assertEqual(observed["runs"], 0)
            self.assertEqual(observed["network"], [])
            self.assertEqual(set(observed["processes"]), {CLI})
            self.assertFalse(marker.exists())
            if view == "chat":
                self.assertEqual(observed["lead_visible"], bool(expected))
                self.assertEqual(observed["setup_visible"], not expected)
            else:
                self.assertEqual(observed["rows"], 0)

        def snapshot():
            # The installed snapshot uses bash and dirname. Keep the fixture
            # executables first so any attempt to launch a provider is recorded.
            path = os.pathsep.join((str(tools), "/usr/bin", "/bin"))
            with patch.dict(self.environment, PATH=path):
                output = self.cli("--no-compile-deps", "--no-vault", "--no-data", "--workflow", "agents.snapshot")
            self.assertFalse(marker.exists())
            prefix = "::dockpipe-surface::"
            self.assertTrue(output.startswith(prefix))
            payload = json.loads(output.removeprefix(prefix))
            self.assertEqual(payload["schema"], 1)
            self.assertEqual(payload["kind"], "snapshot")
            guide, = payload["resources"]
            self.assertEqual(guide["id"], "chat-guide")
            self.assertNotIn("display", guide)
            return payload

        initial = snapshot()
        observe("chat", [])
        self.compile("claude-cli")
        observe("chat", ["claude"])
        self.compile("codex-app-server")
        self.assertEqual(snapshot(), initial)
        observe("chat", ["claude", "codex"])
        for view in ("active", "attention", "recent"):
            observe(view, [])
        for name, remaining in (("claude-cli", ["codex"]), ("codex-app-server", [])):
            archive, = (self.store / "resolvers").glob(f"*-{name}-*.tar.gz")
            self.uninstall(archive)
            self.assertEqual(snapshot(), initial)
            observe("chat", remaining)
        # Resolving assets populates Dockpipe's extraction cache. Removing
        # the archives does not guarantee eviction of those cached files.
        managed = self.workspace / "bin" / ".dockpipe"
        unexpected = [
            path.relative_to(self.workspace) for path in self.workspace.rglob("*")
            if path.is_file() and not path.is_relative_to(managed)
        ]
        self.assertEqual(unexpected, [])
        self.assertFalse(marker.exists())

    @unittest.skipUnless(sys.platform == "linux" and hasattr(os, "WNOWAIT"), "Requires confirmed writer shutdown")
    def test_installed_parallel_delegation_in_both_directions(self):
        for name in ("agents", *RESOLVERS):
            self.compile(name)
        assets = Path(self.cli("scope", "resolver", "dockpipe.agents", "assets-dir"))
        root = self.workspace.parent.resolve()
        self.assertTrue(assets.resolve().is_relative_to(root))
        tools = root / "tools"
        tools.mkdir()
        go = os.environ.get("GO_BIN") or shutil.which("go")
        self.assertTrue(go and Path(go).is_absolute(), "An installed Go toolchain is required")
        (tools / "go").symlink_to(Path(go).resolve(strict=True))
        (tools / "python3").symlink_to(sys.executable)
        for name in ("codex", "claude"):
            shutil.copyfile(Path(__file__).with_name("delegation_cli.py"), tools / name)
            (tools / name).chmod(0o700)

        # Limit native executable discovery to the offline fixtures and build tools.
        environment = {
            key: self.environment[key] for key in (
                "HOME", "DOCKPIPE_BIN", "DOCKPIPE_WORKDIR", "DOCKPIPE_GLOBAL_ROOT",
                "DOCKPIPE_PACKAGES_ROOT", "XDG_STATE_HOME", "GOCACHE",
                "AGENTS_REQUIRE_OFFSCREEN",
            ) if key in self.environment
        }
        environment.update(PATH=str(tools), XDG_CACHE_HOME=str(root / "cache"), GOPROXY="off")
        subprocess.run(
            [sys.executable, "-IB", "-X", "faulthandler", Path(__file__).with_name("installed_delegation.py"), assets],
            cwd=self.workspace, env=environment, stdin=subprocess.DEVNULL, check=True, timeout=240,
        )

    @unittest.skipUnless(os.name == "posix", "The fake CLI uses an executable Python script")
    def test_installed_history_survives_full_uninstall_and_offline_restore(self):
        root = self.workspace.parent
        self.store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        self.store.mkdir(parents=True)
        self.environment["DOCKPIPE_PACKAGES_ROOT"] = str(self.store)
        tools = root / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        fixture = tools / "claude"
        shutil.copyfile(PACKAGES / "claude-cli/tests/fake_claude.py", fixture)
        fixture.chmod(0o700)

        def workflow_manifest(name):
            archive, = (self.store / "workflows").glob(f"*-{name}-*.tar.gz")
            manifest = root / f"{name}.yml"
            with tarfile.open(archive) as package:
                manifest.write_bytes(package.extractfile(f"workflows/{name}/package.yml").read())
            return str(manifest)

        def phase(name, workspace):
            assets = self.cli("scope", "resolver", "dockpipe.agents", "assets-dir")
            self.assertTrue(Path(assets).resolve(strict=True).is_relative_to(root.resolve()))
            capture = root / f"{name}.json"
            if name == "dashboard_workspaces":
                for view in ("agents.active", "agents.attention", "agents.recent"):
                    workflow_manifest(view)
            environment = {
                key: self.environment[key] for key in (
                    "HOME", "DOCKPIPE_BIN", "DOCKPIPE_GLOBAL_ROOT", "DOCKPIPE_PACKAGES_ROOT", "XDG_STATE_HOME",
                )
            }
            if "AGENTS_REQUIRE_OFFSCREEN" in self.environment:
                environment["AGENTS_REQUIRE_OFFSCREEN"] = self.environment["AGENTS_REQUIRE_OFFSCREEN"]
            environment.update(
                PATH=str(tools), DOCKPIPE_WORKDIR=str(workspace), CLAUDE_CLI_BIN=str(fixture),
                DOCKPIPE_PACKAGE_MANIFEST=workflow_manifest("agents.chat"),
                FAKE_CLAUDE_CAPTURE=str(capture), FAKE_CLAUDE_SCENARIO="success",
            )
            subprocess.run(
                [sys.executable, "-IB", Path(__file__).with_name("installed_history.py"), assets,
                 f"InstalledHistory.{name}"],
                cwd=workspace, env=environment, stdin=subprocess.DEVNULL, check=True, timeout=45,
            )
            sends = {"seed", "resume", "send_local_draft", "send_saved_settings"}
            self.assertEqual(capture.exists(), name in sends)

        self.verify_catalog(set(), enabled=False)
        self.compile("agents")
        self.compile("agents", "workflows")
        draft_workspace = root / "queued-drafts"
        draft_workspace.mkdir()
        phase("queue_draft_link", draft_workspace)
        has_qt = find_spec("PySide6") is not None
        if has_qt:
            local = root / "local-draft"
            local.mkdir()
            phase("start_local_draft", local)
        self.compile("claude-cli")
        if has_qt:
            phase("choose_first_lead", local)
            phase("send_local_draft", local)
            rename_workspace = root / "rename"
            rename_workspace.mkdir()
            phase("review_local_rename", rename_workspace)
            phase("choose_retention", rename_workspace)
            phase("reopen_retention", rename_workspace)
            drafts = root / "concurrent-drafts"
            drafts.mkdir()
            phase("concurrent_drafts", drafts)
            settings = root / "concurrent-settings"
            settings.mkdir()
            phase("concurrent_settings", settings)
            phase("send_saved_settings", settings)
            phase("review_local_delete", local)
        phase("seed", self.workspace)
        other = root / "other-workspace"
        other.mkdir()
        phase("isolated_workspace", other)
        roots = set()
        for view in sorted(VIEWS | {"agents.snapshot"}):
            with patch.dict(self.environment, DOCKPIPE_PACKAGE_MANIFEST=workflow_manifest(view)):
                scope = json.loads(self.cli("scope", "--package", "dockpipe.agents"))
                roots.add(Path(scope["state_root"]))
        state, = roots
        history = state / "history.sqlite3"
        self.assertTrue(history.resolve().is_relative_to(root.resolve()))
        self.assertEqual(history.stat().st_mode & 0o777, 0o600)
        original = history.read_bytes()
        self.assertTrue(original)
        for archive in sorted(self.store.rglob("*.tar.gz")):
            self.uninstall(archive)
        self.verify_catalog(set(), enabled=False)
        self.assertEqual(history.read_bytes(), original)
        self.compile("agents")
        self.compile("agents", "workflows")
        self.verify_catalog(set())
        phase("offline", self.workspace)
        phase("restore_draft_link", draft_workspace)
        phase("dashboard_workspaces", self.workspace)
        self.compile("claude-cli")
        self.verify_catalog({"claude-cli"})
        phase("restored", self.workspace)
        phase("resume", self.workspace)

    @unittest.skipUnless(sys.platform == "linux", "Uses isolated executable fixtures on Linux")
    def test_non_chat_workflow_uses_each_resolver_without_agents(self):
        tests = Path(__file__).parent
        go = os.environ.get("GO_BIN") or shutil.which("go")
        self.assertTrue(go and Path(go).is_absolute())
        for resolver, provider in (("codex-app-server", "codex"), ("claude-cli", "claude")):
            with self.subTest(resolver=resolver):
                root = self.store / provider
                workspace = root / "workspace"
                workflow = workspace / "workflows" / "fixture.triage"
                workflow.mkdir(parents=True)
                tools = root / "fixture-tools"
                tools.mkdir()
                (tools / "python3").symlink_to(sys.executable)

                def install_peer(name):
                    if name == "codex":
                        (tools / "go").symlink_to(Path(go).resolve(strict=True))
                    shutil.copyfile(tests / "delegation_cli.py", tools / name)
                    (tools / name).chmod(0o700)

                install_peer(provider)
                requests = root / "requests"
                requests.mkdir()
                (workflow / "assets").mkdir()
                consumer = (tests / "workflow_consumer.py").read_text(encoding="utf-8")
                (workflow / "assets/consumer.py").write_text(
                    consumer.replace("@resolver@", resolver).replace("@provider@", provider), encoding="utf-8",
                )
                for name in ("config.yml", "package.yml"):
                    template = (tests / "triage" / (name + ".in")).read_text(encoding="utf-8")
                    (workflow / name).write_text(template.replace("@resolver@", resolver), encoding="utf-8")
                shutil.copyfile(tests / "triage/launch.sh", workflow / "launch.sh")
                (workflow / "launch.sh").chmod(0o700)
                environment = {
                    key: self.environment[key] for key in (
                        "HOME", "DOCKPIPE_BIN", "DOCKPIPE_GLOBAL_ROOT", "XDG_STATE_HOME", "GOCACHE",
                    ) if key in self.environment
                }
                environment.update(
                    DOCKPIPE_WORKDIR=str(workspace), DOCKPIPE_GLOBAL_ROOT=str(root / "global"),
                    DOCKPIPE_PACKAGES_ROOT=str(root / "global/packages"),
                    PATH=os.pathsep.join((str(tools), "/usr/bin", "/bin")),
                )
                with patch.object(self, "workspace", workspace), patch.object(self, "environment", environment):
                    self.compile(resolver)
                    self.verify_catalog({resolver}, enabled=False)
                    self.cli("workflow", "validate", str(workflow / "config.yml"))
                    self.cli("package", "compile", "workflows", "--from", str(workflow), "--force")
                    workflow.rename(root / "uninstalled-source")
                    self.check_triage(provider, requests)

                    peer, = set(RESOLVERS) - {resolver}
                    peer_tool = "claude" if provider == "codex" else "codex"
                    install_peer(peer_tool)
                    self.compile(peer)
                    self.verify_catalog(set(RESOLVERS), enabled=False)
                    self.check_triage(provider, requests)

                    for phase in ("classification", "priority"):
                        with self.subTest(disconnect=phase):
                            self.check_triage_disconnect(provider, requests, phase)

                    replacement = root / "replacement" / resolver
                    shutil.copytree(PACKAGES / resolver, replacement)
                    adapter = replacement / "resolvers" / resolver / "assets/adapter.py"
                    with adapter.open("a", encoding="utf-8") as output:
                        output.write("\n# Same version, different installed content.\n")

                    def replace_adapter():
                        self.cli("package", "compile", "resolvers", "--from", str(replacement), "--force")

                    self.check_triage_catalog_change(
                        provider, requests, replace_adapter,
                        "The installed execution resolver changed before continuation.",
                    )
                    archive, = (root / "global/packages/resolvers").glob(f"*-{resolver}-*.tar.gz")
                    self.check_triage_catalog_change(
                        provider, requests, lambda: self.uninstall(archive),
                        "The declared execution resolver is unavailable or ambiguous.",
                    )
                    self.verify_catalog({peer}, enabled=False)
                    before = set(requests.glob("*.json"))
                    with self.assertRaises(subprocess.CalledProcessError) as failed:
                        self.run_triage(stderr=subprocess.PIPE)
                    self.assertIn("The declared execution resolver is unavailable or ambiguous.", failed.exception.stderr)
                    self.assertEqual(set(requests.glob("*.json")), before)
                    self.assertFalse((workspace / "triage.json").exists())
                    self.check_incompatible_resolvers(root, resolver, requests)
                    self.compile(resolver)
                    self.verify_catalog(set(RESOLVERS), enabled=False)
                    self.check_triage(provider, requests)

    def check_triage_disconnect(self, provider, requests, phase):
        # The peer streams the expected word, then exits before native completion.
        # Even a plausible answer cannot authorize publishing a report or retrying.
        before = set(requests.glob("*.json"))
        marker = requests / f"disconnect-{phase}"
        marker.touch()
        try:
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.run_triage(stderr=subprocess.PIPE)
        finally:
            marker.unlink()
        self.assertIn("Unconfirmed provider outcome.", failure.exception.stderr)
        self.assertFalse((self.workspace / "triage.json").exists())
        records = self.triage_requests(requests, before)
        self.assertEqual(len(records), 1 if phase == "classification" else 2)
        self.verify_triage_turns(provider, records)
        for stream in (failure.exception.stdout, failure.exception.stderr):
            self.assertNotIn("Traceback", stream)
            for record in records:
                self.assertNotIn(record["thread"], stream)
                self.assertNotIn(record["prompt"], stream)

    def check_triage_catalog_change(self, provider, requests, change, expected_error):
        before = set(requests.glob("*.json"))
        pause = requests / "pause-before-resume"
        classified = requests / "classified"
        self.assertFalse(classified.exists())
        pause.touch()
        with ThreadPoolExecutor(max_workers=1) as executor:
            run = executor.submit(self.run_triage, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 150
                while not classified.exists():
                    if run.done():
                        run.result()
                        self.fail("The workflow continued without pausing for the catalog change.")
                    if time.monotonic() >= deadline:
                        self.fail("The first provider turn did not finish.")
                    time.sleep(0.02)
                change()
            finally:
                pause.unlink()
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                run.result()
        classified.unlink()
        self.assertIn(expected_error, failure.exception.stderr)
        first, = set(requests.glob("*.json")) - before
        record = json.loads(first.read_text(encoding="utf-8"))
        self.assertEqual(record["provider"], provider)
        self.assertEqual(record["prompt"], "Classify issue: build failed")
        self.assertFalse(record["resumed"])
        self.assertFalse((self.workspace / "triage.json").exists())

    def check_incompatible_resolvers(self, root, resolver, requests):
        before = set(requests.glob("*.json"))
        for field, value in (("version", "0.2.0"), ("id", "replacement"), ("v", True)):
            with self.subTest(field=field):
                changed = root / "changed" / field / resolver
                shutil.copytree(PACKAGES / resolver, changed)
                package = changed / "resolvers" / resolver
                if field == "version":
                    for manifest in (changed / "package.yml", package / "package.yml"):
                        original = manifest.read_text(encoding="utf-8")
                        self.assertIn("version: 0.1.0", original)
                        manifest.write_text(original.replace("version: 0.1.0", f"version: {value}"), encoding="utf-8")
                    reason = "Unexpected execution resolver version."
                else:
                    descriptor = package / "assets/agents-provider.json"
                    metadata = json.loads(descriptor.read_text(encoding="utf-8"))
                    metadata[field] = value
                    descriptor.write_text(json.dumps(metadata), encoding="utf-8")
                    reason = "Unsupported execution contract."

                self.cli("package", "compile", "resolvers", "--from", str(changed), "--force")
                archive, = (root / "global/packages/resolvers").glob(f"*-{resolver}-*.tar.gz")
                try:
                    with self.assertRaises(subprocess.CalledProcessError) as mismatch:
                        self.run_triage(stderr=subprocess.PIPE)
                    self.assertIn(reason, mismatch.exception.stderr)
                    self.assertEqual(set(requests.glob("*.json")), before)
                    self.assertFalse((self.workspace / "triage.json").exists())
                finally:
                    self.uninstall(archive)

    def run_triage(self, *, stderr=None):
        self.cli(
            "--no-compile-deps", "--no-vault", "--no-data", "--workflow", "fixture.triage",
            timeout=210, stderr=stderr,
        )

    def check_triage(self, provider, requests):
        before = set(requests.glob("*.json"))
        self.run_triage()
        report = self.workspace / "triage.json"
        self.assertEqual(json.loads(report.read_text(encoding="utf-8")), {"label": "build", "priority": "high"})
        report.rename(self.workspace / f"triage-{len(before)}.json")
        records = self.triage_requests(requests, before)
        self.assertEqual(len(records), 2)
        self.verify_triage_turns(provider, records)

    @staticmethod
    def triage_requests(requests, before):
        paths = set(requests.glob("*.json")) - before
        records = [json.loads(path.read_text(encoding="utf-8")) for path in paths]
        return sorted(records, key=lambda item: item["resumed"])

    def verify_triage_turns(self, provider, records):
        first = records[0]
        self.assertFalse(first["resumed"])
        self.assertEqual(first["prompt"], "Classify issue: build failed")
        if len(records) == 2:
            second = records[1]
            self.assertTrue(second["resumed"])
            self.assertEqual(first["thread"], second["thread"])
            self.assertEqual(second["prompt"], "Prioritize the same issue")
        for record in records:
            self.assertEqual(record["provider"], provider)
            if provider == "codex":
                self.assertEqual(record["settings"]["sandbox"], "read-only")
                self.assertEqual(record["turn"]["sandboxPolicy"]["type"], "readOnly")
                self.assertEqual(record["turn"]["approvalPolicy"], "never")
            else:
                arguments = record["arguments"]
                self.assertIn("--safe-mode", arguments)
                self.assertEqual(arguments[arguments.index("--tools") + 1], "")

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

    @unittest.skipUnless(os.name == "posix", "The fake CLI uses an executable Python script")
    def test_installed_claude_resumes_after_codex_removal(self):
        self.store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        self.store.mkdir(parents=True)
        self.environment["DOCKPIPE_PACKAGES_ROOT"] = str(self.store)
        for name in RESOLVERS:
            self.compile(name)

        tools = self.workspace.parent / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        fixture = tools / "claude"
        shutil.copyfile(PACKAGES / "claude-cli/tests/fake_claude.py", fixture)
        fixture.chmod(0o700)
        capture = tools / "request.json"
        self.environment.update(
            PATH=str(tools),
            CLAUDE_CLI_BIN=str(fixture),
            FAKE_CLAUDE_SCENARIO="success",
            FAKE_CLAUDE_CAPTURE=str(capture),
        )

        def send(provider, prompt, **options):
            request = {
                "v": 1, "op": "start", "prompt": prompt, "read_only": True,
                "model": "sonnet", "reasoning": "medium", **options,
            }
            events = []
            turn = Turn(self.workspace, provider, request, events.append)
            turn.worker.start()
            turn.worker.join(timeout=15)
            self.assertFalse(turn.worker.is_alive())
            self.assertEqual(events[-1]["type"], "done")
            return events

        with patch.dict(os.environ, self.environment, clear=True):
            installed = providers.discover()
            self.assertEqual(set(installed), {"claude", "codex"})
            claude = installed["claude"]
            self.assertTrue(claude.adapter.resolve().is_relative_to(self.workspace.parent))
            first = send(claude, "First turn")
            self.assertEqual(first[-1]["status"], "success", first)
            self.assertEqual(first[0], {"type": "thread", "thread": "native-session-123"})
            thread = first[0]["thread"]

            archive = next((self.store / "resolvers").glob("*-codex-app-server-*.tar.gz"))
            self.uninstall(archive)
            self.assertEqual(set(providers.discover()), {"claude"})
            resumed = send(claude, "Follow up", thread=thread)
            self.assertEqual(resumed[-1]["status"], "success", resumed)
            self.assertEqual(resumed[0], first[0])
            sent = json.loads(capture.read_text(encoding="utf-8"))
            self.assertEqual(sent["prompt"], "Follow up")
            arguments = sent["arguments"]
            for flag, value in (
                ("--resume", thread), ("--model", "sonnet"), ("--effort", "medium"),
                ("--tools", ""), ("--permission-mode", "default"),
            ):
                self.assertEqual(arguments.count(flag), 1)
                self.assertEqual(arguments[arguments.index(flag) + 1], value)

            os.environ["FAKE_CLAUDE_SCENARIO"] = "signed_out"
            denied = send(claude, "Do not dispatch", thread=thread)
            self.assertEqual([event["type"] for event in denied], ["done"])
            self.assertEqual(denied[0]["status"], "failure")
            self.assertEqual(json.loads(capture.read_text(encoding="utf-8")), sent)

            os.environ["FAKE_CLAUDE_SCENARIO"] = "trailing_assistant"
            malformed = send(claude, "Reject late content", thread=thread)
            self.assertEqual(malformed[-1]["status"], "failure")
            self.assertNotIn("private late text", json.dumps(malformed))

    def test_uninstall_while_a_live_adapter_waits_for_write_approval(self):
        self.store = Path(self.environment["DOCKPIPE_GLOBAL_ROOT"]) / "packages"
        self.store.mkdir(parents=True)
        self.environment["DOCKPIPE_PACKAGES_ROOT"] = str(self.store)
        source = self.workspace.parent / "fixture-package"
        resolver = source / "resolvers" / "fixture"
        assets = resolver / "assets"
        assets.mkdir(parents=True)
        (resolver / "profile").write_text("# Offline interactive resolver\n", encoding="utf-8")
        (resolver / "package.yml").write_text(
            "schema: 1\nkind: resolver\nname: fixture\nversion: 0.1.0\n"
            "namespace: dockpipeproject\ntitle: Fixture\ncapability: agents.chat\n",
            encoding="utf-8",
        )
        descriptor = {
            "v": 1, "id": "fixture", "name": "Fixture", "command": ["python3", "adapter.py"],
            "requires": ["python3"], "capabilities": ["resume", "approval"],
        }
        (assets / "agents-provider.json").write_text(json.dumps(descriptor), encoding="utf-8")
        shutil.copyfile(Path(__file__).with_name("worker.py"), assets / "adapter.py")
        self.cli("package", "compile", "resolvers", "--from", str(source), "--force")
        archive = next((self.store / "resolvers").glob("*-fixture-*.tar.gz"))
        state = self.workspace.parent / "fixture-state"
        state.mkdir()
        request = {
            "v": 1, "op": "start", "prompt": "expire write request",
            "state_dir": str(state), "read_only": False,
        }
        waiting = threading.Event()
        events = []

        def record(event):
            events.append(event)
            if event["type"] == "approval":
                waiting.set()

        with patch.dict(os.environ, self.environment, clear=True):
            provider = providers.discover()["fixture"]
            turn = Turn(self.workspace, provider, request, record)
            try:
                turn.worker.start()
                self.assertTrue(waiting.wait(timeout=8), events)
                self.uninstall(archive)
                turn.control({"op": "decision", "id": "pending", "allow": True})
                turn.worker.join(timeout=8)
                self.assertFalse(turn.worker.is_alive())
            finally:
                if turn.worker.is_alive():
                    turn.cancel()
                    turn.worker.join(timeout=8)
        self.assertEqual(turn.blocked_request_id, "pending")
        self.assertEqual([event["type"] for event in events], ["thread", "approval", "done"])
        self.assertEqual(events[-1]["status"], "cancelled")
        self.assertEqual(len(list(state.glob("*.json"))), 1)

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
