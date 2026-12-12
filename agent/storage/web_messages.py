"""Durable, session-local idempotency receipts for normal web sends.

Acceptance is at most once, not a guarantee of execution. Commit the receipt
before enqueueing in the in-memory worker. If a process exits before a durable
turn.started, the receipt remains but the attempt is interrupted, not replayed:
turn setup can already have applied durable guidance or mailbox events. If a
started turn is interrupted by restart, its history remains; it is not resumed.
"""

import hashlib
import json
from sqlite3 import Connection, Row

from .database import Database


def message_fingerprint(content: str, images: list[str], files: list[str]) -> str:
    # Exact input (including attachment order), not the resolved attachment paths.
    payload = json.dumps([content, images, files], separators=(',', ':'), ensure_ascii=True)
    return hashlib.sha256(payload.encode('ascii')).hexdigest()


class WebMessageReceipts:
    def __init__(self, database: Database, session_id: str):
        self.database = database
        self.session_id = session_id

    def _find(self, db: Connection, identifier: str) -> Row | None:
        return db.execute('''SELECT fingerprint, started_seq, event_seq
            FROM web_message_receipts JOIN sessions ON sessions.id=session_id
            WHERE session_id=? AND client_message_id=?''', (self.session_id, identifier)).fetchone()

    def find(self, identifier: str) -> Row | None:
        with self.database.connect() as db:
            return self._find(db, identifier)

    def reserve(self, identifier: str, fingerprint: str) -> Row | None:
        """Commit a new receipt, or return the existing one without changing it."""
        with self.database.connect(write=True) as db:
            if not db.execute('''INSERT INTO web_message_receipts (session_id, client_message_id, fingerprint)
                VALUES (?, ?, ?) ON CONFLICT(session_id, client_message_id) DO NOTHING''',
                              (self.session_id, identifier, fingerprint)).rowcount:
                return self._find(db, identifier)
