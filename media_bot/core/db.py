"""SQLite connection management, schema initialization, settings, and retention hook."""
import json
import logging
import os
import sqlite3
import sys
import time
from contextlib import contextmanager

from . import config

_core = sys.modules[__package__]


class Connection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


def db():
    c = sqlite3.connect(_core.DATA / 'state.sqlite3', timeout=15, factory=Connection)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.execute('PRAGMA secure_delete=ON')
    return c


@contextmanager
def db_keeper():
    """Keep WAL attachment alive without holding a cursor or read transaction.

    The worker owns this otherwise idle connection. Normal short transactions
    still use db(); durability and WAL checkpoint settings remain unchanged.
    """
    connection = sqlite3.connect(
        (_core.DATA / 'state.sqlite3').resolve().as_uri() + '?mode=rw',
        uri=True, timeout=15,
    )
    try:
        cursor = connection.execute('SELECT name FROM sqlite_master')
        try:
            cursor.fetchall()
        finally:
            cursor.close()
        yield connection
    finally:
        connection.close()


def is_busy(error):
    code = getattr(error, 'sqlite_errorcode', None)
    return isinstance(error, sqlite3.OperationalError) and (
        (code is not None and code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
        or str(error) in ('database is locked', 'database table is locked'))


def retry_write(callback, max_seconds=120):
    """Retry one DB-only transaction; callback must never perform external I/O.

    A successful callback can run again if commit itself encounters contention.
    Telegram sends, filesystem changes and credential calls must stay outside it.
    """
    deadline = time.monotonic() + max(0, max_seconds)
    while True:
        try:
            with _core.db() as connection:
                connection.execute('BEGIN IMMEDIATE')
                result = callback(connection)
            return result
        except sqlite3.OperationalError as error:
            remaining = deadline - time.monotonic()
            if not is_busy(error) or remaining <= 0:
                raise
            logging.getLogger(__name__).warning('Local database write delayed (%s); retrying', type(error).__name__)
            time.sleep(min(1, remaining))


def update_album_index(db, operation, *args):
    """An incomplete optional index write must not undo a delivery receipt or inbox offset."""
    db.execute('SAVEPOINT album_index')
    try:
        operation(db, *args)
    except Exception as error:
        db.execute('ROLLBACK TO album_index')
        logging.getLogger(__name__).warning('Telegram album index unavailable (%s)', type(error).__name__)
        return False
    finally:
        db.execute('RELEASE album_index')
    return True


def initialize():
    from ..accounts import maintenance_incidents, pool_checks, usage as account_usage
    from ..ai import ask
    from ..telegram import access, bot_ui
    from ..web.admin import maintenance_access
    from . import notifications, retention

    if not _core.DATA.is_dir():
        raise ValueError('Configured data directory is unavailable')
    (_core.DATA / 'media').mkdir(exist_ok=True)
    with _core.db() as c:
        c.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE IF NOT EXISTS account_login_checks(
          platform TEXT NOT NULL, account_id TEXT NOT NULL, revision INTEGER NOT NULL,
          verified_at REAL NOT NULL, login_failed_at REAL NOT NULL, PRIMARY KEY(platform,account_id));
        CREATE TABLE IF NOT EXISTS account_check_requests(
          platform TEXT NOT NULL, account_id TEXT NOT NULL, revision INTEGER NOT NULL,
          state TEXT NOT NULL, requested_at REAL NOT NULL, started_at REAL NOT NULL,
          finished_at REAL NOT NULL, retry_at REAL NOT NULL, PRIMARY KEY(platform,account_id));
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, update_key TEXT UNIQUE, chat INTEGER,
          url TEXT, platform TEXT, mode TEXT, state TEXT, message TEXT DEFAULT '', status_id INTEGER,
          bridge_id TEXT, retry_at REAL DEFAULT 0, created REAL, delivered REAL, cancel INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY,job TEXT REFERENCES jobs(id), path TEXT,
          name TEXT,size INTEGER,state TEXT DEFAULT 'pending', telegram_id TEXT, UNIQUE(job,path));
        CREATE TABLE IF NOT EXISTS batch_requests(job TEXT PRIMARY KEY REFERENCES jobs(id),
          message_id INTEGER);
        CREATE TABLE IF NOT EXISTS batch_items(job TEXT NOT NULL REFERENCES jobs(id), position INTEGER NOT NULL,
          original_url TEXT NOT NULL, url TEXT NOT NULL, platform TEXT NOT NULL, mode TEXT NOT NULL,
          state TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', error_notified INTEGER NOT NULL DEFAULT 0,
          PRIMARY KEY(job,position));
        CREATE TABLE IF NOT EXISTS links(digest TEXT PRIMARY KEY,file INTEGER REFERENCES files(id),expires REAL);
        CREATE TABLE IF NOT EXISTS sessions(digest TEXT PRIMARY KEY,expires REAL,csrf TEXT);
        CREATE TABLE IF NOT EXISTS attempts(address TEXT,time REAL);
        CREATE TABLE IF NOT EXISTS telegram_inbox(id INTEGER PRIMARY KEY,chat INTEGER NOT NULL,
          payload TEXT NOT NULL,received REAL NOT NULL,state TEXT NOT NULL DEFAULT 'pending',
          started REAL,finished REAL);
        CREATE INDEX IF NOT EXISTS telegram_inbox_order ON telegram_inbox(chat,state,id);
        CREATE TABLE IF NOT EXISTS media_budget(platform TEXT,item TEXT,time REAL,PRIMARY KEY(platform,item));
        CREATE INDEX IF NOT EXISTS media_budget_time ON media_budget(platform,time);
        CREATE TABLE IF NOT EXISTS bot_users(id INTEGER PRIMARY KEY,name TEXT NOT NULL DEFAULT '',
          username TEXT NOT NULL DEFAULT '',state TEXT NOT NULL DEFAULT 'pending'
          CHECK(state IN ('owner','approved','pending','rejected','revoked')),
          requested REAL NOT NULL,last_seen REAL NOT NULL,notice_at REAL NOT NULL DEFAULT 0);
        CREATE UNIQUE INDEX IF NOT EXISTS bot_owner ON bot_users(state) WHERE state='owner';
        DROP TABLE IF EXISTS access_events;
        ''')
        # Both the web and worker processes initialize after deployment.
        c.execute('BEGIN IMMEDIATE')
        check_columns = {row[1] for row in c.execute('PRAGMA table_info(account_check_requests)')}
        if 'candidate_profile' not in check_columns:
            c.execute("ALTER TABLE account_check_requests ADD COLUMN candidate_profile TEXT NOT NULL DEFAULT ''")
        if 'profile_diagnostic' not in check_columns:
            c.execute("ALTER TABLE account_check_requests ADD COLUMN profile_diagnostic TEXT NOT NULL DEFAULT '{}'")
        columns = {r[1] for r in c.execute('PRAGMA table_info(jobs)')}
        if 'account_id' not in columns:
            c.execute("ALTER TABLE jobs ADD COLUMN account_id TEXT NOT NULL DEFAULT ''")
        if 'preferences' not in columns:
            c.execute("ALTER TABLE jobs ADD COLUMN preferences TEXT NOT NULL DEFAULT '{}'")
        # jobs.chat remains the requesting user's ID for permissions and preferences.
        for column in ('group_chat_id', 'original_message_id', 'message_thread_id'):
            if column not in columns:
                c.execute(f'ALTER TABLE jobs ADD COLUMN {column} INTEGER')
        columns = {r[1] for r in c.execute('PRAGMA table_info(files)')}
        if 'telegram_media_kind' not in columns:
            c.execute("ALTER TABLE files ADD COLUMN telegram_media_kind TEXT NOT NULL DEFAULT ''")
        if 'force_document' not in columns:
            c.execute('ALTER TABLE files ADD COLUMN force_document INTEGER NOT NULL DEFAULT 0')
        if 'supports_streaming' not in columns:
            c.execute('ALTER TABLE files ADD COLUMN supports_streaming INTEGER NOT NULL DEFAULT 0')
        if 'link_retention_until' not in columns:
            c.execute('ALTER TABLE files ADD COLUMN link_retention_until REAL NOT NULL DEFAULT 0')
        # Older releases used a different name for the digest column.
        if 'token' in {r[1] for r in c.execute('PRAGMA table_info(links)')}:
            c.execute('ALTER TABLE links RENAME COLUMN token TO digest')
        if 'bridge_id' not in {r[1] for r in c.execute('PRAGMA table_info(jobs)')}:
            c.execute('ALTER TABLE jobs ADD COLUMN bridge_id TEXT')
        c.execute('DROP TABLE IF EXISTS translation_album_members')
        c.execute('DROP TABLE IF EXISTS translation_albums')
        c.execute('CREATE TABLE IF NOT EXISTS media_expiry(path TEXT PRIMARY KEY, expires REAL NOT NULL)')
        c.execute("INSERT OR IGNORE INTO settings VALUES ('enabled','true')")
        maintenance_access.initialize(c)
        pool_checks.initialize(c)
        account_usage.initialize(c)
        ask.initialize(c)
        maintenance_incidents.initialize(c)
    if os.environ.get('MEDIA_BOT_ALLOWED_USERS'):
        with _core.db() as connection:
            connection.executemany(
                """INSERT OR IGNORE INTO bot_users(id,state,requested,last_seen)
                   VALUES (?,'approved',?,?)""",
                [(user, time.time(), time.time()) for user in config._allowed_users()],
            )
    owner = os.environ.get('MEDIA_BOT_OWNER_ID')
    if owner:
        with _core.db() as connection:
            current = connection.execute("SELECT id FROM bot_users WHERE state='owner'").fetchone()
        if not current or current['id'] != int(owner):
            access.set_owner(int(owner))
    bot_ui.initialize()
    notifications.initialize()
    retention.migrate()


def get_setting(key, default=None):
    with _core.db() as c:
        row = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def setting(key, value):
    _core.setting_many({key: value})


def setting_many(values):
    """Skip unchanged settings and combine changed values into one transaction."""
    serialized = [(key, json.dumps(value)) for key, value in values.items()]
    if not serialized:
        return
    changed = []
    with _core.db() as connection:
        for key, value in serialized:
            row = connection.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            if row is None or row[0] != value:
                changed.append((key, value))
    if not changed:
        return
    with _core.db() as connection:
        connection.executemany(
            '''INSERT INTO settings(key,value) VALUES (?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value
               WHERE settings.value IS NOT excluded.value''',
            changed,
        )


def cleanup():
    from . import retention
    retention.sweep()
