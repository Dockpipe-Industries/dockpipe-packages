"""Verify that a project cannot supply the launcher's dependency probes."""

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ASSETS = Path(__file__).resolve().parents[2] / "resolvers/codex-app-server/assets"
sys.path.insert(0, str(ASSETS))

import adapter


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


if __name__ == "__main__":
    unittest.main()
