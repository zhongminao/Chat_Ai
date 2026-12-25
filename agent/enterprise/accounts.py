"""Allowlisted OIDC identities in the existing SQLite transaction boundary."""
from dataclasses import dataclass
import sqlite3
from time import monotonic
from uuid import uuid4

from .settings import valid_subject


class AccountConflict(ValueError):
    pass


@dataclass
class Guest:
    id: str
    deadline: float

    def active(self):
        return self.deadline > monotonic()


class Accounts:
    def __init__(self, database, settings):
        self.database = database
        self.settings = settings
        with database.connect(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS enterprise_accounts (
                id TEXT PRIMARY KEY, subject TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin','member')),
                active INTEGER NOT NULL CHECK (active IN (0,1)),
                generation INTEGER NOT NULL DEFAULT 0)''')
            if 'generation' not in {row['name'] for row in db.execute('PRAGMA table_info(enterprise_accounts)')}:
                db.execute('ALTER TABLE enterprise_accounts ADD COLUMN generation INTEGER NOT NULL DEFAULT 0')
            # Bootstrap once. Restarts never re-enable or elevate an existing account.
            if not db.execute('SELECT 1 FROM enterprise_accounts LIMIT 1').fetchone():
                db.execute('INSERT INTO enterprise_accounts (id,subject,name,role,active) VALUES (?,?,?,?,1)',
                           (uuid4().hex, settings.bootstrap_subject, 'Platform admin', 'admin'))

    @staticmethod
    def _view(row):
        return {**dict(row), 'active': bool(row['active'])}

    def find(self, subject):
        with self.database.connect() as db:
            row = db.execute('SELECT id,name,role,active,generation FROM enterprise_accounts WHERE subject=?', (subject,)).fetchone()
        return self._view(row) if row else None

    def authorized(self, account):
        if guest := account.get('guest'):
            return self.settings.guests and guest.active()
        return self.still_active(account['id'], account['generation'])

    def still_active(self, identifier, generation):
        with self.database.connect() as db:
            return db.execute('SELECT 1 FROM enterprise_accounts WHERE id=? AND active=1 AND generation=?',
                              (identifier, generation)).fetchone() is not None

    def list(self):
        with self.database.connect() as db:
            return [self._view(row) for row in db.execute(
                'SELECT id,name,role,active FROM enterprise_accounts ORDER BY name,id')]

    @staticmethod
    def _require_admin(db, actor_id):
        if not db.execute("SELECT 1 FROM enterprise_accounts WHERE id=? AND active=1 AND role='admin'", (actor_id,)).fetchone():
            raise AccountConflict('Administrator is no longer active')

    def create(self, actor_id, subject, name, role):
        name = name.strip()
        if not valid_subject(subject) or not 1 <= len(name) <= 80 or any(not c.isprintable() for c in name):
            raise ValueError('Invalid OIDC subject or account name')
        identifier = uuid4().hex
        try:
            with self.database.connect(write=True) as db:
                self._require_admin(db, actor_id)
                db.execute('INSERT INTO enterprise_accounts (id,subject,name,role,active) VALUES (?,?,?,?,1)', (identifier, subject, name, role))
        except sqlite3.IntegrityError as exc:
            raise AccountConflict('OIDC subject already registered') from exc
        return {'id': identifier, 'name': name, 'role': role, 'active': True}

    def set_active(self, actor_id, identifier, active):
        with self.database.connect(write=True) as db:
            self._require_admin(db, actor_id)
            row = db.execute('SELECT id,name,role,active FROM enterprise_accounts WHERE id=?', (identifier,)).fetchone()
            if row is None:
                raise FileNotFoundError('Account not found')
            if not active and actor_id == identifier:
                raise AccountConflict('You cannot disable your own account')
            # Disable invalidates already-open streams, even after re-enabling the account.
            db.execute('UPDATE enterprise_accounts SET active=?, generation=generation+? WHERE id=?',
                       (active, row['active'] and not active, identifier))
            return {**self._view(row), 'active': active}
