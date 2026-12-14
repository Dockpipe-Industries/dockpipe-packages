#!/usr/bin/env python3
"""Deterministic installed-CLI fixture. No network or model calls are performed."""

import json
import os
import signal
import subprocess
import sys
import time

scenario = os.environ.get("FAKE_CLAUDE_SCENARIO", "success")
arguments = sys.argv[1:]
if scenario == "slow_probes" and arguments in (["--version"], ["--help"], ["auth", "status"]):
    time.sleep(0.25)
if arguments == ["--version"]:
    print("1.0.0" if scenario == "version" else "2.1.99 (Claude Code)")
    sys.exit(0)
if arguments == ["--help"]:
    if scenario == "capabilities":
        print("--print")
    else:
        print("--print --input-format --output-format --include-partial-messages "
              "--verbose --resume --model --permission-mode --tools --safe-mode --strict-mcp-config")
        print("--disallowedToolsLegacy" if scenario == "no_tool_filter" else "--disallowedTools")
        if scenario == "limited_effort":
            print("  --effort <level>   Effort (low, medium, high)")
            print("  --other <option>   Another flag (max, xhigh)")
        elif scenario != "no_effort":
            print("  --effort <level>   Effort level for the current session")
            print("                    (low, medium, high, xhigh, max)")
    sys.exit(0)
if arguments == ["auth", "status"]:
    print(json.dumps({"loggedIn": scenario != "signed_out"}))
    sys.exit(0)

capture = os.environ.get("FAKE_CLAUDE_CAPTURE")
if capture:
    with open(capture, "w", encoding="utf-8") as stream:
        json.dump({"arguments": arguments, "prompt": sys.stdin.read()}, stream)
else:
    sys.stdin.read()

pid_file = os.environ.get("FAKE_CLAUDE_PID")
if pid_file:
    with open(pid_file, "w", encoding="utf-8") as stream:
        stream.write(str(os.getpid()))

if scenario == "flood":
    message = {"type": "assistant", "message": {"content": [{"type": "text", "text": "a" * 65536}]}}
    while True:
        print(json.dumps(message), flush=True)

if scenario == "hang":
    if pid_file:
        descendant = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        with open(pid_file + ".child", "w", encoding="utf-8") as stream:
            stream.write(str(descendant.pid))
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(30)
if scenario == "malformed":
    # Intentionally raw bytes test framing failure without exposing provider output.
    print("not JSON", flush=True)
    sys.exit(0)
if scenario == "oversized":
    # Exact raw length exercises the one-megabyte CLI frame bound.
    print("x" * (1024 * 1024 + 1), flush=True)
    sys.exit(0)
if scenario == "no_result":
    sys.exit(0)


def event(value):
    print(json.dumps(value), flush=True)


event({"type": "system", "subtype": "init", "session_id": "native-session-123"})
if scenario in ("auth_error", "api_error", "conflicting_error"):
    event({
        "type": "assistant",
        "error": "authentication_failed" if scenario == "auth_error" else "unknown_error",
        "message": {"model": "<synthetic>", "content": [
            {"type": "text", "text": "private provider diagnostic"},
            {"type": "tool_use", "id": "not-a-tool", "name": "Read"},
        ]},
    })
    event({
        "type": "result", "subtype": "success", "is_error": scenario != "conflicting_error",
        "result": "private provider diagnostic", "usage": {"input_tokens": 4, "output_tokens": 1},
    })
    sys.exit(0 if scenario == "conflicting_error" else 1)
event({"type": "stream_event", "event": {
    "type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"},
}})
event({"type": "assistant", "message": {"content": [
    {"type": "text", "text": "Hello"},
    {"type": "tool_use", "name": "Read", "input": {"file_path": "private"}},
]}})
if scenario == "tools":
    event({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "a", "name": "Read", "input": {"path": "private"}},
        {"type": "tool_use", "id": "b", "name": "Glob"},
        {"type": "tool_use", "id": "c", "name": "Grep"},
    ]}})
    event({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "c", "is_error": True, "content": "private"},
        {"type": "tool_result", "tool_use_id": "a", "content": "private"},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False, "content": "private"},
        {"type": "text", "text": "private"},
    ]}})
result = {
    "type": "result", "subtype": "success", "session_id": "native-session-123",
    "is_error": scenario == "revoked", "usage": {"input_tokens": 12, "output_tokens": 3},
}
if scenario == "cost":
    result["total_cost_usd"] = 0.0123455
if scenario == "permission":
    result["permission_denials"] = [{"tool_name": "Bash"}]
if scenario == "burst":
    for _ in range(64):
        event({"type": "assistant", "message": {"content": [{"type": "text", "text": "part"}]}})
if scenario in ("extreme_exponent", "extreme_integer"):
    # Write the numeric literal directly so the fixture cannot coerce it to infinity.
    literal = "1e9999999999999999999" if scenario == "extreme_exponent" else "9" * 5000
    print(json.dumps(result)[:-1] + ', "total_cost_usd": ' + literal + '}', flush=True)
else:
    event(result)
if scenario == "trailing_malformed":
    # Invalid bytes after a valid result must be consumed before success.
    print("not JSON after result", flush=True)
if scenario == "trailing_duplicate":
    event(result)
if scenario == "trailing_conflict":
    event({"type": "system", "session_id": "conflicting-session"})
if scenario == "closed_stdout_wait":
    sys.stdout.flush()
    os.close(sys.stdout.fileno())
    time.sleep(0.5)
    os._exit(0)
if scenario == "flood_after_exit":
    child_code = (
        "import json,time\n"
        "for _ in range(3000):\n"
        " print(json.dumps({'type':'system'}),flush=True)\n"
        " time.sleep(0.01)\n"
    )
    descendant = subprocess.Popen([sys.executable, "-c", child_code])
    if pid_file:
        with open(pid_file + ".child", "w", encoding="utf-8") as stream:
            stream.write(str(descendant.pid))
if scenario == "held_stdout":
    descendant = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    if pid_file:
        with open(pid_file + ".child", "w", encoding="utf-8") as stream:
            stream.write(str(descendant.pid))
if scenario == "revoked":
    print("secret token must never reach host events", file=sys.stderr)
    sys.exit(1)
