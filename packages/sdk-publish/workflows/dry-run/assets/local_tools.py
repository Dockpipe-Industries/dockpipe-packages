"""Local-only tool boundary for the two SDK packaging adapters."""

import os
import signal
import subprocess
from pathlib import Path

from release import require


ALLOWED = {
    ("dotnet", "restore"),
    ("dotnet", "pack"),
    ("dotnet", "build"),
    ("npm", "pack"),
    ("npm", "install"),
    ("yarn", "install"),
    ("pnpm", "install"),
}


def environment(home: Path) -> dict[str, str]:
    """Use fresh caches and config files. Inherit only executable lookup."""
    home.mkdir(exist_ok=True)
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TMPDIR": str(home),
        "DOTNET_CLI_HOME": str(home),
        "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
        "DOTNET_NOLOGO": "1",
        "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "true",
        "DOTNET_GENERATE_ASPNET_CERTIFICATE": "false",
        "NUGET_PACKAGES": str(home / "packages"),
        "NUGET_HTTP_CACHE_PATH": str(home / "http"),
        "COREPACK_ENABLE_NETWORK": "0",
        "NPM_CONFIG_USERCONFIG": str(home / "user.npmrc"),
        "NPM_CONFIG_GLOBALCONFIG": str(home / "global.npmrc"),
        "NPM_CONFIG_CACHE": str(home / "npm"),
        "NPM_CONFIG_OFFLINE": "true",
        "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        "NPM_CONFIG_IGNORE_SCRIPTS": "true",
        "YARN_IGNORE_PATH": "1",
        "YARN_DISABLE_SELF_UPDATE_CHECK": "true",
        "YARN_ENABLE_NETWORK": "0",
        "PNPM_DISABLE_SELF_UPDATE_CHECK": "true",
    }


def run(cwd: Path, tool: str, action: str, *arguments: str) -> None:
    """Run a fixed local action with a two-minute deadline and no shell."""
    require((tool, action) in ALLOWED, "forbidden SDK tool action")
    command = [tool, action]
    if tool != "dotnet":
        command.extend(["--offline", "--ignore-scripts"])

    command.extend(arguments)

    with subprocess.Popen(command, cwd=cwd, env=environment(cwd.parent / "home"),
                          stdin=subprocess.DEVNULL, start_new_session=True) as process:
        try:
            status = process.wait(timeout=120)
        except BaseException:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            raise

    require(status == 0, f"{tool} {action} failed ({status})")
