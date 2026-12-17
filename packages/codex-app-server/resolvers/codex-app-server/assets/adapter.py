#!/usr/bin/env python3
"""Build the source resolver with the local Go toolchain and exec the bridge."""

import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile


def tool_cache():
    """Keep compiled code in the current user's cache outside the workspace."""
    if sys.platform == "win32":
        cache = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        cache = Path.home() / "Library" / "Caches"
    else:
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    if not cache.is_absolute():
        raise ValueError("the user cache path must be absolute")
    path = cache / "dockpipe" / "codex-app-server" / "bin"
    workspace = Path.cwd().resolve()
    if path.is_relative_to(workspace) or path.resolve().is_relative_to(workspace):
        raise ValueError("the resolver cache must be outside the workspace")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or (os.name == "posix" and path.stat().st_mode & 0o022):
        raise ValueError("the resolver cache must be writable only by its owner")
    if os.name == "posix" and path.stat().st_uid != os.geteuid():
        raise ValueError("the resolver cache must belong to the current user")
    return path.resolve()


def safe_binary(binary):
    if not binary.is_file() or binary.is_symlink():
        return False
    if os.name != "posix":
        return True
    metadata = binary.stat()
    return metadata.st_uid == os.geteuid() and metadata.st_mode & 0o022 == 0


def bridge_binary(source, go, environment):
    """Key the bridge by the source tree and selected toolchain."""
    identity = hashlib.sha256()
    toolchain = subprocess.run(
        [go, "version"], env=environment, check=True, capture_output=True, timeout=10
    )
    identity.update(os.fsencode(go))
    identity.update(toolchain.stdout)
    sources = sorted(path for path in source.rglob("*.go") if not path.name.endswith("_test.go"))
    for path in [source / "go.mod", *sources]:
        identity.update(os.fsencode(path.relative_to(source)))
        identity.update(b"\0")
        identity.update(path.read_bytes())
        identity.update(b"\0")

    cache = tool_cache()
    suffix = ".exe" if sys.platform == "win32" else ""
    binary = cache / (identity.hexdigest() + suffix)
    if not safe_binary(binary):
        with tempfile.TemporaryDirectory(dir=cache) as staging:
            candidate = Path(staging) / binary.name
            subprocess.run(
                [
                    go, "build", "-mod=readonly", "-trimpath", "-buildvcs=false",
                    "-o", str(candidate), "./cmd/agents-codex",
                ],
                cwd=source, env=environment, stdout=sys.stderr, check=True, timeout=120,
            )
            if os.name == "posix":
                candidate.chmod(0o700)
            os.replace(candidate, binary)
    if not safe_binary(binary):
        raise ValueError("the resolver binary must be writable only by its owner")
    return binary


def trusted_path_directories():
    """Return canonical external PATH directories, excluding project-controlled entries."""
    workspace = Path.cwd().resolve()
    directories = []
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        try:
            resolved = directory.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if directory.is_relative_to(workspace) or resolved.is_relative_to(workspace) or not resolved.is_dir():
            continue
        if resolved not in directories:
            directories.append(resolved)
    return directories


def windows_npm_codex_candidates(directory):
    """Find npm's native optional-package executable without interpreting command shims."""
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        target, package = "aarch64-pc-windows-msvc", "codex-win32-arm64"
    elif machine in ("amd64", "x86_64"):
        target, package = "x86_64-pc-windows-msvc", "codex-win32-x64"
    else:
        return []
    modules = directory / "node_modules"
    primary = modules / "@openai" / "codex"
    roots = [
        modules / "@openai" / package / "vendor",
        primary / "node_modules" / "@openai" / package / "vendor",
        primary / "vendor",
    ]
    return [root / target / "bin" / "codex.exe" for root in roots]


def installed_tool(name):
    """Select a canonical executable outside the project, never a shell command shim."""
    workspace = Path.cwd().resolve()
    windows = sys.platform == "win32"
    filename = name + ".exe" if windows else name
    for directory in trusted_path_directories():
        candidates = [directory / filename]
        if windows and name == "codex":
            candidates.extend(windows_npm_codex_candidates(directory))
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if candidate.is_relative_to(workspace) or resolved.is_relative_to(workspace):
                continue
            if resolved.is_file() and os.access(resolved, os.X_OK):
                return str(resolved)
    raise ValueError(f"No installed {name} executable found outside the workspace.")


def main():
    go = installed_tool("go")
    environment = os.environ.copy()
    environment["PATH"] = os.pathsep.join(str(path) for path in trusted_path_directories())
    for key in ("GOARCH", "GOOS", "GOFLAGS", "GOTOOLDIR"):
        environment.pop(key, None)
    environment.update(
        GOENV="off", GOWORK="off", GOTOOLCHAIN="local", GO111MODULE="on", CGO_ENABLED="0"
    )
    # Private module patterns can request direct downloads even with a proxy disabled.
    build_environment = environment.copy()
    build_environment.update(GOPROXY="off", GONOPROXY="none")
    binary = bridge_binary(Path(__file__).resolve().parent, os.path.abspath(go), build_environment)
    environment.pop("DOCKPIPE_AGENTS_CODEX_LOCAL_ONLY", None)
    try:
        environment["DOCKPIPE_AGENTS_CODEX_BIN"] = installed_tool("codex")
    except ValueError:
        # Receipt recovery uses the local store alone. Prevent provider
        # operations from falling back to a second executable search.
        environment.pop("DOCKPIPE_AGENTS_CODEX_BIN", None)
        environment["DOCKPIPE_AGENTS_CODEX_LOCAL_ONLY"] = "1"
    os.execve(binary, [str(binary)], environment)


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.SubprocessError, ValueError):
        print(json.dumps({
            "type": "done", "status": "failure",
            "text": "Could not build or launch the Codex adapter. Check the local Go toolchain and cache.",
        }), flush=True)
