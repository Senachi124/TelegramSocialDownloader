"""Display-only upstream account status for the maintenance and owner consoles."""
import time
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from ...accounts import pool as accounts, login_health
from ... import core


REVIEW_INTERVAL = 7 * 24 * 60 * 60
HKT = ZoneInfo('Asia/Hong_Kong')
STATUS_TEXT = {
    'disabled': 'Disabled',
    'login_required': 'Sign-in required',
    'pending_profile': 'Awaiting browser profile verification',
    'review_due': 'Review due',
    'unverified': 'Sign-in unverified',
    'verified': 'Sign-in verified',
}


def list_accounts(pools=None):
    """Read only the broker's public summary. Never return its arbitrary fields."""
    if pools is None:
        pools = core.rpc(core.SECRET_SOCKET, '/accounts')
    checks = login_health.observations()
    now = time.time()
    records = []
    for platform in login_health.PLATFORMS:
        for item in pools[platform]['items']:
            check = checks.get((platform, item['id'], item['revision']))
            updated = item.get('updated') or None
            verified = (check['verified_at'] if check else None) or None
            failed = (check['login_failed_at'] if check else 0) or 0
            expiry = item.get('auth_cookie_expires_at') if platform == 'youtube' else None
            baseline = verified or updated
            review_dates = [date for date in (expiry, baseline + REVIEW_INTERVAL if baseline else None) if date]
            due = min(review_dates) if item['enabled'] and review_dates else None
            if item.get('pending_profile'):
                status = 'pending_profile'
            elif not item['enabled']:
                status = 'disabled'
            elif item.get('last_result') == 'auth_required' or failed > (verified or 0) or (expiry and expiry <= now):
                status = 'login_required'
            elif due and now >= due:
                status = 'review_due'
            elif verified:
                status = 'verified'
            else:
                status = 'unverified'
            records.append(dict(platform=platform, id=item['id'], label=item['label'], enabled=item['enabled'],
                                revision=item['revision'], browser_profile=item.get('browser_profile', ''),
                                updated_at=updated, verified_at=verified, expires_at=expiry, review_at=due, status=status))
    return records


def date(stamp):
    if not stamp:
        return 'Unknown'
    try:
        local = datetime.fromtimestamp(stamp, HKT)
    except (OverflowError, OSError, ValueError):
        return 'Outside supported date range'
    return (f'<time datetime="{local.isoformat(timespec="seconds")}">'
            f'{local:%Y-%m-%d %H:%M} HKT</time>')


def dates(row):
    return ('<dl><dt>Last credential update</dt><dd>' + date(row['updated_at'])
            + '</dd><dt>Last verified sign-in for these credentials</dt><dd>' + date(row['verified_at'])
            + '</dd><dt>Last stored sign-in cookie expires</dt><dd>' + ('Managed by the browser' if row.get('browser_profile') else date(row['expires_at']))
            + '</dd><dt>Next review</dt><dd>' + (date(row['review_at']) if row['enabled'] else 'Disabled')
            + '</dd></dl>')


def render_accounts(rows, controls=None):
    body = ['<p>Review enabled accounts seven days after the last verified sign-in, or after the '
            'credential update if a sign-in has yet to be verified. An earlier final sign-in cookie expiry '
            'advances the review date. The provider can end a session at any time.</p>']
    for platform in login_health.PLATFORMS:
        body.append(f'<section><h2>{escape(accounts.LABELS[platform])}</h2>')
        platform_rows = [row for row in rows if row['platform'] == platform]
        if not platform_rows:
            body.append('<p>No accounts configured.</p>')
        for row in platform_rows:
            body.append(f'<h3>{escape(row["label"])}</h3><p><strong>{STATUS_TEXT[row["status"]]}</strong></p>')
            body.append(dates(row))
            if controls is not None:
                body.append(controls(row))
        body.append('</section>')
    return ''.join(body)
