"""Store revision-bound outcomes of explicit upstream sign-in checks."""
import logging
import sqlite3
import time

from . import core


PLATFORMS = ('instagram', 'youtube')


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
