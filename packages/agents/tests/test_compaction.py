"""Explicit manual compaction of an existing provider thread."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

from test_ui_surfaces import QApplication, FakeBackend, create_window

from backend import Backend, CompactionTarget, NativeForkTarget, WorkerStartError
from providers import Provider

ADAPTER = """
import json
from pathlib import Path
import sys

request = json.loads(sys.stdin.readline())
with Path("requests").open("a", encoding="utf-8") as log:
    print(json.dumps(request), file=log)

def emit(kind, **values):
    print(json.dumps({"type": kind, **values}), flush=True)

emit("thread", thread="original")
if request["op"] == "compact":
    mode = Path("mode").read_text()
    if mode == "cancel":
        emit("tool", text="Compacting context")
        assert json.loads(sys.stdin.readline())["op"] == "cancel"
        emit("done", status="cancelled")
    else:
        if mode == "delta":
            emit("delta", text="unexpected reply")
        emit("done", status="success", thread=mode, text="Context compacted.")
else:
    emit("done", status="success")
"""


class CompactionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        adapter = root / "adapter.py"
        adapter.write_text(ADAPTER, encoding="utf-8")
        capabilities = ("resume", "compact", "read_only", "steer", "cancel", "question", "question_forms")
        self.provider = Provider("codex", "Codex", capabilities, adapter)
        self.backend = Backend(self.workspace, root / "state", {"codex": self.provider})
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.mode = self.workspace / "mode"
        self.mode.write_text("original", encoding="utf-8")

    def wait_for(self, status):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            run = self.backend.snapshot()["runs"][0]
            if run["status"] == status:
                return run
            time.sleep(0.01)
        self.fail(str(run))

    def prepare(self):
        self.assertIsNone(self.backend.compaction_target(self.cid))
        self.backend.send(self.cid, "Original request", read_only=True)
        self.wait_for("success")
        self.backend.edit(self.cid, draft="Unsent draft")
        return self.backend.compaction_target(self.cid)

    def requests(self):
        log = self.workspace / "requests"
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def test_uses_confirmed_thread_and_preserves_draft(self):
        target = self.prepare()
        self.backend.compact(target, confirm_provider=True)
        run = self.wait_for("success")
        self.assertEqual(run["source"], "compact")
        first, second = self.requests()
        self.assertEqual(second, {
            "v": 1, "op": "compact", "thread": "original", "state_dir": first["state_dir"],
            "confirm_provider": True, "read_only": True,
        })
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Unsent draft")
        self.assertEqual(self.backend.last_prompt(self.cid), "Original request")
        self.assertNotEqual(self.backend.compaction_target(self.cid), target)
        with self.assertRaises(ValueError):
            self.backend.compact(target, confirm_provider=True)

    def test_refuses_unconfirmed_or_changed_route(self):
        target = self.prepare()
        for confirmed in (False, 1, None):
            with self.assertRaises(ValueError):
                self.backend.compact(target, confirm_provider=confirmed)
        self.backend.providers["codex"] = replace(self.provider, name="Changed")
        with self.assertRaises(ValueError):
            self.backend.compact(target, confirm_provider=True)
        self.backend.providers["codex"] = self.provider
        self.backend.edit(self.cid, title="Another name")
        with self.assertRaises(ValueError):
            self.backend.compact(target, confirm_provider=True)
        self.assertEqual(len(self.requests()), 1)

    def test_worker_start_failure_preserves_compact_and_fork_routes(self):
        self.backend.providers["codex"] = replace(
            self.provider, capabilities=(*self.provider.capabilities, "thread_fork"),
        )
        target = self.prepare()
        fork = self.backend.native_fork_target(self.cid)
        self.assertIsNotNone(fork)
        with patch("threading.Thread.start", side_effect=RuntimeError("no thread available")):
            with self.assertRaises(WorkerStartError):
                self.backend.compact(target, confirm_provider=True)
        self.assertEqual(self.backend.compaction_target(self.cid), target)
        self.assertEqual(self.backend.native_fork_target(self.cid), fork)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Unsent draft")
        self.assertEqual(len(self.requests()), 1)

    def test_only_stop_is_available_during_compaction(self):
        target = self.prepare()
        self.mode.write_text("cancel", encoding="utf-8")
        self.backend.compact(target, confirm_provider=True)
        run = self.wait_for("running")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(self.requests()) < 2:
            time.sleep(0.01)
        self.assertEqual(len(self.requests()), 2)
        self.assertIsNone(self.backend.compaction_target(self.cid))
        self.assertFalse(self.backend.can_delegate(self.cid))
        with self.assertRaises(ValueError):
            self.backend.steer(run["id"], "Change the scope")
        self.backend.cancel(run["id"])
        self.wait_for("cancelled")
        self.assertIsNone(self.backend.compaction_target(self.cid))
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Unsent draft")

    def test_mismatched_receipt_prevents_success(self):
        target = self.prepare()
        self.mode.write_text("other", encoding="utf-8")
        self.backend.compact(target, confirm_provider=True)
        self.wait_for("unknown")
        self.assertIsNone(self.backend.compaction_target(self.cid))

    def test_no_answer_can_be_injected(self):
        target = self.prepare()
        self.mode.write_text("delta", encoding="utf-8")
        self.backend.compact(target, confirm_provider=True)
        self.wait_for("unknown")
        self.assertFalse(self.backend.db.execute("SELECT 1 FROM messages WHERE role='assistant'").fetchone())


class CompactionWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.backend = FakeBackend()
        self.provider = self.backend.state["providers"][0]
        self.provider["capabilities"].append("compact")
        self.cid = self.backend.create()
        route = NativeForkTarget(self.cid, "fake", "native-original", "model", "low", False, self.backend.state["workspace"])
        self.target = CompactionTarget(route, Provider("fake", "Test lead", ("compact",), Path("unused")), "Fruit notes")
        self.backend.compaction_target = Mock(return_value=self.target)
        self.backend.compact = Mock()
        self.chat = create_window(self.backend, "chat", self.cid)
        self.addCleanup(self.chat.close)

    def test_consent_is_scoped_and_optional(self):
        with patch("ui_main.confirm_text", return_value=False) as confirm:
            self.chat.compact_context.trigger()
        self.backend.compact.assert_not_called()
        content = " ".join(confirm.call_args.args[1:])
        for expected in ("Fruit notes", "native-original", "Test lead", "billable", "model"):
            self.assertIn(expected, content)
        with patch("ui_main.confirm_text", return_value=True):
            self.chat.compact_context.trigger()
        self.backend.compact.assert_called_once_with(self.target, confirm_provider=True)

    def test_switching_conversations_never_retargets_confirmation(self):
        def switch(*args):
            self.chat._open_thread(self.backend.create())
            return True

        with patch("ui_main.confirm_text", side_effect=switch):
            self.chat.compact_context.trigger()
        self.assertNotEqual(self.chat.conversation_id, self.cid)
        self.backend.compact.assert_not_called()

    def test_stale_target_is_rejected_after_confirmation(self):
        def changed(*args):
            self.backend.compaction_target.return_value = None
            return True

        with patch("ui_main.confirm_text", side_effect=changed):
            self.chat.compact_context.trigger()
        self.backend.compact.assert_not_called()
