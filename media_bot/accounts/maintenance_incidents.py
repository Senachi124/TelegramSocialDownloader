"""Track confirmed account login problems and notify the configured Grok routine."""
import http.client
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import urlsplit

from .. import core
from . import login_health

MAX_ATTEMPTS = 4
INTERVAL = 30


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS maintenance_accounts(
        platform TEXT NOT NULL, account_key TEXT NOT NULL, revision INTEGER NOT NULL, observed REAL NOT NULL,
        event_id TEXT UNIQUE, opened REAL, delivery TEXT, attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt REAL NOT NULL DEFAULT 0, PRIMARY KEY(platform, account_key))""")
    db.execute("""CREATE TABLE IF NOT EXISTS maintenance_history(
        event_id TEXT PRIMARY KEY, platform TEXT NOT NULL, opened REAL NOT NULL,
        closed REAL NOT NULL, delivery TEXT NOT NULL)""")


def _archive(db, event_id, closed):
    db.execute("""INSERT OR IGNORE INTO maintenance_history(event_id,platform,opened,closed,delivery)
                  SELECT event_id,platform,opened,?,delivery FROM maintenance_accounts WHERE event_id=?""",
               (closed, event_id))
    db.execute("""DELETE FROM maintenance_history WHERE event_id IN
                  (SELECT event_id FROM maintenance_history ORDER BY closed DESC,event_id LIMIT -1 OFFSET 100)""")


def _observe(db, platform, key, revision, observed, needs_login):
    row = db.execute('SELECT * FROM maintenance_accounts WHERE platform=? AND account_key=?',
                     (platform, key)).fetchone()
    if row:
        current, previous = (revision, observed), (row['revision'], row['observed'])
        if current < previous:
            return
        if bool(row['event_id']) == needs_login:
            if current != previous:
                db.execute('UPDATE maintenance_accounts SET revision=?, observed=? WHERE platform=? AND account_key=?',
                           (revision, observed, platform, key))
            return
    if row and row['event_id']:
        _archive(db, row['event_id'], observed)
    event_id = secrets.token_hex(16) if needs_login else None
    db.execute("""INSERT OR REPLACE INTO maintenance_accounts
                  (platform,account_key,revision,observed,event_id,opened,delivery) VALUES (?,?,?,?,?,?,?)""",
               (platform, key, revision, observed, event_id, observed if needs_login else None,
                'pending' if needs_login else None))
    if needs_login:
        db.execute("INSERT INTO admin_errors(observed,source,reason) VALUES (?,?,'session_login_required')",
                   (observed, platform + '_session'))


def active():
    """Public incident fields only. The caller must authenticate the viewer."""
    with core.db() as db:
        rows = db.execute("""SELECT event_id AS id,platform,opened,delivery AS notification
                             FROM maintenance_accounts WHERE event_id IS NOT NULL ORDER BY opened DESC""")
        return [dict(row) for row in rows]


def recent(limit=10):
    with core.db() as db:
        rows = db.execute("""SELECT event_id AS id,platform,opened,NULL AS closed,delivery AS notification
                             FROM maintenance_accounts WHERE event_id IS NOT NULL
                             UNION ALL SELECT event_id,platform,opened,closed,delivery FROM maintenance_history
                             ORDER BY opened DESC,id LIMIT ?""", (max(0, min(100, limit)),))
        return [dict(row) for row in rows]


def _sync_accounts(db, pools, checks, fetched):
    # The broker's per-account report is authoritative for downloads and survives a worker restart.
    current = {}
    for platform in login_health.PLATFORMS:
        for item in pools[platform]['items']:
            if not item['enabled'] or not (item['cookie_set'] or item.get('browser_profile')):
                continue
            key = core.digest(item['id'])
            current[platform, key] = item['revision']
            check = checks.get((platform, item['id'], item['revision']))
            failed = check['login_failed_at'] if check else 0
            verified = check['verified_at'] if check else 0
            expires = item.get('auth_cookie_expires_at') if platform == 'youtube' else None
            expired_at = expires if expires and 0 < expires <= fetched else 0
            blocked = item['last_result'] == 'auth_required'
            if blocked or expired_at or failed or verified:
                observed = max(item['last_result_at'] if blocked else 0, expired_at, failed, verified)
                _observe(db, platform, key, item['revision'], observed, bool(blocked or expired_at or failed > verified))
    for row in db.execute('SELECT platform,account_key,observed,event_id FROM maintenance_accounts').fetchall():
        key = (row['platform'], row['account_key'])
        if key not in current and row['observed'] <= fetched:
            if row['event_id']:
                _archive(db, row['event_id'], fetched)
            db.execute('DELETE FROM maintenance_accounts WHERE platform=? AND account_key=?', key)
    return current


def _webhook():
    url = os.environ.get('MEDIA_BOT_GROK_ROUTINE_URL', '')
    token_file = os.environ.get('MEDIA_BOT_GROK_ROUTINE_TOKEN_FILE', '')
    if not url and not token_file:
        return None
    parts = urlsplit(url)
    path = Path(token_file)
    if (parts.scheme != 'https' or not parts.hostname or parts.username is not None or parts.password is not None
            or parts.fragment or not path.is_absolute()):
        raise ValueError('Invalid maintenance webhook configuration')
    with path.open('rb') as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name == 'posix' and mode & 0o027):
            raise ValueError('A private webhook token file is required')
        token = stream.read(4097).rstrip(b'\r\n')
    if not re.fullmatch(rb'[\x21-\x7e]{1,4096}', token):
        raise ValueError('Invalid maintenance webhook token')
    return parts, token.decode('ascii')


def _send(configured, event):
    url, token = configured
    target = url.path or '/'
    if url.query:
        target += '?' + url.query
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=5)
    try:
        connection.request('POST', target, json.dumps(event).encode('ascii'),
                           {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        # Only 200 means this Grok Bot routine accepted the event. Never follow redirects.
        return connection.getresponse().status
    finally:
        connection.close()


def _claim(db, current, now):
    for row in db.execute("""SELECT * FROM maintenance_accounts WHERE event_id IS NOT NULL
                             AND delivery IN ('pending','sending') AND next_attempt<=?
                             ORDER BY next_attempt,opened""", (now,)).fetchall():
        event_id = row['event_id']
        if current.get((row['platform'], row['account_key'])) != row['revision']:
            continue
        if row['attempts'] >= MAX_ATTEMPTS:
            db.execute("UPDATE maintenance_accounts SET delivery='failed' WHERE event_id=?", (event_id,))
            continue
        attempt = row['attempts'] + 1
        db.execute("""UPDATE maintenance_accounts SET delivery='sending', attempts=?,next_attempt=?
                      WHERE event_id=?""", (attempt, now + 60 * 2**(attempt-1), event_id))
        return {'event_id': event_id, 'platform': row['platform'], 'reason': 'login_required'}, attempt


def tick():
    now = time.time()
    pools = core.rpc(core.SECRET_SOCKET, '/accounts')
    checks = login_health.observations()
    current = core.retry_write(lambda db: _sync_accounts(db, pools, checks, now))
    configured = _webhook()
    if not configured:
        return
    claimed = core.retry_write(lambda db: _claim(db, current, now))
    if not claimed:
        return
    event, attempt = claimed
    try:
        code = _send(configured, event)
    except (ValueError, OSError, http.client.HTTPException):
        code = None
    if code == 200:
        state = 'accepted'
    elif attempt >= MAX_ATTEMPTS or (code is not None and code < 500 and code not in (408, 429)):
        state = 'failed'
    else:
        state = 'pending'
    core.retry_write(lambda db: db.execute("""UPDATE maintenance_accounts SET delivery=?
                            WHERE event_id=? AND attempts=?""", (state, event['event_id'], attempt)))


def run(stop):
    while not stop.is_set():
        try:
            tick()
        except Exception as error:
            logging.getLogger(__name__).warning('Maintenance notification delayed (%s)', type(error).__name__)
        stop.wait(INTERVAL)
