#!/usr/bin/env python3
import base64
import hashlib
import json
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

LOCK_PATH = Path(__file__).with_name("github-runner-lock.json")
SYSTEMS = {"Linux": "linux", "Darwin": "macos", "Windows": "windows"}
MACHINES = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}
ASSET_SYSTEMS = {"linux": "linux", "macos": "osx", "windows": "win"}
CHUNK_SIZE = 1024 * 1024
REQUIRED_JIT_FILES = {".runner", ".credentials"}
ALLOWED_JIT_FILES = REQUIRED_JIT_FILES | {".credentials_rsaparams"}
RUNNER_ENVIRONMENT = {
    "APPDATA", "COMSPEC", "HOMEDRIVE", "HOMEPATH", "HOME", "LANG", "LOCALAPPDATA",
    "LOGNAME", "PATH", "PATHEXT", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
    "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "USER", "USERNAME",
    "USERPROFILE", "WINDIR",
}


class RunnerError(Exception):
    pass


def select_asset(lock, system, machine):
    operating_system = SYSTEMS.get(system)
    architecture = MACHINES.get(machine.lower())
    target = f"{operating_system}/{architecture}"
    asset = lock["assets"].get(target)
    if asset is None:
        raise RunnerError(f"Unsupported GitHub runner platform: {system}/{machine}")

    version = lock["version"]
    extension = "zip" if operating_system == "windows" else "tar.gz"
    filename = f"actions-runner-{ASSET_SYSTEMS[operating_system]}-{architecture}-{version}.{extension}"
    return {
        **asset,
        "target": target,
        "version": version,
        "filename": filename,
        "url": f"https://github.com/actions/runner/releases/download/v{version}/{filename}",
    }


def verify_archive(source, asset, staged_path=None):
    if not source.is_file():
        raise RunnerError("Supply a regular runner archive file")
    with source.open("rb") as archive:
        if staged_path is None:
            read_archive(archive, asset)
        else:
            with staged_path.open("xb") as staged:
                read_archive(archive, asset, staged)


def read_archive(archive, asset, staged=None):
    digest = hashlib.sha256()
    total = 0
    while chunk := archive.read(CHUNK_SIZE):
        total += len(chunk)
        if total > asset["size"]:
            raise RunnerError("Runner archive exceeds its pinned size")
        digest.update(chunk)
        if staged is not None:
            staged.write(chunk)
    if total != asset["size"] or digest.hexdigest() != asset["sha256"]:
        raise RunnerError("Runner archive does not match its pinned size and SHA-256")


def unique_jit_files(pairs):
    files = dict(pairs)
    if len(files) != len(pairs):
        raise ValueError("Duplicate JIT configuration file")
    return files


def decode_job_config(value):
    if len(value) > 16 * 1024:
        raise RunnerError("GitHub JIT configuration exceeds the session limit")
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
        config = json.loads(decoded, object_pairs_hook=unique_jit_files)
    except (ValueError, RecursionError):
        raise RunnerError("Supply a GitHub JIT configuration via the secret environment") from None

    if not isinstance(config, dict) or not REQUIRED_JIT_FILES <= config.keys() <= ALLOWED_JIT_FILES:
        raise RunnerError("GitHub JIT configuration must contain only the expected runner files")

    for contents in config.values():
        if not isinstance(contents, str) or not contents:
            raise RunnerError("GitHub JIT configuration must contain valid runner file contents")
        try:
            base64.b64decode(contents, validate=True)
        except ValueError:
            raise RunnerError("GitHub JIT configuration must contain valid runner file contents") from None

    return value


def extract_runner(archive, destination, is_windows):
    if is_windows:
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(destination)
        return
    if not hasattr(tarfile, "data_filter"):
        raise RunnerError("The worker Python runtime needs tarfile.data_filter support")
    with tarfile.open(archive, "r:gz") as bundle:
        bundle.extractall(destination, filter="data")


def run_session(source, asset, jit_config, environment):
    is_windows = asset["target"].startswith("windows/")
    with tempfile.TemporaryDirectory(prefix="dockpipe-ci-runner-") as temporary:
        root = Path(temporary)
        staged = root / asset["filename"]
        verify_archive(source, asset, staged)
        runner = root / "runner"
        runner.mkdir()
        extract_runner(staged, runner, is_windows)
        staged.unlink()

        executable = runner / "bin" / ("Runner.Listener.exe" if is_windows else "Runner.Listener")
        if not executable.is_file():
            raise RunnerError("The verified runner archive has no listener executable")
        result = subprocess.run(
            [str(executable), "run", "--jitconfig", jit_config],
            cwd=runner,
            env=environment,
            check=False,
        )
        return result.returncode if result.returncode >= 0 else 128 - result.returncode


def main():
    operation = os.environ.get("DOCKPIPE_CI_RUNNER_OPERATION", "inspect")
    if operation not in {"inspect", "verify", "run-once"}:
        raise RunnerError(f"Unsupported CI runner operation: {operation}")

    with LOCK_PATH.open(encoding="utf-8") as lock_file:
        asset = select_asset(json.load(lock_file), platform.system(), platform.machine())
    if operation == "inspect":
        receipt = {
            "protocol": "dockpipe.ci.runner/v1",
            "operations": ["inspect", "verify", "run-once"],
            **asset,
        }
        print(json.dumps(receipt, sort_keys=True))
        return 0

    supplied_archive = os.environ.get("DOCKPIPE_CI_RUNNER_ARCHIVE")
    if not supplied_archive or not Path(supplied_archive).is_absolute():
        raise RunnerError("Set DOCKPIPE_CI_RUNNER_ARCHIVE to an absolute guest-local path")
    source = Path(supplied_archive)
    if operation == "verify":
        verify_archive(source, asset)
        print(json.dumps({"verified": True, **asset}, sort_keys=True))
        return 0

    if os.environ.get("DOCKPIPE_CI_RUNNER_ENABLE") != "true":
        raise RunnerError("Run-once requires explicit enablement on the guest")
    jit_config = decode_job_config(os.environ.get("DOCKPIPE_GITHUB_JIT_CONFIG", ""))
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in RUNNER_ENVIRONMENT
    }
    return run_session(source, asset, jit_config, environment)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RunnerError, OSError, tarfile.TarError, zipfile.BadZipFile) as error:
        print(f"CI runner: {error}", file=sys.stderr)
        sys.exit(1)
