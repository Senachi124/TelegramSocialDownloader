"""Owner-approved devices for the Instagram and YouTube maintenance console."""
import hashlib
import hmac
import os
import re
import secrets
import time

from ... import core as c

PLATFORMS = ('instagram', 'youtube')
PAIR_SECONDS = 600
DEVICE_SECONDS = 90 * 86400
SESSION_SECONDS = 3 * 86400
DEVICE_COOKIE = 'mb_maintenance_device'
SESSION_COOKIE = 'mb_maintenance_session'


def paired_access_enabled():
    return os.environ.get('MEDIA_BOT_MAINTENANCE_PAIRED_ACCESS', '1').strip() == '1'


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS maintenance_devices(
        digest TEXT PRIMARY KEY, code_digest TEXT UNIQUE, requested REAL NOT NULL,
        approved REAL, expires REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS maintenance_sessions(
        digest TEXT PRIMARY KEY, device TEXT NOT NULL REFERENCES maintenance_devices(digest)
        ON DELETE CASCADE, csrf TEXT NOT NULL, expires REAL NOT NULL)""")


def pair_code(device_token):
    # Separate domain from the device digest. The confirmation code alone cannot sign in.
    return hmac.digest(device_token.encode('ascii'), b'maintenance-pair-v1', 'sha256').hex()[:12].upper()


def _digest(token):
    if isinstance(token, str) and re.fullmatch('[A-Za-z0-9_-]{43}', token):
        return hashlib.sha256(token.encode('ascii')).hexdigest()
    return ''


def request_device(address):
    now = time.time()
    token = secrets.token_urlsafe(32)
    with c.db() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM maintenance_devices WHERE expires<=?', (now,))
        source = 'maintenance:' + c.digest(address)
        db.execute('DELETE FROM attempts WHERE time<?', (now - 900,))
        if db.execute('SELECT count(*) FROM attempts WHERE address=?', (source,)).fetchone()[0] >= 5:
            raise ValueError('Too many device requests.')
        if db.execute('SELECT count(*) FROM maintenance_devices WHERE approved IS NULL').fetchone()[0] >= 128:
            raise ValueError('Too many pending device requests.')
        db.execute('INSERT INTO maintenance_devices VALUES (?,?,?,NULL,?)',
                   (_digest(token), c.digest(pair_code(token)), now, now + PAIR_SECONDS))
        db.execute('INSERT INTO attempts VALUES (?,?)', (source, now))
    return token


def device(token):
    with c.db() as db:
        return db.execute('SELECT approved,expires FROM maintenance_devices WHERE digest=? AND expires>?',
                          (_digest(token), time.time())).fetchone()


def approve(code):
    normalized = code.replace('-', '').strip().upper()
    if not re.fullmatch('[0-9A-F]{12}', normalized):
        return False
    now = time.time()
    with c.db() as db:
        result = db.execute("""UPDATE maintenance_devices SET approved=?, expires=?, code_digest=NULL
            WHERE code_digest=? AND approved IS NULL AND expires>?""",
            (now, now + DEVICE_SECONDS, c.digest(normalized), now))
        return result.rowcount == 1


def authorized_devices():
    with c.db() as db:
        return db.execute("""SELECT substr(digest,1,24) AS id, approved, expires FROM maintenance_devices
            WHERE approved IS NOT NULL AND expires>? ORDER BY approved DESC""", (time.time(),)).fetchall()


def revoke(device_id):
    if not re.fullmatch('[0-9a-f]{24}', device_id):
        return False
    with c.db() as db:
        return db.execute('DELETE FROM maintenance_devices WHERE substr(digest,1,24)=? AND approved IS NOT NULL',
                          (device_id,)).rowcount == 1


def sign_in(device_token):
    now = time.time()
    token = secrets.token_urlsafe(32)
    with c.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT expires FROM maintenance_devices WHERE digest=?
            AND approved IS NOT NULL AND expires>?""", (_digest(device_token), now)).fetchone()
        if not row:
            return None
        db.execute('DELETE FROM maintenance_sessions WHERE device=? OR expires<=?', (_digest(device_token), now))
        db.execute('INSERT INTO maintenance_sessions VALUES (?,?,?,?)',
                   (_digest(token), _digest(device_token), secrets.token_urlsafe(32), min(row[0], now + SESSION_SECONDS)))
    return token


def session(cookies):
    with c.db() as db:
        return db.execute("""SELECT s.digest, s.csrf FROM maintenance_sessions s
            JOIN maintenance_devices d ON d.digest=s.device WHERE s.digest=? AND s.device=?
            AND d.approved IS NOT NULL AND min(s.expires,d.expires)>?""",
            (_digest(cookies.get(SESSION_COOKIE)), _digest(cookies.get(DEVICE_COOKIE)), time.time())).fetchone()


def sign_out(row):
    with c.db() as db:
        db.execute('DELETE FROM maintenance_sessions WHERE digest=?', (row['digest'],))


def main():
    """Local owner equivalent of the HTTPS approve form; the code arrives on stdin."""
    import argparse
    import getpass
    parser = argparse.ArgumentParser(description='Approve a NotSena maintenance device on this installation.')
    parser.add_argument('action', choices=['approve'])
    parser.parse_args()
    if not paired_access_enabled():
        parser.exit(1, 'This installation uses owner-only maintenance.\n')
    if not (c.DATA / 'state.sqlite3').is_file():
        parser.exit(1, 'Set MEDIA_BOT_DATA to the existing service database directory.\n')
    if not approve(getpass.getpass('Code shown on the intended Grok computer: ')):
        parser.exit(1, 'Pairing request is invalid or expired.\n')
    print('Maintenance device approved.')


if __name__ == '__main__':
    main()
