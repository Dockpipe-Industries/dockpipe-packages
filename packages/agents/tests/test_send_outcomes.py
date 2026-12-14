"""Keep send staging and explicitly reviewed summary retries consistent."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, PartialStartError, WorkerStartError
from providers import Provider
from turn import Turn


def unavailable_worker():
    raise RuntimeError("fixture cannot create a worker")


class SendOutcomeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = Path(__file__).resolve().with_name("worker.py")
        self.providers = {
            name: Provider(name, name.title(), ("model", "resume", "read_only"), self.adapter)
            for name in ("codex", "other")
        }
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(lambda: self.backend.close())
        self.cid = self.backend.create()
        self.backend.edit(self.cid, lead="codex", models={"codex": "old"})

    def wait_settled(self):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            with self.backend.lock:
                if not self.backend.turns:
                    return
            time.sleep(0.01)
        self.fail("fixture did not settle its provider turns")

    def test_cancelled_turn_has_one_attributed_status_after_restart(self):
        adapter = self.root / "cancelled.py"
        adapter.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "fixture"}))
event = {"type": "done", "status": "cancelled"}
if request["prompt"].splitlines()[0] == "with detail":
    event["text"] = "Stopped during review"
print(json.dumps(event))
''', encoding="utf-8")
        self.providers["codex"] = Provider("codex", "Codex", ("model", "resume", "read_only"), adapter)

        for prompt in ("without detail", "with detail"):
            self.backend.send(self.cid, prompt)
            self.wait_settled()

        self.backend.close()
        self.backend.wait_closed()
        self.backend = Backend(self.workspace, self.state, self.providers)
        statuses = [
            (message["provider"], message["text"])
            for message in self.backend.messages(self.cid)
            if message["role"] == "system"
        ]
        self.assertEqual(statuses, [("codex", "Turn cancelled"), ("codex", "Stopped during review")])

    def test_zero_started_workers_keep_saved_model_and_failed_attempt(self):
        requests = []

        def unavailable_turn(workspace, provider, request, callback):
            requests.append(dict(request))
            turn = Turn(workspace, provider, request, callback)
            turn.worker.start = unavailable_worker
            return turn

        with patch("backend.Turn", side_effect=unavailable_turn):
            with self.assertRaises(WorkerStartError):
                self.backend.send(self.cid, "hello", model="new")
            self.assertEqual(json.loads(self.backend.conversation(self.cid)["models"]), {"codex": "old"})
            run = self.backend.snapshot()["runs"][0]
            self.assertEqual((run["source"], run["status"]), ("unsent_prompt", "failure"))
            with self.assertRaises(WorkerStartError):
                self.backend.send(self.cid, "next send")
        self.assertEqual([request["model"] for request in requests], ["new", "old"])
        self.backend.close()
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.assertEqual(json.loads(self.backend.conversation(self.cid)["models"]), {"codex": "old"})

    def test_explicit_setting_edit_is_independent_of_failed_send(self):
        self.backend.edit(self.cid, models={"codex": "explicit"})
        with patch("threading.Thread.start", side_effect=RuntimeError("no worker")), self.assertRaises(WorkerStartError):
            self.backend.send(self.cid, "hello")
        self.assertEqual(json.loads(self.backend.conversation(self.cid)["models"]), {"codex": "explicit"})

    def test_partial_start_persists_override_with_the_started_route(self):
        self.backend.edit(self.cid, both=True)

        def create_turn(workspace, provider, request, callback):
            turn = Turn(workspace, provider, request, callback)
            if provider.id == "codex":
                turn.worker.start = unavailable_worker
            return turn

        with patch("backend.Turn", side_effect=create_turn), self.assertRaises(PartialStartError):
            self.backend.send(self.cid, "hello", model="new", broadcast=True)
        self.wait_settled()
        self.assertEqual(json.loads(self.backend.conversation(self.cid)["models"]), {"codex": "new"})
        self.assertEqual({run["status"] for run in self.backend.snapshot()["runs"]}, {"failure", "success"})

    def prepare_report_batch(self):
        # A read-only lead avoids a writable reservation in this fixture while
        # preserving normal native-thread and worker-report ownership.
        self.backend.send(self.cid, "lead", read_only=True)
        self.wait_settled()
        self.backend.delegate(self.cid, "codex", "report")
        self.wait_settled()
        return self.backend.preview_summary(self.cid)

    def summary_adapter(self, outcome):
        path = self.root / "summary_adapter.py"
        if outcome == "failure":
            path.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": request["thread"]}), flush=True)
print(json.dumps({"type": "done", "status": "failure", "text": "Explicit summary failure."}), flush=True)
''', encoding="utf-8")
        else:
            path.write_text('''import json
import sys

json.loads(sys.stdin.readline())
print("invalid provider output", flush=True)
''', encoding="utf-8")
        self.providers["codex"] = Provider("codex", "Codex", ("model", "resume", "read_only"), path)

    def test_explicit_summary_failure_preserves_reports_but_requires_each_fresh_review(self):
        original = self.prepare_report_batch()
        self.summary_adapter("failure")
        with self.assertRaisesRegex(ValueError, "lead settings"):
            self.backend.summarize(self.cid, original)
        original = self.backend.preview_summary(self.cid)
        self.backend.summarize(self.cid, original)
        self.wait_settled()
        failed = [run for run in self.backend.snapshot()["runs"] if run["status"] == "failure"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["source"], "summary")
        self.assertTrue(self.backend.can_summarize(self.cid))
        reviewed = self.backend.preview_summary(self.cid)
        self.assertIn("Previous failed summary attempts for these reports: 1.", reviewed.prompt)
        self.assertNotIn(failed[0]["id"], reviewed.prompt)
        count = len(self.backend.snapshot()["runs"])
        with self.assertRaisesRegex(ValueError, "Review them again"):
            self.backend.summarize(self.cid, original)
        self.assertEqual(len(self.backend.snapshot()["runs"]), count)
        self.assertFalse(self.backend.turns)
        self.backend.summarize(self.cid, reviewed)
        self.wait_settled()
        second_review = self.backend.preview_summary(self.cid)
        self.assertIn("Previous failed summary attempts for these reports: 2.", second_review.prompt)
        with self.assertRaises(ValueError):
            self.backend.summarize(self.cid, reviewed)
        self.assertEqual(len(self.backend.snapshot()["runs"]), count + 1)

    def test_unknown_summary_outcome_blocks_report_replay(self):
        self.prepare_report_batch()
        self.summary_adapter("unknown")
        reviewed = self.backend.preview_summary(self.cid)
        self.backend.summarize(self.cid, reviewed)
        self.wait_settled()
        self.assertTrue(any(run["status"] == "unknown" for run in self.backend.snapshot()["runs"]))
        self.assertFalse(self.backend.can_summarize(self.cid))
        count = len(self.backend.snapshot()["runs"])
        with self.assertRaises(ValueError):
            self.backend.preview_summary(self.cid)
        with self.assertRaises(ValueError):
            self.backend.summarize(self.cid, reviewed)
        self.assertEqual(len(self.backend.snapshot()["runs"]), count)
        self.assertFalse(self.backend.turns)

    def test_confirmed_summary_cancellations_preserve_reports_with_fresh_review(self):
        self.prepare_report_batch()
        path = self.root / "cancel_summary.py"
        path.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": request["thread"]}), flush=True)
print(json.dumps({"type": "delta", "text": "Summary cancellation fixture ready."}), flush=True)
command = json.loads(sys.stdin.readline())
status = "cancelled" if command["op"] == "cancel" else "failure"
print(json.dumps({"type": "done", "status": status}), flush=True)
''', encoding="utf-8")
        self.providers["codex"] = Provider("codex", "Codex", ("model", "resume", "read_only"), path)
        reviewed = self.backend.preview_summary(self.cid)
        ready = threading.Event()
        original_record = self.backend._record

        def record(rid, event):
            original_record(rid, event)
            if event["type"] == "delta":
                ready.set()

        with patch.object(self.backend, "_record", side_effect=record):
            for attempt in (1, 2):
                ready.clear()
                self.backend.summarize(self.cid, reviewed)
                self.assertTrue(ready.wait(timeout=3), "summary did not launch")
                run = self.backend.live(self.cid)[0]
                self.backend.cancel(run["id"])
                self.wait_settled()
                saved = self.backend.run(run["id"])
                self.assertEqual((saved["status"], saved["source"]), ("cancelled", "summary"))
                self.assertTrue(self.backend.can_summarize(self.cid))
                next_review = self.backend.preview_summary(self.cid)
                self.assertIn(f"Previous cancelled summary attempts for these reports: {attempt}.", next_review.prompt)
                self.assertNotIn(run["id"], next_review.prompt)
                count = len(self.backend.snapshot()["runs"])
                with self.assertRaisesRegex(ValueError, "Review them again"):
                    self.backend.summarize(self.cid, reviewed)
                self.assertEqual(len(self.backend.snapshot()["runs"]), count)
                self.assertFalse(self.backend.turns)
                reviewed = next_review
