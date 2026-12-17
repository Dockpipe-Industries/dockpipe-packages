"""Persist only host-confirmed non-delivery when history cannot commit."""

from contextlib import closing, contextmanager
import sqlite3


class UnsentJournal:
    """Independent of history's SQLite lock, with one receipt per failed run."""

    def __init__(self, state):
        self.path = state / "unsent.sqlite3"

    @contextmanager
    def _open(self):
        # An interrupted first write can leave an empty database.
        with closing(sqlite3.connect(self.path, timeout=0)) as receipts, receipts:
            receipts.execute("""
                CREATE TABLE IF NOT EXISTS unsent (
                    run TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('failure','cancelled','unknown')),
                    stopped INTEGER NOT NULL CHECK(stopped IN (0,1))
                )
            """)
            yield receipts

    def record(self, rid, status, stopped):
        # No prompts, attachments, provider messages or paths in this file.
        with self._open() as receipts:
            receipts.execute("INSERT OR REPLACE INTO unsent VALUES (?,?,?)", (rid, status, stopped))

    def discard(self, run_ids):
        if not run_ids:
            return
        try:
            with self._open() as receipts:
                receipts.executemany("DELETE FROM unsent WHERE run=?", ((rid,) for rid in run_ids))
        except sqlite3.Error:
            # History already committed. Stale receipts no longer qualify
            # for recovery and the next owner can prune them.
            pass

    def reconcile(self, history, batches, current_outcomes):
        # A later poll can run alongside new submissions. Never consume the
        # current owner's receipts or a successor draft's guard.
        previous = []
        if self.path.exists():
            with self._open() as receipts:
                previous = [
                    row for row in receipts.execute("SELECT run, status, stopped FROM unsent")
                    if row[0] not in current_outcomes
                ]

        if not previous and not batches:
            return
        with history.event_transaction(True):
            history.db.execute("BEGIN IMMEDIATE")
            for rid, status, stopped in previous:
                if status not in ("failure", "cancelled", "unknown"):
                    continue
                result = history.db.execute("""
                    UPDATE runs SET status=?, source='unsent_' || source
                    WHERE id=? AND status='unknown' AND source IN ('prompt','summary','worker','compact')
                """, (status, rid))
                if not result.rowcount:
                    continue
                if stopped == 1 and status != "unknown":
                    history._release_writer(rid)
                if history.run(rid)["source"] == "unsent_compact":
                    history.append(rid, "system", "Recovered after restart. Compaction was not sent.")
                else:
                    history.append(rid, "system", "Recovered after restart. This prompt was not sent.")

            for cid, first, second in batches:
                guard = history.db.execute("""
                    DELETE FROM pending_drafts
                    WHERE conversation=? AND first_run=? AND second_run IS ?
                """, (cid, first, second))
                if not guard.rowcount:
                    continue
                runs = [history.run(first)]
                if second is not None:
                    runs.append(history.run(second))
                if all(run["conversation"] == cid and run["source"] == "unsent_prompt" for run in runs):
                    history.db.execute("""
                        UPDATE conversations SET draft=? WHERE id=? AND draft=''
                    """, (runs[0]["objective"], cid))

        self.discard([rid for rid, _, _ in previous])
