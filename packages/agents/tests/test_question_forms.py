"""Exercise opted-in transient question forms and complete one-use answers."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend
from providers import Provider
from turn import decode


def form_event():
    return {
        "type": "question",
        "id": "form-request",
        "fields": [
            {
                "id": "pick-field",
                "header": "Private choice header",
                "text": "Private choice question?",
                "options": [
                    {
                        "id": "choice-id",
                        "label": "Private first choice",
                        "description": "Private choice description",
                    },
                    {"id": "other-id", "label": "Private other choice"},
                ],
            },
            {"id": "text-field", "text": "Private text question?", "options": []},
        ],
    }


def decode_event(event):
    return decode((json.dumps(event) + "\n").encode("utf-8"))


class QuestionFormValidationTests(unittest.TestCase):
    def test_two_to_eight_fields_and_utf8_header_boundary_are_valid(self):
        event = form_event()
        self.assertEqual(decode_event(event), event)
        event["fields"] = [
            {"id": f"field-{index}", "header": "é" * 64, "text": "Question?", "options": []}
            for index in range(8)
        ]
        self.assertEqual(decode_event(event), event)

    def test_malformed_form_shapes_and_ambiguous_ids_are_rejected(self):
        invalid = []
        for fields in (None, {}, [], form_event()["fields"][:1], form_event()["fields"] * 5):
            event = form_event()
            event["fields"] = fields
            invalid.append(event)
        for key, value in (("text", "mixed"), ("options", []), ("extra", True)):
            event = form_event()
            event[key] = value
            invalid.append(event)
        for mutation in (
            {"id": "text-field"}, {"id": ""}, {"id": 1},
            {"header": "é" * 65}, {"header": "bad\nheader"}, {"header": None},
            {"extra": True}, {"options": None}, {"text": ""},
        ):
            event = form_event()
            event["fields"][0].update(mutation)
            invalid.append(event)
        event = form_event()
        event["fields"][0]["options"][0]["extra"] = "unsupported"
        invalid.append(event)
        event = form_event()
        event["fields"][0]["options"][1]["label"] = " private FIRST choice "
        invalid.append(event)
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(ValueError):
                decode_event(event)


class QuestionFormBackendTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        self.adapter = self.root / "adapter.py"
        self.fixture = self.root / "fixture.json"
        self.adapter.write_text('''import json
from pathlib import Path
import sys

fixture = json.loads(Path(__file__).with_name("fixture.json").read_text(encoding="utf-8"))
request = json.loads(sys.stdin.readline())
print(json.dumps({"type": "thread", "thread": "native-form-thread"}), flush=True)
print(json.dumps(fixture["question"]), flush=True)
command = json.loads(sys.stdin.readline())
if command == {"op": "cancel"}:
    print(json.dumps({"type": "done", "status": "cancelled"}), flush=True)
elif command == fixture["answer"]:
    print(json.dumps({"type": "answer_received", "id": fixture["question"]["id"]}), flush=True)
    print(json.dumps({"type": "done", "status": "success"}), flush=True)
else:
    print(json.dumps({"type": "done", "status": "failure"}), flush=True)
''', encoding="utf-8")
        self.provider = Provider("fixture", "Fixture", ("resume", "question", "question_forms", "read_only"), self.adapter)
        self.providers = {"fixture": self.provider}
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.answers = [
            {"id": "pick-field", "choice": "choice-id"},
            {"id": "text-field", "text": "Private multi-field response"},
        ]
        self.configure(form_event(), {"op": "answer", "id": "form-request", "answers": self.answers})

    def configure(self, question, answer):
        self.fixture.write_text(json.dumps({"question": question, "answer": answer}), encoding="utf-8")

    def wait_status(self, status):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            runs = self.backend.snapshot()["runs"]
            if runs and runs[0]["status"] == status:
                return runs[0]
            time.sleep(0.01)
        self.fail(f"provider did not reach {status}: {runs}")

    def start_form(self):
        self.backend.send(self.cid, "ask form")
        return self.wait_status("question")

    def test_start_opt_in_requires_both_capabilities_and_writable_mode(self):
        chat = self.backend.conversation(self.cid)
        for capabilities in (("question",), ("question_forms",), ("question", "question_forms")):
            provider = replace(self.provider, capabilities=capabilities + ("read_only",))
            for read_only in (False, True):
                with self.subTest(capabilities=capabilities, read_only=read_only):
                    request = self.backend._request(chat, provider, "prompt", "", read_only=read_only)
                    if not read_only and "question" in capabilities and "question_forms" in capabilities:
                        self.assertIs(request["question_forms"], True)
                    else:
                        self.assertNotIn("question_forms", request)

    def test_answers_commit_once_are_copied_and_remain_transient(self):
        run = self.start_form()
        self.assertEqual(run["question_fields"], form_event()["fields"])
        self.assertNotIn("question_text", run)
        self.assertNotIn("question_options", run)
        run["question_fields"][0]["options"][0]["id"] = "forged"
        self.assertEqual(self.backend.selected_run(self.cid, run["id"])["question_fields"], form_event()["fields"])
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        try:
            observed = observer.snapshot()["runs"][0]
            self.assertNotIn("question_fields", observed)
            self.assertNotIn("question_id", observed)
            self.assertNotIn("question_fields", observer.selected_run(self.cid, run["id"]))
        finally:
            observer.close()
        turn = self.backend.turns[run["id"]]
        original_control = turn.control
        dispatched = []

        def inspect_dispatch(command):
            dispatched.append(deepcopy(command))
            with closing(sqlite3.connect(self.state / "history.sqlite3")) as connection:
                saved = connection.execute("SELECT status FROM runs WHERE id=?", (run["id"],)).fetchone()[0]
                stored = "\n".join(connection.iterdump())
            self.assertEqual(saved, "running")
            self.assertIn("Answer submitted. Delivery unconfirmed.", stored)
            self.assertNotIn("Private multi-field response", stored)
            original_control(command)

        answers = deepcopy(self.answers)
        with patch.object(turn, "control", side_effect=inspect_dispatch):
            self.backend.answer(run["id"], "form-request", answers=answers)
        answers[0]["choice"] = "forged"
        answers[1]["text"] = "changed after dispatch"
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "form-request", answers=self.answers)
        self.wait_status("success")
        self.assertEqual(dispatched, [{"op": "answer", "id": "form-request", "answers": self.answers}])
        stored = "\n".join(self.backend.db.iterdump())
        for secret in ("Private multi-field response", "Private choice question?", "Private choice header", "Private first choice", "Private text question?"):
            self.assertNotIn(secret, stored)
        self.assertIn("Adapter sent the answer.", stored)
        self.assertFalse(self.backend.questions)

    def test_partial_reordered_extra_and_invalid_answers_do_not_consume_form(self):
        run = self.start_form()
        invalid = [None, [], self.answers[:1], list(reversed(self.answers)), tuple(self.answers)]
        for changed in (
            {"id": "unknown", "choice": "choice-id"},
            {"id": "pick-field", "choice": "Private first choice"},
            {"id": "pick-field", "choice": "choice-id", "text": "mixed"},
        ):
            invalid.append([changed, self.answers[1]])
        for changed in (
            {"id": "text-field", "text": " "},
            {"id": "text-field", "text": "é" * 2049},
            {"id": "text-field", "text": "bad\0text"},
            {"id": "text-field", "text": "valid", "extra": True},
        ):
            invalid.append([self.answers[0], changed])
        turn = self.backend.turns[run["id"]]
        with patch.object(turn, "control") as dispatch:
            for answers in invalid:
                with self.subTest(answers=answers), self.assertRaises(ValueError):
                    self.backend.answer(run["id"], "form-request", answers=answers)
            with self.assertRaises(ValueError):
                self.backend.answer(run["id"], "form-request", answers=self.answers, text="mixed")
            with self.assertRaises(ValueError):
                self.backend.answer(run["id"], "stale", answers=self.answers)
            dispatch.assert_not_called()
        self.assertEqual(self.backend.run(run["id"])["status"], "question")
        self.backend.answer(run["id"], "form-request", answers=self.answers)
        self.wait_status("success")

    def test_failed_submission_save_keeps_original_form_answerable(self):
        run = self.start_form()
        turn = self.backend.turns[run["id"]]
        with patch.object(turn, "control") as dispatch:
            with patch.object(self.backend, "append", side_effect=sqlite3.OperationalError("busy")), self.assertRaises(sqlite3.OperationalError):
                self.backend.answer(run["id"], "form-request", answers=self.answers)
            dispatch.assert_not_called()
        self.assertEqual(self.backend.run(run["id"])["status"], "question")
        self.backend.answer(run["id"], "form-request", answers=self.answers)
        self.wait_status("success")

    def test_stop_expires_all_fields_and_keeps_answers_out_of_history(self):
        run = self.start_form()
        self.backend.cancel(run["id"])
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "form-request", answers=self.answers)
        self.wait_status("cancelled")
        self.assertFalse(self.backend.questions)
        self.assertNotIn("Private multi-field response", "\n".join(self.backend.db.iterdump()))

    def test_form_from_provider_without_opt_in_fails_closed(self):
        self.providers["fixture"] = replace(self.provider, capabilities=("resume", "question", "read_only"))
        self.backend.send(self.cid, "ask form")
        self.wait_status("unknown")
        self.assertFalse(self.backend.questions)

    def test_read_only_form_is_not_offered(self):
        self.backend.send(self.cid, "ask form", read_only=True)
        self.wait_status("unknown")
        self.assertFalse(self.backend.questions)

    def test_single_question_keeps_legacy_answer_contract(self):
        self.configure(
            {"type": "question", "id": "single", "text": "Single private question?", "options": []},
            {"op": "answer", "id": "single", "text": "Single private answer"},
        )
        run = self.start_form()
        self.assertEqual(run["question_text"], "Single private question?")
        self.assertNotIn("question_fields", run)
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "single", answers=[])
        self.backend.answer(run["id"], "single", text="Single private answer")
        self.wait_status("success")

    def test_single_choice_field_with_other_accepts_private_text_once(self):
        event = form_event()
        event["fields"] = event["fields"][:1]
        event["fields"][0]["allow_other"] = True
        answers = [{"id": "pick-field", "text": "Private Other response"}]
        self.configure(event, {"op": "answer", "id": "form-request", "answers": answers})
        run = self.start_form()
        self.assertIs(run["question_fields"][0]["allow_other"], True)
        self.backend.answer(run["id"], "form-request", answers=answers)
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "form-request", answers=answers)
        self.wait_status("success")
        self.assertNotIn("Private Other response", "\n".join(self.backend.db.iterdump()))

    def test_single_other_field_still_accepts_a_declared_choice(self):
        event = form_event()
        event["fields"] = event["fields"][:1]
        event["fields"][0]["allow_other"] = True
        answers = self.answers[:1]
        self.configure(event, {"op": "answer", "id": "form-request", "answers": answers})
        run = self.start_form()
        self.backend.answer(run["id"], "form-request", answers=answers)
        self.wait_status("success")

    def test_other_text_must_be_nonblank_bounded_and_exclusive_with_choice(self):
        event = form_event()
        event["fields"] = event["fields"][:1]
        event["fields"][0]["allow_other"] = True
        answers = [{"id": "pick-field", "text": "é" * 2048}]
        self.configure(event, {"op": "answer", "id": "form-request", "answers": answers})
        run = self.start_form()
        invalid = [
            {"id": "pick-field", "text": " "},
            {"id": "pick-field", "text": "é" * 2049},
            {"id": "pick-field", "text": "bad\0text"},
            {"id": "pick-field", "choice": "choice-id", "text": "other"},
            {"id": "pick-field", "choice": "choice-id", "text": ""},
            {"id": "pick-field", "choice": "unknown"},
        ]
        for answer in invalid:
            with self.subTest(answer=answer), self.assertRaises(ValueError):
                self.backend.answer(run["id"], "form-request", answers=[answer])
        self.assertEqual(self.backend.run(run["id"])["status"], "question")
        self.backend.answer(run["id"], "form-request", answers=answers)
        self.wait_status("success")

    def test_explicit_false_other_flag_does_not_allow_text_for_choices(self):
        event = form_event()
        event["fields"][0]["allow_other"] = False
        self.configure(event, {"op": "answer", "id": "form-request", "answers": self.answers})
        run = self.start_form()
        with self.assertRaises(ValueError):
            self.backend.answer(run["id"], "form-request", answers=[
                {"id": "pick-field", "text": "not permitted"}, self.answers[1],
            ])
        self.backend.answer(run["id"], "form-request", answers=self.answers)
        self.wait_status("success")


class QuestionOtherValidationTests(unittest.TestCase):
    def test_other_flag_is_boolean_and_requires_nonempty_choice_options(self):
        for value in (None, 0, 1, "true", [], {}):
            event = form_event()
            event["fields"][0]["allow_other"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode_event(event)
        for value in (True, False):
            event = form_event()
            event["fields"][1]["allow_other"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                decode_event(event)

    def test_other_flag_is_reserved_for_form_fields(self):
        event = {"type": "question", "id": "single", "text": "Question?", "options": [], "allow_other": True}
        with self.assertRaises(ValueError):
            decode_event(event)
        event = form_event()
        event["fields"][0]["options"][0]["allow_other"] = True
        with self.assertRaises(ValueError):
            decode_event(event)

    def test_one_field_requires_explicit_true_other_flag(self):
        event = form_event()
        event["fields"] = event["fields"][:1]
        for flag in (None, False):
            candidate = deepcopy(event)
            if flag is not None:
                candidate["fields"][0]["allow_other"] = flag
            with self.subTest(flag=flag), self.assertRaises(ValueError):
                decode_event(candidate)
        event["fields"][0]["allow_other"] = True
        self.assertEqual(decode_event(event), event)
