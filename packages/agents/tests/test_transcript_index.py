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

    def test_older_writer_routing_changes_invalidate_reviews_only_on_commit(self):
        database = self.state / "history.sqlite3"
        with closing(sqlite3.connect(database)) as legacy:
            legacy.executescript("""
                CREATE TABLE conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, updated REAL NOT NULL,
                    lead TEXT NOT NULL, both INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,
                    draft TEXT DEFAULT '', models TEXT DEFAULT '{}', reasoning TEXT DEFAULT '{}'
                );
                INSERT INTO conversations (id, title, updated, lead, draft)
                VALUES ('c', 'Chat', 1, 'first', 'Saved text');
            """)
            history = History(self.state, owner=False)
            with closing(history.db):
                self.assertEqual(history.conversation("c")["routing_revision"], 0)
                legacy.execute("UPDATE conversations SET both=1 WHERE id='c'")
                legacy.rollback()
                self.assertEqual(history.conversation("c")["routing_revision"], 0)
                with legacy:
                    legacy.execute("UPDATE conversations SET lead='first', both=0 WHERE id='c'")
                    legacy.execute("UPDATE conversations SET both=1 WHERE id='c'")
                    legacy.execute("UPDATE conversations SET both=0 WHERE id='c'")
                self.assertEqual(history.conversation("c")["routing_revision"], 2)
        reopened = History(self.state, owner=False)
        with closing(reopened.db):
            chat = reopened.conversation("c")
            self.assertEqual(chat["routing_revision"], 2)
            self.assertEqual(chat["draft"], "Saved text")

    def test_dashboard_alert_upgrade_tracks_legacy_commits_and_rollbacks(self):
        with closing(sqlite3.connect(self.state / "history.sqlite3")) as legacy:
            legacy.executescript("""
                CREATE TABLE conversations (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, updated REAL NOT NULL,
                    lead TEXT NOT NULL, both INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,
                    draft TEXT DEFAULT '', models TEXT DEFAULT '{}', reasoning TEXT DEFAULT '{}'
                );
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY, conversation TEXT, provider TEXT, status TEXT,
                    parent TEXT, objective TEXT, input INTEGER, output INTEGER
                );
                INSERT INTO conversations (id,title,updated,lead,archived,draft)
                VALUES ('a','Visible',1,'fake',0,'keep'), ('b','Hidden',2,'fake',1,'');
                INSERT INTO runs VALUES ('first','a','fake','unknown','','',1,2);
                INSERT INTO runs VALUES ('second','b','fake','failure','','',3,4);
            """)
            history = History(self.state, owner=False)
            self.addCleanup(history.db.close)

            def visible():
                _, runs = history.dashboard_rows(recent=False, show_titles=False)
                return [run["id"] for run in runs]

            self.assertEqual(visible(), ["first"])
            legacy.execute("UPDATE conversations SET archived=0 WHERE id='b'")
            legacy.rollback()
            self.assertEqual(visible(), ["first"])
            with legacy:
                legacy.execute("UPDATE conversations SET archived=0 WHERE id='b'")
                legacy.execute("UPDATE runs SET status='success' WHERE id='first'")
                legacy.execute("""
                    INSERT INTO runs (id,conversation,provider,status,parent,objective)
                    VALUES ('third','a','fake','failure','','')
                """)
            self.assertEqual(visible(), ["third", "second"])
            with legacy:
                legacy.execute("UPDATE conversations SET archived=1 WHERE id='b'")
                legacy.execute("UPDATE runs SET conversation='b' WHERE id='third'")
                legacy.execute("UPDATE runs SET status='unknown' WHERE id='first'")
            self.assertEqual(visible(), ["first"])
            self.assertEqual(history.conversation("a")["draft"], "keep")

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
        self.assertIsNone(history.run("r")["requested_model"])
        self.assertIsNone(history.run("r")["requested_reasoning"])

    def test_upgrade_reconciles_interrupted_worker_and_preserves_legacy_writer_history(self):
        database = self.state / "history.sqlite3"
        # The first Agents schema had neither source and access columns on
        # runs nor a conversation index on messages.
        with closing(sqlite3.connect(database)) as legacy:
            legacy.executescript("""
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY, conversation TEXT, provider TEXT, status TEXT,
                    parent TEXT, objective TEXT, approval_id TEXT DEFAULT '',
                    approval_text TEXT DEFAULT '', input INTEGER, output INTEGER
                );
                CREATE TABLE messages (
                    sequence INTEGER PRIMARY KEY, run TEXT, role TEXT, text TEXT
                );
                CREATE TABLE preferences (key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO runs VALUES ('lead','chat','codex','success','','request','','',20,7);
                INSERT INTO runs VALUES (
                    'child','chat','claude','approval','lead','review','old-request','pending',NULL,NULL
                );
                INSERT INTO messages VALUES (1,'lead','assistant','Original ca');
                INSERT INTO messages VALUES (2,'lead','assistant','fé');
                INSERT INTO preferences VALUES ('focus','chat:child');
            """)

        observer = History(self.state, owner=False)
        with closing(observer.db):
            self.assertEqual(observer.run("child")["status"], "approval")
            self.assertEqual(observer.preference("focus"), "chat:child")

        owner = History(self.state, owner=True)
        with closing(owner.db):
            lead = owner.run("lead")
            self.assertEqual((lead["source"], lead["read_only"]), ("legacy", 1))
            self.assertEqual((lead["input"], lead["output"]), (20, 7))
            self.assertIsNone(lead["run_tokens"])
            child = owner.run("child")
            self.assertEqual((child["parent"], child["source"]), ("lead", "worker"))
            self.assertEqual(child["status"], "unknown")
            self.assertEqual((child["approval_id"], child["approval_text"]), ("", ""))
            self.assertEqual(owner.take_focus(), ("chat", "child"))
            with owner.db:
                owner.append("lead", "tool", "Newer entry")

        with closing(sqlite3.connect(database)) as legacy, legacy:
            legacy.execute("INSERT INTO messages (run,role,text) VALUES ('lead','tool','Older writer')")

        reopened = History(self.state, owner=True)
        with closing(reopened.db):
            self.assertEqual(reopened.take_focus(), "")
            self.assertEqual(reopened.run("child")["status"], "unknown")
            self.assertEqual(
                [row["text"] for row in reopened.messages("chat")],
                ["Original café", "Newer entry", "Older writer"],
            )
            self.assertEqual(reopened.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_latest_plan_seeks_across_tool_output_and_keeps_worker_identity(self):
        history = History(self.state, owner=False)
        self.addCleanup(history.db.close)
        with history.db:
            for cid in ("c", "other"):
                history.db.execute(
                    "INSERT INTO conversations (id,title,updated,lead) VALUES (?,'Chat',0,'codex')", (cid,),
                )
            lead = history.add_run("c", "claude", "lead")
            history.add_run("c", "codex", "first", parent=lead, source="worker")
            worker = history.add_run("c", "codex", "second", parent=lead, source="worker")
            other = history.add_run("other", "codex", "private")
            history.append(worker, "tool", "Plan update\nFirst")
            history.append(worker, "tool", "Plan update v1\n- [pending] Verify")
            history.append(lead, "tool", "Plan update\nWrong provider")
            history.append(other, "tool", "Plan update\nWrong conversation")
            history.append(worker, "assistant", "Plan update\nWrong role")
            for _ in range(4001):
                history.append(worker, "tool", "Progress")
        first = history.messages("c")[0]
        self.assertTrue(first["has_earlier"])
        history.db.set_progress_handler(lambda: 1, 1000)
        try:
            plan = history.latest_plan("c")
        finally:
            history.db.set_progress_handler(None, 0)
        self.assertLess(plan["first_sequence"], first["first_sequence"])
        self.assertEqual(plan["text"], "Plan update v1\n- [pending] Verify")
        self.assertEqual((plan["run"], plan["parent"], plan["worker_number"]), (worker, lead, 2))
        self.assertIsNone(history.latest_plan("absent"))
        with history.db:
            history.db.execute("INSERT INTO messages (run,role,text) VALUES (?, 'tool', ?)", (worker, "Plan update\nFinal"))
        self.assertEqual(history.latest_plan("c")["text"], "Plan update\nFinal")

    def test_run_pages_seek_past_other_workers_and_require_the_conversation(self):
        history = History(self.state, owner=False)
        self.addCleanup(history.db.close)
        with history.db:
            history.db.execute("INSERT INTO conversations (id,title,updated,lead) VALUES ('c','Chat',0,'fake')")
            lead = history.add_run("c", "fake", "lead")
            worker = history.add_run("c", "peer", "worker", parent=lead, source="worker", read_only=True)
            sibling = history.add_run("c", "peer", "private", parent=lead, source="worker", read_only=True)
            for index in range(4001):
                history.append(worker, "tool", str(index))
                history.append(sibling, "assistant", "private")
        self.assertEqual(history.messages("other", run_id=worker), [])
        queries = []
        history.db.set_trace_callback(queries.append)
        latest = history.messages("c", run_id=worker)
        earlier = history.messages("c", before=latest[0]["first_sequence"], run_id=worker)
        history.db.set_trace_callback(None)
        self.assertEqual(len(latest), 4000)
        self.assertTrue(latest[0]["has_earlier"])
        self.assertEqual([row["text"] for row in earlier], ["worker", "0"])
        self.assertEqual(latest[-1]["text"], "4000")
        self.assertEqual({row["run"] for row in latest + earlier}, {worker})
        self.assertEqual(len(queries), 2)
        for query in queries:
            plan = [row["detail"] for row in history.db.execute("EXPLAIN QUERY PLAN " + query)]
            self.assertIn("run_messages", plan[0])
            self.assertNotIn("TEMP B-TREE", " ".join(plan))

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
