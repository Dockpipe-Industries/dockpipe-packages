"""Bound transient image envelopes without saving or replaying their content."""

import base64
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ASSETS = Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"
sys.path.insert(0, str(ASSETS))

from backend import Backend, ImageSendTarget, MAX_IMAGE_BYTES, MAX_IMAGE_REQUEST_BYTES
from providers import Provider


def image_url(data=b"private attachment bytes", mime="png"):
    return f"data:image/{mime};base64," + base64.b64encode(data).decode("ascii")


class ImageSendTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.state = self.root / "history"
        adapter = Path(__file__).resolve()
        self.providers = {
            "first": Provider("first", "First", ("image", "model", "reasoning", "read_only", "terminal_output"), adapter),
            "second": Provider("second", "Second", ("read_only",), adapter),
        }
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()
        self.requests = []
        dispatch_patch = patch.object(self.backend, "_start", side_effect=self.capture_dispatch)
        self.dispatch = dispatch_patch.start()
        self.addCleanup(dispatch_patch.stop)

    def capture_dispatch(self, scheduled, clear_draft_for=None, model_update=None):
        # Inspect the actual Turn request without starting any provider. Mark the
        # fixture complete so Restore can send a second independent request.
        for rid, turn in scheduled:
            self.requests.append(dict(turn.request))
            self.backend.db.execute("UPDATE runs SET status='success' WHERE id=?", (rid,))

    def test_inline_images_are_transient_and_restore_only_replays_text(self):
        for mime in ("png", "jpeg"):
            with self.subTest(mime=mime):
                data_url = image_url(mime=mime)
                self.backend.send(self.cid, "Describe the attachment", image=data_url)
                self.assertEqual(self.requests[-1]["image"], data_url)
                self.assertEqual(self.requests[-1]["prompt"], "Describe the attachment")
                self.assertNotIn("terminal_output", self.requests[-1])
                stored = "\n".join(self.backend.db.iterdump())
                self.assertNotIn(data_url, stored)
                self.assertNotIn(data_url.split(",", 1)[1], stored)
                self.assertIn("Image attachment included in this send attempt.", stored)
                self.assertEqual(self.backend.last_prompt(self.cid), "Describe the attachment")
                self.backend.send(self.cid, self.backend.last_prompt(self.cid))
                self.assertNotIn("image", self.requests[-1])

    def test_image_validation_rejects_paths_and_noncanonical_envelopes(self):
        invalid = (
            "", 123, b"bytes", str(self.root / "private.png"),
            "file:///private/photo.png", "https://example.com/photo.png",
            "data:image/gif;base64,Zg==", "data:image/PNG;base64,Zg==",
            "data:image/png;base64,", "data:image/png;base64,Zg",
            "data:image/png;base64,Zg===", "data:image/png;base64,Zh==",
            "data:image/png;base64,Zg==\n", "data:image/png;base64,_w==",
            "data:image/jpeg;charset=utf-8;base64,Zg==", "data:image/png;base64,é",
        )
        for image in invalid:
            with self.subTest(image=image), self.assertRaises(ValueError):
                self.backend.send(self.cid, "Describe", image=image)
        self.dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_decoded_image_budget_includes_exact_boundary(self):
        data_url = image_url(b"\0" * MAX_IMAGE_BYTES)
        self.backend.send(self.cid, "Describe", image=data_url)
        self.assertEqual(self.requests[-1]["image"], data_url)
        with self.assertRaisesRegex(ValueError, "512 KiB"):
            self.backend.send(self.cid, "Describe", image=image_url(b"\0" * (MAX_IMAGE_BYTES + 1)))
        self.assertEqual(len(self.requests), 1)

    def test_complete_serialized_request_is_bounded_after_prompt_escaping(self):
        # A valid 100 KiB prompt expands to 600 KiB in JSON. The image alone
        # fits its decoded budget, but the final serialized envelope does not.
        with self.assertRaisesRegex(ValueError, "complete image request"):
            self.backend.send(self.cid, "\x01" * 100_000, image=image_url(b"\0" * MAX_IMAGE_BYTES))
        self.dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])
        self.backend.send(self.cid, "Describe", image=image_url(b"\0" * MAX_IMAGE_BYTES))
        wire_bytes = json.dumps(self.requests[-1], ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(wire_bytes), MAX_IMAGE_REQUEST_BYTES)

    def test_images_require_one_capable_lead_outside_summaries(self):
        self.backend.edit(self.cid, both=True)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Compare", image=image_url(), broadcast=True)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Summarize", image=image_url(), preserve_draft=True)
        self.backend.edit(self.cid, lead="second")
        with self.assertRaisesRegex(ValueError, "cannot receive images"):
            self.backend.send(self.cid, "Describe", image=image_url())
        self.dispatch.assert_not_called()
        self.backend.send(self.cid, "Ordinary fallback")
        self.assertNotIn("image", self.requests[-1])

    def test_image_review_binds_only_selected_history_and_access(self):
        self.backend.edit(self.cid, draft="Describe")
        history = self.backend.review_history(self.cid, "first", read_only=False)
        target = ImageSendTarget(
            self.cid, "first", "Describe", "", "", False, history, False,
            self.workspace, self.state / "provider-first",
        )
        arguments = {"image": image_url(), "expected_image_route": target}
        for change in ({"read_only": True}, {"capture_output_from": "first"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "access"):
                self.backend.send(self.cid, "Describe", **arguments, **change)
        self.backend.edit(self.cid, draft="Other draft")
        with self.assertRaisesRegex(ValueError, "draft"):
            self.backend.send(self.cid, "Describe", **arguments)
        self.backend.edit(self.cid, draft="Describe")
        with self.backend.db:
            self.backend.db.execute(
                "INSERT INTO threads(conversation, provider, read_only, thread) VALUES (?, 'first', 1, 'private')",
                (self.cid,),
            )
        self.dispatch.assert_not_called()
        self.backend.send(self.cid, "Describe", **arguments)
        self.assertNotIn("thread", self.requests[0])
        self.assertEqual(self.backend.review_history(self.cid, "first").thread, "private")
        with self.assertRaisesRegex(ValueError, "history changed"):
            self.backend.send(self.cid, "Describe", **arguments)
        self.dispatch.assert_called_once()

    def test_image_review_detects_thread_change_during_request_creation(self):
        self.backend.edit(self.cid, draft="Describe")
        history = self.backend.review_history(self.cid, "first")
        target = ImageSendTarget(
            self.cid, "first", "Describe", "", "", True, history, False,
            self.workspace, self.state / "provider-first",
        )
        with (
            patch.object(self.backend, "_request", return_value={"thread": "another-thread"}),
            self.assertRaisesRegex(ValueError, "thread changed"),
        ):
            self.backend.send(self.cid, "Describe", read_only=True, image=image_url(), expected_image_route=target)
        self.dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_image_review_rejects_another_workspace_or_history_location(self):
        self.backend.edit(self.cid, draft="Describe")
        target = ImageSendTarget(
            self.cid, "first", "Describe", "", "", False,
            self.backend.review_history(self.cid, "first", read_only=False), False,
            self.workspace, self.state / "provider-first",
        )
        for field in ("workspace", "state_dir"):
            changed = replace(target, **{field: self.root / "another"})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "workspace or provider history"):
                self.backend.send(self.cid, "Describe", image=image_url(), expected_image_route=changed)
        self.dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Describe")

    def test_image_review_rejects_changes_to_the_prepared_request(self):
        self.backend.edit(self.cid, draft="Describe")
        target = ImageSendTarget(
            self.cid, "first", "Describe", "", "", True,
            self.backend.review_history(self.cid, "first"), False,
            self.workspace, self.state / "provider-first",
        )
        prepare = self.backend._request
        for key, value in (
            ("state_dir", str(self.root / "other")), ("prompt", "different"),
            ("read_only", False), ("read_only", 1), ("terminal_output", True),
            ("model", "other"), ("reasoning", "high"), ("file_reference", "extra.txt"),
            ("images", [image_url(), image_url()]),
        ):
            def changed_request(*args, **kwargs):
                request = prepare(*args, **kwargs)
                request[key] = value
                return request

            with (
                self.subTest(key=key, value_type=type(value)),
                patch.object(self.backend, "_request", side_effect=changed_request),
                self.assertRaisesRegex(ValueError, "image request changed"),
            ):
                self.backend.send(self.cid, "Describe", image=image_url(), read_only=True, expected_image_route=target)
        self.dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])
        self.assertEqual(self.backend.conversation(self.cid)["draft"], "Describe")

    def test_reviewed_route_is_rechecked_for_lead_model_and_reasoning(self):
        self.backend.edit(self.cid, models={"first": "selected"}, reasoning={"first": "high"})
        for route in (("second", "selected", "high"), ("first", "old", "high"), ("first", "selected", "low")):
            with self.subTest(route=route), self.assertRaisesRegex(ValueError, "route changed"):
                self.backend.send(self.cid, "Describe", image=image_url(), expected_image_route=route)
        route = ("first", "selected", "high")
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Describe", model="different", image=image_url(), expected_image_route=route)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Describe", expected_image_route=route)
        self.dispatch.assert_not_called()
        self.backend.send(self.cid, "Describe", image=image_url(), expected_image_route=route, read_only=True)
        self.assertEqual(self.requests[-1]["model"], "selected")
        self.assertEqual(self.requests[-1]["reasoning"], "high")
        self.assertTrue(self.requests[-1]["read_only"])

    def enable_multiple_images(self):
        provider = self.providers["first"]
        self.providers["first"] = replace(provider, capabilities=provider.capabilities + ("images",))

    def test_read_only_batch_preserves_order_and_leaves_writable_history_untouched(self):
        self.enable_multiple_images()
        provider = self.providers["first"]
        self.providers["first"] = replace(provider, capabilities=provider.capabilities + ("resume",))
        self.backend.edit(self.cid, draft="Compare")
        with self.backend.db as db:
            db.executemany(
                "INSERT INTO threads(conversation, provider, read_only, thread) VALUES (?, 'first', ?, ?)",
                [(self.cid, 0, "write-history"), (self.cid, 1, "read-history")],
            )
        writable = self.backend.review_history(self.cid, "first", read_only=False)
        target = ImageSendTarget(
            self.cid, "first", "Compare", "", "", True,
            self.backend.review_history(self.cid, "first", read_only=True), False,
            self.workspace, self.state / "provider-first",
        )
        images = [image_url(b"second"), image_url(b"first")]
        with self.assertRaises(ValueError):
            self.backend.send(
                self.cid, "Compare", images=images, read_only=True, expected_image_route=replace(target, history=writable),
            )
        self.dispatch.assert_not_called()
        self.backend.send(self.cid, "Compare", images=images, read_only=True, expected_image_route=target)
        request, = self.requests
        self.assertTrue(request["read_only"])
        self.assertEqual(request["thread"], "read-history")
        self.assertEqual(request["images"], images)
        self.assertEqual(self.backend.review_history(self.cid, "first", read_only=False), writable)
        self.assertFalse(self.backend.snapshot()["active_writer"])

    def test_reviewed_images_preserve_writable_controls_and_order(self):
        self.enable_multiple_images()
        provider = self.providers["first"]
        self.providers["first"] = replace(
            provider, capabilities=provider.capabilities + ("question", "question_forms", "rate_limit_alert"),
        )
        self.backend.edit(self.cid, draft="Compare")
        target = ImageSendTarget(
            self.cid, "first", "Compare", "", "", False,
            self.backend.review_history(self.cid, "first", read_only=False), True,
            self.workspace, self.state / "provider-first",
        )
        images = [image_url(b"second"), image_url(b"first")]
        self.backend.send(
            self.cid, "Compare", images=images, capture_output_from="first", expected_image_route=target,
        )
        request, = self.requests
        self.assertEqual(request, {
            "v": 1, "op": "start", "prompt": "Compare", "read_only": False,
            "state_dir": str(target.state_dir), "images": images, "terminal_output": True,
            "question_forms": True, "rate_limit_alert": True,
        })

    def test_multiple_images_are_copied_transient_and_never_restored(self):
        self.enable_multiple_images()
        for count in (2, 3, 4):
            with self.subTest(count=count):
                images = [image_url(f"private attachment {index}".encode()) for index in range(count)]
                expected = list(images)
                self.backend.send(self.cid, "Compare these attachments", images=images)
                request = self.requests[-1]
                self.assertEqual(request["images"], expected)
                self.assertIsNot(request["images"], images)
                self.assertNotIn("image", request)
                self.assertEqual(request["prompt"], "Compare these attachments")
                images.clear()
                self.assertEqual(request["images"], expected)
                stored = "\n".join(self.backend.db.iterdump())
                self.assertIn(f"{count} image attachments included in this send attempt.", stored)
                for data_url in expected:
                    self.assertNotIn(data_url, stored)
                    self.assertNotIn(data_url.split(",", 1)[1], stored)
                self.backend.send(self.cid, self.backend.last_prompt(self.cid))
                self.assertNotIn("image", self.requests[-1])
                self.assertNotIn("images", self.requests[-1])

    def test_multiple_images_require_both_capabilities(self):
        provider = self.providers["first"]
        for capabilities in (("image",), ("images",), ()):
            self.providers["first"] = replace(provider, capabilities=capabilities)
            with self.subTest(capabilities=capabilities), self.assertRaises(ValueError):
                self.backend.send(self.cid, "Compare", images=[image_url(), image_url(mime="jpeg")])
        self.dispatch.assert_not_called()
        self.backend.send(self.cid, "Text-only fallback")
        self.assertNotIn("images", self.requests[-1])

    def test_multiple_images_validate_count_members_and_exclusive_wire_fields(self):
        self.enable_multiple_images()
        data_url = image_url()
        invalid = (
            [], [data_url], [data_url] * 5, (data_url, data_url), data_url, {}, 1,
            [data_url, None], [data_url, "data:image/png;base64,Zh=="],
        )
        for images in invalid:
            with self.subTest(images=images), self.assertRaises(ValueError):
                self.backend.send(self.cid, "Compare", images=images)
        with self.assertRaises(ValueError):
            self.backend.send(self.cid, "Compare", image=data_url, images=[data_url, data_url])
        self.dispatch.assert_not_called()
        self.assertFalse(self.backend.snapshot()["runs"])

    def test_multiple_images_share_decoded_budget_and_final_request_limit(self):
        self.enable_multiple_images()
        images = [image_url(b"\0" * (MAX_IMAGE_BYTES // 4))] * 4
        self.backend.send(self.cid, "Compare", images=images)
        wire = json.dumps(self.requests[-1], ensure_ascii=False).encode("utf-8") + b"\n"
        self.assertLessEqual(len(wire), MAX_IMAGE_REQUEST_BYTES)
        with self.assertRaisesRegex(ValueError, "together.*512 KiB"):
            self.backend.send(self.cid, "Compare", images=[images[0], image_url(b"\0" * (3 * MAX_IMAGE_BYTES // 4 + 1))])
        with self.assertRaisesRegex(ValueError, "complete image request"):
            self.backend.send(self.cid, "\x01" * 100_000, images=images)
        self.assertEqual(len(self.requests), 1)

    def test_multiple_images_keep_summary_broadcast_and_review_restrictions(self):
        self.enable_multiple_images()
        images = [image_url(), image_url(mime="jpeg")]
        self.backend.edit(self.cid, both=True)
        for arguments in ({"broadcast": True}, {"preserve_draft": True}, {"expected_image_route": ("second", "", "")}):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                self.backend.send(self.cid, "Compare", images=images, **arguments)
        self.dispatch.assert_not_called()
        self.backend.send(self.cid, "Compare", images=images, read_only=True, expected_image_route=("first", "", ""))
        self.assertTrue(self.requests[-1]["read_only"])
        self.assertEqual(self.requests[-1]["prompt"], "Compare")
