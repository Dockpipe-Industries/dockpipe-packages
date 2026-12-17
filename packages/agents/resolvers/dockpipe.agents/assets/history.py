"""Workspace history. Only the chat owner may reconcile interrupted runs."""

from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import groupby
import re
import sqlite3
import threading
import time
from typing import NamedTuple
import uuid


LIVE = ("running", "approval", "question", "cancelling")
RECENT_ORDER = "ORDER BY updated DESC, rowid DESC LIMIT 20"
WORKSPACE_WRITER = "(SELECT value FROM preferences WHERE key='workspace_writer')"
# An older writer may release a reservation without clearing its source.
# Only project the run ID when the current reservation matches the saved token.
FILE_EDIT_SOURCE = f"""(
    SELECT substr(value, instr(value, ':') + 1) FROM preferences
    WHERE key='file_edit_source' AND instr(value, {WORKSPACE_WRITER} || ':') = 1
)"""
UNSENT_SOURCES = ("unsent_prompt", "unsent_summary", "unsent_worker", "unsent_compact")
UNSENT_FLAG = f"r.source IN {UNSENT_SOURCES} AS unsent"

# A workspace can remain paused longer than the latest 100 alerts. IN
# deduplicates a writer that is already in the recent set.
VISIBLE_ALERTS = f"""
    SELECT sequence FROM (
        SELECT rowid AS sequence FROM runs
        WHERE alert_visible=1 AND status IN ('failure','unknown')
        ORDER BY sequence DESC LIMIT 100
    )
    UNION ALL
    SELECT rowid FROM runs WHERE id={WORKSPACE_WRITER} AND status IN ('failure','unknown')
    UNION ALL
    SELECT rowid FROM runs WHERE id={FILE_EDIT_SOURCE} AND status='success'
"""
SEARCH_LIMIT = 50
SEARCH_QUERY_LIMIT = 200
SEARCH_ROWS = 40_000
SEARCH_CHARACTERS = 16_000_000
SEARCH_SECONDS = 2
SEARCH_KINDS = (
    "user", "assistant", "worker", "writer", "summary", "unsent", "tool", "system",
    "plan", "diff", "worker_diff",
)
PLAN_HEADING = "Plan update v1"

# Share the exact predicate with the partial index so older patches remain
# reachable without scanning every later tool event during a UI refresh.
RUN_DIFF_FILTER = "role='tool' AND text GLOB 'Diff update\n*'"
PLAN_FILTER = "role='tool' AND (text GLOB 'Plan update\n?*' OR text GLOB 'Plan update v1\n?*')"

# Match the dispatch order used by preview_summary, including siblings
# outside the current transcript page or the recent activity window.
WORKER_NUMBER = """
    CASE WHEN r.parent != '' THEN (
        SELECT COUNT(*) FROM runs AS sibling
        WHERE sibling.parent = r.parent AND sibling.parent != ''
          AND sibling.conversation = r.conversation
          AND sibling.rowid <= r.rowid
    ) END AS worker_number
"""

WORKER_OUTCOMES = """
    CASE WHEN r.parent != '' THEN (
        SELECT group_concat(
            CASE
                WHEN sibling.status IN (
                    'running','approval','question','cancelling','success','failure','cancelled'
                ) THEN sibling.status
                ELSE 'unknown'
            END
        )
        FROM runs AS sibling
        WHERE sibling.parent=r.parent AND sibling.parent != ''
          AND sibling.conversation=r.conversation
    ) END AS sibling_outcomes
"""


@dataclass
class ChatUsage:
    runs: int = 0
    workers: int = 0
    tokens: int = 0
    token_reports: int = 0
    cost_micros: int = 0
    cost_reports: int = 0

    def include(self, worker, tokens, cost_micros):
        self.runs += 1
        if worker:
            self.workers += 1
        if type(tokens) is int and tokens >= 0:
            self.tokens += tokens
            self.token_reports += 1
        if type(cost_micros) is int and cost_micros >= 0:
            self.cost_micros += cost_micros
            self.cost_reports += 1


def _include_worker_counts(run):
    # A lead turn has at most eight workers. Include siblings outside the
    # visible alert window, keeping active states separate from final results.
    outcomes = run.pop("sibling_outcomes")
    if not outcomes:
        return
    counts = Counter(outcomes.split(","))
    active = {status: counts.pop(status) for status in LIVE if status in counts}
    if active:
        counts["active"] = sum(active.values())
        run["active_worker_counts"] = active
    run["worker_counts"] = dict(counts)


class RecentFocus(NamedTuple):
    conversation: str
    run: str
    routing_revision: int


class ActiveFocus(NamedTuple):
    conversation: str
    run: str


class AlertFocus(NamedTuple):
    conversation: str
    run: str
    revision: int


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
    provider: str
    role: str
    source: str
    read_only: bool
    worker_number: int | None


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


def review_heading(provider, role, text):
    """Recognize the same nonempty updates in search and transcript links."""
    if role != "tool" or provider != "codex":
        return ""
    for heading in ("Plan update", PLAN_HEADING, "Diff update"):
        if text.startswith(heading + "\n") and len(text) > len(heading) + 1:
            return heading
    return ""


def _matches_message_kind(row, kind):
    role = row["role"]
    if kind in ("plan", "diff", "worker_diff"):
        heading = review_heading(row["provider"], role, row["text"])
        if kind == "plan":
            return heading in ("Plan update", PLAN_HEADING)
        return heading == "Diff update" and (kind == "diff" or row["worker_number"] is not None)
    if kind == "unsent":
        return role == "user" and row["source"] in UNSENT_SOURCES
    if kind == "summary":
        return role == "assistant" and row["source"] in ("summary", "unsent_summary")
    if kind in ("worker", "writer"):
        if role != "assistant" or row["worker_number"] is None:
            return False
        return kind == "worker" or not row["read_only"]
    return role == kind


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
            -- Scanning backward also orders tied timestamps by descending rowid.
            CREATE INDEX IF NOT EXISTS recent_visible_chats ON conversations(updated)
                WHERE archived=0;
            CREATE INDEX IF NOT EXISTS conversation_runs ON runs(conversation);
            CREATE INDEX IF NOT EXISTS worker_siblings ON runs(parent) WHERE parent != '';
            CREATE INDEX IF NOT EXISTS live_dashboard_runs ON runs(status)
                WHERE status IN ('running','approval','question','cancelling');
            CREATE INDEX IF NOT EXISTS dashboard_alert_runs ON runs(status)
                WHERE status='failure' OR status='unknown';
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
            # Reading models and reasoning from a table row can pull in the
            # preceding draft's overflow pages. Keep sidebar fields together
            # and match the draft expression in snapshot_rows exactly.
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS conversation_sidebar ON conversations(
                    updated DESC, id, title, lead, both, archived, models, reasoning,
                    routing_revision, (draft IS NOT NULL AND draft != '')
                )
            """)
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
            if "patch_save_attempted" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN patch_save_attempted INTEGER NOT NULL DEFAULT 0")
            if "patch_confirmation" not in columns:
                self.db.execute("ALTER TABLE runs ADD COLUMN patch_confirmation TEXT")
            # Even an older writer must retire the preceding confirmation at
            # reservation time, before the Files operation can fail or crash.
            self.db.execute("""
                CREATE TRIGGER IF NOT EXISTS clear_patch_confirmation
                AFTER UPDATE OF patch_save_attempted ON runs
                WHEN NEW.patch_confirmation IS NOT NULL
                BEGIN
                    UPDATE runs SET patch_confirmation=NULL WHERE id=NEW.id;
                END
            """)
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

            # Keep the usage snapshot off table pages containing long objectives.
            self.db.execute("""
                CREATE INDEX IF NOT EXISTS conversation_usage
                ON runs(conversation, provider, parent, source, run_tokens, cost_usd_micros)
            """)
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
            self._index_dashboard_alerts(columns)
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

    def _index_dashboard_alerts(self, columns):
        """Keep the alert limit independent of how many newer runs are archived."""
        if "alert_visible" not in columns:
            self.db.execute("ALTER TABLE runs ADD COLUMN alert_visible INTEGER NOT NULL DEFAULT 0")
            self.db.execute("""
                UPDATE runs SET alert_visible=1
                WHERE status IN ('failure','unknown')
                  AND conversation IN (SELECT id FROM conversations WHERE archived=0)
            """)
        # The constant key leaves the partial index in run rowid order.
        self.db.execute("""
            CREATE INDEX IF NOT EXISTS visible_dashboard_alerts ON runs(alert_visible)
            WHERE alert_visible=1
        """)
        # Keep older writers compatible. Only alert transitions need to
        # maintain the index, including recovery of interrupted turns.
        for operation, event in (("insert", "INSERT"), ("change", "UPDATE OF status, conversation")):
            self.db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS dashboard_alert_{operation}
                AFTER {event} ON runs
                WHEN NEW.status IN ('failure','unknown') OR NEW.alert_visible=1
                BEGIN
                    UPDATE runs SET alert_visible=(
                        COALESCE(NEW.status IN ('failure','unknown'), 0) AND EXISTS (
                            SELECT 1 FROM conversations WHERE id=NEW.conversation AND archived=0
                        )
                    ) WHERE rowid=NEW.rowid;
                END
            """)
        self.db.execute("""
            CREATE TRIGGER IF NOT EXISTS dashboard_alert_archive
            AFTER UPDATE OF archived ON conversations
            WHEN NEW.archived IS NOT OLD.archived
            BEGIN
                UPDATE runs SET alert_visible=(NEW.archived IS 0)
                WHERE conversation=NEW.id AND status IN ('failure','unknown');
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
        self.db.execute(f"""
            CREATE INDEX IF NOT EXISTS run_plan_updates ON messages(run, sequence)
            WHERE {PLAN_FILTER}
        """)
        self.db.execute(f"""
            CREATE INDEX IF NOT EXISTS transcript_plans ON messages(transcript, sequence)
            WHERE {PLAN_FILTER}
        """)
        self.db.execute(f"""
            CREATE INDEX IF NOT EXISTS transcript_diffs ON messages(transcript, sequence)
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
        # Pollers share this connection with provider event transactions.
        # Hold the writer's lock through fetch so a rolled-back status is never visible.
        with self.lock:
            row = self.db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise ValueError("Run no longer exists.")
        return row

    def preference(self, key):
        row = self.db.execute("SELECT value FROM preferences WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def set_preference(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO preferences VALUES (?,?)", (key, value))

    @staticmethod
    def _dashboard_filter_key(view):
        if view not in ("active", "attention", "recent"):
            raise ValueError("Unknown dashboard widget.")
        return f"dashboard_filters.{view}"

    @staticmethod
    def _valid_dashboard_filters(view, provider, activity):
        choices = {
            "active": ("workers", "running", "cancelling"),
            "attention": ("paused", "failure", "unknown", "unsent"),
            "recent": ("active", "idle", "unsent"),
        }
        return (
            isinstance(provider, str)
            and isinstance(activity, str)
            and (not provider or re.fullmatch(r"[a-z][a-z0-9.-]{0,62}", provider) is not None)
            and activity in ("", "waiting", "approval", "question", *choices[view])
        )

    def dashboard_filters(self, view):
        key = self._dashboard_filter_key(view)
        with self.lock, self._nonblocking_transaction():
            value = self.preference(key)
        if not isinstance(value, str):
            return None, None
        provider, separator, activity = value.partition("/")
        if not separator or not self._valid_dashboard_filters(view, provider, activity):
            return None, None
        return provider or None, activity or None

    def save_dashboard_filters(self, view, provider, activity):
        key = self._dashboard_filter_key(view)
        if provider is None:
            provider = ""
        if activity is None:
            activity = ""
        if not self._valid_dashboard_filters(view, provider, activity):
            raise ValueError("Choose valid filters for this widget.")
        with self.lock, self._nonblocking_transaction():
            if provider or activity:
                self.set_preference(key, f"{provider}/{activity}")
            else:
                self.db.execute("DELETE FROM preferences WHERE key=?", (key,))

    def matches_alert(self, cid, run_id, revision):
        with self.lock:
            row = self.db.execute(f"""
                SELECT 1 FROM runs r JOIN conversations c ON c.id=r.conversation
                WHERE r.id=? AND r.conversation=? AND c.archived=0 AND r.status_revision=?
                  AND (r.status IN ('approval','question') OR r.rowid IN ({VISIBLE_ALERTS}))
            """, (run_id, cid, revision)).fetchone()
            return row is not None

    def matches_active_link(self, cid, run_id):
        """Follow a finished run, but never redirect a running-task link to a decision."""
        with self.lock:
            row = self.db.execute("""
                SELECT 1 FROM runs r JOIN conversations c ON c.id=r.conversation
                WHERE r.id=? AND r.conversation=? AND c.archived=0
                  AND r.status NOT IN ('approval','question')
            """, (run_id, cid)).fetchone()
            return row is not None

    def _recent_revision(self, cid):
        with self.lock:
            row = self.db.execute(f"""
                SELECT routing_revision FROM (
                    SELECT id, routing_revision FROM conversations WHERE archived=0 {RECENT_ORDER}
                )
                WHERE id=?
            """, (cid,)).fetchone()
            return row[0] if row is not None else None

    def matches_recent_link(self, cid, routing_revision):
        return self._recent_revision(cid) == routing_revision

    def _check_widget_destination(self, view, cid, run_id):
        if view == "active":
            row = self.db.execute("""
                SELECT r.status FROM runs r JOIN conversations c ON c.id=r.conversation
                WHERE r.id=? AND r.conversation=? AND c.archived=0
            """, (run_id, cid)).fetchone()
            if row is None or row["status"] not in LIVE:
                raise ValueError("The task is no longer active. Select a current row.")
            if row["status"] in ("approval", "question"):
                raise ValueError("The task now needs attention. Select the request to open it.")
        elif view == "recent":
            revision = self._recent_revision(cid)
            if run_id or revision is None:
                raise ValueError("The conversation is no longer in Recent. Select a current row.")
            return revision
        else:
            raise ValueError("Unknown dashboard destination.")

    def focus(self, cid, run_id="", *, alert_revision=None, widget=None, recent_revision=None):
        queue_id = uuid.uuid4().hex
        with self.lock, self.db:
            if alert_revision is not None or widget is not None:
                self.db.execute("BEGIN IMMEDIATE")
            if alert_revision is not None:
                if not self.matches_alert(cid, run_id, alert_revision):
                    raise ValueError("This alert changed. Select a current row.")
                self.set_preference("focus_alert", str(alert_revision))
            else:
                self.db.execute("DELETE FROM preferences WHERE key='focus_alert'")
                if widget is not None:
                    revision = self._check_widget_destination(widget, cid, run_id)
                    if widget == "active":
                        # Legacy writers can replace the link without clearing this marker.
                        self.set_preference("focus_alert", "active:" + queue_id)
                    elif widget == "recent":
                        if recent_revision is not None and revision != recent_revision:
                            raise ValueError("This conversation changed. Select a current row.")
                        # Older readers treat the queue ID as opaque. Older writers
                        # replace it entirely, so their links cannot inherit this scope.
                        queue_id = f"recent:{queue_id}:{revision}"
                else:
                    self.conversation(cid)
                    if run_id and self.run(run_id)["conversation"] != cid:
                        raise ValueError("The task is no longer in this conversation.")
            self.set_preference("focus", cid + ":" + run_id)
            self.set_preference("focus_id", queue_id)

    def _focus_request(self):
        row = self.db.execute("""
            SELECT value, (SELECT value FROM preferences WHERE key='focus_id')
            FROM preferences WHERE key='focus'
        """).fetchone()
        return tuple(row) if row else ("", None)

    def take_focus(self, *, strict=False):
        """Consume the latest queued dashboard link.

        Alert links carry their revision through any deferred UI navigation.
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
                marker = self.preference("focus_alert")
                if marker:
                    self.db.execute("DELETE FROM preferences WHERE key='focus_alert'")
                    if len(destination) != 2:
                        return ""
                    if re.fullmatch(r"active:[0-9a-f]{32}", marker):
                        if marker != f"active:{current[1]}":
                            return destination
                        if not self.matches_active_link(*destination):
                            return ""
                        return ActiveFocus(*destination)
                    if not marker.isdecimal() or len(marker) > 19:
                        return ""
                    if not self.matches_alert(*destination, marker):
                        return ""
                    return AlertFocus(*destination, int(marker))
                if (current[1] or "").startswith("recent:"):
                    token = re.fullmatch(r"recent:[0-9a-f]{32}(?::([0-9]{1,19}))?", current[1])
                    if not token or len(destination) != 2 or destination[1]:
                        return ""
                    # Earlier writers saved no revision. Bind those links at claim time.
                    if token[1] is None:
                        revision = self._recent_revision(destination[0])
                        if revision is None:
                            return ""
                    else:
                        revision = int(token[1])
                        if not self.matches_recent_link(destination[0], revision):
                            return ""
                    return RecentFocus(destination[0], "", revision)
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

    def latest_plan(self, cid):
        """Find the latest Codex plan without loading intervening transcript pages."""
        return self._latest_chat_update(cid, "transcript_plans", PLAN_FILTER)

    def latest_run_plan(self, cid, run_id):
        """Find one turn's latest recorded plan, independent of sibling updates."""
        if not run_id:
            return None
        return self._latest_chat_update(cid, "run_plan_updates", PLAN_FILTER, run_id=run_id)

    def latest_chat_diff(self, cid):
        """An empty update retires the earlier patch even across transcript pages."""
        row = self._latest_chat_update(cid, "transcript_diffs", RUN_DIFF_FILTER)
        if row and row["text"] == "Diff update\n":
            return None
        return row

    def _latest_chat_update(self, cid, index, predicate, *, run_id=None):
        scope = "transcript=?"
        parameters = (cid,)
        if run_id is not None:
            scope = "messages.run=? AND transcript=?"
            parameters = (run_id, cid)
        with self.lock:
            row = self.db.execute(f"""
                SELECT sequence AS first_sequence, run, role, provider, parent, read_only, r.status, {WORKER_NUMBER},
                       CASE WHEN length(text) <= 2000000 THEN text END AS text
                FROM messages INDEXED BY {index} CROSS JOIN runs AS r ON r.id=messages.run
                WHERE {scope} AND r.conversation=messages.transcript
                  AND r.provider='codex' AND {predicate}
                ORDER BY sequence DESC LIMIT 1
            """, parameters).fetchone()
        if row is None:
            return None
        if row["text"] is None:
            raise ValueError("The latest update exceeds the transcript display limit.")
        return dict(row)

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

    def chat_usage(self, cid) -> dict[str, ChatUsage]:
        """Read all retained run totals on demand, outside the recent activity window."""
        totals = {}
        # A local report must neither wait on the chat lock nor see a partial event.
        uri = self._history_path.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as reader:
                rows = reader.execute(f"""
                    SELECT r.provider, r.parent != '' AS worker, r.run_tokens, r.cost_usd_micros, {UNSENT_FLAG}
                    FROM runs AS r WHERE r.conversation=?
                """, (cid,))
                # Valid individual counters can overflow SQLite SUM.
                for provider, worker, tokens, cost, unsent in rows:
                    if unsent:
                        continue
                    if provider not in totals:
                        totals[provider] = ChatUsage()
                    totals[provider].include(worker, tokens, cost)
        except sqlite3.OperationalError as error:
            if str(error) == "database is locked":
                raise ValueError("History is busy. Reopen Chat usage in a moment.") from error
            raise
        return totals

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

        with self._nonblocking_transaction():
            yield

    @contextmanager
    def _nonblocking_transaction(self):
        """Fail promptly on contention, including commit. Caller holds the history lock."""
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

    def search_messages(self, query, cancelled=None, *, conversation=None, before=None, kind=None):
        """Find literal text in local messages, newest first, using a bounded read-only connection.

        The optional event lets a caller abandon the query. Results cover archived and
        open chats unless scoped to one conversation. Assistant fragments are joined for matching only when they would
        be contiguous in that conversation's transcript.
        """
        validate_search_query(query)
        if kind is not None and kind not in SEARCH_KINDS:
            raise ValueError("Choose a supported message type.")
        # Searching in reverse finds the latest ending occurrence, including overlaps.
        pattern = re.compile(re.escape(query[::-1]), re.IGNORECASE)
        deadline = time.monotonic() + SEARCH_SECONDS
        hits = []
        has_older = False
        scan_limited = False
        scanned = 0
        continuations = {}
        pending_chats = None

        def cancelled_or_expired():
            return (cancelled is not None and cancelled.is_set()) or time.monotonic() >= deadline

        boundary_rows = 0
        boundary_size = 0

        def reply_boundary(search, cid, run):
            # Only a contiguous reply crossing this cursor can repeat a hit.
            # Bound its lookahead separately from the older page.
            nonlocal boundary_rows, boundary_size
            newer = search.execute("""
                SELECT role, run, text FROM messages INDEXED BY transcript_page
                WHERE transcript=? AND sequence>=? ORDER BY sequence
            """, (cid, before))
            prefix = ""
            tail = ""
            overlap = len(query) - 1
            for part in newer:
                if part["role"] != "assistant" or part["run"] != run:
                    break
                text = part["text"]
                boundary_rows += 1
                boundary_size += len(text)
                if boundary_rows > SEARCH_ROWS or boundary_size > SEARCH_CHARACTERS or cancelled_or_expired():
                    return None
                candidate = tail + text
                if pattern.search(candidate[::-1]):
                    return run, (), True
                if overlap:
                    prefix += text[:overlap - len(prefix)]
                    tail = candidate[-overlap:]
            # A match ending in the prefix belongs to the newer page.
            parts = ((before, prefix, len(prefix)),) if prefix else ()
            return run, parts, False

        uri = self._history_path.resolve().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as search:
                search.set_progress_handler(cancelled_or_expired, 1000)
                search.row_factory = sqlite3.Row
                columns = f"""
                    sequence, run, role, text, conversation, title, archived,
                    r.provider, r.source, r.read_only, {WORKER_NUMBER}
                """
                # Seek below the cursor before applying the page's scan budget.
                conditions = []
                parameters = []
                if conversation is not None:
                    conditions.append("transcript=? AND r.conversation=messages.transcript")
                    parameters.append(conversation)
                if before is not None:
                    conditions.append("sequence < ?")
                    parameters.append(before)
                where = " WHERE " + " AND ".join(conditions) if conditions else ""
                rows = search.execute(f"""
                    SELECT {columns}
                    FROM messages
                    CROSS JOIN runs AS r ON r.id=messages.run
                    CROSS JOIN conversations ON conversations.id=r.conversation
                """ + where + " ORDER BY sequence DESC LIMIT ?", (*parameters, SEARCH_ROWS + 1))
                seen_chats = set()
                for index, row in enumerate(rows):
                    if has_older:
                        # Older rows can only displace a hit by completing
                        # a split reply that ends above the page cutoff.
                        if pending_chats is None:
                            pending_chats = {
                                chat for chat, (_, parts, _) in continuations.items()
                                if parts and parts[-1][0] > hits[0][0]
                            }
                        if not pending_chats:
                            break
                    scanned += len(row["text"])
                    if index == SEARCH_ROWS or scanned > SEARCH_CHARACTERS or cancelled_or_expired():
                        scan_limited = True
                        break

                    cid = row["conversation"]
                    if before is not None and cid not in seen_chats:
                        seen_chats.add(cid)
                        if row["role"] == "assistant":
                            boundary = reply_boundary(search, cid, row["run"])
                            if boundary is None:
                                scan_limited = True
                                break
                            continuations[cid] = boundary
                    if pending_chats is not None:
                        if cid not in pending_chats:
                            continue
                        pending_chats.remove(cid)
                    if kind is not None and not _matches_message_kind(row, kind):
                        # Hidden messages still separate replies and consume the scan budget.
                        continuations.pop(cid, None)
                        continue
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
                                    provider=row["provider"], role=row["role"], source=row["source"],
                                    read_only=bool(row["read_only"]), worker_number=row["worker_number"],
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
                        if pending_chats is not None and next_prefix and next_prefix[-1][0] > hits[0][0]:
                            pending_chats.add(cid)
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
                       CASE WHEN role='user' AND parent!='' THEN EXISTS (
                           SELECT 1 FROM messages AS earlier INDEXED BY run_messages
                           WHERE earlier.run=r.id AND earlier.sequence<messages.sequence AND earlier.role='user'
                       ) END AS worker_steering,
                       CASE WHEN r.provider='codex' AND {RUN_DIFF_FILTER} THEN
                           CASE WHEN EXISTS (
                               SELECT 1 FROM messages AS newer INDEXED BY run_diff_updates
                               WHERE newer.run=r.id AND newer.sequence>messages.sequence
                                 AND {RUN_DIFF_FILTER}
                           ) THEN 'superseded' ELSE r.status END
                       END AS diff_status,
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
                if not message.get("worker_steering"):
                    del message["worker_steering"]
                if message["diff_status"] is None:
                    del message["diff_status"]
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

    def snapshot_rows(self, *, draft_targets=None):
        if draft_targets is None:
            run_fields = "r.*"
            rows = self.db.execute("SELECT * FROM conversations ORDER BY updated DESC, rowid ASC")
        else:
            # Activity displays worker objectives. Lead prompts come from
            # the selected transcript or a separate prompt lookup.
            run_fields = """
                r.id, r.conversation, r.provider, r.status, r.parent,
                CASE WHEN r.parent != '' THEN r.objective END AS objective,
                r.approval_id, r.approval_text, r.input, r.output, r.cached_input,
                r.reasoning_output, r.cost_usd_micros, r.run_tokens, r.context_window,
                r.detached_review, r.status_revision, r.worker_proposal_end,
                r.patch_save_attempted, r.patch_confirmation, r.source, r.read_only,
                r.requested_model, r.requested_reasoning, r.alert_visible
            """
            # Keep the current draft in case switching fails. If the current
            # chat disappeared, match the first open row chosen by _latest_thread.
            rows = self.db.execute("""
                SELECT id, title, updated, lead, both, archived, models, reasoning, routing_revision,
                       draft IS NOT NULL AND draft != '' AS has_draft,
                       CASE WHEN rowid = COALESCE(
                           (SELECT rowid FROM conversations WHERE id=?),
                           (SELECT rowid FROM conversations WHERE archived=0
                            ORDER BY updated DESC, rowid ASC LIMIT 1)
                       ) OR id=? THEN COALESCE(draft, '') END AS draft
                FROM conversations ORDER BY updated DESC, rowid ASC
            """, draft_targets)
        conversations = []
        for row in rows:
            item = dict(row)
            item["has_draft"] = bool(item.get("has_draft", item["draft"]))
            if draft_targets is not None and item["draft"] is None:
                del item["draft"]
            item["both"] = bool(item["both"])
            item["archived"] = bool(item["archived"])
            conversations.append(item)
        runs = self.db.execute(f"""
            SELECT {run_fields}, {WORKER_NUMBER} FROM runs AS r
            WHERE status IN ('running','approval','question','cancelling')
               OR rowid IN (
                    SELECT rowid FROM runs
                    WHERE status NOT IN ('running','approval','question','cancelling')
                    ORDER BY rowid DESC LIMIT 100
               )
            ORDER BY status IN ('running','approval','question','cancelling') DESC, rowid DESC
        """)
        return conversations, [dict(row) for row in runs]

    def _recent_dashboard_rows(self, show_titles):
        # Limit the chats before looking up each latest task. The conversation
        # remains the link target, even when the latest task changes.
        fields = "id, lead, updated, title" if show_titles else "id, lead, updated"
        rows = self.db.execute(f"""
            WITH recent AS (
                SELECT rowid AS position, routing_revision, {fields}
                FROM conversations WHERE archived=0 {RECENT_ORDER}
            ), activity AS (
                SELECT conversation, COUNT(*) AS active_count,
                       SUM(status='approval') AS approval_count,
                       SUM(status='question') AS question_count
                FROM runs WHERE status IN ('running','approval','question','cancelling')
                GROUP BY conversation
            )
            SELECT c.*, COALESCE(a.active_count, 0) AS active_count,
                   COALESCE(a.approval_count, 0) AS approval_count,
                   COALESCE(a.question_count, 0) AS question_count,
                   r.provider, r.status, {UNSENT_FLAG}, r.input, r.output, r.run_tokens,
                   r.cached_input, r.reasoning_output, r.context_window, r.cost_usd_micros,
                   {WORKER_NUMBER}, {WORKER_OUTCOMES}
            FROM recent AS c
            LEFT JOIN activity AS a ON a.conversation=c.id
            LEFT JOIN runs AS r ON r.rowid=(
                SELECT rowid FROM runs WHERE conversation=c.id ORDER BY rowid DESC LIMIT 1
            )
            ORDER BY c.updated DESC, c.position DESC
        """)
        conversations = []
        for row in rows:
            latest = dict(row)
            latest.pop("position")
            chat_fields = (
                "id", "lead", "updated", "routing_revision", "active_count", "approval_count", "question_count",
            )
            chat = {key: latest.pop(key) for key in chat_fields}
            chat["waiting_count"] = chat["approval_count"] + chat["question_count"]
            if show_titles:
                chat["title"] = latest.pop("title")
            if latest["status"] is not None:
                _include_worker_counts(latest)
                chat["latest_run"] = latest
            conversations.append(chat)
        return conversations

    def dashboard_rows(self, *, recent, show_titles):
        """Do not load composer, routing, approval or objective text for widgets."""
        if recent:
            return self._recent_dashboard_rows(show_titles), []

        chat_fields = "c.lead, c.updated, c.title" if show_titles else "c.lead, c.updated"
        rows = self.db.execute(f"""
            SELECT r.id, r.conversation, r.provider, r.parent, r.status, r.status_revision,
                   {UNSENT_FLAG},
                   (r.status IN ('failure','unknown') AND r.id IS {WORKSPACE_WRITER})
                       OR (r.status='success' AND r.id IS {FILE_EDIT_SOURCE}) AS writes_paused,
                   r.input, r.output, r.run_tokens, r.cached_input, r.reasoning_output,
                   r.context_window, r.cost_usd_micros, {WORKER_NUMBER}, {chat_fields},
                   {WORKER_OUTCOMES}
            FROM runs AS r
            JOIN conversations AS c ON c.id=r.conversation
            WHERE c.archived=0 AND (
                r.status IN ('running','approval','question','cancelling')
                OR r.rowid IN ({VISIBLE_ALERTS})
            )
            ORDER BY r.status IN ('running','approval','question','cancelling') DESC,
                     writes_paused DESC, r.rowid DESC
        """)
        # Read each task and its conversation from the same SQLite snapshot.
        # Idle chats need no activity rows, even when titles are enabled.
        conversations = {}
        runs = []
        for row in rows:
            run = dict(row)
            _include_worker_counts(run)
            cid = run["conversation"]
            chat = {"id": cid, "lead": run.pop("lead"), "updated": run.pop("updated")}
            if show_titles:
                chat["title"] = run.pop("title")
            conversations[cid] = chat
            runs.append(run)
        return list(conversations.values()), runs
