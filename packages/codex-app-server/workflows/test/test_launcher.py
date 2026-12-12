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
