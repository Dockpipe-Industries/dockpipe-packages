"""Check terminal wire limits, isolation and the read-only desktop surface."""

from contextlib import closing
import os
import sqlite3
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"))

from backend import Backend
from providers import Provider
from terminal_output import MAX_TERMINAL_BYTES, MAX_TERMINAL_RUNS, TerminalOutput, TRUNCATED
from turn import decode


class TerminalTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.workspace = root / "project"
        self.workspace.mkdir()
        self.state = root / "history"
        adapter = root / "provider.py"
        adapter.write_text('''import json
import sys

request = json.loads(sys.stdin.readline())
assert request["terminal_output"] is True
print(json.dumps({"type": "terminal", "text": "<b>private output</b>"}))
print(json.dumps({"type": "terminal", "text": " line two"}))
print(json.dumps({"type": "done", "status": "success"}))
''', encoding="utf-8")
        self.providers = {"fixture": Provider("fixture", "Fixture", ("terminal_output", "read_only"), adapter)}
        self.backend = Backend(self.workspace, self.state, self.providers)
        self.addCleanup(self.backend.close)
        self.cid = self.backend.create()

    def send(self):
        self.backend.send(self.cid, "run fixture", read_only=True)
        deadline = time.monotonic() + 5
        while self.backend.live(self.cid) and time.monotonic() < deadline:
            time.sleep(0.01)
        run = self.backend.snapshot()["runs"][0]
        self.assertEqual(run["status"], "success")
        return run["id"]

    def test_private_output_is_scoped_to_one_chat_and_never_saved(self):
        rid = self.send()
        options, selected, text = self.backend.terminal_output(self.cid)
        self.assertEqual(options, [(rid, "fixture", False)])
        self.assertEqual(selected, rid)
        self.assertEqual(text, "<b>private output</b> line two")
        self.assertNotIn("private output", str(self.backend.snapshot()))
        self.assertNotIn("private output", str(self.backend.messages(self.cid)))
        self.assertNotIn(b"private output", (self.state / "history.sqlite3").read_bytes())
        self.assertEqual(self.backend.terminal_output(self.backend.create(), rid), ([], None, ""))
        observer = Backend(self.workspace, self.state, self.providers, owner=False)
        try:
            with self.assertRaises(ValueError):
                observer.terminal_output(self.cid)
        finally:
            observer.close()
        self.backend.delete(self.cid)
        self.assertNotIn(rid, self.backend._terminal.runs)

    def test_failed_delete_or_purge_retains_output_until_commit(self):
        rid = self.send()
        self.backend.edit(self.cid, archived=True)
        with self.backend.db:
            self.backend.db.execute("UPDATE conversations SET updated=0")
        preview = self.backend.preview_retention(1)
        self.assertEqual([item["id"] for item in preview], [self.cid])
        self.backend.db.execute("PRAGMA busy_timeout=0")
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT id FROM conversations").fetchall()
            with self.assertRaises(sqlite3.OperationalError):
                self.backend.delete(self.cid)
            self.assertEqual(self.backend.terminal_output(self.cid)[1], rid)
            with self.assertRaises(sqlite3.OperationalError):
                self.backend.purge_archived(1, preview)
            self.assertEqual(self.backend.terminal_output(self.cid)[1], rid)
        self.backend.purge_archived(1, preview)
        self.assertNotIn(rid, self.backend._terminal.runs)

    def test_plain_text_and_limits(self):
        cache = TerminalOutput()
        run = {"id": "original", "conversation": "cid", "provider": "fixture", "parent": "lead"}
        cache.append(run, "a\x00\x1b\u202e")
        self.assertEqual(cache.read("cid", None)[2], "a���")
        cache.append(run, "🙂" * MAX_TERMINAL_BYTES)
        cache.append(run, "late")
        text = cache.read("cid", None)[2]
        self.assertTrue(text.endswith(TRUNCATED))
        self.assertLessEqual(len(text.removesuffix(TRUNCATED).encode()), MAX_TERMINAL_BYTES)
        for index in range(MAX_TERMINAL_RUNS):
            cache.append(dict(run, id=str(index)), "result")
        self.assertNotIn("original", cache.runs)
        self.assertEqual(len(cache.runs), MAX_TERMINAL_RUNS)

    def test_reject_empty_output_and_unrequested_events(self):
        with self.assertRaises(ValueError):
            decode(b'{"type":"terminal","text":""}\\n')
        with self.backend.lock, self.backend.db:
            rid, turn = self.backend._schedule(self.cid, self.providers["fixture"], "prompt", {"read_only": True})
            self.backend.turns[rid] = turn
            try:
                with self.assertRaisesRegex(ValueError, "Unexpected terminal"):
                    self.backend._event(rid, {"type": "terminal", "text": "unrequested"})
            finally:
                self.backend.turns.pop(rid)
        self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))

    def test_command_output_view_is_read_only_and_clearable(self):
        try:
            from PySide6.QtWidgets import QApplication
        except ModuleNotFoundError:
            self.skipTest("PySide6 unavailable")
        from ui_main import create_window
        from ui_terminal import TerminalDialog

        app = QApplication.instance() or QApplication([])
        self.send()
        chat = create_window(self.backend, "chat", self.cid)
        try:
            chat.show()
            app.processEvents()
            self.assertTrue(chat.view_terminal.isVisible())
            chat.view_terminal.trigger()
            dialog = chat.findChild(TerminalDialog)
            self.assertTrue(dialog.output.isReadOnly())
            self.assertEqual(dialog.output.toPlainText(), "<b>private output</b> line two")
            dialog.clear_output.click()
            self.assertEqual(dialog.output.toPlainText(), "")
            self.assertEqual(self.backend.terminal_output(self.cid), ([], None, ""))
            dialog.close()
        finally:
            chat.close()
            chat.deleteLater()
            app.processEvents()
