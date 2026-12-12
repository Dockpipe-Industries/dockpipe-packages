"""Exercise bounded navigation independently of the live conversation."""

import os
from pathlib import Path
import sys
import unittest


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers" / "dockpipe.agents" / "assets"))

try:
    from PySide6.QtWidgets import QApplication
except ModuleNotFoundError as error:
    if error.name != "PySide6":
        raise
    raise unittest.SkipTest("PySide6 is required for Qt surface tests.") from error

from ui_transcript import EarlierMessages, Transcript


class TranscriptPagesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_page_cursors_do_not_change_live_transcript(self):
        def load(cid, before=None):
            self.assertEqual(cid, "chat")
            if before == 20:
                return [{"role": "assistant", "text": "middle", "first_sequence": 10, "has_earlier": True}]
            self.assertEqual(before, 10)
            return [{"role": "assistant", "text": "start", "first_sequence": 1}]

        transcript = Transcript()
        self.addCleanup(transcript.close)
        transcript.set_history_loader(load)
        messages = [{"role": "assistant", "text": "end", "first_sequence": 20, "has_earlier": True}]
        transcript.update_messages("chat", messages, {}, set())
        self.assertFalse(transcript.earlier_button.isHidden())
        dialog = EarlierMessages(transcript, load, "chat", 20, {})
        self.addCleanup(dialog.close)
        self.assertIn("middle", dialog.page.toPlainText())
        dialog.older.click()
        self.assertFalse(dialog.older.isEnabled())
        self.assertIn("start", dialog.page.toPlainText())
        dialog.newer.click()
        self.assertFalse(dialog.newer.isEnabled())
        self.assertIn("middle", dialog.page.toPlainText())
        self.assertIn("end", transcript.toPlainText())
        transcript.update_messages("other", [], {}, set())
        self.assertTrue(transcript.earlier_button.isHidden())
