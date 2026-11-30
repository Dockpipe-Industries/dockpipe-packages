import importlib.util
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
WORKFLOW = PACKAGE / "resolvers/dockpipe.github.actions-runner/assets/workflows/runner-session"
SCRIPT = WORKFLOW / "assets/scripts/runner-session.py"
SPEC = importlib.util.spec_from_file_location("runner_session", SCRIPT)
SESSION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SESSION)


class RunnerSessionTests(unittest.TestCase):
    def setUp(self):
        self.lock = json.loads(SESSION.LOCK_PATH.read_text(encoding="utf-8"))

    def test_platform_selection_covers_six_locked_archives(self):
        systems = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}
        machines = {"AMD64": "x64", "aarch64": "arm64"}
        targets = set()
        for system, os_name in systems.items():
            for machine, architecture in machines.items():
                with self.subTest(system=system, machine=machine):
                    asset = SESSION.select_asset(self.lock, system, machine)
                    targets.add(asset["target"])
                    self.assertEqual(asset["target"], f"{os_name}/{architecture}")
                    self.assertTrue(asset["url"].endswith(asset["filename"]))
                    self.assertEqual(len(asset["sha256"]), 64)
        self.assertEqual(targets, set(self.lock["assets"]))

    def test_unsupported_platform_fails(self):
        for system, machine in (("FreeBSD", "amd64"), ("Linux", "ppc64le")):
            with self.subTest(system=system, machine=machine):
                with self.assertRaisesRegex(SESSION.RunnerError, "Unsupported"):
                    SESSION.select_asset(self.lock, system, machine)

    def test_archive_verification_checks_size_and_content(self):
        contents = b"runner asset"
        asset = {"size": len(contents), "sha256": hashlib.sha256(contents).hexdigest()}
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source"
            staged = Path(temporary) / "staged"
            source.write_bytes(contents)
            SESSION.verify_archive(source, asset, staged)
            self.assertEqual(staged.read_bytes(), contents)
            for invalid in (b"short", b"invalid data", b"too much data"):
                source.write_bytes(invalid)
                with self.assertRaisesRegex(SESSION.RunnerError, "pinned"):
                    SESSION.verify_archive(source, asset)

    def test_bad_secret_cannot_enter_launch_arguments(self):
        self.assertEqual(SESSION.decode_job_config("e30="), "e30=")
        for invalid in ("", "abc&def", "e30=\n"):
            with self.assertRaisesRegex(SESSION.RunnerError, "JIT configuration"):
                SESSION.decode_job_config(invalid)

    def test_run_requires_opt_in_and_scrubs_controller_tokens(self):
        environment = {
            "DOCKPIPE_CI_RUNNER_OPERATION": "run-once",
            "DOCKPIPE_CI_RUNNER_ARCHIVE": str(Path.cwd() / "archive"),
            "DOCKPIPE_GITHUB_JIT_CONFIG": "e30=",
            "GH_TOKEN": "controller-token",
            "CUSTOM_VAULT_TOKEN": "private-token",
            "PATH": "/guest/bin",
        }
        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaisesRegex(SESSION.RunnerError, "explicit enablement"):
                SESSION.main()
            os.environ["DOCKPIPE_CI_RUNNER_ENABLE"] = "true"
            with patch.object(SESSION, "run_session", return_value=43) as run:
                self.assertEqual(SESSION.main(), 43)
                self.assertEqual(run.call_args.args[2], "e30=")
                self.assertEqual(run.call_args.args[3], {"PATH": "/guest/bin"})

    def test_linux_session_launches_verified_listener_and_cleans_workspace(self):
        contents = b"test listener"
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "asset.tar.gz"
            with tarfile.open(archive, "w:gz") as bundle:
                listener = tarfile.TarInfo("bin/Runner.Listener")
                listener.mode = 0o755
                listener.size = len(contents)
                bundle.addfile(listener, io.BytesIO(contents))
            asset = {
                "filename": archive.name,
                "target": "linux/x64",
                "size": archive.stat().st_size,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
            workspaces = []

            def execute(arguments, *, cwd, env, check):
                workspaces.append(cwd)
                self.assertEqual(Path(arguments[0]).read_bytes(), contents)
                self.assertEqual(arguments[1:], ["run", "--jitconfig", "e30="])
                self.assertEqual(env, {})
                self.assertFalse(check)
                return subprocess.CompletedProcess(arguments, 7)

            with patch.object(SESSION.subprocess, "run", side_effect=execute):
                self.assertEqual(SESSION.run_session(archive, asset, "e30=", {}), 7)
            self.assertEqual(len(workspaces), 1)
            self.assertFalse(workspaces[0].exists())

    def test_default_cli_operation_only_reports_a_locked_asset(self):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT)],
            env={key: value for key, value in os.environ.items() if not key.startswith("DOCKPIPE_CI_RUNNER_")},
            check=True,
            capture_output=True,
            text=True,
        )
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt["protocol"], "dockpipe.ci.runner/v1")
        self.assertIn(receipt["target"], self.lock["assets"])
