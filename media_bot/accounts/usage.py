"""Bounded per-account usage history stored in state.sqlite3 for Admin Panel display.

Only sanitized classifications, counts, and bounded diagnostic notes are stored.
Never persist cookies, tokens, headers, raw user URLs, or untrusted upstream text.
"""
from datetime import datetime
import logging
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from . import pool as accounts
from .. import core
from ..browser import profiles as browser_profiles
from ..platforms.instagram import limits as instagram_limits
from ..platforms.instagram.limit_messages import describe as instagram_limit_message


HKT = ZoneInfo('Asia/Hong_Kong')
MAX_PER_ACCOUNT = 50
DEFAULT_DISPLAY_LIMIT = 20

SOURCES = {
    'telegram': 'Telegram',
    'telegram_batch': 'Telegram batch',
    'archive': 'Instagram Archive',
    'admin_test': 'Admin test',
    'signin_check': 'Sign-in check',
}

# outcome -> (human label, semantic badge class: 'on' | 'warn' | 'err' | '')
OUTCOMES = {
    'success': ('Succeeded', 'on'),
    'passed': ('Passed', 'on'),
    'verified': ('Verified', 'on'),
    'no_media': ('No media', ''),
    'story_unavailable': ('Story unavailable', ''),
    'cancelled': ('Cancelled', ''),
    'skipped': ('Skipped', ''),
    'deferred': ('Deferred', 'warn'),
    'busy': ('Browser busy', 'warn'),
    'quota': ('Quota wait', 'warn'),
    'rate_limited': ('Rate limited', 'warn'),
    'http_429': ('HTTP 429', 'warn'),
    'upstream_restriction': ('Upstream restriction', 'warn'),
    'auth_required': ('Sign-in required', 'err'),
    'login_required': ('Sign-in required', 'err'),
    'challenge': ('Verification required', 'err'),
    'identity_mismatch': ('Account mismatch', 'err'),
    'identity_unavailable': ('Identity unavailable', 'err'),
    'access_error': ('Access denied', 'err'),
    'forbidden': ('Access denied', 'err'),
    'interrupted': ('Interrupted', 'warn'),
    'unverified': ('Unverified', 'warn'),
    'failed': ('Failed', 'err'),
}

SUCCESS_OUTCOMES = frozenset({'success', 'passed', 'verified'})
WARNING_OUTCOMES = frozenset({'deferred', 'busy', 'quota', 'rate_limited', 'http_429', 'upstream_restriction', 'interrupted', 'unverified'})
FAILURE_OUTCOMES = frozenset({'auth_required', 'login_required', 'challenge', 'identity_mismatch', 'identity_unavailable', 'access_error', 'forbidden', 'failed'})

_URL_RE = re.compile(r'https?://\S+', re.IGNORECASE)
_MODE_RE = re.compile(r'^[A-Za-z0-9_ ,/-]{1,64}$')

_REDIRECT_LABELS = {
    'home': 'redirect to home',
    'login': 'redirect to sign-in',
    'verification': 'redirect to verification',
    'same_origin': 'same-origin redirect',
    'external': 'external redirect',
    'invalid': 'invalid redirect',
}


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS account_usage_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observed REAL NOT NULL,
            platform TEXT NOT NULL,
            account_id TEXT NOT NULL,
            source TEXT NOT NULL,
            mode TEXT NOT NULL DEFAULT '',
            method TEXT NOT NULL DEFAULT '',
            outcome TEXT NOT NULL,
            media_count INTEGER NOT NULL DEFAULT 0,
            detail TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS account_usage_lookup
            ON account_usage_log(platform, account_id, id DESC);
    ''')


def _clean_mode(value):
    text = str(value or '').strip()
    if not text:
        return ''
    text = re.sub(r'\s+', ' ', text)[:64]
    return text if _MODE_RE.fullmatch(text) else ''


def _clean_method(platform, value, browser_profile=''):
    if browser_profile and browser_profiles.valid_slot(platform, browser_profile):
        return f'browser:{browser_profile}'
    text = str(value or '').strip().lower()
    if text.startswith('browser:'):
        slot = text.partition(':')[2]
        return f'browser:{slot}' if browser_profiles.valid_slot(platform, slot) else 'browser'
    if text in ('browser', 'cookies'):
        return text
    return ''


def _clean_detail(value):
    text = str(value or '').strip()
    if not text:
        return ''
    text = _URL_RE.sub('[url]', text)
    text = ''.join(ch if ord(ch) >= 32 else ' ' for ch in text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:160]


def format_method(method):
    if not method:
        return ''
    if method == 'cookies':
        return 'Cookies'
    if method == 'browser':
        return 'Browser'
    if method.startswith('browser:'):
        return f'Browser ({method.partition(":")[2]})'
    return ''


def format_mode(mode):
    if not mode:
        return ''
    mapping = {
        'post': 'Post / Video',
        'stories': 'Stories',
        'browser_verify': 'Browser check',
        'browser_bind': 'Browser bind',
        'cookie_check': 'Cookie check',
        'qr_login': 'QR sign-in',
    }
    return mapping.get(mode, mode)


def format_timestamp(stamp):
    if not stamp:
        return 'Unknown'
    try:
        local = datetime.fromtimestamp(stamp, HKT)
    except (OverflowError, OSError, ValueError):
        return 'Time unavailable'
    return local.strftime('%Y-%m-%d %H:%M:%S HKT'), local.isoformat(timespec='seconds')


def record(platform, account_id, source, outcome, *, mode='', method='', browser_profile='',
           media_count=0, detail='', observed=None):
    if platform not in accounts.PLATFORMS:
        return False
    if not isinstance(account_id, str) or not 0 < len(account_id) <= 128:
        return False
    if source not in SOURCES or outcome not in OUTCOMES:
        return False
    stamp = time.time() if observed is None else float(observed)
    count = int(media_count) if isinstance(media_count, int) and not isinstance(media_count, bool) and media_count > 0 else 0
    clean_mode = _clean_mode(mode)
    clean_method = _clean_method(platform, method, browser_profile=browser_profile)
    clean_detail = _clean_detail(detail)

    def persist(db):
        initialize(db)
        db.execute(
            '''INSERT INTO account_usage_log(observed,platform,account_id,source,mode,method,outcome,media_count,detail)
               VALUES (?,?,?,?,?,?,?,?,?)''',
            (stamp, platform, account_id, source, clean_mode, clean_method, outcome, count, clean_detail),
        )
        db.execute(
            '''DELETE FROM account_usage_log
               WHERE platform=? AND account_id=? AND id NOT IN (
                   SELECT id FROM account_usage_log
                   WHERE platform=? AND account_id=?
                   ORDER BY id DESC LIMIT ?
               )''',
            (platform, account_id, platform, account_id, MAX_PER_ACCOUNT),
        )

    try:
        core.retry_write(persist, max_seconds=2)
        return True
    except sqlite3.Error:
        logging.getLogger(__name__).warning('Could not record account usage event.')
        return False


def _diagnostic_note(platform, result):
    if not isinstance(result, dict):
        return ''
    parts = []
    ig_diag = result.get('instagram_diagnostic')
    if isinstance(ig_diag, dict):
        if ig_diag.get('status'):
            parts.append(f'HTTP {ig_diag["status"]}')
        if ig_diag.get('redirect') in _REDIRECT_LABELS:
            parts.append(_REDIRECT_LABELS[ig_diag['redirect']])
        elif ig_diag.get('kind'):
            parts.append(str(ig_diag['kind']).replace('_', ' '))
    prof_diag = result.get('profile_diagnostic')
    if not parts and isinstance(prof_diag, dict):
        if prof_diag.get('http_status'):
            parts.append(f'HTTP {prof_diag["http_status"]}')
        if prof_diag.get('redirect') in _REDIRECT_LABELS:
            parts.append(_REDIRECT_LABELS[prof_diag['redirect']])
        elif prof_diag.get('reason') and prof_diag['reason'] not in ('complete', 'unclassified'):
            parts.append(str(prof_diag['reason']).replace('_', ' '))
    failure = result.get('failure')
    if not parts and failure:
        parts.append(str(failure).replace('_', ' '))
    if platform == 'instagram' and result.get('retry_at') and not parts:
        reason = instagram_limits.result_reason(result)
        if reason:
            parts.append(instagram_limit_message(reason, 'en'))
    return ' · '.join(dict.fromkeys(p for p in parts if p))


def record_capture(platform, credential, result, *, source, mode=''):
    """Classify and persist one download or archive attempt for a pool account."""
    if not credential or not credential.get('id') or not isinstance(result, dict):
        return False
    failure = str(result.get('failure') or '')
    wait_reason = str(result.get('wait_reason') or '')
    ig_reason = instagram_limits.result_reason(result) if platform == 'instagram' else None
    if source == 'archive':
        media_count = int(result.get('saved_count') or 0)
    else:
        media_count = len(result.get('files') or ())

    if failure == 'cancelled':
        outcome = 'cancelled'
    elif wait_reason == 'profile_busy' or failure == 'busy':
        outcome = 'busy'
    elif wait_reason == 'quota' or failure == 'quota' or ig_reason in ('local_request_budget', 'local_media_quota'):
        outcome = 'quota'
    elif result.get('retry_at') or result.get('instagram_cooldown_active'):
        if platform == 'instagram' and ig_reason in ('http_429', 'upstream_restriction'):
            outcome = ig_reason
        else:
            outcome = 'rate_limited'
    elif result.get('auth_required') or failure == 'login_required':
        outcome = 'auth_required'
    elif failure == 'challenge':
        outcome = 'challenge'
    elif failure == 'account_mismatch':
        outcome = 'identity_mismatch'
    elif failure == 'forbidden':
        outcome = 'access_error'
    elif failure == 'story_unavailable':
        outcome = 'story_unavailable'
    elif result.get('no_media'):
        outcome = 'no_media'
    elif result.get('code') and failure != 'conversion_failed':
        outcome = 'failed'
    else:
        outcome = 'success'

    slot = credential.get('browser_profile') or ''
    method = 'browser' if slot else 'cookies'
    detail = '' if outcome == 'success' else _diagnostic_note(platform, result)
    return record(
        platform,
        credential['id'],
        source,
        outcome,
        mode=mode,
        method=method,
        browser_profile=slot,
        media_count=media_count,
        detail=detail,
    )


def purge(platform, account_id):
    if platform not in accounts.PLATFORMS or not isinstance(account_id, str) or not account_id:
        return
    try:
        core.retry_write(
            lambda db: db.execute(
                'DELETE FROM account_usage_log WHERE platform=? AND account_id=?',
                (platform, account_id),
            ),
            max_seconds=2,
        )
    except sqlite3.Error:
        logging.getLogger(__name__).warning('Could not purge usage history for deleted account.')


def _summarize(rows, limit):
    entries = [dict(row) for row in rows[:limit]]
    total = len(rows)
    succeeded = sum(1 for row in rows if row['outcome'] in SUCCESS_OUTCOMES)
    failed = sum(1 for row in rows if row['outcome'] in FAILURE_OUTCOMES)
    warned = sum(1 for row in rows if row['outcome'] in WARNING_OUTCOMES)
    media_total = sum(int(row['media_count'] or 0) for row in rows)
    last_observed = rows[0]['observed'] if rows else 0
    return {
        'entries': entries,
        'total': total,
        'succeeded': succeeded,
        'failed': failed,
        'warned': warned,
        'media_total': media_total,
        'last_observed': last_observed,
    }


def for_account(platform, account_id, limit=DEFAULT_DISPLAY_LIMIT):
    if platform not in accounts.PLATFORMS or not isinstance(account_id, str) or not account_id:
        return _summarize([], limit)
    try:
        with core.db() as db:
            rows = db.execute(
                '''SELECT id,observed,platform,account_id,source,mode,method,outcome,media_count,detail
                   FROM account_usage_log
                   WHERE platform=? AND account_id=?
                   ORDER BY id DESC LIMIT ?''',
                (platform, account_id, MAX_PER_ACCOUNT),
            ).fetchall()
    except sqlite3.OperationalError:
        return _summarize([], limit)
    return _summarize(rows, limit)


def by_platform(platform, limit_per_account=DEFAULT_DISPLAY_LIMIT):
    if platform not in accounts.PLATFORMS:
        return {}
    grouped = {}
    try:
        with core.db() as db:
            rows = db.execute(
                '''SELECT id,observed,platform,account_id,source,mode,method,outcome,media_count,detail
                   FROM account_usage_log
                   WHERE platform=?
                   ORDER BY id DESC''',
                (platform,),
            ).fetchall()
    except sqlite3.OperationalError:
        return {}
    for row in rows:
        grouped.setdefault(row['account_id'], []).append(row)
    return {account_id: _summarize(items, limit_per_account) for account_id, items in grouped.items()}
