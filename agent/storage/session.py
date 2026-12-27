"""Session metadata lives in SQLite; session directories hold image and report files."""
import json
import os
import shutil
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .database import Database
from .event_log import EventLog
from .images import ImageStore
from ..enterprise.settings import is_guest_owner


@dataclass(frozen=True)
class Session:
    id: str
    directory: Path
    events: EventLog
    images: ImageStore

    @property
    def workspace(self) -> Path:
        return self.directory / "workspace"


class SessionStore:
    def __init__(self, root: Path, *, issuer: str | None = None):
        root = root.resolve()
        self.root = root / 'sessions'
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = Database(root / 'chat_ai.sqlite3')
        self.issuer = issuer
        self._event_indexes: dict[str, dict] = {}
        try:
            with self.database.connect(write=issuer is not None) as connection:
                has_installation = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='enterprise_installation'"
                ).fetchone()
                bound = (connection.execute('SELECT issuer FROM enterprise_installation').fetchone()
                         if has_installation else None)
                if bound and bound['issuer'] != issuer:
                    raise RuntimeError('Enterprise storage requires its original OIDC issuer and enterprise mode')
                if issuer and not bound:
                    if connection.execute('SELECT 1 FROM sessions LIMIT 1').fetchone():
                        raise RuntimeError('Enterprise mode requires separate empty storage; no implicit adoption')
                    connection.execute('''CREATE TABLE IF NOT EXISTS enterprise_installation (
                        singleton INTEGER PRIMARY KEY CHECK (singleton=1), issuer TEXT NOT NULL)''')
                    connection.execute('INSERT INTO enterprise_installation VALUES (1, ?)', (issuer,))
            with self.database.connect() as connection:
                sessions = connection.execute("SELECT id, json_extract(metadata, '$.owner_id') AS owner FROM sessions").fetchall()
            # Guest identities do not survive restart. An interrupted erasure
            # may already have removed their journals; the startup sweep retries.
            sessions = [row for row in sessions if not issuer or not is_guest_owner(row['owner'])]
            for row in sessions:
                journal = self.root / row['id'] / 'events.jsonl'
                if not journal.is_file():
                    raise FileNotFoundError(f'No event journal: {journal}; restore the session from a JSONL backup')
            # All journals exist; recover any streaming summary lag and validate history.
            for row in sessions:
                self.open(row['id']).events.repair_summary()
        except BaseException:
            self.database.close()
            raise

    def create(self, on_event: Callable[[dict[str, Any]], None] | None = None, **metadata: Any) -> Session:
        session_id = uuid.uuid4().hex
        created = datetime.now(timezone.utc)
        parent, title = metadata.pop('parent_session_id', None), metadata.pop('title', None)
        directory = self.root / session_id
        directory.mkdir()
        try:
            journal = directory / 'events.jsonl'
            with journal.open('xb') as file:
                file.flush()
                os.fsync(file.fileno())
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            with self.database.connect(write=True) as connection:
                if self.issuer:
                    owner = metadata.get('owner_id')
                    if parent:
                        owner = self._owner(connection, parent)
                    if not owner:
                        raise ValueError('Enterprise session requires a verified owner')
                    metadata['owner_id'] = owner
                payload = json.dumps(metadata, ensure_ascii=False)
                connection.execute('''INSERT INTO sessions (id, parent_session_id, created_at, updated_at, title, metadata)
                    VALUES (?, ?, ?, ?, ?, ?)''', (session_id, parent, created.isoformat(), created.timestamp(), title, payload))
        except BaseException:
            shutil.rmtree(directory)
            raise
        return self.open(session_id, on_event)

    def path(self, session_id: str) -> Path:
        directory = (self.root / session_id).resolve()
        if directory.parent != self.root or (self.issuer and directory.name != session_id):
            raise FileNotFoundError(session_id)
        with self.database.connect() as connection:
            if connection.execute('SELECT 1 FROM sessions WHERE id=?', (session_id,)).fetchone() is None:
                raise FileNotFoundError(session_id)
        return directory

    def open(self, session_id: str, on_event: Callable[[dict[str, Any]], None] | None = None) -> Session:
        directory = self.path(session_id)
        return Session(session_id, directory, EventLog(self.database, session_id, directory, on_event,
                       index=self._event_indexes.setdefault(session_id, {})),
                       ImageStore(self.database, session_id, directory))

    def metadata(self, session_id: str) -> dict:
        with self.database.connect() as connection:
            row = connection.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
        if row is None:
            raise FileNotFoundError(session_id)
        result = {**json.loads(row['metadata']), 'id': row['id'], 'createdAt': row['created_at']}
        if row['parent_session_id'] is not None:
            result['parent_session_id'] = row['parent_session_id']
        if row['title'] is not None:
            result['title'] = row['title']
        return result

    @staticmethod
    def _owner(connection, session_id):
        row = connection.execute("SELECT json_extract(metadata, '$.owner_id') FROM sessions WHERE id=?",
                                 (session_id,)).fetchone()
        return row[0] if row else None

    def owns(self, session_id: str, owner_id: str) -> bool:
        with self.database.connect() as connection:
            return bool(owner_id) and self._owner(connection, session_id) == owner_id

    def list_summaries(self, owner_id: str | None = None) -> list[dict]:
        """List the repairable projection; activitySeq is the last visible-output/outcome seq.

        Streaming deltas are batch-projected at durable event boundaries or recovery,
        like event_seq. Neither listing nor metadata/image edits read the journal.
        """
        with self.database.connect() as connection:
            rows = connection.execute('''SELECT id, parent_session_id, COALESCE(NULLIF(title, ''), auto_title) AS title,
                empty, status, activity_seq AS activitySeq, created_at AS createdAt, updated_at AS updatedAt,
                CASE WHEN json_type(metadata, '$.archived') = 'true' THEN 0
                    ELSE json_type(metadata, '$.pinned') = 'true' END AS pinned,
                json_type(metadata, '$.archived') = 'true' AS archived,
                CASE WHEN json_type(metadata, '$.archived') = 'true'
                    AND json_type(metadata, '$.archivedAt') IN ('integer', 'real')
                    THEN json_extract(metadata, '$.archivedAt') END AS archivedAt
                FROM sessions WHERE (? IS NULL OR json_extract(metadata, '$.owner_id') = ?)
                ORDER BY updated_at DESC''', (owner_id, owner_id)).fetchall()
        return [{**dict(row), 'empty': bool(row['empty']),
                 'pinned': bool(row['pinned']), 'archived': bool(row['archived'])} for row in rows]

    def children(self, session_id: str) -> list[str]:
        with self.database.connect() as connection:
            return [row['id'] for row in connection.execute('SELECT id FROM sessions WHERE parent_session_id=?', (session_id,))]

    def guest_sessions(self, owner_id=None):
        if not self.issuer or (owner_id is not None and not is_guest_owner(owner_id)):
            raise ValueError('Guest session storage requires an enterprise guest identity')
        with self.database.connect() as connection:
            rows = connection.execute("""SELECT id, json_extract(metadata, '$.owner_id') AS owner FROM sessions
                WHERE json_extract(metadata, '$.owner_id') GLOB 'guest:*'
                AND (? IS NULL OR json_extract(metadata, '$.owner_id') = ?)
                ORDER BY parent_session_id IS NULL""", (owner_id, owner_id))
            return {row['id']: row['owner'] for row in rows}

    def erase_guest(self, session_id, owner_id):
        if not self.issuer or not is_guest_owner(owner_id) or not self.owns(session_id, owner_id):
            raise FileNotFoundError(session_id)
        directory = self.path(session_id)
        if directory.is_dir():
            shutil.rmtree(directory)
        elif directory.exists():
            raise ValueError('Invalid guest session directory')
        # Keep the owner row as a durable cleanup handle until file removal
        # succeeds, including across a crash between these two operations.
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        with self.database.connect(write=True) as connection:
            connection.execute('DELETE FROM sessions WHERE id=?', (session_id,))
        self._event_indexes.pop(session_id, None)

    def delete(self, session_id: str, *, children: Sequence[str] = ()) -> None:
        identifiers = [*children, session_id]
        directories = [self.path(identifier) for identifier in identifiers]
        with self.database.connect(write=True) as connection:
            connection.executemany('DELETE FROM sessions WHERE id=?', [(identifier,) for identifier in identifiers])
        for directory in directories:
            shutil.rmtree(directory, ignore_errors=False)
        for identifier in identifiers:
            self._event_indexes.pop(identifier, None)

    @staticmethod
    def _validate_title(title: str) -> str:
        title = title.strip()
        if not title or len(title) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in title):
            raise ValueError('会话名称需要 1–80 个字符，不能包含换行或控制字符')
        return title

    def update(self, session_id: str, **changes: Any) -> dict:
        """Atomically update user-facing main-session properties without changing recency."""
        if not changes or changes.keys() - {'title', 'pinned', 'archived'}:
            raise ValueError('需要提供 title、pinned 或 archived')
        if 'title' in changes:
            changes['title'] = self._validate_title(changes['title'])
        for key in ('pinned', 'archived'):
            if key in changes and type(changes[key]) is not bool:
                raise ValueError(f'{key} 必须是布尔值')
        with self.database.connect(write=True) as connection:
            row = connection.execute(
                'SELECT parent_session_id, metadata FROM sessions WHERE id=?', (session_id,)).fetchone()
            if row is None:
                raise FileNotFoundError(session_id)
            if row['parent_session_id'] is not None:
                raise ValueError('只能修改主会话的名称、置顶或归档状态')
            metadata = json.loads(row['metadata'])
            was_archived = metadata.get('archived') is True
            if 'archived' in changes:
                archived_at = metadata.get('archivedAt') if was_archived and changes['archived'] else None
                if type(archived_at) not in (int, float):
                    archived_at = None
                if changes['archived'] and not was_archived:
                    archived_at = datetime.now(timezone.utc).timestamp()
                changes['archivedAt'] = archived_at
            # Archived final state wins; unarchiving must not restore a stale legacy pin.
            if was_archived:
                changes.setdefault('pinned', False)
            if changes.get('archived', was_archived):
                changes['pinned'] = False
            metadata.update({key: value for key, value in changes.items() if key != 'title'})
            connection.execute('UPDATE sessions SET metadata=? WHERE id=?',
                               (json.dumps(metadata, ensure_ascii=False), session_id))
            if 'title' in changes:
                connection.execute('UPDATE sessions SET title=? WHERE id=?', (changes['title'], session_id))
        return changes

    def read_monitor(self, session_id: str) -> dict:
        with self.database.connect() as connection:
            row = connection.execute('SELECT cursor, resources FROM monitors WHERE session_id=?', (session_id,)).fetchone()
        return {'cursor': row['cursor'], 'resources': json.loads(row['resources'])} if row else {}

    def save_monitor(self, session_id: str, cursor: int, resources: dict) -> bool:
        payload = json.dumps(resources, ensure_ascii=False)
        with self.database.connect(write=True) as connection:
            return bool(connection.execute('''INSERT INTO monitors VALUES (?, ?, ?) ON CONFLICT(session_id)
                DO UPDATE SET cursor=excluded.cursor, resources=excluded.resources
                WHERE monitors.cursor < excluded.cursor''', (session_id, cursor, payload)).rowcount)
