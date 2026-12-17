"""Native reviews use one saved read-only route and preserve ordinary drafts."""

from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, WorkerStartError, validate_review_target
from providers import Provider


class ReviewTargetTests(unittest.TestCase):
    def test_exact_targets_are_detached_and_preserve_instructions(self):
        targets = (
            {"type": "uncommittedChanges"},
            {"type": "baseBranch", "branch": "feature/review-1.0"},
            {"type": "baseBranch", "branch": "a" * 128},
            {"type": "commit", "sha": "a" * 40},
            {"type": "commit", "sha": "0123456789abcdef" * 4},
            {"type": "custom", "instructions": "  Examine café/文件.txt\n\tFocus on correctness.  "},
            {"type": "custom", "instructions": "é" * 4096},
        )
        for target in targets:
            with self.subTest(target=target):
                validated = validate_review_target(target)
                self.assertEqual(validated, target)
                self.assertIsNot(validated, target)

    def test_rejects_mixed_shapes_and_unsafe_branch_names(self):
        invalid = [None, [], {}, {"type": []}, {"type": "other"}]
        for target in (
            {"type": "uncommittedChanges"},
            {"type": "baseBranch", "branch": "main"},
            {"type": "commit", "sha": "a" * 40},
            {"type": "custom", "instructions": "Review"},
        ):
            invalid.append({**target, "extra": "unexpected"})
        branches = (
            "", "HEAD", "-main", "refs//main", "/main", "main/", "a..b",
            "a/.hidden", "main.lock", "main.", "a/@{b}", "a b", "café", "a" * 129,
        )
        invalid.extend({"type": "baseBranch", "branch": branch} for branch in branches)
        for target in invalid:
            with self.subTest(target=target), self.assertRaises(ValueError):
                validate_review_target(target)

    def test_rejects_short_uppercase_shas_and_nonprintable_instructions(self):
        for sha in (None, "a" * 39, "A" * 40, "f" * 41, "g" * 64, "a" * 65):
            with self.subTest(sha=sha), self.assertRaises(ValueError):
                validate_review_target({"type": "commit", "sha": sha})
        for instructions in (None, "", " \t\n", "é" * 4097, "bad\rline", "bad\0", "bad\x1b", "bad\u00a0space", "bad\u202eline"):
            with self.subTest(instructions=instructions), self.assertRaises(ValueError):
                validate_review_target({"type": "custom", "instructions": instructions})


class ReviewBackendTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.adapter = self.root / "adapter.py"
        self.adapter.write_text('''import json
from pathlib import Path
import sys

request = json.loads(sys.stdin.readline())
mode = Path(__file__).with_name("mode").read_text(encoding="utf-8")
thread = request.get("thread", "readonly-native")
if request.get("review", {}).get("delivery") == "detached":
    assert request["fork_thread"] == "readonly-native"
    assert len(request["fork_attempt"]) == 64
    assert "thread" not in request and request["read_only"]
    thread = "review-child"
print(json.dumps({"type": "thread", "thread": thread}), flush=True)
if mode in ("approval", "question"):
    event = {"type": mode, "id": "forbidden-request", "text": "Do something?"}
    if mode == "question":
        event["options"] = []
    print(json.dumps(event), flush=True)
else:
    print(json.dumps({"type": "delta", "text": "Review started."}), flush=True)
if mode in ("unknown", "failure"):
    status = mode
elif mode in ("missing", "mismatch"):
    status = "success"
elif mode != "success":
    control = json.loads(sys.stdin.readline())
    status = "cancelled" if control == {"op": "cancel"} else "failure"
else:
    status = "success"
done = {"type": "done", "status": status}
if mode == "success":
    done["thread"] = thread
elif mode == "mismatch":
    done["thread"] = "unexpected"
print(json.dumps(done), flush=True)
''', encoding="utf-8")
        self.mode = self.root / "mode"
        self.mode.write_text("success", encoding="utf-8")
        capabilities = (
            "review", "read_only", "resume", "model", "reasoning", "steer",
            "approval", "question", "question_forms", "terminal_output",
        )
        self.provider = Provider("fixture", "Fixture", capabilities, self.adapter)
        self.providers = {
            "fixture": self.provider,
            "other": Provider("other", "Other", ("read_only",), self.adapter),
        }
        self.backend = Backend(self.workspace, self.root / "history", self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.backend.edit(self.cid, draft="Keep my exact unfinished draft", both=True)
        self.requests = []

    def capture_dispatch(self, scheduled, clear_draft_for=None, model_update=None):
        self.assertIsNone(clear_draft_for)
        self.assertIsNone(model_update)
        for rid, turn in scheduled:
            self.requests.append(turn.request)
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))

    def wait_run(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            runs = self.backend.snapshot()["runs"]
            if runs and predicate(runs[0]):
                return runs[0]
            time.sleep(0.01)
        self.fail(f"Review did not reach expected state: {runs}")

    def test_review_thread_owned_by_another_chat_settles_without_rebinding(self):
        other = self.backend.create()
        with self.backend.db:
            self.backend.db.execute(
                "INSERT INTO threads VALUES (?,?,?,?)", (other, "fixture", True, "readonly-native")
            )
        target = {"type": "uncommittedChanges"}
        self.backend.review(self.cid, "fixture", target)
        run = self.wait_run(lambda run: run["status"] == "unknown")
        self.assertNotIn(run["id"], self.backend.turns)
        bindings = self.backend.db.execute("SELECT conversation,thread FROM threads")
        self.assertEqual([tuple(row) for row in bindings], [(other, "readonly-native")])
        self.assertTrue(any(
            "Review continuation was not confirmed" in message["text"]
            for message in self.backend.messages(self.cid)
        ))

        with self.backend.db:
            self.backend.db.execute("UPDATE threads SET thread='different' WHERE conversation=?", (other,))
        self.backend.review(self.cid, "fixture", target)
        self.wait_run(lambda run: run["status"] == "success")

    def test_single_saved_route_preserves_draft_and_prompt_recovery(self):
        self.backend.edit(self.cid, models={"fixture": "saved-model"}, reasoning={"fixture": "high"})
        with self.backend.db:
            parent = self.backend.add_run(self.cid, "fixture", "Ordinary prompt")
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (parent,))
        target = {"type": "custom", "instructions": "Check correctness\n\tand errors."}
        with patch.object(self.backend, "_start", side_effect=self.capture_dispatch):
            self.backend.review(self.cid, "fixture", target, expected_settings=("saved-model", "high"))
        target["instructions"] = "mutated"
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(request["model"], "saved-model")
        self.assertEqual(request["reasoning"], "high")
        self.assertTrue(request["read_only"])
        self.assertEqual(request["review"]["instructions"], "Check correctness\n\tand errors.")
        self.assertEqual(request["prompt"], "Review with custom instructions:\nCheck correctness\n\tand errors.")
        for field in ("terminal_output", "question_forms", "image", "images"):
            self.assertNotIn(field, request)
        run = self.backend.snapshot()["runs"][0]
        self.assertEqual(run["source"], "review")
        self.assertEqual(run["provider"], "fixture")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep my exact unfinished draft")
        self.assertEqual(self.backend.last_prompt(self.cid), "Ordinary prompt")
        self.assertEqual(self.backend._parent(self.backend.conversation(self.cid)), parent)
        self.assertFalse(self.backend._draft_recovery)

    def detached_source(self):
        self.backend.providers["fixture"] = replace(
            self.provider, capabilities=self.provider.capabilities + ("detached_review", "thread_fork", "fork_recovery")
        )
        with self.backend.db:
            self.backend.db.execute(
                "INSERT INTO threads VALUES (?,?,?,?)", (self.cid, "fixture", True, "readonly-native")
            )
        return self.backend.review_history(self.cid, "fixture")

    def start_detached(self, history):
        return self.backend.review(
            self.cid, "fixture", {"type": "uncommittedChanges"},
            expected_settings=("", ""), expected_history=history, detached=True,
        )

    def test_detached_review_preserves_parent_and_binds_only_the_confirmed_child(self):
        history = self.detached_source()
        child = self.start_detached(history)
        run = self.wait_run(lambda row: row["status"] == "success")
        self.assertEqual(run["conversation"], child)
        self.assertEqual(run["source"], "fork")
        self.assertTrue(run["detached_review"])
        self.assertEqual(self.backend.review_history(child, "fixture").thread, "review-child")
        self.assertEqual(self.backend.review_history(self.cid, "fixture"), history)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep my exact unfinished draft")
        self.assertEqual(self.backend.messages(self.cid), [])
        self.assertTrue(all(message["source"] == "review" for message in self.backend.messages(child)))
        self.assertFalse(self.backend.db.execute("SELECT 1 FROM pending_forks").fetchone())
        with self.assertRaisesRegex(ValueError, "lead conversation"):
            self.backend._parent(self.backend.conversation(child))

    def test_detached_review_rechecks_capabilities_and_source(self):
        fresh = self.backend.review_history(self.cid, "fixture")
        with self.assertRaises(ValueError):
            self.start_detached(fresh)
        history = self.detached_source()
        with self.assertRaisesRegex(ValueError, "history changed"):
            self.start_detached(fresh)
        self.backend.providers["fixture"] = self.provider
        with self.assertRaisesRegex(ValueError, "separate chat"):
            self.start_detached(history)
        self.assertEqual(len(self.backend.snapshot()["conversations"]), 1)
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_detached_review_rejects_a_mismatched_child_receipt(self):
        self.mode.write_text("mismatch", encoding="utf-8")
        history = self.detached_source()
        child = self.start_detached(history)
        self.wait_run(lambda row: row["status"] == "unknown")
        self.assertFalse(self.backend.review_history(child, "fixture").thread)
        self.assertEqual(self.backend.review_history(self.cid, "fixture"), history)
        with self.assertRaisesRegex(ValueError, "fork was not confirmed"):
            self.backend.send(child, "Continue", read_only=True)

    def test_review_rechecks_history_before_scheduling(self):
        target = {"type": "uncommittedChanges"}
        fresh = self.backend.review_history(self.cid, "fixture")
        with self.backend.db:
            self.backend.db.execute(
                "INSERT INTO threads VALUES (?,?,?,?)", (self.cid, "fixture", True, "readonly-native")
            )
        bound = self.backend.review_history(self.cid, "fixture")
        self.assertEqual(bound.thread, "readonly-native")
        with patch.object(self.backend, "_start") as dispatch:
            with self.assertRaisesRegex(ValueError, "history changed"):
                self.backend.review(self.cid, "fixture", target, expected_history=fresh)
            with self.backend.db:
                rid = self.backend.add_run(self.cid, "fixture", "Later prompt", read_only=True)
                self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))
            with self.assertRaisesRegex(ValueError, "history changed"):
                self.backend.review(self.cid, "fixture", target, expected_history=bound)
            dispatch.assert_not_called()
        self.assertEqual([run["id"] for run in self.backend.snapshot()["runs"]], [rid])

        current = self.backend.review_history(self.cid, "fixture")
        with patch.object(self.backend, "_start", side_effect=self.capture_dispatch):
            self.backend.review(self.cid, "fixture", target, expected_history=current)
        self.assertEqual(self.requests[0]["thread"], "readonly-native")

    def test_lead_and_saved_settings_are_rechecked_without_dispatch(self):
        self.backend.edit(self.cid, models={"fixture": "saved-model"}, reasoning={"fixture": "high"})
        with patch.object(self.backend, "_start") as dispatch:
            for lead, settings in (
                ("other", ("saved-model", "high")),
                ("fixture", ("old-model", "high")),
                ("fixture", ("saved-model", "low")),
                ("fixture", ["saved-model", "high"]),
            ):
                with self.subTest(lead=lead, settings=settings), self.assertRaises(ValueError):
                    self.backend.review(self.cid, lead, {"type": "uncommittedChanges"}, expected_settings=settings)
            dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_both_capabilities_and_owner_are_required(self):
        with patch.object(self.backend, "_start") as dispatch:
            for capabilities in (("review",), ("read_only",), ()):
                self.providers["fixture"] = replace(self.provider, capabilities=capabilities)
                with self.subTest(capabilities=capabilities), self.assertRaises(ValueError):
                    self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
            self.providers["fixture"] = self.provider
            self.backend.owner = False
            try:
                with self.assertRaises(ValueError):
                    self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
            finally:
                self.backend.owner = True
            self.backend.edit(self.cid, archived=True)
            with self.assertRaises(ValueError):
                self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
            dispatch.assert_not_called()

    def test_read_only_thread_continuity_is_isolated_from_writable_threads(self):
        with self.backend.db:
            self.backend.db.execute("INSERT INTO threads VALUES (?,?,?,?)", (self.cid, "fixture", False, "writable-native"))
        self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
        self.wait_run(lambda run: run["status"] == "success")
        with patch.object(self.backend, "_start", side_effect=self.capture_dispatch):
            self.backend.review(self.cid, "fixture", {"type": "commit", "sha": "a" * 40})
        self.assertEqual(self.requests[-1]["thread"], "readonly-native")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep my exact unfinished draft")
        with self.assertRaises(ValueError):
            self.backend._parent(self.backend.conversation(self.cid))

    def test_unconfirmed_review_never_binds_a_fresh_thread(self):
        for mode in ("failure", "unknown", "missing", "mismatch"):
            with self.subTest(mode=mode):
                self.mode.write_text(mode, encoding="utf-8")
                self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
                run = self.wait_run(lambda run: run["status"] in ("failure", "unknown"))
                self.assertEqual(run["status"], "failure" if mode == "failure" else "unknown")
                self.assertIsNone(self.backend.db.execute("SELECT thread FROM threads").fetchone())
        with patch.object(self.backend, "_start", side_effect=self.capture_dispatch):
            self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
        self.assertNotIn("thread", self.requests[-1])

    def test_failed_review_preserves_an_established_binding(self):
        with self.backend.db:
            self.backend.db.execute("INSERT INTO threads VALUES (?,?,?,?)", (self.cid, "fixture", True, "existing"))
        self.mode.write_text("unknown", encoding="utf-8")
        self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
        self.wait_run(lambda run: run["status"] == "unknown")
        self.assertEqual(self.backend.db.execute("SELECT thread FROM threads").fetchone()[0], "existing")

    def test_review_can_run_beside_another_conversations_writer(self):
        self.mode.write_text("hold", encoding="utf-8")
        self.backend.send(self.cid, "Ordinary editing task")
        self.wait_run(lambda run: any(message["role"] == "assistant" for message in self.backend.messages(self.cid)))
        writer = self.backend.preference("workspace_writer")
        review_cid = self.backend.create()
        with patch.object(self.backend, "_start", side_effect=self.capture_dispatch):
            self.backend.review(review_cid, "fixture", {"type": "uncommittedChanges"})
        self.assertTrue(self.requests[-1]["read_only"])
        self.assertEqual(self.backend.preference("workspace_writer"), writer)
        self.backend.cancel(writer)

    def test_native_thread_action_cleanup_blocks_review_dispatch(self):
        self.backend._active_thread_action = object()
        try:
            with patch.object(self.backend, "_start") as dispatch:
                with self.assertRaisesRegex(ValueError, "native thread change"):
                    self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
                dispatch.assert_not_called()
        finally:
            self.backend._active_thread_action = None
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_live_review_blocks_delegation_steering_and_second_review_but_can_stop(self):
        self.mode.write_text("hold", encoding="utf-8")
        self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
        self.wait_run(lambda run: any(message["role"] == "assistant" for message in self.backend.messages(self.cid)))
        rid, turn = next(iter(self.backend.turns.items()))
        self.assertFalse(self.backend.can_delegate(self.cid))
        with self.assertRaises(ValueError):
            self.backend.delegate(self.cid, "other", "Worker task")
        before = self.backend.messages(self.cid)
        with self.assertRaises(ValueError):
            self.backend.steer(rid, "Change the review")
        self.assertEqual(self.backend.messages(self.cid), before)
        with self.assertRaises(ValueError):
            self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
        for control in ({"op": "steer", "text": "other"}, {"op": "decision", "id": "x", "allow": True}, {"op": "answer", "id": "x", "text": "answer"}):
            with self.subTest(control=control), self.assertRaises(ValueError):
                turn.control(control)
        self.backend.cancel(rid)
        run = self.wait_run(lambda run: run["status"] == "cancelled")
        self.assertEqual(run["source"], "review")
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep my exact unfinished draft")

    def test_interactive_provider_requests_fail_closed(self):
        for mode in ("approval", "question"):
            with self.subTest(mode=mode):
                self.mode.write_text(mode, encoding="utf-8")
                self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
                run = self.wait_run(lambda run: run["status"] not in ("running", "cancelling"))
                self.assertEqual(run["status"], "unknown")
                self.assertFalse(run.get("approval_id"))
                self.assertFalse(self.backend.questions)
                self.assertFalse(self.backend.proposals)

    def test_worker_start_failure_does_not_create_prompt_retry(self):
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("No threads available")):
            with self.assertRaises(WorkerStartError):
                self.backend.review(self.cid, "fixture", {"type": "uncommittedChanges"})
        run = self.backend.snapshot()["runs"][0]
        self.assertEqual(run["status"], "failure")
        self.assertEqual(run["source"], "review")
        self.assertEqual(self.backend.last_prompt(self.cid), "")
        self.assertFalse(self.backend._draft_recovery)
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Keep my exact unfinished draft")


if __name__ == "__main__":
    unittest.main()
