#!/usr/bin/env python3
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

API_ROOT = "https://api.github.com"
API_VERSION = "2026-03-10"
MAX_RESPONSE = 1024 * 1024
NAME_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,63}")
LABEL_PATTERN = re.compile(r"dockpipe-[a-z0-9][a-z0-9-]{0,55}")


class ControllerError(Exception):
    pass


class RefuseRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        return None


def github_request(token, path, payload=None, *, method=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(
        f"{API_ROOT}{path}",
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": API_VERSION,
        },
    )
    try:
        with build_opener(RefuseRedirects()).open(request, timeout=20) as response:
            if method == "DELETE":
                if response.status != 204:
                    raise ControllerError("GitHub did not confirm runner removal")
                return
            body = response.read(MAX_RESPONSE + 1)
    except HTTPError as error:
        raise ControllerError(f"GitHub returned HTTP {error.code} for {request.get_method()}") from None
    except URLError:
        raise ControllerError(f"GitHub request failed for {request.get_method()}") from None
    if len(body) > MAX_RESPONSE:
        raise ControllerError("GitHub response exceeded the size limit")
    try:
        result = json.loads(body)
    except (ValueError, UnicodeError):
        raise ControllerError("GitHub returned an invalid JSON response") from None
    if not isinstance(result, dict):
        raise ControllerError("GitHub did not return a JSON object")
    return result


def positive_id(value, subject):
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
        value = int(value)
    if type(value) is not int or value < 1:
        raise ControllerError(f"Set a positive GitHub {subject} ID")
    return value


def runner_status(runner, expected_name):
    if runner.get("name") != expected_name:
        raise ControllerError("GitHub runner name does not match the requested runner")
    return {
        "id": positive_id(runner.get("id"), "runner"),
        "name": expected_name,
        "status": runner.get("status"),
        "busy": runner.get("busy"),
    }


def get_runner(token, origin, runner_id, name):
    receipt = runner_status(github_request(token, f"{origin}/runners/{runner_id}"), name)
    if receipt["id"] != runner_id:
        raise ControllerError("GitHub runner ID does not match the requested runner")
    return receipt


def revoke(token, origin, runner_id, name):
    receipt = get_runner(token, origin, runner_id, name)
    if receipt["status"] != "offline" or receipt["busy"] is not False:
        raise ControllerError("Stop the guest and wait for the runner to be offline and idle before revoking it")

    github_request(token, f"{origin}/runners/{runner_id}", method="DELETE")
    return {"id": runner_id, "name": name, "revoked": True}


def private_config_path(supplied):
    if os.name != "posix":
        raise ControllerError("The controller needs a POSIX private file store")
    if not supplied:
        raise ControllerError("Provide an output path for the guest JIT configuration")
    output = Path(supplied)
    if not output.is_absolute() or output.parent != output.parent.resolve():
        raise ControllerError("Use an absolute JIT output path under a canonical private directory")
    directory = output.parent.stat()
    if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) & 0o077:
        raise ControllerError("The JIT output directory must be private to the controller user")
    return output


def prepare(token, origin, group_id, workflow, name, label, output):
    group = github_request(token, f"{origin}/runner-groups/{group_id}")
    if (
        group.get("id") != group_id
        or group.get("default") is not False
        or group.get("visibility") != "selected"
        or group.get("restricted_to_workflows") is not True
        or group.get("selected_workflows") != [workflow]
    ):
        raise ControllerError("Select a dedicated GitHub group restricted to the exact trusted workflow")

    if os.path.lexists(output):
        raise FileExistsError("The selected JIT output already exists")

    with tempfile.TemporaryDirectory(prefix=".dockpipe-jit-", dir=output.parent) as private:
        staged = Path(private) / "config"
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        receipt = None
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as config_file:
                registration = github_request(token, f"{origin}/runners/generate-jitconfig", {
                    "name": name,
                    "runner_group_id": group_id,
                    "labels": [label],
                    "work_folder": "_work",
                })
                runner = registration.get("runner")
                if not isinstance(runner, dict):
                    raise ControllerError("GitHub did not return a runner receipt")
                receipt = runner_status(runner, name)
                config = registration.get("encoded_jit_config")
                if not isinstance(config, str) or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", config):
                    raise ControllerError(f"GitHub runner {receipt['id']} returned an invalid JIT configuration")
                config_file.write(config)
                config_file.flush()
                os.fsync(config_file.fileno())

            # Publish the complete file without replacing a concurrent writer's output.
            os.link(staged, output)
        except KeyboardInterrupt as error:
            raise ControllerError(
                f"JIT handoff for {name} was interrupted. Verify the runner and output before retrying."
            ) from error
        except (ControllerError, OSError) as error:
            if receipt is None:
                raise ControllerError(
                    f"Registration outcome for {name} is unknown. Check GitHub before retrying."
                ) from error

            runner_id = receipt["id"]
            try:
                revoke(token, origin, runner_id, name)
            except (ControllerError, OSError, KeyboardInterrupt):
                raise ControllerError(
                    f"Could not complete JIT handoff for runner {runner_id}. "
                    "Verify its status and revoke it before retrying."
                ) from error
            raise ControllerError(
                f"Could not complete JIT handoff for runner {runner_id}. The registration was revoked."
            ) from error
    return receipt


def main():
    operation = os.environ.get("DOCKPIPE_CI_CONTROLLER_OPERATION", "status")
    if operation not in {"status", "prepare", "revoke"}:
        raise ControllerError("Choose status, prepare, or revoke")

    organization = os.environ.get("DOCKPIPE_GITHUB_ORGANIZATION", "")
    name = os.environ.get("DOCKPIPE_GITHUB_RUNNER_NAME", "")
    token = os.environ.get("DOCKPIPE_GITHUB_CONTROLLER_TOKEN")
    if not NAME_PATTERN.fullmatch(organization) or not LABEL_PATTERN.fullmatch(name) or not token:
        raise ControllerError("Set the GitHub organization, Dockpipe runner name and controller secret")
    origin = f"/orgs/{organization}/actions"

    if operation in {"status", "revoke"}:
        runner_id = positive_id(os.environ.get("DOCKPIPE_GITHUB_RUNNER_ID"), "runner")
        action = get_runner if operation == "status" else revoke
        receipt = action(token, origin, runner_id, name)
    else:
        group_id = positive_id(os.environ.get("DOCKPIPE_GITHUB_RUNNER_GROUP_ID"), "runner group")
        workflow = os.environ.get("DOCKPIPE_GITHUB_TRUSTED_WORKFLOW", "")
        workflow_pattern = rf"{organization}/[\w.-]+/\.github/workflows/[\w.-]+\.ya?ml@refs/heads/[\w./-]+"
        if not re.fullmatch(workflow_pattern, workflow, re.ASCII):
            raise ControllerError("Specify the trusted GitHub workflow at its protected branch reference")
        label = os.environ.get("DOCKPIPE_GITHUB_RUNNER_LABEL", "")
        if not LABEL_PATTERN.fullmatch(label):
            raise ControllerError("Use an explicit Dockpipe runner label")
        output = private_config_path(os.environ.get("DOCKPIPE_GITHUB_JIT_OUTPUT"))
        receipt = prepare(token, origin, group_id, workflow, name, label, output)
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except (ControllerError, OSError) as error:
        print(f"CI runner controller: {error}", file=sys.stderr)
        sys.exit(1)
