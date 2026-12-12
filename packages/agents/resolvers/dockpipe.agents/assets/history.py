"""Workspace history. Only the chat owner may reconcile interrupted runs."""

import sqlite3
from itertools import groupby
import threading
import time
import uuid


LIVE = ("running", "approval", "question", "cancelling")


class History:
    def __init__(self, state, owner):
        self.lock = threading.RLock()
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(state / "history.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                updated REAL NOT NULL,
                lead TEXT NOT NULL,
                both INTEGER DEFAULT 0,
                archived INTEGER DEFAULT 0,
                draft TEXT DEFAULT '',
                models TEXT DEFAULT '{}',
                reasoning TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS threads (
                conversation TEXT REFERENCES conversations ON DELETE CASCADE,
                provider TEXT NOT NULL,
                read_only INTEGER NOT NULL,
                thread TEXT NOT NULL,
                PRIMARY KEY (conversation, provider, read_only),
                UNIQUE (provider, thread)
            );
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                conversation TEXT REFERENCES conversations ON DELETE CASCADE,
                provider TEXT NOT NULL,
                status TEXT NOT NULL,
                parent TEXT NOT NULL,
                objective TEXT NOT NULL,
                approval_id TEXT DEFAULT '',
                approval_text TEXT DEFAULT '',
                input INTEGER,
                output INTEGER
            );
            CREATE INDEX IF NOT EXISTS conversation_runs ON runs(conversation);
            CREATE TABLE IF NOT EXISTS messages (
                sequence INTEGER PRIMARY KEY,
                run TEXT REFERENCES runs ON DELETE CASCADE,
                role TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS run_messages ON messages(run);
            CREATE TABLE IF NOT EXISTS preferences (key TEXT PRIMARY KEY, value TEXT);
        """)
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(runs)")}
            if "source" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN source TEXT DEFAULT 'legacy'")
                self.db.execute("UPDATE runs SET source='worker' WHERE parent!=''")
            if "read_only" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN read_only INTEGER DEFAULT 1")

        if owner:
            with self.db:
                self.db.execute("""
                    UPDATE runs SET status='unknown', approval_id='', approval_text=''
                    WHERE status IN ('running','approval','question','cancelling')
                """)

    def conversation(self, cid):
        row = self.db.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise ValueError("Conversation no longer exists.")
        return row

    def run(self, rid):
        row = self.db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise ValueError("Run no longer exists.")
        return row

    def preference(self, key):
        row = self.db.execute("SELECT value FROM preferences WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def set_preference(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO preferences VALUES (?,?)", (key, value))

    def focus(self, cid, run_id=""):
        with self.lock, self.db:
            self.conversation(cid)
            if run_id and self.run(run_id)["conversation"] != cid:
                raise ValueError("The task is no longer in this conversation.")
            self.set_preference("focus", cid + ":" + run_id)

    def take_focus(self):
        try:
            with self.lock, self.db:
                if not self.preference("focus"):
                    return ""
                self.db.execute("BEGIN IMMEDIATE")
                target = self.preference("focus")
                if not target:
                    return ""
                self.set_preference("focus", "")
                return tuple(target.split(":", 1))
        except sqlite3.OperationalError as error:
            if "locked" in str(error).lower() or "busy" in str(error).lower():
                return ""
            raise

    def selected_run(self, cid, run_id):
        with self.lock:
            run = self.run(run_id)
            if run["conversation"] != cid:
                raise ValueError("The task is no longer in this conversation.")
            return dict(run)

    def last_prompt(self, cid):
        with self.lock:
            row = self.db.execute("""
                SELECT objective FROM runs WHERE conversation=? AND source='prompt'
                ORDER BY rowid DESC LIMIT 1
            """, (cid,)).fetchone()
            return row[0] if row else ""

    def add_run(self, cid, provider, prompt, parent="", source="prompt", read_only=False):
        rid = uuid.uuid4().hex
        self.db.execute("""
            INSERT INTO runs (id,conversation,provider,status,parent,objective,source,read_only)
            VALUES (?,?,?,'running',?,?,?,?)
        """, (rid, cid, provider, parent, prompt, source, read_only))
        self.db.execute("UPDATE conversations SET updated=? WHERE id=?", (time.time(), cid))
        self.append(rid, "user", prompt)
        return rid

    def append(self, rid, role, text):
        self.db.execute(
            "INSERT INTO messages (run,role,text) VALUES (?,?,?)",
            (rid, role, text),
        )

    def messages(self, cid):
        with self.lock:
            rows = self.db.execute("""
                SELECT role, provider, text, run, parent, source FROM messages JOIN runs ON runs.id=messages.run
                WHERE conversation=? ORDER BY sequence DESC LIMIT 4000
            """, (cid,))
            result = []
            size = 0
            for row in rows:
                size += len(row["text"])
                if size > 2_000_000:
                    break
                result.append(dict(row))
            result.reverse()
            grouped = []
            for (_, role), parts in groupby(result, key=lambda row: (row["run"], row["role"])):
                if role != "assistant":
                    grouped.extend(parts)
                    continue
                first = next(parts)
                first["text"] = "".join([first["text"], *(part["text"] for part in parts)])
                grouped.append(first)
            return grouped

    def live(self, cid):
        return self.db.execute("""
            SELECT * FROM runs WHERE conversation=?
            AND status IN ('running','approval','question','cancelling')
        """, (cid,)).fetchall()

    def snapshot_rows(self):
        conversations = []
        for row in self.db.execute("SELECT * FROM conversations ORDER BY updated DESC"):
            item = dict(row)
            item["both"] = bool(item["both"])
            item["archived"] = bool(item["archived"])
            conversations.append(item)
        runs = self.db.execute("""
            SELECT * FROM runs
            WHERE status IN ('running','approval','question','cancelling')
               OR rowid IN (
                    SELECT rowid FROM runs
                    WHERE status NOT IN ('running','approval','question','cancelling')
                    ORDER BY rowid DESC LIMIT 100
               )
            ORDER BY status IN ('running','approval','question','cancelling') DESC, rowid DESC
        """)
        return conversations, [dict(row) for row in runs]
