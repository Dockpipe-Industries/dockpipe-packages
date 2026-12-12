"""Discover provider packages through the same catalog as the host."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


def dockpipe(*arguments):
    executable = Path(os.environ["DOCKPIPE_BIN"])
    workspace = Path(os.environ["DOCKPIPE_WORKDIR"])
    if not executable.is_absolute() or not workspace.is_absolute():
        raise ValueError("Dockpipe must provide absolute workflow paths.")

    result = subprocess.run(
        [str(executable), *arguments, "--workdir", str(workspace)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=True,
    )
    return result.stdout.decode("utf-8").strip()


def package_state():
    scope = json.loads(dockpipe("scope", "--package", "dockpipe.agents"))
    root = Path(scope["state_root"])
    if not root.is_absolute():
        raise ValueError("Invalid package state directory.")
    return root


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    capabilities: tuple[str, ...]
    adapter: Path
    error: str = ""
    inspection: tuple[str, ...] = ()

    def describe(self):
        return {
            "id": self.id,
            "name": self.name,
            "capabilities": list(self.capabilities),
            "error": self.error,
            "inspect": list(self.inspection),
        }

    def command(self):
        if self.error or not self.adapter.is_file():
            raise ValueError(self.error or "The provider was removed. Reopen Agents.")
        return [sys.executable, "-I", "-B", str(self.adapter)]


def load_provider(assets):
    if not assets.is_absolute() or not assets.is_dir():
        raise ValueError("Invalid provider assets directory.")

    descriptor = assets / "agents-provider.json"
    adapter = assets / "adapter.py"
    for path in (descriptor, adapter):
        if path.is_symlink() or not path.is_file():
            raise ValueError("Missing or linked adapter asset.")
    if descriptor.stat().st_size > 16384:
        raise ValueError("Oversized provider metadata.")

    document = json.loads(descriptor.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or type(document.get("v")) is not int or document["v"] != 1:
        raise ValueError("Unsupported provider version.")
    if document.get("command") != ["python3", "adapter.py"]:
        raise ValueError("Unsupported provider entry point.")

    identifier = document["id"]
    name = document["name"]
    if not re.fullmatch(r"[a-z][a-z0-9.-]{0,62}", identifier):
        raise ValueError("Invalid provider identity.")
    if not isinstance(name, str) or not 0 < len(name) <= 100:
        raise ValueError("Invalid provider name.")

    for field in ("requires", "capabilities"):
        if not isinstance(document[field], list) or not all(
            isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", item)
            for item in document[field]
        ):
            raise ValueError("Invalid provider requirements.")

    sections = document.get("inspect", [])
    allowed = ("models", "account", "usage", "skills", "mcp", "plugins")
    if not isinstance(sections, list) or any(section not in allowed for section in sections):
        raise ValueError("Invalid inspection capabilities.")

    missing = [
        tool for tool in document["requires"]
        if tool != "python3" and not shutil.which(tool)
    ]
    error = "Missing tools: " + ", ".join(missing) if missing else ""
    return Provider(identifier, name, tuple(document["capabilities"]), adapter, error, tuple(sections))


def discover():
    catalog = json.loads(dockpipe("catalog", "list", "--format", "json"))
    providers = {}
    for resolver in catalog.get("resolver_details", []):
        if resolver.get("capability") != "agents.chat":
            continue

        name = resolver["name"]
        try:
            assets = Path(dockpipe("scope", "resolver", name, "assets-dir"))
            provider = load_provider(assets)
        except (KeyError, ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
            provider = Provider(name, name, (), Path(), "Invalid or unavailable provider package.")

        if provider.id in providers:
            raise ValueError(f"Conflicting providers for {provider.id}.")
        providers[provider.id] = provider

    return providers
