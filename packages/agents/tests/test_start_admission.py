"""Order Stop and the initial prompt claim at the host dispatch boundary."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from turn import Turn


class StartAdmissionTests(unittest.TestCase):
    def check_claim_order(self, claim_first):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            adapter = root / "adapter.py"
            adapter.write_text('''import json
from pathlib import Path
import sys

line = sys.stdin.readline()
if line:
    Path("prompt-received").touch()
    command = json.loads(sys.stdin.readline())
    status = "cancelled" if command["op"] == "cancel" else "failure"
else:
    status = "failure"
print(json.dumps({"type": "done", "status": status}), flush=True)
''', encoding="utf-8")
            provider = Provider("fixture", "Fixture", (), adapter)
            backend = Backend(workspace, root / "history", {"fixture": provider})
            cid = backend.create()
            backend.edit(cid, draft="reviewed prompt")
            at_claim = threading.Event()
            release = threading.Event()
            turns = []

            def create_turn(*args, **kwargs):
                turn = Turn(*args, **kwargs)
                original = turn._claim_write
                turns.append(turn)

                def claim(message):
                    if message["op"] != "start":
                        return original(message)
                    accepted = original(message) if claim_first else None
                    at_claim.set()
                    if not release.wait(timeout=3):
                        raise AssertionError("fixture did not release start admission")
                    return accepted if claim_first else original(message)

                turn._claim_write = claim
                return turn

            try:
                with patch("backend.Turn", side_effect=create_turn):
                    backend.send(cid, "reviewed prompt")
                self.assertTrue(at_claim.wait(timeout=2), "writer did not reach start admission")
                rid = backend.snapshot()["runs"][0]["id"]
                backend.cancel(rid)
                release.set()
                turns[0].worker.join(timeout=3)
                self.assertFalse(turns[0].worker.is_alive())
                saved = backend.run(rid)
                if claim_first:
                    self.assertTrue((workspace / "prompt-received").exists())
                    self.assertTrue(turns[0].dispatch_started)
                    self.assertEqual((saved["status"], saved["source"]), ("cancelled", "prompt"))
                    self.assertEqual(backend.conversation(cid)["draft"], "")
                else:
                    self.assertFalse((workspace / "prompt-received").exists())
                    self.assertFalse(turns[0].dispatch_started)
                    self.assertEqual(saved["source"], "unsent_prompt")
                    self.assertEqual(saved["status"], "cancelled" if turns[0].writer_stopped else "unknown")
                    self.assertEqual(backend.conversation(cid)["draft"], "reviewed prompt")
            finally:
                release.set()
                backend.close()
                backend.wait_closed()

    def test_stop_winning_start_claim_never_delivers_prompt(self):
        self.check_claim_order(claim_first=False)

    def test_start_claim_winning_stop_keeps_delivered_cancellation_path(self):
        self.check_claim_order(claim_first=True)
