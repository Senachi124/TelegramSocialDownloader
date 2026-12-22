"""Store revision-bound outcomes of explicit upstream sign-in checks."""
import json
import logging
import sqlite3
import time

from .. import core
from ..browser import protocol as profile_protocol


PLATFORMS = ('instagram', 'youtube')
REQUEST_COOLDOWN = 60
PLATFORM_INTERVAL = 30
MAX_PENDING = 8
MAX_HISTORY = 128
QUEUE_TTL = 10 * 60


def recover_verified(platform, public_item, revision):
    if public_item.get('last_result') != 'auth_required':
        return True
    if public_item['revision'] != revision:
        return False
    reply = core.rpc(core.SECRET_SOCKET, '/recover-login', {
        'platform': platform, 'id': public_item['id'], 'revision': revision,
        'failed_at': public_item['last_result_at'],
    })
    return reply['recovered']


def record(platform, account_id, revision, *, verified, observed=None):
    if platform not in PLATFORMS or type(revision) is not int or revision < 1:
        raise ValueError('Invalid account check')
    if observed is None:
        observed = time.time()
    values = (platform, account_id, revision, observed if verified else 0, 0 if verified else observed)

    def persist(db):
        db.execute("""INSERT INTO account_login_checks(platform,account_id,revision,verified_at,login_failed_at)
                      VALUES (?,?,?,?,?)
                      ON CONFLICT(platform,account_id) DO UPDATE SET
                        revision=excluded.revision,
                        verified_at=MAX(excluded.verified_at,
                          CASE WHEN revision=excluded.revision THEN verified_at ELSE 0 END),
                        login_failed_at=MAX(excluded.login_failed_at,
                          CASE WHEN revision=excluded.revision THEN login_failed_at ELSE 0 END)
                      WHERE excluded.revision >= account_login_checks.revision""", values)

    try:
        core.retry_write(persist, max_seconds=2)
    except sqlite3.Error:
        # A reporting failure must not change the outcome of an existing credential update.
        logging.getLogger(__name__).warning('Could not record the account sign-in check.')


def observations():
    with core.db() as db:
        rows = db.execute('SELECT platform,account_id,revision,verified_at,login_failed_at FROM account_login_checks')
        return {(row['platform'], row['account_id'], row['revision']): row for row in rows}


def _public_request(row):
    public = {key: row[key] or None for key in ('revision', 'state', 'requested_at', 'finished_at', 'retry_at', 'candidate_profile')}
    try:
        public.update(profile_protocol.capture_diagnostic(json.loads(row['profile_diagnostic'])))
    except (ValueError, TypeError):
        pass
    return public


def check_requests():
    with core.db() as db:
        return {(row['platform'], row['account_id']): _public_request(row)
                for row in db.execute('SELECT * FROM account_check_requests')}


def request_check(platform, account_id, *, candidate_profile="", expected_revision=None):
    """Queue a check against one revision of the selected account."""
    if platform not in PLATFORMS or not isinstance(account_id, str) or not 0 < len(account_id) <= 128:
        raise ValueError('Unknown or disabled downloader account.')
    pool = core.rpc(core.SECRET_SOCKET, '/accounts')[platform]
    account = next((row for row in pool['items'] if row['id'] == account_id
                    and ((row['enabled'] and (row['cookie_set'] or row.get('browser_profile') or row.get('pending_profile')))
                         or (candidate_profile and row.get('pending_profile') and not row.get('stored_cookie_set')))), None)
    if not account or (candidate_profile and expected_revision != account["revision"]):
        raise ValueError('Unknown or disabled downloader account.')
    if candidate_profile and (account.get('owned_profile') != candidate_profile or account.get('browser_state') != 'ready'):
        raise ValueError('Verify only this account’s own browser.')
    if candidate_profile and not (account.get('pending_profile') or account.get('browser_profile') == candidate_profile):
        raise ValueError('Save the browser sign-in method before verifying.')
    key = (platform, account_id)
    now = time.time()
    def queue(db):
        old = db.execute('SELECT * FROM account_check_requests WHERE platform=? AND account_id=?', key).fetchone()
        pending = old and old['state'] in ('queued', 'running')
        if pending and old['revision'] == account['revision'] and old['candidate_profile'] and not candidate_profile:
            return _public_request(old)
        if account.get('pending_profile') and not candidate_profile:
            raise ValueError('Choose Verify browser for the selected profile.')
        if platform == 'instagram' and not (candidate_profile or account.get('browser_profile')):
            raise ValueError('Instagram sign-in checks require a browser profile.')
        if old and old['revision'] == account['revision'] and old['candidate_profile'] == candidate_profile and (pending or old['retry_at'] > now):
            return _public_request(old)
        count = db.execute("SELECT count(*) FROM account_check_requests WHERE state IN ('queued','running')").fetchone()[0]
        if not pending and count >= MAX_PENDING:
            raise ValueError('The downloader sign-in check queue is full. Try again shortly.')
        started = old['started_at'] if old else 0
        retry = started + REQUEST_COOLDOWN if started and started + REQUEST_COOLDOWN > now else 0
        db.execute("""INSERT OR REPLACE INTO account_check_requests
                      (platform,account_id,revision,state,requested_at,started_at,finished_at,retry_at,candidate_profile)
                      VALUES (?,?,?,'queued',?,?,0,?,?)""", (*key, account['revision'], now, started, retry, candidate_profile))
        db.execute("""DELETE FROM account_check_requests WHERE rowid IN (
                      SELECT rowid FROM account_check_requests WHERE state NOT IN ('queued','running')
                      ORDER BY requested_at DESC LIMIT -1 OFFSET ?)""", (MAX_HISTORY - MAX_PENDING,))
        return {'revision': account['revision'], 'state': 'queued', 'requested_at': now, 'finished_at': None,
                'retry_at': retry or None, 'candidate_profile': candidate_profile or None}
    return core.retry_write(queue)


def queue_bound_profiles(platform, items):
    """Reuse the host's normal maintenance cadence for currently linked accounts."""
    bound = [item for item in items if item['enabled'] and item.get('browser_profile')]
    if not bound:
        return 0
    history = check_requests()
    # Larger installations rotate through the least recently checked accounts.
    bound.sort(key=lambda item: (history.get((platform, item['id']), {}).get('requested_at') or 0, item['id']))
    queued = 0
    for item in bound:
        try:
            state = request_check(platform, item['id'])['state']
        except ValueError:
            continue  # Full queue or a concurrent owner change.
        queued += int(state in ('queued', 'running'))
    return queued


def _claim(db):
    now = time.time()
    # The process lock is held throughout the probe. Any remaining running row
    # belongs to a process that stopped. Preserve its rate reservation on recovery.
    db.execute("UPDATE account_check_requests SET state='queued' WHERE state='running'")
    db.execute("""UPDATE account_check_requests SET state='cancelled',finished_at=?,retry_at=0
                  WHERE state='queued' AND requested_at < ?""", (now, now - QUEUE_TTL))
    row = db.execute("""SELECT q.* FROM account_check_requests q WHERE q.state='queued' AND q.retry_at<=?
                        AND NOT EXISTS (SELECT 1 FROM account_check_requests recent
                            WHERE recent.platform=q.platform AND recent.started_at>?)
                        ORDER BY q.requested_at,q.platform,q.account_id LIMIT 1""",
                     (now, now - PLATFORM_INTERVAL)).fetchone()
    if row:
        db.execute("""UPDATE account_check_requests SET state='running',started_at=?,retry_at=?
                      WHERE platform=? AND account_id=?""", (now, now + REQUEST_COOLDOWN, row['platform'], row['account_id']))
    return row


def _probe(row, diagnostic):
    from ..core import features
    from .pool_checks import frozen

    platform = row['platform']
    account = next((a for a in core.rpc(core.SECRET_SOCKET, '/accounts')[platform]['items']
                    if a['id'] == row['account_id']), None)
    if not account:
        return 'cancelled', 0
    profile = row['candidate_profile'] or account.get('browser_profile')
    if not profile and (platform == 'instagram' or account.get('pending_profile')):
        # Requests persisted by older releases can still be in the queue.
        return 'cancelled', 0
    until, _ = core.platform_cooldown(platform)
    if until > time.time() or frozen() or not core.get_setting('enabled', False) or not features.download_enabled(platform):
        return 'deferred', None if platform == 'instagram' else until
    if profile:
        from ..browser import jobs as profile_jobs
        return profile_jobs.probe(row, account, diagnostic)
    from . import usage as account_usage
    from ..platforms.youtube.maintenance import run
    counts = run(row['account_id'], row['revision'])
    if counts.get('updated') or counts.get('unchanged'):
        account_usage.record(platform, account['id'], 'signin_check', 'verified',
                             mode='cookie_check', method='cookies',
                             detail='Cookies updated' if counts.get('updated') else 'Session valid')
        return 'verified', 0
    if counts.get('login_required'):
        account_usage.record(platform, account['id'], 'signin_check', 'login_required',
                             mode='cookie_check', method='cookies')
        return 'login_required', 0
    if counts.get('rate_limited') or counts.get('deferred'):
        account_usage.record(platform, account['id'], 'signin_check',
                             'rate_limited' if counts.get('rate_limited') else 'deferred',
                             mode='cookie_check', method='cookies')
        return 'deferred', core.platform_cooldown(platform)[0]
    if counts.get('superseded') or not counts:
        return 'cancelled', 0
    account_usage.record(platform, account['id'], 'signin_check', 'unverified',
                         mode='cookie_check', method='cookies')
    return 'unverified', 0


def run_next():
    import fcntl

    with core.db() as db:
        if not db.execute("SELECT 1 FROM account_check_requests WHERE state IN ('queued','running') LIMIT 1").fetchone():
            return
    with (core.DATA / 'account-check.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        row = core.retry_write(_claim)
        if not row:
            return
        diagnostic = {}
        try:
            state, retry = _probe(row, diagnostic)
        except Exception as error:
            logging.getLogger(__name__).warning('Downloader sign-in check incomplete (%s)', type(error).__name__)
            diagnostic.clear()
            state, retry = 'unverified', 0
        finished_at = 0 if state == 'queued' else time.time()
        def finish(db):
            next_retry = retry
            if next_retry is None:
                # Bind the check to the Instagram pause still in force at commit.
                # A busy viewer supplies its own numeric retry and stays independent.
                from ..platforms.instagram.limits import active_cooldown
                next_retry = active_cooldown(db)[0]
            db.execute("""UPDATE account_check_requests
                         SET state=?, finished_at=?, retry_at=MAX(retry_at,?), profile_diagnostic=?
                         WHERE platform=? AND account_id=? AND revision=? AND requested_at=? AND candidate_profile=? AND state='running'""",
                       (state, finished_at, next_retry, json.dumps(diagnostic), row['platform'], row['account_id'],
                        row['revision'], row['requested_at'], row['candidate_profile']))
        core.retry_write(finish)


def run_requests(stop):
    from ..browser import ownership as profile_ownership
    while not stop.is_set():
        try:
            profile_ownership.reset_next()
        except (ValueError, OSError, KeyError):
            logging.getLogger(__name__).warning('Browser cleanup queue delayed')
        try:
            run_next()
        except Exception as error:
            logging.getLogger(__name__).warning('Downloader sign-in queue delayed (%s)', type(error).__name__)
        stop.wait(5)
