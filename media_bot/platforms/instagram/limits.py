"""Classify download limits and retain the cause of the shared Instagram cooldown."""
import json
import math
import re
import time

from ... import core

DEADLINE = 'instagram_cooldown'
DETAIL = 'instagram_cooldown_detail'


def _upstream(reason):
    return (isinstance(reason, str) and
            (reason == 'upstream_restriction' or re.fullmatch(r'http_[45][0-9]{2}', reason) is not None))


def result_reason(result):
    if result.get('wait_reason') == 'quota':
        return 'local_media_quota'
    diagnostic = result.get('instagram_diagnostic') or {}
    if diagnostic.get('kind') == 'local_request_budget':
        return 'local_request_budget'
    cause = result.get('instagram_limit_reason')
    if _upstream(cause):
        return cause
    status = diagnostic.get('status')
    if status == 429 or 429 in (result.get('http_errors') or ()):
        return 'http_429'
    if diagnostic.get('kind') == 'rate_limited':
        return 'upstream_restriction'
    if type(status) is int and 400 <= status <= 599 and result.get('retry_at'):
        return f'http_{status}'
    return 'unknown'


def _read(db):
    settings = dict(db.execute('SELECT key,value FROM settings WHERE key IN (?,?)', (DEADLINE, DETAIL)))
    until = json.loads(settings.get(DEADLINE, '0'))
    try:
        detail = json.loads(settings.get(DETAIL, '{}'))
    except (TypeError, ValueError):
        return until, 'unknown'
    # An older version or a manual reset may have replaced just the deadline.
    if isinstance(detail, dict) and until == detail.get('until') and _upstream(detail.get('reason')):
        return until, detail['reason']
    return until, 'unknown'


def active_cooldown(db=None):
    if db is not None:
        return _read(db)
    with core.db() as db:
        return _read(db)


def pause_after_browser_limit():
    """Honor a rate limit observed by the owner in the remote Instagram browser."""
    from .policy import RequestWindow

    window = RequestWindow(core.DATA / 'instagram-api-rate.sqlite3')
    window.block(900, 'http_429')
    return sync_window_cooldown(window)


def _extend(db, until, reason):
    current = _read(db)
    if current[0] >= until:
        return current
    reason = reason if _upstream(reason) else 'unknown'
    db.executemany('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)', (
        (DEADLINE, json.dumps(until)), (DETAIL, json.dumps({'until': until, 'reason': reason})),
    ))
    return until, reason


def extend_cooldown(until, reason):
    """Keep deadline and provenance together, preserving a concurrent longer block."""
    return core.retry_write(lambda db: _extend(db, until, reason))


def sync_window_cooldown(window):
    """Publish the current pacing state, even if the owner just cancelled a cached block."""
    def update(db):
        with window.connect() as rate:
            return _extend(db, *window.block_state(rate))
    return core.retry_write(update)


def clear_cooldown(expected_until):
    """Clear the pause displayed to the owner without discarding request history."""
    from ...accounts.login_health import REQUEST_COOLDOWN
    from .policy import RequestWindow

    try:
        expected = float(expected_until)
    except (ValueError, TypeError, OverflowError):
        raise ValueError('Invalid Instagram cooldown deadline.') from None
    if isinstance(expected_until, bool) or not math.isfinite(expected) or expected <= 0:
        raise ValueError('Invalid Instagram cooldown deadline.')
    if expected <= time.time():
        return False

    window = RequestWindow(core.DATA / 'instagram-api-rate.sqlite3')

    def clear(db):
        if expected <= time.time() or _read(db)[0] != expected:
            return False
        # Keep the main DB writer lock until the pacing change commits. If this
        # process stops between commits, the global pause still guards workers
        # and the same owner request can finish the cancellation.
        with window.connect() as rate:
            rate.execute('BEGIN IMMEDIATE')
            until, reason = window.block_state(rate)
            if until > expected:
                _extend(db, until, reason)
                return False
            rate.execute('UPDATE state SET blocked_until=0 WHERE id=1')
            rate.execute('DELETE FROM cooldown_origin WHERE id=1')
        db.execute('DELETE FROM settings WHERE key IN (?,?)', (DEADLINE, DETAIL))
        db.execute("""UPDATE account_check_requests SET retry_at=started_at+?
                      WHERE platform='instagram' AND state='deferred' AND finished_at>0 AND retry_at=?""",
                   (REQUEST_COOLDOWN, expected))
        return True

    return core.retry_write(clear)
