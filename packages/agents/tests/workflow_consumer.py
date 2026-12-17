"""Offline issue classification fixture using only the installed v1 resolver wire contract."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


DECLARED_RESOLVER = "@resolver@"
EXPECTED_PROVIDER = "@provider@"
EXPECTED_VERSION = "0.1.0"


class TriageError(Exception):
    """A fixed diagnostic safe to show in the workflow log."""


def dockpipe(*arguments):
    return subprocess.check_output(
        [os.environ["DOCKPIPE_BIN"], *arguments, "--workdir", str(Path.cwd())],
        stdin=subprocess.DEVNULL, text=True, timeout=15,
    ).strip()


def resolver():
    catalog = json.loads(dockpipe("catalog", "list", "--format", "json"))
    entries = catalog.get("resolver_details", [])
    matches = [
        row for row in entries
        if row.get("name") == DECLARED_RESOLVER and row.get("capability") == "agents.chat"
    ]
    if len(matches) != 1:
        raise TriageError("The declared execution resolver is unavailable or ambiguous.")
    if matches[0].get("version") != EXPECTED_VERSION:
        raise TriageError("Unexpected execution resolver version.")
    assets = Path(dockpipe("scope", "resolver", DECLARED_RESOLVER, "assets-dir")).resolve(strict=True)
    if not assets.is_relative_to(Path.cwd().parent):
        raise TriageError("Resolver is outside the test catalog.")
    descriptor = json.loads((assets / "agents-provider.json").read_text(encoding="utf-8"))
    if (
        type(descriptor.get("v")) is not int or descriptor["v"] != 1
        or descriptor.get("id") != EXPECTED_PROVIDER
        or descriptor.get("command") != ["python3", "adapter.py"]
    ):
        raise TriageError("Unsupported execution contract.")
    if not {"read_only", "resume"}.issubset(descriptor["capabilities"]):
        raise TriageError("Read-only continuation is required.")
    return assets / "adapter.py"


def classify(adapter, prompt, state, environment, thread=None):
    start = {"v": 1, "op": "start", "prompt": prompt, "state_dir": str(state), "read_only": True}
    if thread is not None:
        start["thread"] = thread
    observed = None
    answer = []
    complete = False
    with subprocess.Popen(
        [sys.executable, "-IB", adapter], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env=environment, text=True, encoding="utf-8",
    ) as process:
        watchdog = threading.Timer(150, process.kill)
        watchdog.start()
        try:
            print(json.dumps(start), file=process.stdin, flush=True)
            for index, line in enumerate(process.stdout):
                if complete or index >= 64 or len(line.encode("utf-8")) > 262144:
                    raise TriageError("Unexpected events after completion or outside fixture limits.")
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    raise TriageError("Malformed resolver event.") from None
                if not isinstance(event, dict):
                    raise TriageError("Malformed resolver event.")
                kind = event.get("type")
                if kind == "thread":
                    candidate = event.get("thread")
                    if observed is not None or not isinstance(candidate, str) or not 1 <= len(candidate) <= 1024:
                        raise TriageError("Unexpected provider thread.")
                    if thread is not None and thread != candidate:
                        raise TriageError("The continuation changed provider thread.")
                    observed = candidate
                elif kind == "delta":
                    fragment = event.get("text")
                    if not isinstance(fragment, str) or not fragment:
                        raise TriageError("Invalid resolver response text.")
                    answer.append(fragment)
                elif kind == "done":
                    if event.get("status") != "success" or not observed or event.get("thread", observed) != observed:
                        raise TriageError("Unconfirmed provider outcome.")
                    complete = True
                elif kind not in ("usage", "tool"):
                    raise TriageError("The read-only workflow cannot handle interactive requests.")
            if process.wait() != 0 or not complete:
                raise TriageError("Resolver disconnected without a confirmed result.")
        finally:
            watchdog.cancel()
            if process.poll() is None:
                process.kill()
    return observed, "".join(answer)


def main():
    root = Path.cwd().parent
    tools = root / "fixture-tools"
    if not (tools / "python3").is_file() or not (root / "requests").is_dir():
        raise TriageError("Run through the isolated catalog test.")
    environment = {
        "HOME": str(root / "home"), "PATH": str(tools), "XDG_CACHE_HOME": str(root / "cache"),
        "DELEGATION_FIXTURE": str(root / "requests"), "FIXTURE_CLASSIFICATION": "1",
        "GOPROXY": "off", "GOTOOLCHAIN": "local",
    }
    if "GOCACHE" in os.environ:
        environment["GOCACHE"] = os.environ["GOCACHE"]
    adapter = resolver()
    state = root / "consumer-state"
    state.mkdir(mode=0o700, exist_ok=True)
    thread, label = classify(adapter, "Classify issue: build failed", state, environment)
    if label != "build":
        raise TriageError("Unexpected issue label.")
    # The installation test can change the catalog after the first adapter
    # has exited. Never keep a provider process waiting on the test harness.
    pause = root / "requests" / "pause-before-resume"
    if pause.exists():
        (pause.parent / "classified").touch()
        deadline = time.monotonic() + 60
        while pause.exists():
            if time.monotonic() >= deadline:
                raise TriageError("Timed out waiting for the catalog change.")
            time.sleep(0.02)
    if resolver() != adapter:
        raise TriageError("The installed execution resolver changed before continuation.")
    _, priority = classify(adapter, "Prioritize the same issue", state, environment, thread)
    if priority != "high":
        raise TriageError("Unexpected issue priority.")
    report = {"label": label, "priority": priority}
    Path("triage.json").write_text(json.dumps(report), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except TriageError as error:
        sys.exit(str(error))
