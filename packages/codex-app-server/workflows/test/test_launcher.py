"""Verify that a project cannot supply the launcher's dependency probes."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[2] / "resolvers/codex-app-server/assets"
sys.path.insert(0, str(ASSETS))

import adapter


class DescriptorTests(unittest.TestCase):
    def test_optional_inspection_capabilities_preserve_legacy_sections(self):
        descriptor = json.loads((ASSETS / "agents-provider.json").read_text(encoding="utf-8"))
        self.assertIn("archive_descendants", descriptor["capabilities"])
        self.assertIn("review", descriptor["capabilities"])
        self.assertIn("thread_actions", descriptor["capabilities"])
        self.assertIn("thread_search", descriptor["capabilities"])
        self.assertIn("workspace_files", descriptor["capabilities"])
        self.assertIn("question_forms", descriptor["capabilities"])
        self.assertEqual(descriptor["inspect"], [
            "models", "account", "usage", "skills", "mcp", "plugins",
            "threads", "archived_threads", "thread_messages",
        ])


class LauncherTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "XDG cache paths")
    def test_cache_must_resolve_outside_project(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            project = root / "project"
            project.mkdir()
            alias = root / "alias"
            alias.symlink_to(project, target_is_directory=True)
            with patch.object(Path, "cwd", return_value=project):
                for directory in (project, alias):
                    with patch.dict(os.environ, XDG_CACHE_HOME=str(directory)):
                        with self.assertRaises(ValueError):
                            adapter.tool_cache()
                self.assertFalse((project / "dockpipe").exists())
                with patch.dict(os.environ, XDG_CACHE_HOME=str(root / "private")):
                    self.assertTrue(adapter.tool_cache().is_relative_to(root / "private"))

    @unittest.skipUnless(os.name == "posix", "POSIX executable aliases")
    def test_launch_uses_checked_target_even_when_intermediate_link_changes(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            project = root / "project"
            external = root / "tools"
            project.mkdir()
            external.mkdir()
            (external / "go").touch(mode=0o700)
            alias = root / "bin"
            alias.symlink_to(project / "link", target_is_directory=True)
            link = project / "link"
            link.symlink_to(external, target_is_directory=True)
            with patch.object(Path, "cwd", return_value=project):
                with patch.object(os, "get_exec_path", return_value=[str(alias)]):
                    selected = adapter.installed_tool("go")
            link.unlink()
            link.symlink_to(project, target_is_directory=True)
            self.assertEqual(Path(selected), external / "go")

    def test_dependency_lookup_ignores_workspace_and_relative_paths(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            project = root / "project"
            installed = root / "installed"
            name = "go.exe" if os.name == "nt" else "go"
            for directory in (project, installed):
                directory.mkdir()
                tool = directory / name
                tool.touch(mode=0o700)

            with patch.object(Path, "cwd", return_value=project):
                with patch.object(os, "get_exec_path", return_value=[".", str(project)]):
                    with self.assertRaises(ValueError):
                        adapter.installed_tool("go")
                with patch.object(os, "get_exec_path", return_value=[str(project), str(installed)]):
                    self.assertEqual(adapter.installed_tool("go"), str(installed / name))

class SafeEnvironmentTests(unittest.TestCase):
    def test_bridge_build_forbids_module_downloads_without_changing_provider_environment(self):
        inherited = {"GOPROXY": "direct", "GOPRIVATE": "*", "GONOPROXY": "*", "GOTOOLCHAIN": "auto"}
        with patch.dict(os.environ, inherited):
            with patch.object(adapter, "installed_tool", return_value=sys.executable):
                with patch.object(adapter, "bridge_binary", return_value=Path("bridge")) as build:
                    with patch.object(os, "execve") as launch:
                        adapter.main()
        environment = build.call_args.args[2]
        self.assertEqual(environment["GOPROXY"], "off")
        self.assertEqual(environment["GONOPROXY"], "none")
        self.assertEqual(environment["GOTOOLCHAIN"], "local")
        self.assertEqual(launch.call_args.args[2]["GOPROXY"], "direct")
        self.assertEqual(launch.call_args.args[2]["GONOPROXY"], "*")

    def test_filtered_path_is_canonical_and_preserves_external_node_directory(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            project, node = root / "project", root / "node"
            project.mkdir()
            node.mkdir()
            with patch.object(Path, "cwd", return_value=project):
                with patch.object(os, "get_exec_path", return_value=[".", str(project), str(node)]):
                    self.assertEqual(adapter.trusted_path_directories(), [node])

    def test_windows_npm_discovers_native_optional_package_without_shim_execution(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            project, npm = root / "project", root / "npm"
            project.mkdir()
            npm.mkdir()
            (npm / "codex.cmd").write_text("unchecked shell shim")
            native = npm / "node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe"
            native.parent.mkdir(parents=True)
            native.touch(mode=0o700)
            with patch.object(Path, "cwd", return_value=project):
                with patch.object(os, "get_exec_path", return_value=[str(npm)]):
                    with patch.object(sys, "platform", "win32"):
                        with patch.object(adapter.platform, "machine", return_value="AMD64"):
                            self.assertEqual(adapter.installed_tool("codex"), str(native))

    def test_missing_codex_allows_only_local_bridge_operations(self):
        def find_tool(name):
            if name == "codex":
                raise ValueError("Codex is not installed")
            return sys.executable

        with patch.dict(os.environ, {"DOCKPIPE_AGENTS_CODEX_BIN": "original"}):
            with patch.object(adapter, "installed_tool", side_effect=find_tool):
                with patch.object(adapter, "bridge_binary", return_value=Path("bridge")):
                    with patch.object(os, "execve") as launch:
                        adapter.main()
        environment = launch.call_args.args[2]
        self.assertEqual(environment["DOCKPIPE_AGENTS_CODEX_LOCAL_ONLY"], "1")
        self.assertNotIn("DOCKPIPE_AGENTS_CODEX_BIN", environment)

    def test_filtered_path_is_inherited_by_build_and_bridge_exec(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            project, tools = root / "project", root / "tools"
            project.mkdir()
            tools.mkdir()
            suffix = ".exe" if sys.platform == "win32" else ""
            for name in ("go", "codex"):
                (tools / (name + suffix)).touch(mode=0o700)
            entries = [".", str(project), str(tools)]
            with patch.object(Path, "cwd", return_value=project):
                with patch.object(os, "get_exec_path", return_value=entries):
                    with patch.dict(os.environ, {"PATH": os.pathsep.join(entries), "DOCKPIPE_AGENTS_CODEX_BIN": "original"}):
                        with patch.object(adapter, "bridge_binary", return_value=tools / ("bridge" + suffix)) as build:
                            with patch.object(os, "execve") as launch:
                                adapter.main()
                            expected = str(tools)
                            self.assertEqual(build.call_args.args[2]["PATH"], expected)
                            self.assertEqual(launch.call_args.args[2]["PATH"], expected)
                            self.assertEqual(launch.call_args.args[2]["DOCKPIPE_AGENTS_CODEX_BIN"], str(tools / ("codex" + suffix)))
                            self.assertEqual(os.environ["DOCKPIPE_AGENTS_CODEX_BIN"], "original")


if __name__ == "__main__":
    unittest.main()
