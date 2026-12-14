"""Workspace history. Only the chat owner may reconcile interrupted runs."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import groupby
import re
import sqlite3
import threading
import time
import uuid


LIVE = ("running", "approval", "question", "cancelling")
RECENT_ORDER = "ORDER BY updated DESC, rowid DESC LIMIT 20"
SEARCH_LIMIT = 50
SEARCH_QUERY_LIMIT = 200
SEARCH_ROWS = 40_000
SEARCH_CHARACTERS = 16_000_000
SEARCH_SECONDS = 2

# Share the exact predicate with the partial index so older patches remain
# reachable without scanning every later tool event during a UI refresh.
RUN_DIFF_FILTER = "role='tool' AND text GLOB 'Diff update\n*'"

# Match the dispatch order used by preview_summary, including siblings
# outside the current transcript page or the recent activity window.
WORKER_NUMBER = """
    CASE WHEN r.parent != '' THEN (
        SELECT COUNT(*) FROM runs AS sibling
        WHERE sibling.parent = r.parent AND sibling.parent != ''
          AND sibling.rowid <= r.rowid
    ) END AS worker_number
"""


@dataclass(frozen=True)
class MessageSearchHit:
    conversation: str
    title: str
    archived: bool
    run: str
    sequence: int
    trailing_characters: int
    match: str
    excerpt: str


@dataclass(frozen=True)
class MessageSearchResult:
    hits: tuple[MessageSearchHit, ...]
    scan_limited: bool
    has_older: bool = False

    @property
    def limited(self):
        return self.scan_limited or self.has_older


def validate_search_query(query):
    """Validate the complete query in Unicode characters."""
    if not isinstance(query, str) or not query.strip() or len(query) > SEARCH_QUERY_LIMIT or "\0" in query:
        raise ValueError(f"Enter up to {SEARCH_QUERY_LIMIT} characters of text to find.")


def _match_excerpt(text, start, end):
    first = max(0, start - 55)
    last = min(len(text), end + 55)
    excerpt = " ".join(text[first:last].split())
    return ("…" if first else "") + excerpt + ("…" if last < len(text) else "")


class History:
    def __init__(self, state, owner):
        self.lock = threading.RLock()
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._history_path = state / "history.sqlite3"
        self.db = sqlite3.connect(self._history_path, check_same_thread=False)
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
                output INTEGER,
                cached_input INTEGER,
                reasoning_output INTEGER,
                cost_usd_micros INTEGER,
                run_tokens INTEGER,
                context_window INTEGER,
                detached_review INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS worker_threads (
                run TEXT PRIMARY KEY REFERENCES runs ON DELETE CASCADE,
                provider TEXT NOT NULL,
                thread TEXT NOT NULL,
                UNIQUE (provider, thread)
            );
            CREATE TRIGGER IF NOT EXISTS prevent_worker_continuation
            BEFORE INSERT ON threads
            WHEN EXISTS (
                SELECT 1 FROM worker_threads WHERE provider=NEW.provider AND thread=NEW.thread
            )
            BEGIN
                SELECT RAISE(ABORT, 'Worker threads cannot become lead continuations.');
            END;
            CREATE TABLE IF NOT EXISTS pending_forks (
                run TEXT PRIMARY KEY REFERENCES runs ON DELETE CASCADE,
                attempt TEXT NOT NULL UNIQUE,
                parent_thread TEXT NOT NULL,
                provisional TEXT
            );
            CREATE TABLE IF NOT EXISTS pending_drafts (
                conversation TEXT PRIMARY KEY REFERENCES conversations ON DELETE CASCADE,
                first_run TEXT NOT NULL REFERENCES runs ON DELETE CASCADE,
                second_run TEXT REFERENCES runs ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS conversation_runs ON runs(conversation);
            CREATE INDEX IF NOT EXISTS worker_siblings ON runs(parent) WHERE parent != '';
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
            chat_columns = {row["name"] for row in self.db.execute("PRAGMA table_info(conversations)")}
            if "routing_revision" not in chat_columns:
                self.db.execute("ALTER TABLE conversations ADD COLUMN routing_revision INTEGER NOT NULL DEFAULT 0")
            # Restoring a provider or reopening a chat cannot restore a prior
            # authorization. Track committed transitions, including older writers.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS advance_conversation_routing_revision
                AFTER UPDATE OF lead, both, archived ON conversations
                WHEN OLD.lead IS NOT NEW.lead OR OLD.both IS NOT NEW.both
                    OR OLD.archived IS NOT NEW.archived
                BEGIN
                    UPDATE conversations SET routing_revision=OLD.routing_revision+1 WHERE id=NEW.id;
                END
            """)

            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(runs)")}
            if "status_revision" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN status_revision INTEGER NOT NULL DEFAULT 0")
            # A worker can return to the same status between widget polls.
            # Track transitions even for older writers without saving question IDs.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS advance_run_status_revision
                AFTER UPDATE OF status ON runs
                WHEN OLD.status != NEW.status
                BEGIN
                    UPDATE runs SET status_revision=OLD.status_revision+1 WHERE id=NEW.id;
                END
            """)
            if "worker_proposal_end" not in columns:
                # Only the host can identify a proposal. Leave older replies untouched.
                self.db.execute("ALTER TABLE runs ADD COLUMN worker_proposal_end INTEGER")
            if "detached_review" not in columns:
                # Keep source='fork' so older writers still enforce the receipt guard.
                self.db.execute("ALTER TABLE runs ADD COLUMN detached_review INTEGER NOT NULL DEFAULT 0")
            if "source" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN source TEXT DEFAULT 'legacy'")
                self.db.execute("UPDATE runs SET source='worker' WHERE parent!=''")
            if "read_only" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN read_only INTEGER DEFAULT 1")
            # NULL means an older scheduler did not record the choice. An empty
            # string means that the request left it to the provider.
            for field in ("requested_model", "requested_reasoning"):
                if field not in columns:
                    self.db.execute(f"ALTER TABLE runs ADD COLUMN {field} TEXT")
            for field in ("cached_input", "reasoning_output", "cost_usd_micros", "run_tokens", "context_window"):
                if field not in columns:
                    # NULL preserves unknown usage in history created before
                    # providers supplied these optional details.
                    self.db.execute(f"ALTER TABLE runs ADD COLUMN {field} INTEGER")

            self.db.execute("""
                CREATE INDEX IF NOT EXISTS native_fork_runs ON runs(conversation) WHERE source='fork'
            """)
            # Older hosts schedule a run before dispatch but do not know
            # about provisional fork bindings. Keep the guard in the history
            # itself so a downgrade cannot silently start a fresh thread.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS require_confirmed_fork
                BEFORE INSERT ON runs
                WHEN EXISTS (
                    SELECT 1 FROM runs
                    WHERE conversation=NEW.conversation AND source='fork' AND status!='success'
                )
                BEGIN
                    SELECT RAISE(ABORT, 'Unconfirmed provider fork. Return to the original chat.');
                END
            """)
            # Older writers only recognize a bound model after the child
            # commits. A pending receipt already depends on these settings.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS preserve_pending_fork_settings
                BEFORE UPDATE OF models,reasoning ON conversations
                WHEN (OLD.models IS NOT NEW.models OR OLD.reasoning IS NOT NEW.reasoning)
                    AND EXISTS (
                        SELECT 1 FROM pending_forks p JOIN runs r ON r.id=p.run
                        WHERE r.conversation=OLD.id
                    )
                BEGIN
                    SELECT RAISE(ABORT, 'Recover the provider fork before editing its settings.');
                END
            """)
            # Older Agents releases reserve each native action before starting
            # its worker. Reject conflicting archives at that same boundary.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS preserve_pending_fork_archive
                BEFORE INSERT ON preferences
                WHEN NEW.key='native_thread_action'
                    AND json_extract(NEW.value, '$.action')='archive'
                    AND EXISTS (
                        SELECT 1 FROM pending_forks p JOIN runs r ON r.id=p.run
                        WHERE r.provider=json_extract(NEW.value, '$.provider')
                          AND (p.provisional IS NULL OR p.provisional=json_extract(NEW.value, '$.thread'))
                    )
                BEGIN
                    SELECT RAISE(ABORT, 'Recover the provider fork before archiving this thread.');
                END
            """)
            self._index_transcripts()

        if owner:
            with self.db:
                self.db.execute("""
                    UPDATE runs SET status='unknown', approval_id='', approval_text=''
                    WHERE status IN ('running','approval','question','cancelling')
                """)

                # A short run may never appear live in a UI snapshot. Count committed
                # endings on this owner connection without retaining IDs or prompts.
                self.db.execute("CREATE TEMP TABLE run_endings (revision INTEGER NOT NULL)")
                self.db.execute("INSERT INTO run_endings VALUES (0)")
                self.db.execute("""
                    CREATE TEMP TRIGGER count_run_endings
                    AFTER UPDATE OF status ON main.runs
                    WHEN OLD.status IN ('running','approval','question','cancelling')
                     AND NEW.status NOT IN ('running','approval','question','cancelling')
                    BEGIN
                        UPDATE run_endings SET revision = revision + 1;
                    END
                """)

    def _index_transcripts(self):
        """Index immutable run membership, including messages from older writers."""
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(messages)")}
        if "transcript" not in columns:
            self.db.execute("ALTER TABLE messages ADD COLUMN transcript TEXT")
            self.db.execute("""
                UPDATE messages SET transcript=(
                    SELECT conversation FROM runs WHERE runs.id=messages.run
                )
            """)
        self.db.execute("""
            CREATE INDEX IF NOT EXISTS transcript_page ON messages(transcript, sequence)
        """)
        self.db.execute(f"""
            CREATE INDEX IF NOT EXISTS run_diff_updates ON messages(run, sequence)
            WHERE {RUN_DIFF_FILTER}
        """)
        self.db.execute("""
            CREATE TRIGGER IF NOT EXISTS index_message AFTER INSERT ON messages
            WHEN NEW.transcript IS NULL
            BEGIN
                UPDATE messages
                SET transcript=(SELECT conversation FROM runs WHERE id=NEW.run)
                WHERE sequence=NEW.sequence;
            END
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

    def _matches_alert(self, cid, run_id, revision):
        row = self.db.execute("""
            SELECT 1 FROM runs r JOIN conversations c ON c.id=r.conversation
            WHERE r.id=? AND r.conversation=? AND c.archived=0 AND r.status_revision=?
              AND r.status IN ('approval','question','failure','unknown')
        """, (run_id, cid, revision)).fetchone()
        return row is not None

    def _check_widget_destination(self, view, cid, run_id):
        if view == "active":
            row = self.db.execute("""
                SELECT r.status FROM runs r JOIN conversations c ON c.id=r.conversation
                WHERE r.id=? AND r.conversation=? AND c.archived=0
            """, (run_id, cid)).fetchone()
            if row is None or row["status"] not in LIVE:
                raise ValueError("The task is no longer active. Select a current row.")
        elif view == "recent":
            row = self.db.execute(f"""
                SELECT 1 FROM (SELECT id FROM conversations WHERE archived=0 {RECENT_ORDER})
                WHERE id=?
            """, (cid,)).fetchone()
            if row is None or run_id:
                raise ValueError("The conversation is no longer in Recent. Select a current row.")
        else:
            raise ValueError("Unknown dashboard destination.")

    def focus(self, cid, run_id="", *, alert_revision=None, widget=None):
        with self.lock, self.db:
            if alert_revision is not None or widget is not None:
                self.db.execute("BEGIN IMMEDIATE")
            if alert_revision is not None:
                if not self._matches_alert(cid, run_id, alert_revision):
                    raise ValueError("This alert changed. Select a current row.")
                self.set_preference("focus_alert", str(alert_revision))
            else:
                self.db.execute("DELETE FROM preferences WHERE key='focus_alert'")
                if widget is not None:
                    self._check_widget_destination(widget, cid, run_id)
                else:
                    self.conversation(cid)
                    if run_id and self.run(run_id)["conversation"] != cid:
                        raise ValueError("The task is no longer in this conversation.")
            self.set_preference("focus", cid + ":" + run_id)
            self.set_preference("focus_id", uuid.uuid4().hex)

    def _focus_request(self):
        row = self.db.execute("""
            SELECT value, (SELECT value FROM preferences WHERE key='focus_id')
            FROM preferences WHERE key='focus'
        """).fetchone()
        return tuple(row) if row else ("", None)

    def take_focus(self, *, strict=False):
        """Consume the latest queued dashboard link.

        For a manual switch, strict mode consumes only the link observed at the
        start of the claim and lets storage contention block the switch.
        """
        try:
            with self.lock, self.db:
                observed = self._focus_request()
                if not observed[0]:
                    return ""
                self.db.execute("BEGIN IMMEDIATE")
                current = self._focus_request()
                if not current[0] or (strict and current != observed):
                    return ""
                self.set_preference("focus", "")
                self.db.execute("DELETE FROM preferences WHERE key='focus_id'")
                destination = tuple(current[0].split(":", 1))
                revision = self.preference("focus_alert")
                if revision:
                    self.db.execute("DELETE FROM preferences WHERE key='focus_alert'")
                    if len(destination) != 2 or not self._matches_alert(*destination, revision):
                        return ""
                return destination
        except sqlite3.OperationalError as error:
            message = str(error).lower()
            if not strict and ("locked" in message or "busy" in message):
                return ""
            raise

    def selected_run(self, cid, run_id):
        with self.lock:
            run = self.db.execute(f"""
                SELECT r.*, {WORKER_NUMBER} FROM runs AS r WHERE r.id=?
            """, (run_id,)).fetchone()
            if run is None:
                raise ValueError("The task is no longer available.")
            if run["conversation"] != cid:
                raise ValueError("The task is no longer in this conversation.")
            return dict(run)

    def latest_run_diff(self, cid, run_id):
        """Read only the most recent Codex tool patch for this conversation and run."""
        with self.lock:
            row = self.db.execute(f"""
                SELECT sequence, text FROM messages INDEXED BY run_diff_updates
                CROSS JOIN runs AS r ON r.id=messages.run
                WHERE messages.run=? AND transcript=? AND r.conversation=messages.transcript
                  AND r.provider='codex' AND {RUN_DIFF_FILTER}
                ORDER BY sequence DESC LIMIT 1
            """, (run_id, cid)).fetchone()
        if row is None:
            return None
        return row["sequence"], row["text"].removeprefix("Diff update\n")

    def last_prompt(self, cid):
        with self.lock:
            row = self.db.execute("""
                SELECT objective FROM runs WHERE conversation=? AND source='prompt'
                ORDER BY rowid DESC LIMIT 1
            """, (cid,)).fetchone()
            return row[0] if row else ""

    def add_run(
        self, cid, provider, prompt, parent="", source="prompt", read_only=False, *,
        requested_model=None, requested_reasoning=None,
    ):
        rid = uuid.uuid4().hex
        self.db.execute("""
            INSERT INTO runs (
                id, conversation, provider, status, parent, objective, source, read_only,
                requested_model, requested_reasoning
            ) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?)
        """, (rid, cid, provider, parent, prompt, source, read_only, requested_model, requested_reasoning))
        self.db.execute("UPDATE conversations SET updated=? WHERE id=?", (time.time(), cid))
        self.append(rid, "user", prompt)
        return rid

    @contextmanager
    def event_transaction(self, stopping):
        """Keep SQLite lock waits out of the Stop budget, including commit.

        The caller holds the history lock throughout. A busy database follows
        the same recovery path as any other failure to record an event.
        """
        if not stopping:
            with self.db:
                yield
            return

        timeout = self.db.execute("PRAGMA busy_timeout").fetchone()[0]
        self.db.execute("PRAGMA busy_timeout=0")
        try:
            with self.db:
                yield
        finally:
            self.db.execute(f"PRAGMA busy_timeout={timeout:d}")

    def append(self, rid, role, text):
        self.db.execute(
            """
            INSERT INTO messages (run,role,text,transcript)
            VALUES (?,?,?,(SELECT conversation FROM runs WHERE id=?))
            """,
            (rid, role, text, rid),
        )

    def search_messages(self, query, cancelled=None, *, conversation=None, before=None):
        """Find literal text in local messages, newest first, using a bounded read-only connection.

        The optional event lets a caller abandon the query. Results cover archived and
        open chats unless scoped to one conversation. Assistant fragments are joined for matching only when they would
        be contiguous in that conversation's transcript.
        """
        validate_search_query(query)
        # Searching in reverse finds the latest ending occurrence, including overlaps.
        pattern = re.compile(re.escape(query[::-1]), re.IGNORECASE)
        deadline = time.monotonic() + SEARCH_SECONDS
        hits = []
        has_older = False
        scan_limited = False
        scanned = 0
        continuations = {}

        def cancelled_or_expired():
            return (cancelled is not None and cancelled.is_set()) or time.monotonic() >= deadline

        uri = self._history_path.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as search:
                search.set_progress_handler(cancelled_or_expired, 1000)
                search.row_factory = sqlite3.Row
                if conversation is None:
                    rows = search.execute("""
                        SELECT sequence, run, role, text, conversation, title, archived
                        FROM messages
                        JOIN runs ON runs.id=messages.run
                        JOIN conversations ON conversations.id=runs.conversation
                        ORDER BY sequence DESC LIMIT ?
                    """, (SEARCH_ROWS + 1,))
                else:
                    # Apply the budget to this transcript, even if other chats are busy.
                    rows = search.execute("""
                        SELECT sequence, run, role, text, conversation, title, archived
                        FROM messages INDEXED BY transcript_page
                        CROSS JOIN runs ON runs.id=messages.run
                        CROSS JOIN conversations ON conversations.id=runs.conversation
                        WHERE transcript=? AND runs.conversation=messages.transcript
                        ORDER BY sequence DESC LIMIT ?
                    """, (conversation, SEARCH_ROWS + 1))
                for index, row in enumerate(rows):
                    scanned += len(row["text"])
                    if index == SEARCH_ROWS or scanned > SEARCH_CHARACTERS or cancelled_or_expired():
                        scan_limited = True
                        break

                    cid = row["conversation"]
                    if row["role"] == "assistant":
                        previous_run, prefix, found = continuations.get(cid, ("", (), False))
                        if previous_run != row["run"]:
                            prefix, found = (), False
                        if found:
                            continue
                    else:
                        prefix = ()
                        continuations.pop(cid, None)

                    fragment = row["text"]
                    candidate = fragment + "".join(part[1] for part in prefix)
                    match = pattern.search(candidate[::-1])
                    found = match is not None
                    if found:
                        match_start = len(candidate) - match.end()
                        match_end = len(candidate) - match.start()
                        end = match_end
                        for sequence, part, full_length in ((row["sequence"], fragment, len(fragment)), *prefix):
                            if end <= len(part):
                                # Filter after joining fragments so a reply already
                                # returned on a newer page cannot match again.
                                if before is not None and sequence >= before:
                                    break
                                hit = MessageSearchHit(
                                    cid, row["title"], bool(row["archived"]), row["run"],
                                    sequence, full_length - end, candidate[match_start:match_end],
                                    _match_excerpt(candidate, match_start, match_end),
                                )
                                heappush(hits, (sequence, hit))
                                if len(hits) > SEARCH_LIMIT:
                                    heappop(hits)
                                    has_older = True
                                break
                            end -= len(part)

                    if row["role"] == "assistant":
                        remaining = len(query) - 1
                        next_prefix = []
                        if not found:
                            for sequence, part, full_length in ((row["sequence"], fragment, len(fragment)), *prefix):
                                if remaining <= 0:
                                    break
                                if part:
                                    next_prefix.append((sequence, part[:remaining], full_length))
                                    remaining -= len(part)
                        continuations[cid] = row["run"], tuple(next_prefix), found
        except sqlite3.OperationalError:
            if not cancelled_or_expired():
                raise
            scan_limited = True
        newest_first = tuple(hit for _, hit in sorted(hits, reverse=True))
        return MessageSearchResult(newest_first, scan_limited=scan_limited, has_older=has_older)

    def messages(self, cid, before=None, *, run_id=None):
        """Return one bounded chronological page, with a cursor for older text."""
        with self.lock:
            # Seek directly to the exclusive cursor. A nullable OR predicate
            # forces SQLite to scan newer pages before reaching this one.
            index = "run_messages" if run_id is not None else "transcript_page"
            query = f"""
                SELECT sequence, role, provider, text, run, parent, read_only, {WORKER_NUMBER},
                       r.worker_proposal_end,
                       CASE WHEN detached_review=1 THEN 'review' ELSE source END AS source
                FROM messages INDEXED BY {index} CROSS JOIN runs AS r ON r.id=messages.run
                WHERE transcript=? AND r.conversation=messages.transcript
            """
            parameters = [cid]
            if run_id is not None:
                query += " AND messages.run=?"
                parameters.append(run_id)
            if before is not None:
                query += " AND sequence < ?"
                parameters.append(before)
            rows = self.db.execute(query + " ORDER BY sequence DESC LIMIT 4001", parameters)
            result = []
            size = 0
            for row in rows:
                size += len(row["text"])
                if len(result) == 4000 or size > 2_000_000:
                    if not result:
                        raise ValueError("A stored message exceeds the transcript display limit.")
                    result[-1]["has_earlier"] = True
                    break
                message = dict(row)
                if message.pop("worker_proposal_end") == message["sequence"]:
                    message["worker_proposal"] = True
                message["first_sequence"] = message.pop("sequence")
                message["last_sequence"] = message["first_sequence"]
                result.append(message)
            result.reverse()
            grouped = []
            for (_, role), parts in groupby(result, key=lambda row: (row["run"], row["role"])):
                if role != "assistant":
                    grouped.extend(parts)
                    continue
                first = next(parts)
                parts = list(parts)
                if parts:
                    first["last_sequence"] = parts[-1]["last_sequence"]
                    if parts[-1].get("worker_proposal"):
                        first["worker_proposal"] = True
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
        runs = self.db.execute(f"""
            SELECT r.*, {WORKER_NUMBER} FROM runs AS r
            WHERE status IN ('running','approval','question','cancelling')
               OR rowid IN (
                    SELECT rowid FROM runs
                    WHERE status NOT IN ('running','approval','question','cancelling')
                    ORDER BY rowid DESC LIMIT 100
               )
            ORDER BY status IN ('running','approval','question','cancelling') DESC, rowid DESC
        """)
        return conversations, [dict(row) for row in runs]

    def dashboard_rows(self, *, recent, show_titles):
        """Do not load composer, routing, approval or objective text for widgets."""
        fields = "id, lead, updated"
        if show_titles:
            fields += ", title"
        query = f"SELECT {fields} FROM conversations WHERE archived=0"
        if recent:
            query += " " + RECENT_ORDER
        conversations = [dict(row) for row in self.db.execute(query)]
        if recent:
            return conversations, []
        # All live tasks are visible. Only eligible terminal alerts share
        # the dashboard limit, independently of the chat activity history.
        runs = self.db.execute(f"""
            SELECT r.id, r.conversation, r.provider, r.parent, r.status, r.status_revision,
                   r.input, r.output, r.run_tokens, {WORKER_NUMBER}
            FROM runs AS r
            JOIN conversations AS c ON c.id=r.conversation
            WHERE c.archived=0 AND (
                r.status IN ('running','approval','question','cancelling')
                OR r.rowid IN (
                    SELECT alert.rowid FROM runs AS alert
                    JOIN conversations AS chat ON chat.id=alert.conversation
                    WHERE chat.archived=0 AND alert.status IN ('failure','unknown')
                    ORDER BY alert.rowid DESC LIMIT 100
                )
            )
            ORDER BY r.status IN ('running','approval','question','cancelling') DESC, r.rowid DESC
        """)
        return conversations, [dict(row) for row in runs]
