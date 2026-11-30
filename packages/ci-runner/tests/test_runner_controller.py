import importlib.util
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PACKAGE = Path(__file__).resolve().parents[1]
WORKFLOWS = PACKAGE / "resolvers/dockpipe.github.actions-runner/assets/workflows"
SCRIPT = WORKFLOWS / "runner-controller/assets/scripts/runner-controller.py"
SPEC = importlib.util.spec_from_file_location("runner_controller", SCRIPT)
CONTROLLER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONTROLLER)

ORG_PATH = "/orgs/example/actions"
WORKFLOW = "example/repo/.github/workflows/pilot.yml@refs/heads/dev"
GROUP = {
    "id": 7,
    "default": False,
    "visibility": "selected",
    "restricted_to_workflows": True,
    "selected_workflows": [WORKFLOW],
}
RUNNER = {"id": 9, "name": "dockpipe-pilot", "status": "offline", "busy": False}


class RunnerControllerTests(unittest.TestCase):
    def prepare(self, output):
        return CONTROLLER.prepare(
            "controller-secret", ORG_PATH, 7, WORKFLOW, "dockpipe-pilot", "dockpipe-arm64", output
        )

    def test_accepts_only_one_trusted_workflow_and_writes_private_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            replies = [GROUP, {"runner": RUNNER, "encoded_jit_config": "e30="}]
            with patch.object(CONTROLLER, "github_request", side_effect=replies) as request:
                self.assertEqual(self.prepare(output), RUNNER)
            self.assertEqual(request.call_args.args[1], f"{ORG_PATH}/runners/generate-jitconfig")
            self.assertEqual(request.call_args.args[2]["labels"], ["dockpipe-arm64"])
            self.assertEqual(output.read_text(encoding="ascii"), "e30=")
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)

    def test_group_with_broader_access_is_refused_before_registration(self):
        for wrong in (
            {"default": True},
            {"visibility": "all"},
            {"restricted_to_workflows": False},
            {"selected_workflows": [WORKFLOW, "unexpected"]},
        ):
            with self.subTest(wrong=wrong), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / "runner.jit"
                with patch.object(CONTROLLER, "github_request", return_value={**GROUP, **wrong}) as request:
                    with self.assertRaisesRegex(CONTROLLER.ControllerError, "trusted workflow"):
                        self.prepare(output)
                self.assertEqual(request.call_count, 1)
                self.assertFalse(output.exists())

    def test_refuses_existing_output_without_registering(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            output.write_text("existing")
            with patch.object(CONTROLLER, "github_request", return_value=GROUP) as request:
                with self.assertRaises(FileExistsError):
                    self.prepare(output)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(output.read_text(), "existing")

    def test_malformed_registration_removes_empty_output_and_identifies_runner(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            replies = [GROUP, {"runner": RUNNER, "encoded_jit_config": "invalid!"}]
            with patch.object(CONTROLLER, "github_request", side_effect=replies):
                with self.assertRaisesRegex(CONTROLLER.ControllerError, "runner 9"):
                    self.prepare(output)
            self.assertFalse(output.exists())
