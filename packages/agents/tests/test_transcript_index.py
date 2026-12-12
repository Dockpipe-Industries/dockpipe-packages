"""Exercise upgrade and paged lookups on an interleaved conversation history."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "resolvers/dockpipe.agents/assets"))

from history import History


class TranscriptIndexTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)

    def test_legacy_history_and_writer_remain_visible_after_upgrade(self):
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as legacy:
            legacy.executescript("""
                CREATE TABLE messages (
                    sequence INTEGER PRIMARY KEY,
                    run TEXT REFERENCES runs ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    text TEXT NOT NULL
                );
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY, conversation TEXT, provider TEXT, status TEXT,
                    parent TEXT, objective TEXT
                );
                INSERT INTO runs VALUES ('r', 'c', 'fixture', 'success', '', '');
                INSERT INTO messages VALUES (17, 'r', 'assistant', 'old');
            """)
        history = History(self.state, owner=False)
        self.addCleanup(history.db.close)
        with history.db:
            history.db.execute("INSERT INTO messages (run,role,text) VALUES ('r','user','legacy writer')")
            history.append("r", "assistant", "current writer")
        page = history.messages("c")
        self.assertEqual([row["text"] for row in page], ["old", "legacy writer", "current writer"])
        self.assertEqual(page[0]["first_sequence"], 17)
        self.assertEqual(history.messages("other"), [])

    def test_refresh_and_deep_cursor_seek_without_sorting_the_conversation(self):
        history = History(self.state, owner=False)
        self.addCleanup(history.db.close)
        with history.db:
            for cid in ("a", "b"):
                history.db.execute(
                    "INSERT INTO conversations (id,title,updated,lead) VALUES (?,?,0,'fixture')", (cid, cid)
                )
            runs = [history.add_run(cid, "fixture", "start") for cid in ("a", "b") for _ in range(50)]
            for index in range(20000):
                history.append(runs[index % len(runs)], "tool", str(index))

        queries = []
        history.db.set_trace_callback(queries.append)
        latest = history.messages("a")
        previous = history.messages("a", before=latest[0]["first_sequence"])
        oldest = history.messages("a", before=previous[0]["first_sequence"])
        history.db.set_trace_callback(None)
        self.assertEqual([len(page) for page in (latest, previous, oldest)], [4000, 4000, 2050])
        self.assertTrue(latest[0]["has_earlier"])
        self.assertTrue(previous[0]["has_earlier"])
        self.assertNotIn("has_earlier", oldest[0])
        self.assertLess(previous[-1]["last_sequence"], latest[0]["first_sequence"])
        self.assertEqual(len(queries), 3)
        for index, query in enumerate(queries):
            plan = [row["detail"] for row in history.db.execute("EXPLAIN QUERY PLAN " + query)]
            self.assertIn("transcript_page", plan[0])
            self.assertNotIn("TEMP B-TREE", " ".join(plan))
            if index:
                self.assertIn("<?", plan[0])
