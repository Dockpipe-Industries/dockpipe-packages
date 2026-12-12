#!/usr/bin/env python3
"""Build the source resolver with the local Go toolchain and exec the bridge."""

import hashlib
import json
import os
from pathlib import Path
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
                [go, "build", "-trimpath", "-buildvcs=false", "-o", str(candidate), "./cmd/agents-codex"],
                cwd=source, env=environment, stdout=sys.stderr, check=True, timeout=120,
            )
            if os.name == "posix":
                candidate.chmod(0o700)
            os.replace(candidate, binary)
    if not safe_binary(binary):
        raise ValueError("the resolver binary must be writable only by its owner")
    return binary


def installed_tool(name):
    """Skip relative search paths and executables supplied by the workspace."""
    workspace = Path.cwd().resolve()
    filename = name + ".exe" if os.name == "nt" else name
    for entry in os.get_exec_path():
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        candidate = directory / filename
        try:
            resolved = candidate.resolve(strict=True)
            parent = directory.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if any(path.is_relative_to(workspace) for path in (candidate, parent, resolved)):
            continue
        if resolved.is_file() and os.access(resolved, os.X_OK):
            return str(resolved)
    raise ValueError(f"No installed {name} executable found outside the workspace.")


def main():
    go = installed_tool("go")
    codex = installed_tool("codex")
    environment = os.environ.copy()
    for key in ("GOARCH", "GOOS", "GOFLAGS", "GOTOOLDIR"):
        environment.pop(key, None)
    environment.update(
        GOENV="off", GOWORK="off", GOTOOLCHAIN="local", GO111MODULE="on", CGO_ENABLED="0"
    )
    binary = bridge_binary(Path(__file__).resolve().parent, os.path.abspath(go), environment)
    os.environ["DOCKPIPE_AGENTS_CODEX_BIN"] = codex
    os.execv(binary, [str(binary)])


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.SubprocessError, ValueError):
        print(json.dumps({
            "type": "done", "status": "failure",
            "text": "Could not build or launch the Codex adapter. Check the local Go toolchain and cache.",
        }), flush=True)
