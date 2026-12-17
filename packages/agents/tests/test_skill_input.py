"""Select opaque live skill choices without persisting or replaying a skill ID."""

from dataclasses import replace
from contextlib import contextmanager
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

from backend import Backend, SKILL_CHOICE_SECONDS, SkillReview
from providers import Provider


SKILL_ID = "skill-" + "a" * 64
SKILL_NAME = "Review café"


def choice(identifier=SKILL_ID, name=SKILL_NAME, efforts=None):
    return {"type": "option", "id": identifier, "text": name, "efforts": [] if efforts is None else efforts}


class SkillLookupClock:
    """Advance only after native success reaches the selected lock boundary."""

    def __init__(self):
        self.now = 1000
        self.deadline = None
        self.callback = None
        self.cancelled = False

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        time.sleep(seconds)

    def create_timer(self, seconds, callback):
        self.deadline = self.now + seconds
        self.callback = callback
        return self

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def expire(self):
        # Retain the callback to model a timer already admitted when a racing
        # completion cancels it. The completion claim must still prevent reuse.
        self.now = self.deadline
        self.callback()


@contextmanager
def skill_lookup_clock():
    clock = SkillLookupClock()
    with patch("backend.time", clock), patch("turn.time", clock), patch(
        "backend.threading.Timer", side_effect=clock.create_timer,
    ):
        yield clock


class SkillInputTests(unittest.TestCase):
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

root = Path(__file__).parent
request = json.loads(sys.stdin.readline())
if request["op"] == "inspect":
    assert request == {"v": 1, "op": "inspect", "section": "skill_choices"}
    fixture = json.loads((root / "choices.json").read_text(encoding="utf-8"))
    for event in fixture["rows"]:
        print(json.dumps(event), flush=True)
    print(json.dumps(fixture["done"]), flush=True)
else:
    (root / "request.json").write_text(json.dumps(request), encoding="utf-8")
    if "thread" in request:
        print(json.dumps({"type": "thread", "thread": request["thread"]}), flush=True)
    print(json.dumps({"type": "delta", "text": "Skill fixture reply."}), flush=True)
    done = {"type": "done", "status": "success"}
    if "thread" in request:
        done["thread"] = request["thread"]
    print(json.dumps(done), flush=True)
''', encoding="utf-8")
        self.provider = Provider(
            "first", "First", ("skill_input", "read_only", "model", "reasoning", "image", "terminal_output"), self.adapter
        )
        self.providers = {
            "first": self.provider,
            "second": Provider("second", "Second", ("read_only",), self.adapter),
        }
        self.backend = Backend(self.workspace, self.root / "history", self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.backend.edit(self.cid, draft="Explain the change", models={"first": "selected"}, reasoning={"first": "high"})

    def prepare(self, rows=None, done=None):
        document = {"rows": [choice()] if rows is None else rows, "done": {"type": "done", "status": "success"} if done is None else done}
        (self.root / "choices.json").write_text(json.dumps(document), encoding="utf-8")

    def load_choices(self, rows=None):
        self.prepare(rows)
        return self.backend.inspect("first", "skill_choices").result(timeout=4)

    def send(self, **arguments):
        options = {"skill_id": SKILL_ID, "skill_name": SKILL_NAME, "expected_skill_route": ("first", "selected", "high")}
        options.update(arguments)
        self.backend.send(self.cid, "Explain the change", **options)

    def wait_success(self):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            runs = self.backend.snapshot()["runs"]
            if runs and runs[0]["status"] != "running":
                self.assertEqual(runs[0]["status"], "success")
                return runs[0]
            time.sleep(0.005)
        self.fail("fixture did not finish")

    def test_choices_are_capability_gated_nonpaged_parameterless_and_transient(self):
        before = "\n".join(self.backend.db.iterdump())
        self.assertEqual(self.load_choices(), [{"id": SKILL_ID, "text": SKILL_NAME, "efforts": []}])
        self.assertEqual("\n".join(self.backend.db.iterdump()), before)
        with patch("backend.Turn") as launch:
            for arguments in ({"search": ""}, {"search": "skill"}, {"thread": "native"}, {"cursor": "page"}):
                with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                    self.backend.inspect("first", "skill_choices", **arguments)
            self.providers["first"] = replace(self.provider, capabilities=("read_only",))
            with self.assertRaises(ValueError):
                self.backend.inspect("first", "skill_choices")
            launch.assert_not_called()

    def test_choice_catalog_accepts_exact_name_and_row_bounds(self):
        rows = [choice(identifier=f"skill-{index:064x}", name=f"Skill {index}") for index in range(64)]
        rows[0]["text"] = "é" * 128
        results = self.load_choices(rows)
        self.assertEqual(len(results), 64)
        self.assertEqual(results[0]["text"], "é" * 128)

    def test_later_lookup_cannot_be_replaced_by_an_earlier_callback(self):
        from turn import Turn

        first_waiting = threading.Event()
        release_first = threading.Event()
        self.addCleanup(release_first.set)
        held_turns = []

        def create_turn(workspace, provider, request, callback, **arguments):
            first = not held_turns

            def receive(event):
                if first and event["type"] == "done":
                    first_waiting.set()
                    if not release_first.wait(timeout=3):
                        raise AssertionError("fixture did not release earlier lookup")
                callback(event)

            turn = Turn(workspace, provider, request, receive, **arguments)
            held_turns.append(turn)
            return turn

        self.prepare([choice(name="Earlier name")])
        with patch("backend.Turn", side_effect=create_turn):
            earlier = self.backend.inspect("first", "skill_choices")
            try:
                self.assertTrue(first_waiting.wait(timeout=2))
                self.prepare([choice(name=SKILL_NAME)])
                later = self.backend.inspect("first", "skill_choices")
                self.assertEqual(later.result(timeout=3)[0]["text"], SKILL_NAME)
            finally:
                release_first.set()
            self.assertEqual(earlier.result(timeout=3)[0]["text"], "Earlier name")
        self.assertEqual(self.backend._skill_choices["first"][1], {SKILL_ID: SKILL_NAME})
        self.send()
        self.wait_success()

    def test_skill_lookup_times_out_while_cache_publication_waits_for_history_lock(self):
        from turn import Turn

        completion_ready = threading.Event()
        release_completion = threading.Event()
        lock_attempted = threading.Event()
        turns = []
        terminal_statuses = []
        callback_threads = set()
        original_lock = self.backend.lock

        class AcquisitionSignalLock:
            def acquire(self, *arguments, **keywords):
                if threading.get_ident() in callback_threads:
                    lock_attempted.set()
                return original_lock.acquire(*arguments, **keywords)

            def release(self):
                original_lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *arguments):
                self.release()

        self.backend.lock = AcquisitionSignalLock()

        def create_turn(workspace, provider, request, callback, **arguments):
            def receive(event):
                if event["type"] == "done":
                    callback_threads.add(threading.get_ident())
                    terminal_statuses.append(event["status"])
                    completion_ready.set()
                    if not release_completion.wait(timeout=3):
                        raise AssertionError("fixture did not release completion")
                callback(event)

            turn = Turn(workspace, provider, request, receive, **arguments)
            turns.append(turn)
            return turn

        self.prepare()
        with patch("backend.Turn", side_effect=create_turn), skill_lookup_clock() as clock:
            future = self.backend.inspect("first", "skill_choices")
            try:
                self.assertTrue(completion_ready.wait(timeout=2))
                self.assertEqual(terminal_statuses, ["success"])
                with self.backend.lock:
                    release_completion.set()
                    self.assertTrue(lock_attempted.wait(timeout=1), "terminal callback never attempted the history lock")
                    self.assertFalse(future.done())
                    self.assertFalse(future.running())
                    self.assertFalse(clock.cancelled)
                    clock.expire()
                    with self.assertRaisesRegex(ValueError, "lookup timed out"):
                        future.result(timeout=1)
                    self.assertNotIn("first", self.backend._skill_choices)
            finally:
                release_completion.set()
                turns[0].worker.join(timeout=3)
                self.backend.lock = original_lock
            self.assertFalse(turns[0].worker.is_alive())
        self.assertNotIn("first", self.backend._skill_choices)
        self.assertFalse(self.backend.inspections)

    def test_skill_result_never_reacquires_history_lock_after_claiming_completion(self):
        from turn import Turn

        history_requested = threading.Event()
        history_acquired = threading.Event()
        release_history = threading.Event()
        release_publication = threading.Event()
        callback_threads = set()
        terminal_statuses = []
        original_lock = self.backend.lock
        turns = []

        class PublicationLock:
            def __init__(self):
                self.transferred = False

            def acquire(self, *arguments, **keywords):
                return original_lock.acquire(*arguments, **keywords)

            def release(self):
                original_lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *arguments):
                self.release()
                if threading.get_ident() in callback_threads and not self.transferred:
                    self.transferred = True
                    history_requested.set()
                    if not history_acquired.wait(timeout=2):
                        raise AssertionError("fixture did not acquire history lock")
                    if not release_publication.wait(timeout=3):
                        raise AssertionError("fixture did not release publication")

        self.backend.lock = PublicationLock()

        def hold_history():
            if not history_requested.wait(timeout=3):
                return
            with self.backend.lock:
                history_acquired.set()
                release_history.wait(timeout=3)

        def create_turn(workspace, provider, request, callback, **arguments):
            def receive(event):
                if event["type"] == "done":
                    terminal_statuses.append(event["status"])
                    callback_threads.add(threading.get_ident())
                callback(event)

            turn = Turn(workspace, provider, request, receive, **arguments)
            turns.append(turn)
            return turn

        history_worker = threading.Thread(target=hold_history, daemon=True)
        history_worker.start()
        self.prepare()
        try:
            with patch("backend.Turn", side_effect=create_turn), skill_lookup_clock() as clock:
                future = self.backend.inspect("first", "skill_choices")
                self.assertTrue(history_acquired.wait(timeout=2))
                self.assertEqual(terminal_statuses, ["success"])
                self.assertTrue(future.running(), "cache publication did not claim completion before releasing its lock")
                self.assertFalse(future.done())
                clock.expire()
                release_publication.set()
                self.assertEqual(future.result(timeout=2), [{"id": SKILL_ID, "text": SKILL_NAME, "efforts": []}])
        finally:
            release_publication.set()
            release_history.set()
            history_worker.join(timeout=3)
            for turn in turns:
                turn.worker.join(timeout=3)
            self.backend.lock = original_lock
        self.assertFalse(history_worker.is_alive())

    def test_invalid_choices_fail_without_retaining_an_older_selection(self):
        cases = (
            [choice(identifier="skill-" + "A" * 64)], [choice(identifier="skill-short")],
            [choice(name="")], [choice(name="a/b")], [choice(name="a\\b")],
            [choice(name="bad\nname")], [choice(name="x" * 129)], [choice(name="€" * 86)],
            [choice(efforts=["high"])], [choice(), choice()],
            [choice(), choice(identifier="skill-" + "b" * 64, name=SKILL_NAME.upper())],
            [choice(identifier=f"skill-{index:064x}", name=f"Skill {index}") for index in range(65)],
        )
        for rows in cases:
            with self.subTest(rows=rows):
                self.load_choices()
                self.prepare(rows)
                with self.assertRaises(ValueError):
                    self.backend.inspect("first", "skill_choices").result(timeout=4)
                self.assertNotIn("first", self.backend._skill_choices)
                with self.assertRaisesRegex(ValueError, "Refresh skill choices"):
                    self.send()
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_multiple_skills_require_full_review_and_live_distinct_choices(self):
        other = ("skill-" + "b" * 64, "Other")
        self.load_choices([choice(), choice(*other)])
        history = self.backend.review_history(self.cid, "first", read_only=False)
        review = SkillReview(
            history, False, "selected", "high", "Explain the change", SKILL_ID, SKILL_NAME, (other,),
            workspace=self.workspace, state_dir=self.root / "history" / "provider-first",
        )
        with self.assertRaisesRegex(ValueError, "cannot receive"):
            self.send(expected_skill_route=review)
        self.providers["first"] = replace(self.provider, capabilities=self.provider.capabilities + ("multi_skill_input",))
        for invalid in (
            ((SKILL_ID, SKILL_NAME),), (other, other), (other,) * 4, ((other[0], "Changed"),), (("path", "Other"),),
        ):
            with self.subTest(extra=invalid), self.assertRaises(ValueError):
                self.send(expected_skill_route=replace(review, additional=invalid))
        self.assertEqual(self.backend.snapshot()["runs"], [])
        self.send(expected_skill_route=review)
        run = self.wait_success()
        request = json.loads((self.root / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request["skill_ids"], [SKILL_ID, other[0]])
        self.assertNotIn("skill_id", request)
        self.assertNotIn("skill_name", request)
        self.assertEqual(request["prompt"], "Explain the change")
        stored = "\n".join(self.backend.db.iterdump())
        for identifier, name in ((SKILL_ID, SKILL_NAME), other):
            self.assertNotIn(identifier, stored)
            self.assertIn(f"Selected skill: {name}.", stored)
        self.assertNotIn("skill_ids", run)

    def test_one_skill_wire_marker_and_restore_do_not_reuse_selection(self):
        rows = self.load_choices()
        rows[0]["text"] = "Caller mutation"
        self.send(read_only=True)
        run = self.wait_success()
        request = json.loads((self.root / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(request["skill_id"], SKILL_ID)
        self.assertEqual(request["prompt"], "Explain the change")
        self.assertEqual(request["model"], "selected")
        self.assertEqual(request["reasoning"], "high")
        self.assertIs(request["read_only"], True)
        for field in ("skill_name", "skills", "image", "images", "terminal_output"):
            self.assertNotIn(field, request)
        stored = "\n".join(self.backend.db.iterdump())
        self.assertNotIn(SKILL_ID, stored)
        markers = [row for row in self.backend.messages(self.cid) if row["role"] == "system"]
        self.assertEqual(len(markers), 1)
        self.assertIn(f"Selected skill: {SKILL_NAME}.", markers[0]["text"])
        self.assertEqual(run["source"], "prompt")
        self.assertEqual(self.backend.last_prompt(self.cid), "Explain the change")
        self.backend.send(self.cid, self.backend.last_prompt(self.cid), read_only=True)
        self.wait_success()
        request = json.loads((self.root / "request.json").read_text(encoding="utf-8"))
        self.assertNotIn("skill_id", request)

    def test_reviewed_read_only_skill_uses_only_the_read_only_history_in_writable_chat(self):
        self.providers["first"] = replace(self.provider, capabilities=self.provider.capabilities + ("resume",))
        with self.backend.db as db:
            db.executemany(
                "INSERT INTO threads(conversation, provider, read_only, thread) VALUES (?, 'first', ?, ?)",
                [(self.cid, 0, "writable-thread"), (self.cid, 1, "read-thread")],
            )
        self.load_choices()
        history = self.backend.review_history(self.cid, "first", read_only=True)
        writable = self.backend.review_history(self.cid, "first", read_only=False)
        review = SkillReview(
            history, True, "selected", "high", "Explain the change", SKILL_ID, SKILL_NAME,
            workspace=self.workspace, state_dir=self.backend.provider_state_dir("first"),
        )
        with self.assertRaises(ValueError):
            self.send(read_only=True, expected_skill_route=replace(review, history=writable))
        self.assertFalse((self.root / "request.json").exists())
        self.send(read_only=True, expected_skill_route=review)
        self.wait_success()
        request = json.loads((self.root / "request.json").read_text(encoding="utf-8"))
        self.assertTrue(request["read_only"])
        self.assertEqual(request["thread"], "read-thread")
        self.assertEqual(request["skill_id"], SKILL_ID)
        self.assertEqual(self.backend.review_history(self.cid, "first", read_only=False), writable)
        self.assertFalse(self.backend.snapshot()["active_writer"])

    def test_writable_skill_send_omits_optional_delegation_suffix(self):
        self.load_choices()
        self.send()
        self.wait_success()
        request = json.loads((self.root / "request.json").read_text(encoding="utf-8"))
        self.assertIs(request["read_only"], False)
        self.assertEqual(request["prompt"], "Explain the change")
        self.assertNotIn("[Agents] Optional:", request["prompt"])

    def test_skill_reply_cannot_request_automatic_delegation(self):
        self.backend.edit(self.cid, both=True)
        self.load_choices()
        adapter = self.adapter.read_text(encoding="utf-8")
        adapter = adapter.replace('"Skill fixture reply."', 'json.dumps({"delegate": "second", "objective": "Inspect this"})')
        self.adapter.write_text(adapter, encoding="utf-8")
        self.send()
        self.wait_success()
        self.assertFalse(self.backend.proposals)
        self.backend.send(self.cid, "Ordinary delegation control")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.backend.proposals:
            time.sleep(0.005)
        self.assertTrue(self.backend.proposals, "ordinary reply did not prove the proposed worker is eligible")

    def test_review_binds_skill_access_and_exact_history_before_dispatch(self):
        other_id = "skill-" + "b" * 64
        self.load_choices([choice(), choice(identifier=other_id, name="Other")])
        history = self.backend.review_history(self.cid, "first", read_only=False)
        review = SkillReview(
            history, False, "selected", "high", "Explain the change", SKILL_ID, SKILL_NAME,
            workspace=self.workspace, state_dir=self.root / "history" / "provider-first",
        )
        with patch.object(self.backend, "_start") as start:
            for change in ({"skill_id": other_id, "skill_name": "Other"}, {"read_only": True}):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "history changed"):
                    self.send(expected_skill_route=review, **change)
            with (
                patch.object(self.backend, "_request", return_value={"thread": "other"}),
                self.assertRaisesRegex(ValueError, "thread changed"),
            ):
                self.send(expected_skill_route=review)
            with self.backend.db:
                self.backend.db.execute(
                    "INSERT INTO threads(conversation,provider,read_only,thread) VALUES (?, 'first', 0, 'new-thread')",
                    (self.cid,),
                )
            with self.assertRaisesRegex(ValueError, "history changed"):
                self.send(expected_skill_route=review)
            start.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Explain the change")

    def test_skill_review_rejects_location_and_request_changes(self):
        self.load_choices()
        review = SkillReview(
            self.backend.review_history(self.cid, "first", read_only=False),
            False, "selected", "high", "Explain the change", SKILL_ID, SKILL_NAME,
            workspace=self.workspace, state_dir=self.root / "history" / "provider-first",
        )
        for field in ("workspace", "state_dir"):
            changed = replace(review, **{field: self.root / "other"})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "history changed"):
                self.send(expected_skill_route=changed)

        prepare = self.backend._request
        for key, value in (
            ("prompt", "Different"), ("state_dir", str(self.root / "other")), ("read_only", True),
            ("skill_ids", [SKILL_ID]), ("file_reference", "extra.txt"), ("terminal_output", True),
            ("model", "another"), ("reasoning", "low"),
        ):
            def change_request(*args, **kwargs):
                request = prepare(*args, **kwargs)
                request[key] = value
                return request

            with (
                self.subTest(key=key),
                patch.object(self.backend, "_request", side_effect=change_request),
                self.assertRaisesRegex(ValueError, "skill request changed"),
            ):
                self.send(expected_skill_route=review)
        self.assertFalse((self.root / "request.json").exists())
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Explain the change")

    def test_saved_route_draft_capability_and_exact_cached_name_are_rechecked(self):
        self.load_choices()
        cases = (
            {"expected_skill_route": ("second", "selected", "high")},
            {"expected_skill_route": ("first", "old", "high")},
            {"expected_skill_route": ("first", "selected", "low")},
            {"expected_skill_route": None}, {"skill_name": "Forged skill"},
            {"skill_id": "skill-" + "b" * 64}, {"skill_id": None},
            {"skill_name": None}, {"skill_name": "a/b"}, {"model": "other"}, {"read_only": 1},
        )
        with patch.object(self.backend, "_start") as dispatch:
            for arguments in cases:
                with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                    self.send(**arguments)
            self.backend.edit(self.cid, draft="New draft")
            with self.assertRaisesRegex(ValueError, "draft changed"):
                self.send()
            self.backend.edit(self.cid, draft="Explain the change")
            self.providers["first"] = replace(self.provider, capabilities=("read_only", "model", "reasoning"))
            with self.assertRaises(ValueError):
                self.send()
            dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_expired_or_missing_lookup_and_disallowed_send_modes_never_dispatch(self):
        with self.assertRaisesRegex(ValueError, "Refresh skill choices"):
            self.send()
        self.load_choices()
        self.backend._skill_choices["first"] = (time.monotonic() - SKILL_CHOICE_SECONDS, {SKILL_ID: SKILL_NAME})
        with self.assertRaisesRegex(ValueError, "Refresh skill choices"):
            self.send()
        self.load_choices()
        self.backend.edit(self.cid, both=True)
        cases = (
            {"broadcast": True}, {"preserve_draft": True},
            {"image": "data:image/png;base64,Zg=="}, {"images": ["data:image/png;base64,Zg=="] * 2},
            {"capture_output_from": "first"},
        )
        with patch.object(self.backend, "_start") as dispatch:
            for arguments in cases:
                with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                    self.send(**arguments)
            dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])


if __name__ == "__main__":
    unittest.main()
