"""Deterministic one-turn peer. Record exactly what was disclosed."""

import json
import os
from pathlib import Path
import sys
import time
import uuid


def emit(kind, **values):
    print(json.dumps({"type": kind, **values}), flush=True)


if sys.argv[1:] == ["separate-group-child"]:
    os.setpgid(0, 0)
    print("ready", flush=True)
    time.sleep(3)
    sys.exit()

request = json.loads(sys.stdin.readline())
if request.get("op") == "inspect":
    assert set(request) == {"v", "op", "section"}
    if request["section"] == "account":
        assert json.loads(sys.stdin.readline())["op"] == "cancel"
        emit("done", status="cancelled")
    else:
        if os.environ.get("DOCKPIPE_TEST_COLD_INSPECTION"):
            time.sleep(0.55)
        emit("option", id="sample", text="Sample model", efforts=["high"])
        emit("done", status="success")
    sys.exit()

thread = request.get("thread", uuid.uuid4().hex)
root = Path(request["state_dir"])
(root / (uuid.uuid4().hex + ".json")).write_text(json.dumps(request))
prompt = request["prompt"].splitlines()[0]
if prompt == "thread after cancel":
    assert json.loads(sys.stdin.readline())["op"] == "cancel"
    emit("thread", thread=thread)
    emit("done", status="cancelled")
    sys.exit()

if prompt == "broken":
    print("not a provider event")
    sys.exit()
if prompt == "unlinked":
    emit("done", status="success")
    sys.exit()
if prompt == "mismatch":
    thread = "someone-else"

emit("thread", thread=thread)
if prompt == "comparison failure" and root.name == "provider-second":
    emit("done", status="failure", text="Fixture unavailable after dispatch")
    sys.exit()

if prompt == "change worker thread":
    emit("thread", thread="changed-worker-thread")
if prompt in ("conflicting worker receipt", "conflicting lead receipt"):
    emit("done", status="success", thread="changed-worker-thread")
    sys.exit()
if prompt == "matching receipt":
    emit("done", status="success", thread=thread)
    sys.exit()
if prompt in ("done then delayed eof", "done then delayed exit", "done with quick cleanup"):
    emit("done", status="success")
    release = root / "release-done-cleanup"
    if prompt == "done then delayed exit":
        sys.stdout.flush()
        os.close(sys.stdout.fileno())
    if prompt != "done with quick cleanup":
        barrier_deadline = time.monotonic() + 5
        while not release.exists():
            if time.monotonic() >= barrier_deadline:
                os._exit(2)
            time.sleep(0.005)
    if prompt == "done then delayed eof":
        time.sleep(0.45)
    if prompt != "done then delayed exit":
        sys.stdout.flush()
        os.close(sys.stdout.fileno())
    time.sleep(0.45 if prompt != "done with quick cleanup" else 0.02)
    os._exit(0)

if prompt == "continuous output":
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        emit("delta", text="still streaming")
        time.sleep(0.01)
    emit("done", status="success")
    sys.exit()

if prompt == "separate process group":
    import subprocess

    # Keep the same session but close every provider pipe.
    child = subprocess.Popen(
        [sys.executable, __file__, "separate-group-child"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    with child.stdout:
        assert child.stdout.readline() == b"ready\n"
    emit("done", status="success")
    sys.exit()

if prompt in ("leak", "clean eof"):
    if prompt == "leak":
        import subprocess
        subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(20)"],
            stdin=subprocess.DEVNULL,
        )
    emit("done", status="success")
    sys.exit()

if prompt == "hold":
    while True:
        command = json.loads(sys.stdin.readline())
        if command["op"] == "steer":
            emit("delta", text=command["text"])
        if command["op"] == "cancel":
            emit("done", status="cancelled")
            sys.exit()
elif prompt in ("ask", "select one"):
    options = []
    expected = {"op": "answer", "id": "q1", "text": "transient response"}
    if prompt == "select one":
        options = [{"id": "opt1", "label": "First"}, {"id": "opt2", "label": "Second"}]
        expected = {"op": "answer", "id": "q1", "choice": "opt2"}
    emit("question", id="q1", text="Transient question?", options=options)
    answer = json.loads(sys.stdin.readline())
    if answer == {"op": "cancel"}:
        emit("done", status="cancelled")
        sys.exit()
    if answer != expected:
        emit("done", status="failure")
        sys.exit()
    emit("answer_received", id="q1")
elif prompt == "expire write request":
    emit("approval", id="pending", text="Edit the fixture file?")
    command = json.loads(sys.stdin.readline())
    if command == {"op": "cancel"}:
        emit("done", status="cancelled")
    else:
        emit("done", status="failure")
    sys.exit()
elif prompt in ("approve", "review fixture edit"):
    writing = prompt == "review fixture edit"
    emit("approval", id="a", text="Edit fixture file?" if writing else "Read selected file?")
    decision = json.loads(sys.stdin.readline())
    if decision != {"op": "decision", "id": "a", "allow": True}:
        emit("done", status="failure")
        sys.exit()
    emit("decision_received", id="a")
    if writing and not request["read_only"]:
        Path("worker-note.txt").write_text("Reviewed edit", encoding="utf-8")
        emit("delta", text="Saved the reviewed edit")
elif prompt == "blank delegation":
    emit("delta", text=json.dumps({"delegate": "second", "objective": "   "}))
elif prompt == "edit fixture" and not request["read_only"]:
    Path("worker-note.txt").write_text("Edited by worker", encoding="utf-8")
    emit("delta", text="Updated worker-note.txt")
elif prompt == "request edits":
    emit("delta", text=json.dumps({"delegate": "second", "objective": "approve", "access": "workspace_write"}))
elif prompt == "split":
    emit("delta", text=json.dumps({"delegate": "second", "objective": "Inspect only this."}))
else:
    emit("delta", text="answer from " + root.name)
    emit("tool", text="Inspection complete")
emit("usage", input=42, output=10, run_tokens=52)
emit("done", status="success")
