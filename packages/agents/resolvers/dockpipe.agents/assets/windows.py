"""Correlate a surface with a live Linux X11 window via public process identity."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys

from providers import package_state


LAUNCH_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
VIEWS = {
    "chat": "Agents",
    "active": "Active agents",
    "attention": "Needs attention",
    "recent": "Recent conversations",
}


def process_token(pid):
    if sys.platform != "linux" or type(pid) is not int or not 0 < pid < 2**31:
        return None
    try:
        proc = Path("/proc") / str(pid)
        if proc.stat().st_uid != os.getuid():
            return None
        fields = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()
        if fields[0] in (b"Z", b"X"):
            return None
        start = int(fields[19])
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{start}"
    except (OSError, ValueError, IndexError):
        return None


@contextmanager
def register(state, view, platform):
    token = process_token(os.getpid())
    if platform != "xcb" or not token:
        yield
        return

    record = state / f"{view}.json"
    data = {
        "pid": os.getpid(),
        "token": token,
        "launch": os.environ.get("DOCKPIPE_SURFACE_LAUNCH_ID", ""),
    }
    temporary = record.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(record)
    try:
        launch = data["launch"]
        if view == "chat" and LAUNCH_ID.fullmatch(launch):
            try:
                print(f"::dockpipe-display-ready::{launch}", flush=True)
            except (OSError, ValueError):
                # The launcher's normal inventory poll can still find the window.
                pass
        yield
    finally:
        record.unlink(missing_ok=True)


def notify_chat_closed():
    """Release a pending GUI launch even when the platform could not register a display."""
    launch = os.environ.get("DOCKPIPE_SURFACE_LAUNCH_ID", "")
    if not LAUNCH_ID.fullmatch(launch):
        return
    try:
        print(f"::dockpipe-display-closed::{launch}", flush=True)
    except (OSError, ValueError):
        # A detached launcher cannot receive the optional notification.
        pass


def snapshot(state):
    resources = []
    for view, title in VIEWS.items():
        record = state / f"{view}.json"
        try:
            if record.is_symlink() or record.stat().st_size > 4096:
                continue
            data = json.loads(record.read_text(encoding="utf-8"))
            pid = data["pid"]
            token = process_token(pid)
            if not token or token != data["token"]:
                continue
            item = {
                "id": view,
                "title": title,
                "state": "running",
                "details": {},
                "actions": [],
                "display": {
                    "kind": "native-window",
                    "process_id": pid,
                    "process_start_token": token,
                },
            }
            if view in {"active", "attention", "recent"}:
                item["dashboard_widget"] = True
            if LAUNCH_ID.fullmatch(data.get("launch", "")):
                item["launch_id"] = data["launch"]
            resources.append(item)
        except (OSError, TypeError, ValueError, KeyError, RecursionError):
            continue
    if not resources:
        # Discovery also reads this snapshot. Only the surface action opens chat.
        resources.append({
            "id": "chat-guide",
            "title": "Choose Actions → Open chat",
            "state": "Available",
            "details": {},
            "actions": [],
        })
    return {"schema": 1, "kind": "snapshot", "resources": resources}


if __name__ == "__main__":
    print("::dockpipe-surface::" + json.dumps(snapshot(package_state())))
