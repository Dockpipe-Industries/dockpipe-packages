"""Deterministic one-turn peer. Record exactly what was disclosed."""

import json
from pathlib import Path
import sys
import uuid


def emit(kind, **values):
    print(json.dumps({"type": kind, **values}), flush=True)


request = json.loads(sys.stdin.readline())
thread = request.get("thread", uuid.uuid4().hex)
root = Path(request["state_dir"])
(root / (uuid.uuid4().hex + ".json")).write_text(json.dumps(request))
prompt = request["prompt"].splitlines()[0]
if prompt == "broken":
    print("not a provider event")
    sys.exit()
if prompt == "mismatch":
    thread = "someone-else"

emit("thread", thread=thread)
if prompt == "hold":
    while True:
        command = json.loads(sys.stdin.readline())
        if command["op"] == "steer":
            emit("delta", text=command["text"])
        if command["op"] == "cancel":
            emit("done", status="cancelled")
            sys.exit()
elif prompt == "approve":
    emit("approval", id="a", text="Read selected file?")
    decision = json.loads(sys.stdin.readline())
    if decision != {"op": "decision", "id": "a", "allow": True}:
        emit("done", status="failure")
        sys.exit()
elif prompt == "split":
    emit("delta", text=json.dumps({"delegate": "second", "objective": "Inspect only this."}))
else:
    emit("delta", text="answer from " + root.name)
    emit("tool", text="Inspection complete")
emit("usage", input=42, output=10)
emit("done", status="success")
