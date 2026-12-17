"""Discover provider packages through the same catalog as the host."""

from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Optional

from turn import EFFORTS


def dockpipe(*arguments, timeout=15):
    executable = Path(os.environ["DOCKPIPE_BIN"])
    workspace = Path(os.environ["DOCKPIPE_WORKDIR"])
    if not executable.is_absolute() or not workspace.is_absolute():
        raise ValueError("Dockpipe must provide absolute workflow paths.")

    result = subprocess.run(
        [str(executable), *arguments, "--workdir", str(workspace)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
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
    default_effort: str = ""
    recovery_error: Optional[str] = None
    read_only_tools: str = ""
    resolver_name: str = ""
    reasoning_efforts: tuple[str, ...] = ()
    adapter_digest: bytes = b""
    # Catalog metadata is for setup. Launch checks the resolved asset path
    # and adapter digest, which also work with catalogs that omit the version.
    resolver_version: str = field(default="", compare=False)

    def installation_current(self):
        """Recheck the selected resolver before launch without trusting the extraction cache."""
        if not self.resolver_name:
            return True
        try:
            assets = Path(dockpipe("scope", "resolver", self.resolver_name, "assets-dir", timeout=3))
            return assets == self.adapter.parent and load_provider(assets, self.resolver_name) == self
        except (KeyError, ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
            return False

    @property
    def can_recover_fork(self):
        error = self.error if self.recovery_error is None else self.recovery_error
        return not error and {"thread_fork", "fork_recovery", "resume"}.issubset(self.capabilities)

    def describe(self):
        return {
            "id": self.id,
            "name": self.name,
            "resolver_name": self.resolver_name,
            "resolver_version": self.resolver_version,
            "capabilities": list(self.capabilities),
            "error": self.error,
            "inspect": list(self.inspection),
            "default_effort": self.default_effort,
            "reasoning_efforts": list(self.reasoning_efforts),
        }

    def command(self, *, recover_fork=False):
        error = self.error
        if recover_fork:
            if not self.can_recover_fork:
                raise ValueError(self.recovery_error or error or "This provider cannot recover interrupted forks.")
            error = ""
        if error or not self.adapter.is_file():
            raise ValueError(error or "The provider was removed. Reopen Agents.")
        return [sys.executable, "-I", "-B", str(self.adapter)]


def load_provider(assets, resolver_name=""):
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
    if not isinstance(identifier, str) or not re.fullmatch(r"[a-z][a-z0-9.-]{0,62}", identifier):
        raise ValueError("Invalid provider identity.")
    if not isinstance(name, str) or not 0 < len(name) <= 100:
        raise ValueError("Invalid provider name.")
    try:
        name.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise ValueError("Invalid provider name.") from None

    for field in ("requires", "capabilities"):
        if not isinstance(document[field], list) or not all(
            isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", item)
            for item in document[field]
        ):
            raise ValueError("Invalid provider requirements.")

    sections = document.get("inspect", [])
    allowed = (
        "models", "account", "usage", "skills", "mcp", "plugins",
        "threads", "archived_threads", "thread_messages",
    )
    if not isinstance(sections, list) or any(section not in allowed for section in sections):
        raise ValueError("Invalid inspection capabilities.")

    read_only_tools = document.get("read_only_tools", "")
    if read_only_tools not in ("", "disabled", "workspace_read"):
        raise ValueError("Invalid read-only tool policy.")
    if read_only_tools and "read_only" not in document["capabilities"]:
        raise ValueError("A read-only tool policy requires read-only support.")

    default_effort = document.get("default_effort", "")
    if not isinstance(default_effort, str) or default_effort and default_effort not in EFFORTS:
        raise ValueError("Invalid default reasoning effort.")

    efforts = document.get("reasoning_efforts", [])
    if "reasoning_efforts" in document and (
        "reasoning" not in document["capabilities"] or not isinstance(efforts, list) or not efforts
        or any(item not in EFFORTS for item in efforts) or len(set(efforts)) != len(efforts)
        or (default_effort and default_effort not in efforts)
    ):
        raise ValueError("Invalid provider reasoning efforts.")

    recovery_tools = document.get("fork_recovery_requires", document["requires"])
    if not isinstance(recovery_tools, list) or any(tool not in document["requires"] for tool in recovery_tools):
        raise ValueError("Invalid fork recovery requirements.")

    missing = []
    for tool in document["requires"]:
        if tool == "python3":
            continue
        if identifier == "claude" and tool == "claude" and os.environ.get("CLAUDE_CLI_BIN"):
            # The adapter owns absolute-path, version and permission validation.
            continue
        if not shutil.which(tool):
            missing.append(tool)
    error = "Missing tools: " + ", ".join(missing) if missing else ""
    missing_recovery = [tool for tool in missing if tool in recovery_tools]
    digest = hashlib.sha256()
    with adapter.open("rb") as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)

    return Provider(
        identifier, name, tuple(document["capabilities"]), adapter, error,
        inspection=tuple(sections), default_effort=default_effort, read_only_tools=read_only_tools,
        reasoning_efforts=tuple(efforts),
        recovery_error="Missing tools: " + ", ".join(missing_recovery) if missing_recovery else "",
        resolver_name=resolver_name,
        adapter_digest=digest.digest(),
    )


class SetupIssue(ValueError):
    """Fixed guidance safe to display after a failed setup check."""


class _ProviderConflict(ValueError):
    guidance = "Multiple resolvers claim the same provider ID. Check both Dockpipe package stores."


class _SetupExpired(Exception):
    """Discard incomplete discovery instead of reporting a missing resolver."""

    def __init__(self, message="Provider discovery timed out."):
        super().__init__(message)


class _SetupDeadline:
    def __init__(self, cancelled=None):
        self.deadline = time.monotonic() + 6
        self.cancelled = cancelled

    def remaining_time(self):
        remaining = self.deadline - time.monotonic()
        if self.cancelled is not None and self.cancelled.is_set():
            raise _SetupExpired("Provider check cancelled.")
        if remaining <= 0:
            raise _SetupExpired()
        return remaining

    def lookup(self, *arguments):
        try:
            return dockpipe(*arguments, timeout=min(3, self.remaining_time()))
        except subprocess.TimeoutExpired:
            if arguments[:2] == ("scope", "resolver"):
                # Catalog names and subprocess diagnostics may contain private text.
                if arguments[2] == "codex-app-server":
                    raise _SetupExpired("Codex resolver lookup timed out.") from None
                if arguments[2] == "claude-cli":
                    raise _SetupExpired("Claude resolver lookup timed out.") from None
                raise _SetupExpired("Resolver lookup timed out.") from None
            raise _SetupExpired() from None


def discover(*, allow_local_chat=False):
    if not allow_local_chat:
        return _discover(dockpipe)

    deadline = _SetupDeadline()
    try:
        providers = _discover(deadline.lookup)
        deadline.remaining_time()
        return providers
    except _SetupExpired as issue:
        message = str(issue)
    except _ProviderConflict as issue:
        message = issue.guidance
    except (AttributeError, KeyError, ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
        message = "Could not verify the local provider catalog."

    # Keep the existing history accessible without selecting a partial route.
    message += " You can save drafts. Check Provider setup and reopen Agents."
    diagnostic = Provider("diagnostic:catalog", "Dockpipe", (), Path(), message)
    return {diagnostic.id: diagnostic}


def _claude_override_error(override, workspace):
    """Check local metadata only. The adapter still validates every launch."""
    candidate = Path(override)
    if not candidate.is_absolute():
        return "CLAUDE_CLI_BIN needs an absolute path."

    unavailable = "CLAUDE_CLI_BIN must point to an available executable."
    try:
        resolved = candidate.resolve(strict=True)
        if candidate.is_relative_to(workspace) or resolved.is_relative_to(workspace):
            return "Choose a CLAUDE_CLI_BIN executable outside the workspace."
        if os.name == "nt" and resolved.suffix.lower() != ".exe":
            return "CLAUDE_CLI_BIN needs a Windows .exe file."
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            return unavailable
    except (OSError, RuntimeError, ValueError):
        return unavailable
    return ""


def _external_path_error(tools, workspace, remaining_time, *, resolve_directories=False):
    # Windows resolvers have their own executable and npm layout rules.
    if os.name != "posix":
        return ""
    missing = list(tools)
    for entry in os.get_exec_path():
        remaining_time()
        directory = Path(entry)
        if not directory.is_absolute() or directory.is_relative_to(workspace):
            continue
        if resolve_directories:
            # Codex filters the directory itself before looking up either tool.
            try:
                directory = directory.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if directory.is_relative_to(workspace):
                continue
        for tool in tuple(missing):
            try:
                candidate = (directory / tool).resolve(strict=True)
                if candidate.is_relative_to(workspace):
                    continue
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    missing.remove(tool)
            except (OSError, RuntimeError):
                continue
        if not missing:
            return ""
    return "Need executable tools on PATH outside the workspace: " + ", ".join(missing)


def _setup_tool_error(provider, workspace, remaining_time):
    if provider.error:
        return provider.error
    if provider.id == "codex" and provider.resolver_name == "codex-app-server":
        return _external_path_error(("codex", "go"), workspace, remaining_time, resolve_directories=True)
    if provider.id == "claude" and provider.resolver_name == "claude-cli":
        override = os.environ.get("CLAUDE_CLI_BIN")
        if override:
            return _claude_override_error(override, workspace)
        return _external_path_error(("claude",), workspace, remaining_time)
    return ""


def check_setup(current, cancelled):
    """Compare the current catalog with the chat snapshot without loading any adapter."""
    deadline = _SetupDeadline(cancelled)
    try:
        selected = _discover(deadline.lookup)
        deadline.remaining_time()
        workspace = Path(os.environ.get("DOCKPIPE_WORKDIR", ".")).resolve(strict=True)
        errors = {
            identifier: _setup_tool_error(provider, workspace, deadline.remaining_time)
            for identifier, provider in selected.items()
        }
        deadline.remaining_time()
    except _SetupExpired as issue:
        raise SetupIssue(str(issue)) from None
    except _ProviderConflict as issue:
        raise SetupIssue(issue.guidance) from None
    except (AttributeError, KeyError, ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError):
        raise ValueError("Could not check the local provider catalog.") from None
    changed = selected.keys() != current.keys()
    rows = []
    for identifier, provider in selected.items():
        previous = current.get(identifier)
        row = provider.describe()
        row["error"] = errors[identifier]
        # Two package stores can publish different assets under the same
        # resolver name and version. Report the change without exporting paths.
        if previous is None:
            row["setup_change"] = "added"
        elif provider.adapter != previous.adapter:
            row["setup_change"] = "assets"
        elif provider.error != previous.error:
            row["setup_change"] = "tools"
        elif provider != previous:
            row["setup_change"] = "descriptor"
        elif provider.resolver_version != previous.resolver_version:
            row["setup_change"] = "version"
        if "setup_change" in row:
            changed = True
        rows.append(row)
    return rows, changed


def _discover(lookup):
    catalog = json.loads(lookup("catalog", "list", "--format", "json"))
    providers = {}
    diagnostics = {}
    for index, resolver in enumerate(catalog.get("resolver_details", [])):
        if resolver.get("capability") != "agents.chat":
            continue

        name = resolver["name"]
        try:
            assets = Path(lookup("scope", "resolver", name, "assets-dir"))
            provider = load_provider(assets, name)
            version = resolver.get("version")
            if isinstance(version, str) and re.fullmatch(r"[0-9][0-9A-Za-z.+-]{0,95}", version):
                provider = replace(provider, resolver_version=version)
        except (KeyError, ValueError, TypeError, OSError, RecursionError, subprocess.SubprocessError):
            # A broken resolver has no validated provider identity. The colon
            # namespace cannot collide with descriptor IDs or become a route.
            identifier = f"diagnostic:resolver:{index}"
            label = str(name).encode("utf-8", errors="replace").decode("utf-8")
            diagnostics[identifier] = Provider(
                identifier, label, (), Path(), "Invalid or unavailable provider package.",
            )
            continue

        if provider.id in providers:
            raise _ProviderConflict(f"Conflicting providers for {provider.id}.")
        providers[provider.id] = provider

    return {**providers, **diagnostics}
