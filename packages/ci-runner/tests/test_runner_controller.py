import base64
import importlib.util
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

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
JIT_FILES = {".runner": "e30=", ".credentials": "e30=", ".credentials_rsaparams": "e30="}
JIT_CONFIG = base64.b64encode(json.dumps(JIT_FILES).encode("utf-8")).decode("ascii")


class RunnerControllerTests(unittest.TestCase):
    def prepare(self, output):
        return CONTROLLER.prepare(
            "controller-secret", ORG_PATH, 7, WORKFLOW, "dockpipe-pilot", "dockpipe-arm64", output
        )

    def test_accepts_only_one_trusted_workflow_and_writes_private_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            replies = [GROUP, {"runner": RUNNER, "encoded_jit_config": JIT_CONFIG}]
            with patch.object(CONTROLLER, "github_request", side_effect=replies) as request:
                self.assertEqual(self.prepare(output), RUNNER)
            self.assertEqual(request.call_args.args[1], f"{ORG_PATH}/runners/generate-jitconfig")
            self.assertEqual(request.call_args.args[2]["labels"], ["dockpipe-arm64"])
            self.assertEqual(output.read_text(encoding="ascii"), JIT_CONFIG)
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
            replies = [GROUP, {"runner": RUNNER, "encoded_jit_config": "invalid!"}, RUNNER, None]
            with patch.object(CONTROLLER, "github_request", side_effect=replies) as request:
                with self.assertRaisesRegex(CONTROLLER.ControllerError, "runner 9.*revoked"):
                    self.prepare(output)
                self.assertEqual(request.call_args_list[-2:], [
                    call("controller-secret", f"{ORG_PATH}/runners/9"),
                    call("controller-secret", f"{ORG_PATH}/runners/9", method="DELETE"),
                ])
            self.assertFalse(output.exists())

    def test_publish_collision_preserves_the_other_file_and_revokes(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            replies = [GROUP, {"runner": RUNNER, "encoded_jit_config": JIT_CONFIG}, RUNNER, None]

            def competing_writer(staged, target):
                self.assertEqual(staged.read_text(encoding="ascii"), JIT_CONFIG)
                self.assertFalse(target.exists())
                target.write_text("other handoff", encoding="ascii")
                raise FileExistsError()

            with patch.object(CONTROLLER, "github_request", side_effect=replies) as request:
                with patch.object(CONTROLLER.os, "link", side_effect=competing_writer):
                    with self.assertRaisesRegex(CONTROLLER.ControllerError, "runner 9.*revoked"):
                        self.prepare(output)
                self.assertEqual(request.call_args, call("controller-secret", f"{ORG_PATH}/runners/9", method="DELETE"))
            self.assertEqual(output.read_text(encoding="ascii"), "other handoff")
            self.assertEqual(list(output.parent.iterdir()), [output])

    def test_unconfirmed_registration_requires_reconciliation_without_deleting(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            replies = [GROUP, CONTROLLER.ControllerError("request failed")]
            with patch.object(CONTROLLER, "github_request", side_effect=replies) as request:
                with self.assertRaisesRegex(CONTROLLER.ControllerError, "dockpipe-pilot.*unknown"):
                    self.prepare(output)
                self.assertEqual(request.call_count, 2)
            self.assertEqual(list(output.parent.iterdir()), [])

    def test_revoke_refuses_a_different_or_active_runner(self):
        for wrong in ({"id": 10}, {"name": "other"}, {"status": "online"}, {"busy": True}, {"busy": None}):
            with self.subTest(wrong=wrong):
                with patch.object(CONTROLLER, "github_request", return_value={**RUNNER, **wrong}) as request:
                    with self.assertRaises(CONTROLLER.ControllerError):
                        CONTROLLER.revoke("controller-secret", ORG_PATH, 9, "dockpipe-pilot")
                    self.assertEqual(request.call_args_list, [call("controller-secret", f"{ORG_PATH}/runners/9")])

    def test_failed_rollback_reports_the_exact_runner_for_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "runner.jit"
            replies = [
                GROUP,
                {"runner": RUNNER, "encoded_jit_config": "invalid!"},
                RUNNER,
                CONTROLLER.ControllerError("delete failed"),
            ]
            with patch.object(CONTROLLER, "github_request", side_effect=replies):
                with self.assertRaisesRegex(CONTROLLER.ControllerError, "runner 9.*revoke it before retrying"):
                    self.prepare(output)
            self.assertFalse(output.exists())

    def test_delete_requires_githubs_no_content_receipt(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        with patch.object(CONTROLLER, "build_opener", return_value=opener):
            response.status = 200
            with self.assertRaisesRegex(CONTROLLER.ControllerError, "did not confirm"):
                CONTROLLER.github_request("controller-secret", f"{ORG_PATH}/runners/9", method="DELETE")
            response.status = 204
            self.assertIsNone(CONTROLLER.github_request("controller-secret", f"{ORG_PATH}/runners/9", method="DELETE"))
        self.assertEqual(opener.open.call_args.args[0].get_method(), "DELETE")
        response.read.assert_not_called()
