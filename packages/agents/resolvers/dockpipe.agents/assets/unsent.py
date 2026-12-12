"""Persist only host-confirmed non-delivery when history cannot commit."""

from contextlib import closing
import sqlite3


class UnsentJournal:
    """Independent of history's SQLite lock, with one receipt per failed run."""

    def __init__(self, state):
        self.path = state / "unsent.sqlite3"

    def record(self, rid, status, stopped):
        # No prompts, attachments, provider messages or paths in this file.
        with closing(sqlite3.connect(self.path, timeout=0)) as receipts, receipts:
            receipts.execute("""
                CREATE TABLE IF NOT EXISTS unsent (
                    run TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('failure','cancelled','unknown')),
                    stopped INTEGER NOT NULL CHECK(stopped IN (0,1))
                )
            """)
            receipts.execute("INSERT OR REPLACE INTO unsent VALUES (?,?,?)", (rid, status, stopped))

    def discard(self, rid):
        with closing(sqlite3.connect(self.path, timeout=0)) as receipts, receipts:
            receipts.execute("DELETE FROM unsent WHERE run=?", (rid,))

    def reconcile(self, history):
        # Only the new owner calls this, after interrupted runs become unknown.
        # Commit history before deleting receipts. Replaying after a crash is
        # harmless because only unknown, unclassified runs are eligible.
        if not self.path.exists():
            with history.db:
                history.db.execute("DELETE FROM pending_drafts")
            return
        with closing(sqlite3.connect(self.path, timeout=0)) as receipts, receipts:
            with history.db:
                for rid, status, stopped in receipts.execute("SELECT run, status, stopped FROM unsent"):
                    if status not in ("failure", "cancelled", "unknown"):
                        continue
                    result = history.db.execute("""
                        UPDATE runs SET status=?, source='unsent_' || source
                        WHERE id=? AND status='unknown' AND source IN ('prompt','summary')
                    """, (status, rid))
                    if not result.rowcount:
                        continue
                    if stopped == 1 and status != "unknown":
                        history._release_writer(rid)
                    history.append(rid, "system", "Recovered after restart. This prompt was not sent.")
                history.db.execute("""
                    UPDATE conversations SET draft=(
                        SELECT first.objective FROM pending_drafts AS batch
                        JOIN runs AS first ON first.id=batch.first_run
                        WHERE batch.conversation=conversations.id
                    )
                    WHERE draft='' AND id IN (
                        SELECT batch.conversation FROM pending_drafts AS batch
                        JOIN runs AS first ON first.id=batch.first_run
                        LEFT JOIN runs AS second ON second.id=batch.second_run
                        WHERE first.conversation=batch.conversation AND first.source='unsent_prompt'
                          AND (batch.second_run IS NULL OR (
                              second.conversation=batch.conversation AND second.source='unsent_prompt'
                          ))
                    )
                """)
                history.db.execute("DELETE FROM pending_drafts")
            receipts.execute("DELETE FROM unsent")
