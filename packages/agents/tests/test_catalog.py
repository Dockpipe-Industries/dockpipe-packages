"""Compile isolated source packages and inspect their installed contribution matrix."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


PACKAGES = Path(__file__).resolve().parents[2]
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
        self.assertEqual({action["workflow_id"] for action in pages[0]["actions"]}, VIEWS)
        self.assertTrue(Path(pages[0]["snapshot"]).is_file())
        for name in expected:
            assets = Path(self.cli("scope", "resolver", name, "assets-dir"))
            self.assertFalse(assets.is_relative_to(PACKAGES))
            self.assertTrue((assets / "adapter.py").is_file())
            metadata = json.loads((assets / "agents-provider.json").read_text(encoding="utf-8"))
            self.assertEqual(metadata["command"], ["python3", "adapter.py"])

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
