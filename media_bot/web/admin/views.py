"""Server-rendered Telegram service management pages."""
import re
import time
from datetime import datetime
from html import escape
from importlib.resources import files
from urllib.parse import urlencode

from ... import __version__, core as c
from ...accounts import usage as account_usage, pool as accounts, pool_checks
from ...core import error_log
from ...browser import profiles as browser_profiles
from ...platforms.instagram.limit_messages import describe as instagram_limit_message
from . import account_maintenance
from .actions import accounts_path


STYLE = files(__package__).joinpath('console.css').read_text(encoding='utf-8')
PAGES = {'': 'Bot connection', 'features': 'Features', 'users': 'Users & groups',
         'subscriptions': 'Takaneko subscriptions', 'accounts': 'Accounts', 'keys': 'API credentials',
         'errors': 'Error log'}


def page(title, body, *, signed_in=False, route=None, session_fields='', notice='', maintenance_only=False):
    title = escape(title)
    product = 'Telegram Social Downloader'
    if signed_in:
        links = []
        navigation = {'maintenance/': 'Account maintenance'} if maintenance_only else PAGES
        for path, label in navigation.items():
            current = ' aria-current="page"' if path == route else ''
            links.append(f'<a href="{c.BASE}{path}"{current}>{escape(label)}</a>')
        home = c.BASE + ('maintenance/' if maintenance_only else '')
        logout = 'maintenance/logout' if maintenance_only else 'logout'
        signout = form(logout, session_fields, button('Sign out', kind='secondary')) if session_fields else ''
        version_badge = f'<span class="rail-version" aria-label="Application version">v{escape(__version__)}</span>'
        rail = (f'<aside class="rail"><div class="rail-brand"><a class="product" href="{home}">{product}</a>'
                f'{version_badge}</div>'
                f'<nav aria-label="Service settings">{"".join(links)}</nav>{signout}</aside>')
        feedback = f'<p class="notice" role="status">{escape(notice)}</p>' if notice else ''
        content = ('<a class="skip" href="#main-content">Skip to content</a><div class="shell">' + rail
                   + f'<main id="main-content" tabindex="-1"><h1>{title}</h1>{feedback}{body}</main></div>')
    else:
        content = (f'<main class="entry"><p class="product">{product}</p>'
                   f'<div class="entry-card"><h1>{title}</h1>{body}</div></main>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<meta name="theme-color" content="#f4f6fb">'
            f'<meta name="robots" content="noindex,nofollow"><title>{title} · {product}</title>'
            f'<style>{STYLE}</style></head><body>{content}</body></html>')


def field(name, label, kind='text', *, value='', attrs=''):
    return (f'<label>{label}<input type="{kind}" name="{name}" value="{escape(str(value),quote=True)}" '
            f'{attrs}></label>')


def form(action, hidden, controls, multipart=False):
    encoding = ' enctype="multipart/form-data"' if multipart else ''
    return f'<form method="post" action="{c.BASE}{action}"{encoding}>{hidden}{controls}</form>'


def button(text, action='', *, kind='', aria_label=''):
    value = f' name="action" value="{escape(action, quote=True)}"' if action else ''
    style = f' class="{kind}"' if kind in ('secondary', 'danger') else ''
    label = f' aria-label="{escape(aria_label, quote=True)}"' if aria_label else ''
    return f'<button type="submit"{style}{value}{label}>{escape(text)}</button>'


def hidden_field(name, value):
    return f'<input type="hidden" name="{name}" value="{escape(str(value),quote=True)}">'


def errors(entries):
    rows = []
    for entry in entries:
        observed = entry['observed']
        stamp = 'Time unavailable'
        if observed is not None:
            when = datetime.fromtimestamp(observed, error_log.HKT)
            stamp = (f'<time datetime="{when.isoformat(timespec="seconds")}">'
                     f'{when:%Y-%m-%d %H:%M:%S} HKT</time>')
        rows.append(f'<li><div class="error-meta"><strong>{escape(entry["source"])}</strong>'
                    f'<span>{stamp}</span></div><p>{escape(entry["message"])}</p></li>')
    if not rows:
        return '<section><p>No recent errors.</p></section>'
    return '<ol class="error-log" aria-label="Recent errors">' + ''.join(rows) + '</ol>'


def connection(hidden):
    recent = error_log.recent(5)
    if recent:
        history = ('<section id="recent-errors"><div class="section-head"><h2>Recent errors</h2>'
                   f'<a href="{c.BASE}errors">View error history</a></div>'
                   + f'<details><summary>{len(recent)} recent error(s) <span class="muted">Expand details</span></summary>'
                   + errors(recent) + '</details></section>')
    else:
        history = ('<section id="recent-errors"><div class="section-head"><h2>Recent errors</h2>'
                   f'<span class="state on">Clean</span></div><p class="muted">No recent errors. <a href="{c.BASE}errors">View error history</a></p></section>')
    try:
        token_set = c.rpc(c.SECRET_SOCKET, '/status')['token_set']
    except (OSError, KeyError, ValueError):
        return ('<section id="connection-status"><h2>Connection status</h2>'
                '<p role="alert">The credential broker is unavailable. Try again shortly.</p></section>' + history)
    enabled = c.get_setting('enabled', False)
    alerts = c.get_setting('failure_alerts', True)
    health = str(c.get_setting('telegram_health', 'Not checked yet'))
    health = HEALTH_LABELS.get(health, health)
    check = form('check', hidden, button('Check connection', kind='secondary')) if token_set else ''
    poll_badge = '<span class="state on">Enabled</span>' if enabled else '<span class="state warn">Paused</span>'
    token_status = '<span class="state on">Configured</span>' if token_set else f'<a href="#bot-token">Add bot token</a>'
    summary = ('<section id="connection-status"><div class="section-head"><h2>Bot status &amp; connectivity</h2>'
               + check + '</div><dl class="metrics"><div><dt>Polling</dt><dd>'
               + poll_badge + '</dd></div><div><dt>Bot token</dt>'
               + f'<dd>{token_status}</dd></div><div><dt>Telegram API</dt><dd>{escape(health)}</dd></div>'
               + f'<div><dt>Version</dt><dd class="version-value">v{escape(__version__)}</dd></div></dl></section>')
    options = (f'<label class="check"><input type="checkbox" name="enabled" value="1" {"checked" if enabled else ""}>'
               'Enable Telegram polling and processing</label>'
               f'<label class="check"><input type="checkbox" name="failure_alerts" value="1" {"checked" if alerts else ""}>'
               'Send failure alerts to owner</label>')
    settings = '<section id="bot-operation"><h2>Bot operation</h2>' + form('bot-options', hidden,
                options + button('Save bot settings')) + '</section>'
    limits = []
    for platform in accounts.PLATFORMS:
        key = platform + '_media_limit'
        limits.append(field(key, accounts.LABELS[platform], 'number', value=c.get_setting(key, 20),
                            attrs='min="1" max="1000" required'))
    quota = ('<section id="media-limits"><details><summary>Media rate limits '
             '<span class="muted">Per-minute cap per platform</span></summary>'
             '<p>Maximum media items downloaded per minute for each platform.</p>'
             + form('media-limits', hidden, '<div class="field-grid">' + ''.join(limits) + '</div>'
                    + button('Save media limits')) + '</details></section>')
    token_action = 'Replace bot token' if token_set else 'Save bot token'
    token_form = form('bot-token', hidden,
                      field('token', 'New bot token' if token_set else 'BotFather token', 'password',
                            attrs='required autocomplete="new-password" spellcheck="false"') + button(token_action))
    if token_set:
        token = ('<section id="bot-token"><details><summary>Bot token '
                 '<span class="muted">Replace saved BotFather token</span></summary>'
                 + token_form + '</details></section>')
    else:
        token = '<section id="bot-token"><h2>Bot token</h2>' + token_form + '</section>'
    return summary + (settings + history + quota + token if token_set else token + settings + history + quota)


HEALTH_LABELS = {
    '已連線': 'Connected', 'Awaiting first poll': 'Not checked yet',
    'Token／Webhook 設定需檢查': 'Check the bot token and webhook',
    'Telegram 暫時不可用': 'Telegram temporarily unavailable',
    '待設定或連線暫時中斷': 'Check the connection and bot settings',
}


def users(hidden, offset):
    with c.db() as db:
        rows = list(db.execute("""SELECT id,name,username,state FROM bot_users ORDER BY
          CASE state WHEN 'pending' THEN 0 WHEN 'owner' THEN 1 ELSE 2 END,id LIMIT 51 OFFSET ?""", (offset,)))
    items = []
    decisions = {'pending': ('approve', 'reject'), 'approved': ('revoke',),
                 'rejected': ('approve',), 'revoked': ('approve',)}
    for row in rows[:50]:
        uid = row['id']
        name = row['name'] or 'Unnamed user'
        handle = '@' + escape(row['username']) + ' · ' if row['username'] else ''
        state = row['state']
        state_text = 'Awaiting approval' if state == 'pending' else escape(state.capitalize())
        tone = ' warn' if state == 'pending' else ' on' if state in ('approved', 'owner') else ''
        buttons = []
        for action in decisions.get(state, ()):
            label = 'Revoke access' if action == 'revoke' else action.capitalize()
            kind = {'approve': '', 'reject': 'secondary', 'revoke': 'danger'}[action]
            buttons.append(button(label, action, kind=kind, aria_label=f'{label} · {name} ({uid})'))
        controls = ''
        if buttons:
            target = hidden + hidden_field('user_id', uid) + hidden_field('offset', offset)
            controls = form('access', target, '<div class="actions">' + ''.join(buttons) + '</div>')
        items.append(f'<div class="record"><div class="record-info"><strong>{escape(name)}</strong>'
                     f'<p class="muted">{handle}Telegram ID {uid}</p></div>'
                     f'<span class="state{tone}">{state_text}</span>{controls}</div>')

    pages = []
    if offset:
        previous = urlencode({'offset': max(0, offset - 50)})
        pages.append(f'<a rel="prev" href="{c.BASE}users?{previous}">Previous users</a>')
    if len(rows) > 50:
        following = urlencode({'offset': offset + 50})
        pages.append(f'<a rel="next" href="{c.BASE}users?{following}">Next users</a>')
    pagination = '<nav aria-label="User list pages">' + ' '.join(pages) + '</nav>' if pages else ''
    listing = ''.join(items)
    if not offset and all(row['state'] == 'owner' for row in rows):
        listing += '<p>Ask a user to send <code>/start</code> in a private chat with the bot to request access.</p>'
    elif not listing:
        listing = '<p>No users on this page.</p>'
    auto = c.get_setting('auto_approve_users', False)
    policy = (f'<label><input type="checkbox" name="enabled" value="1" {"checked" if auto else ""}> '
              'Automatically approve requests in private chats</label>' + button('Save approval policy'))
    groups = ', '.join(str(i) for i in c.get_setting('translation_groups', []))
    group_field = field('groups', 'Telegram group IDs', value=groups, attrs='aria-describedby="group-id-help"')
    revoke_note = ('<p class="muted">Revoking access cancels that user’s active downloads and invalidates their download links.</p>'
                   if any(row['state'] == 'approved' for row in rows[:50]) else '')
    return ('<section id="user-access"><h2>User access</h2>' + revoke_note
            + listing + pagination + '</section>'
            + '<section id="approval-policy"><h2>Approval policy</h2>' + form('admission', hidden, policy) + '</section>'
            + '<section id="translation-groups"><h2>Translation groups</h2>'
            + '<p id="group-id-help">Enter negative group IDs separated by commas. Clear the field to remove all groups.</p>'
            + form('groups', hidden, group_field + button('Save groups')) + '</section>')


def _credential_actions(item, primary, noun):
    label = item['label']
    if noun == 'account' and item.get('pending_profile'):
        if not item.get('stored_cookie_set'):
            return ''
        action = 'disable' if item['enabled'] else 'enable'
        return button(action.capitalize(), action, kind='secondary', aria_label=f'{action.capitalize()} account {label}')
    if item['enabled']:
        controls = ''
        if not primary:
            controls += button('Make primary', 'primary', kind='secondary',
                               aria_label=f'Make primary — {noun} {label}')
        controls += button('Disable', 'disable', kind='secondary', aria_label=f'Disable {noun} {label}')
    else:
        controls = button('Enable', 'enable', aria_label=f'Enable {noun} {label}')
        if noun != 'account':
            controls += button('Delete', 'delete', kind='danger', aria_label=f'Delete {noun} {label}')
    return f'<div class="actions">{controls}</div>'


def _credential_state(enabled, primary):
    if not enabled:
        return '<span class="state">Disabled</span>'
    text = 'Enabled · Primary' if primary else 'Enabled'
    return f'<span class="state on">{text}</span>'


def _account_edit(platform, entry, item=None):
    label = accounts.LABELS[platform]
    importing = item is not None and platform in ('instagram', 'youtube')
    switching = bool(item and (item.get('browser_profile') or item.get('pending_profile')))
    has_backup = bool(item and (item.get('cookie_backup_set') or item.get('stored_cookie_set')))
    controls = (hidden_field('label', item['label']) if importing else
                field('label', 'Account name', value=item['label'] if item else '', attrs='maxlength="60" required'))
    if platform == 'youtube':
        hint = 'Paste a Netscape cookies.txt export or upload the file below.'
    elif platform == 'bilibili':
        hint = ('Paste a Bilibili Cookie header, Netscape .bilibili.com cookies.txt, or JSON cookie export '
                '(SESSDATA plus optional browser risk cookies such as buvid3/buvid4/bili_ticket).')
    elif platform == 'instagram':
        hint = 'Paste a Cookie header or select a Netscape cookies.txt file.'
    elif platform == 'twitter':
        hint = 'Paste a Cookie header, browser cookie JSON, or Netscape cookies.txt export.'
    else:
        hint = 'Paste a Cookie header or Netscape cookies.txt export.'
    if not importing and item:
        hint += ' Leave blank to keep saved cookies.'
    uploads = platform in ('instagram', 'youtube', 'bilibili')
    required = ' required' if item is None and not uploads else ''
    hint_id = f'cookie-format-{platform}-{item["id"] if item else "new"}'
    controls += (f'<label>Cookies<textarea name="cookie" rows="3" autocomplete="off" spellcheck="false" '
                 f'aria-describedby="{escape(hint_id,quote=True)}"{required}></textarea></label>'
                 f'<p class="muted" id="{escape(hint_id,quote=True)}">{hint}</p>')
    if uploads:
        upload_label = 'Upload cookies (.txt or .json)' if platform == 'bilibili' else 'Upload cookies.txt'
        upload_accept = (
            'accept=".txt,.json,text/plain,application/json"'
            if platform == 'bilibili' else 'accept=".txt,text/plain"'
        )
        controls += field(f'{platform}_cookie_file', upload_label, 'file', attrs=upload_accept)
    if importing:
        if switching and has_backup:
            controls += ('<div class="actions">'
                         + button('Save cookies only', 'save-cookies-only', kind='secondary')
                         + button('Save & switch to cookies', 'import-cookies') + '</div>')
        elif switching:
            controls += button('Save & switch to cookies', 'import-cookies')
        else:
            controls += button('Update imported cookies', 'import-cookies')
    else:
        action_label = f'Save changes to {item["label"]}' if item else f'Add account for {label}'
        controls += button('Save changes' if item else 'Add account', 'save', aria_label=action_label)
    return form('account', entry, controls, multipart=uploads)


_ACCOUNT_RESULTS = {
    'unknown': 'No result yet', 'success': 'Last download succeeded', 'auth_required': 'Sign in again and replace cookies',
    'login_verified': 'Sign-in verified',
    'access_error': 'Access denied on last attempt', 'failed': 'Last download failed', 'rate_limited': 'Rate limited on last attempt',
}


_SWITCH_RESULT = {
    'queued': 'Browser verification is queued. Close noVNC when you finish signing in. The request waits up to 10 minutes for this browser.',
    'running': 'Checking the browser sign-in.',
    'deferred': 'Verification was deferred. Retry when the downloader can check this account.',
    'login_required': 'Sign in to the provider in this account’s browser, then close noVNC and try again.',
    'challenge': 'Complete the provider’s verification in this account’s browser, then close noVNC and try again.',
    'identity_unavailable': 'The provider did not identify the signed-in account. Check the active account in noVNC.',
    'identity_mismatch': 'The signed-in account differs from the one linked to this browser. Check the active account in noVNC.',
    'forbidden': 'The provider refused the browser sign-in check. Open noVNC and check for a verification prompt before retrying.',
    'unverified': 'The downloader could not verify the browser sign-in. Confirm the active account in noVNC before retrying.',
    'cancelled': 'The browser verification request was cancelled.',
}


def _verification_details(check):
    from ...browser import protocol as profile_protocol

    diagnostic = profile_protocol.capture_diagnostic(check.get('profile_diagnostic')).get('profile_diagnostic', {})
    if not diagnostic or diagnostic['stage'] == 'complete':
        return ''
    stage = diagnostic['stage'].replace('_', ' ').capitalize()
    reason = {
        'human_verification': 'verification prompt',
        'upstream_login': 'sign-in required',
        'upstream_limit': 'provider rate limit',
        'upstream_forbidden': 'access refused',
        'identity_unavailable': 'account identity unavailable',
        'profile_unavailable': 'browser profile unavailable',
        'unclassified': 'cause not recorded',
    }.get(diagnostic['reason'], diagnostic['reason'].replace('_', ' '))
    status = diagnostic.get('http_status')
    if (diagnostic['stage'] == 'account_verification' and status and 300 <= status < 400
            and diagnostic['reason'] in ('unexpected_client_result', 'identity_redirect')):
        reason = {
            'home': 'redirect to the provider home page',
            'login': 'redirect to provider sign-in',
            'verification': 'redirect to provider verification',
            'same_origin': 'redirect to another page on the same site',
            'external': 'redirect to another site',
            'invalid': 'unrecognized redirect destination',
        }.get(diagnostic.get('redirect'), 'redirect did not identify the account')
    parts = [stage, reason]
    if status:
        parts.append(f'HTTP {status}')
    return ' · '.join(parts)


def _signin_switch(platform, item, entry):
    slot = item.get('owned_profile', '')
    generation = item.get('profile_generation', '')
    valid_slot = browser_profiles.valid_slot(platform, slot)
    browser_ready = (valid_slot and item.get('browser_state') == 'ready'
                     and isinstance(generation, str) and bool(re.fullmatch('[0-9a-f]{32}', generation)))
    browser_name = f'{accounts.LABELS[platform]} {slot.partition("-")[2] or "1"}' if valid_slot else 'Dedicated browser'
    switching = bool(item.get('browser_profile') or item.get('pending_profile'))

    if switching:
        browser_seg = f'<span class="mode-pill is-active">{escape(browser_name)}</span>'
    elif item['enabled'] and browser_ready:
        fields = entry + hidden_field('generation', generation)
        browser_seg = form('maintenance/use-profile', fields, button(f'Switch to browser · {browser_name}'))
    else:
        browser_seg = f'<span class="mode-pill is-muted">{escape(browser_name)}</span>'

    if not switching:
        cookie_seg = '<span class="mode-pill is-active">Imported cookies</span>'
    elif item.get('stored_cookie_set'):
        cookie_seg = form('account', entry, button('Use saved cookies', 'restore-cookies', kind='secondary'))
    elif item.get('cookie_backup_set'):
        cookie_seg = form('account', entry, button('Switch to imported cookies', 'use-imported-cookies', kind='secondary'))
    else:
        cookie_seg = '<span class="mode-pill is-muted">Imported cookies (none saved)</span>'

    return ('<div class="mode-switch-row"><span class="mode-switch-label">Sign-in method</span>'
            f'<div class="mode-switch" role="group" aria-label="Sign-in method switch">{browser_seg}{cookie_seg}</div></div>')


def _browser_controls(platform, item, entry, gateway, check, platform_cooldown):
    slot = item.get('owned_profile', '')
    generation = item.get('profile_generation', '')
    if not browser_profiles.valid_slot(platform, slot):
        return '<p class="muted">Dedicated browser unavailable for this account.</p>'
    refresh = escape(c.BASE + accounts_path(platform, account_id=item['id'], refresh=True), quote=True)
    if item.get('browser_state') == 'waiting':
        return f'<p class="muted">Preparing browser… <a href="{refresh}">Refresh status</a></p>'
    if (item.get('browser_state') != 'ready' or not isinstance(generation, str)
            or not re.fullmatch('[0-9a-f]{32}', generation)):
        return '<p class="muted">Dedicated browser currently unavailable.</p>'
    browser_name = f'{accounts.LABELS[platform]} {slot.partition("-")[2] or "1"}'
    if gateway:
        url = f'{c.BASE}maintenance/desktop/{slot}/{generation}/'
        controls = f'<a class="browser-link" href="{url}" target="_blank" rel="noopener">Open {browser_name} in noVNC ↗</a>'
    else:
        controls = '<p class="muted">Browser gateway offline.</p>'
    fields = entry + hidden_field('generation', generation)
    if not item.get('pending_profile'):
        return controls

    candidate = check.get('candidate_profile') == slot and check.get('revision') == item['revision']
    state = check.get('state') if candidate else ''
    busy = state in ('queued', 'running')
    until, reason = platform_cooldown
    retry_at = max((check.get('retry_at') or 0) if candidate else 0, until)
    now = time.time()
    disabled_account = not item['enabled'] and item.get('stored_cookie_set')
    feedback_id = f'verify-status-{slot}'
    label = ('Retry verification' if state and not busy else 'Verify browser') + f' · {browser_name}'
    if busy or retry_at > now or disabled_account:
        controls += f'<button type="button" class="secondary" disabled aria-describedby="{feedback_id}">{label}</button>'
    else:
        controls += form('maintenance/verify-profile', fields, button(label))
    message = _SWITCH_RESULT.get(state, 'Finish signing in to this account in noVNC, close the viewer, then verify the browser.')
    if disabled_account:
        message = 'Enable this account under Manage account to verify its browser.'
    if candidate:
        details = _verification_details(check)
        if details:
            message += ' ' + escape(details) + '.'
        if check.get('finished_at'):
            message += ' Last attempt finished ' + account_maintenance.date(check['finished_at']) + '.'
    if until > now:
        message += ' Browser verification is paused. ' + escape(instagram_limit_message(reason, 'en')) + '.'
    if retry_at > now and (until > now or not busy):
        message += ' Try again after ' + account_maintenance.date(retry_at) + '.'
    message += f' <a href="{refresh}">Refresh verification status</a>'
    controls += f'<p class="method-feedback" id="{feedback_id}">{message}</p>'
    previous_state = check.get('state')
    if (check.get('candidate_profile') == slot and type(check.get('revision')) is int
            and check['revision'] < item['revision'] and check.get('finished_at')
            and previous_state not in ('queued', 'running') and (previous_state in _SWITCH_RESULT or previous_state == 'verified')):
        previous = previous_state.replace('_', ' ').capitalize()
        detail = _verification_details(check)
        if detail:
            previous += ' · ' + detail
        controls += ('<p class="muted">Previous browser verification · ' + account_maintenance.date(check['finished_at'])
                     + ' · ' + escape(previous) + '</p>')
    return controls


def _account_summary(platform, item, maintenance):
    result = _ACCOUNT_RESULTS.get(item['last_result'], 'Unknown')
    if platform == 'instagram' and item['last_result'] in ('http_429', 'upstream_restriction'):
        result = instagram_limit_message(item['last_result'], 'en')
    browser = item.get('pending_profile') or item.get('browser_profile')
    if browser and item['last_result'] == 'auth_required':
        result = 'Sign in again in this account’s browser'
    if browser:
        source = 'Dedicated browser'
        slot = item.get('owned_profile', '') or item.get('browser_profile', '')
        if browser_profiles.valid_slot(platform, slot):
            source += f' · {accounts.LABELS[platform]} {slot.partition("-")[2] or "1"}'
    else:
        source = 'Imported cookies'
    status = account_maintenance.STATUS_TEXT[maintenance['status']] if maintenance else ''
    if item.get('pending_profile') and item['last_result'] == 'unknown':
        return source, account_maintenance.STATUS_TEXT['pending_profile']
    return source, ' · '.join(dict.fromkeys(filter(None, (status, result))))


def _account_usage_section(usage):
    summary = usage or {'entries': (), 'total': 0, 'succeeded': 0, 'failed': 0, 'warned': 0, 'media_total': 0}
    total = int(summary.get('total') or 0)
    succeeded = int(summary.get('succeeded') or 0)
    failed = int(summary.get('failed') or 0)
    warned = int(summary.get('warned') or 0)
    media_total = int(summary.get('media_total') or 0)
    entries = summary.get('entries') or ()
    if total:
        issues = failed + warned
        hint = f'{total} recent · {succeeded} ok' + (f' / {issues} issue{"s" if issues != 1 else ""}' if issues else '')
    else:
        hint = 'No usage recorded yet'
    inner = ''
    if not entries:
        inner = ('<p class="muted">No usage recorded for this account yet. '
                 'Downloads, archive jobs, tests, and sign-in checks appear here automatically.</p>')
    else:
        inner = (
            '<dl class="usage-summary">'
            f'<div><dt>Recorded</dt><dd>{total}</dd></div>'
            f'<div><dt>Succeeded</dt><dd>{succeeded}</dd></div>'
            f'<div><dt>Warnings</dt><dd>{warned}</dd></div>'
            f'<div><dt>Failed</dt><dd>{failed}</dd></div>'
            f'<div><dt>Media items</dt><dd>{media_total}</dd></div>'
            '</dl><ol class="usage-log" aria-label="Account usage history">'
        )
        rows = []
        for entry in entries:
            label, tone = account_usage.OUTCOMES.get(entry.get('outcome', ''), ('Unknown', ''))
            tone_cls = f' {tone}' if tone else ''
            source_label = account_usage.SOURCES.get(entry.get('source', ''), str(entry.get('source', '')))
            mode_label = account_usage.format_mode(entry.get('mode', ''))
            method_label = account_usage.format_method(entry.get('method', ''))
            meta_parts = [escape(part) for part in (source_label, mode_label, method_label) if part]
            ts = account_usage.format_timestamp(entry.get('observed'))
            if isinstance(ts, tuple):
                stamp = f'<time datetime="{ts[1]}">{ts[0]}</time>'
            else:
                stamp = escape(str(ts))
            detail_parts = []
            count = int(entry.get('media_count') or 0)
            if count:
                detail_parts.append(f'{count} media item{"s" if count != 1 else ""}')
            if entry.get('detail'):
                detail_parts.append(escape(entry['detail']))
            detail_html = f'<p class="usage-detail">{" · ".join(detail_parts)}</p>' if detail_parts else ''
            rows.append(
                '<li><div class="usage-row-head">'
                f'<span class="state{tone_cls}">{escape(label)}</span>'
                f'<span class="usage-meta">{" · ".join(meta_parts)}</span>'
                f'<span class="usage-time">{stamp}</span></div>{detail_html}</li>'
            )
        inner += ''.join(rows) + '</ol>'
    return f'<details class="account-usage"><summary>Usage history <span class="muted">{escape(hint)}</span></summary>{inner}</details>'


def _active_bilibili_qr():
    from ...platforms import bilibili

    sess = c.get_setting('bilibili_qr_session')
    if not isinstance(sess, dict):
        return None
    created = sess.get('created_at')
    login_url = sess.get('login_url')
    if (not isinstance(created, (int, float)) or isinstance(created, bool)
            or not isinstance(login_url, str)
            or not 0 <= time.time() - created < bilibili.QR_SESSION_TTL):
        return None
    return sess


def _bilibili_qr_panel(hidden, qr_session, *, account_id='', account_label=''):
    from ...platforms import bilibili
    from ...platforms.bilibili import qr_svg

    fields = hidden + hidden_field('id', account_id)
    active = qr_session and str(qr_session.get('account_id') or '') == account_id
    if active:
        svg = qr_svg.render_svg(qr_session['login_url'])
        remaining = max(1, int(bilibili.QR_SESSION_TTL - (time.time() - qr_session['created_at'])))
        if qr_session.get('phase') == 'scanned':
            status_html = '<span class="state warn">Scanned — awaiting confirmation</span>'
            steps = ('<p>Tap <strong>Confirm login</strong> on your phone in the Bilibili app, '
                     'then click <strong>Check scan &amp; save cookies</strong>.</p>')
        else:
            status_html = f'<span class="state">Waiting for scan</span> <span class="muted">Expires in ~{remaining}s</span>'
            steps = ('<p>1. Open the <strong>Bilibili mobile app</strong> and scan this QR code.<br>'
                     '2. Tap <strong>Confirm login</strong> on your phone, then click '
                     '<strong>Check scan &amp; save cookies</strong>.</p>')
        regen_fields = fields + hidden_field('label', qr_session.get('label', ''))
        controls = (
            '<div class="actions">'
            + form('bilibili-qr', fields, button('Check scan & save cookies', 'poll'))
            + form('bilibili-qr', regen_fields, button('New QR code', 'generate', kind='secondary'))
            + form('bilibili-qr', fields, button('Cancel', 'cancel', kind='secondary'))
            + '</div>'
        )
        return (f'<div class="qr-panel"><div class="qr-frame">{svg}</div>'
                f'<div class="qr-copy"><p>{status_html}</p>{steps}{controls}</div></div>')

    if account_id:
        note = ('<p class="muted">Scan with the Bilibili mobile app to refresh saved cookies '
                '(<code>SESSDATA</code>, <code>bili_jct</code>, <code>DedeUserID</code>, and active risk cookies) '
                'without exporting browser files.</p>')
        aria = f'Generate Bilibili QR code to refresh {account_label}' if account_label else ''
        return note + form('bilibili-qr', fields,
                           button('Generate QR code to refresh cookies', 'generate', kind='secondary', aria_label=aria))

    controls = (
        field('label', 'Account name (optional — defaults to Bilibili username)', attrs='maxlength="60"')
        + button('Generate Bilibili QR code', 'generate')
    )
    return ('<p class="muted">Sign in directly with the Bilibili mobile app QR scanner to save verified cookies '
            'and VIP status.</p>' + form('bilibili-qr', fields, controls))


def _account_record(platform, prefix, item, primary, maintenance=None, *, checks=None, gateway=False, session_fields='',
                    platform_cooldown=(0, ''), can_simulate=False, usage=None, qr_session=None):
    from . import maintenance_console

    entry = prefix + hidden_field('id', item['id']) + hidden_field('revision', item['revision'])
    label = escape(item['label'])
    key = escape(item['id'], quote=True)
    state = _credential_state(item['enabled'], primary)
    if item.get('pending_profile') and not item.get('stored_cookie_set') and not item['enabled']:
        state = '<span class="state warn">Awaiting verification</span>'
    quick_actions = _credential_actions(item, primary, 'account')
    header_actions = form('account', entry, quick_actions) if quick_actions else ''
    body = (f'<article class="account-card" id="account-{key}" aria-labelledby="name-{key}">'
            f'<header class="account-card-head"><div class="account-card-title">'
            f'<h3 class="account-identity" id="name-{key}">{label}</h3>{state}</div>'
            f'{header_actions}</header>')
    source, detail = _account_summary(platform, item, maintenance)
    has_browser = platform in ('instagram', 'youtube')
    facts = [f'<div><dt>Download sign-in method</dt><dd>{source}</dd></div>']
    slot = item.get('owned_profile', '')
    if has_browser and not (item.get('pending_profile') or item.get('browser_profile')) and browser_profiles.valid_slot(platform, slot):
        ordinal = slot.partition('-')[2] or '1'
        facts.append(f'<div><dt>Dedicated browser</dt><dd>{accounts.LABELS[platform]} {ordinal}</dd></div>')
    facts.append(f'<div><dt>Latest status</dt><dd>{escape(detail)}</dd></div>')
    if platform == 'bilibili':
        ch = item.get('cookie_health') or {}
        ch_status = ch.get('status') or 'empty'
        badge_map = {
            'fresh': '<span class="state on">Fresh</span>',
            'aging': '<span class="state warn">Aging</span>',
            'expired': '<span class="state err">Expired</span>',
        }
        health_badge = badge_map.get(ch_status, '<span class="state">Empty</span>')
        cookie_count = int(item.get('cookie_count') or 0)
        meta_parts = [f'{cookie_count} cookie{"s" if cookie_count != 1 else ""}']
        if item.get('updated'):
            meta_parts.append(f'{int(ch.get("age_days") or 0)}d old')
        facts.append(f'<div><dt>Cookie health</dt><dd>{health_badge} {escape(" · ".join(meta_parts))}</dd></div>')
        exp_ts = item.get('auth_cookie_expires_at')
        exp_days = ch.get('expires_in_days')
        if exp_ts:
            exp_text = account_maintenance.date(exp_ts)
            if exp_days is not None:
                exp_text += f' ({exp_days}d left)'
        elif item.get('updated') and exp_days is not None:
            exp_text = f'Review in {exp_days}d (28d window)'
        else:
            exp_text = 'No explicit expiry'
        facts.append(f'<div><dt>Cookie expires</dt><dd>{escape(exp_text)}</dd></div>')
        prof = item.get('bili_profile')
        if isinstance(prof, dict) and (prof.get('uname') or prof.get('mid')):
            vip_text = 'VIP' if prof.get('is_vip') else 'Standard'
            if prof.get('is_vip') and prof.get('vip_due_at'):
                vip_text += f' (until {account_maintenance.date(prof["vip_due_at"])})'
            prof_parts = [
                prof.get('uname') or '',
                f'UID {prof["mid"]}' if prof.get('mid') else '',
                vip_text,
            ]
            facts.append(f'<div><dt>Bilibili account</dt><dd>{escape(" · ".join(filter(None, prof_parts)))}</dd></div>')
    last_used = max(item.get('last_used') or 0, (usage or {}).get('last_observed') or 0)
    facts.append(f'<div><dt>Last used</dt><dd>{account_maintenance.date(last_used) if last_used else "Never"}</dd></div>')
    if has_browser:
        body += '<div class="account-signin" role="group" aria-label="Download sign-in method">'
        body += _signin_switch(platform, item, entry)
    body += '<dl class="account-facts">' + ''.join(facts) + '</dl>'
    if platform == 'bilibili' and item['enabled'] and item.get('cookie_set'):
        verify_form = form(
            'bilibili-verify-account',
            session_fields + hidden_field('id', item['id']),
            button('Verify sign-in', kind='secondary', aria_label=f'Verify Bilibili sign-in for {item["label"]}'),
        )
        body += f'<div class="account-browser-tools">{verify_form}</div>'
    if has_browser:
        check = (checks or {}).get((platform, item['id']), {})
        body += ('<div class="account-browser-tools">'
                 + _browser_controls(platform, item, entry, gateway, check, platform_cooldown) + '</div>')
        switching = item.get('browser_profile') or item.get('pending_profile')
        if item.get('pending_profile'):
            body += '<p class="callout">Downloads for this account are paused until its browser is verified.</p>'
        has_backup = item.get('cookie_backup_set') or item.get('stored_cookie_set')
        if switching and not has_backup:
            cookie_summary = 'Switch to imported cookies <span class="muted">Upload cookies to enable</span>'
        else:
            cookie_summary = 'Edit imported cookies <span class="muted">Update stored cookies</span>'
        body += (f'<details class="cookie-method"><summary>{cookie_summary}</summary>'
                 + _account_edit(platform, entry, item) + '</details></div>')
    body += '<div class="account-details">'
    if platform == 'bilibili':
        qr_open = ' open' if (qr_session and qr_session.get('account_id') == item['id']) else ''
        body += (f'<details{qr_open}><summary>Refresh cookies with QR code '
                 '<span class="muted">Bilibili mobile app</span></summary>'
                 + _bilibili_qr_panel(session_fields, qr_session, account_id=item['id'], account_label=item['label'])
                 + '</details>')
    body += _account_usage_section(usage)
    if can_simulate and item['enabled']:
        sim_fields = entry + hidden_field('scope', 'accounts')
        sim_controls = (
            '<div class="sim-controls">'
            + field('url', 'Bilibili video URL' if platform == 'bilibili' else f'{accounts.LABELS[platform]} post or story URL', 'url',
                    attrs='required maxlength="2048" placeholder="https://…"')
            + button('Test account response', kind='secondary', aria_label=f'Test response using {item["label"]}')
            + '</div>'
        )
        body += ('<details><summary>Test response with URL <span class="muted">Simulate Telegram request</span></summary>'
                 + form('pool-check/' + platform, sim_fields, sim_controls) + '</details>')
    if maintenance:
        heading = 'Credential dates' if platform == 'instagram' and not item.get('browser_profile') else 'Sign-in checks and dates'
        body += (f'<details><summary>{heading} <span class="muted">Diagnostics</span></summary><div class="account-checks">'
                 + maintenance_console.account_checks(maintenance, session_fields, checks or {}, True)
                 + '</div>' + account_maintenance.dates(maintenance) + '</details>')
    manage_hint = 'Rename or remove' if has_browser else 'Edit cookies, rename, or remove'
    body += f'<details class="account-settings"><summary>Manage account <span class="muted">{manage_hint}</span></summary>'
    if has_browser:
        rename = field('label', 'Account name', value=item['label'], attrs='maxlength="60" required')
        body += form('account', entry, rename + button('Save name', 'save'))
    else:
        body += _account_edit(platform, entry, item)
    if not item['enabled'] and not primary:
        confirm = field('confirm_label', f'Type the account name “{label}” to confirm',
                        attrs='required maxlength="60" autocomplete="off"')
        warning = (' Its dedicated browser is retired immediately. Its data is erased after any active '
                   'session finishes. Reassignment is possible only after cleanup succeeds.'
                   if item.get('owned_profile') else '')
        body += ('<details><summary>Delete account…</summary><p>This permanently removes this account.'
                 + warning + '</p>' + form('account', entry, confirm + button('Delete account permanently', 'delete', kind='danger'))
                 + '</details>')
    return body + '</details></div></article>'


def _render_check_preview(platform, check, *, general=True):
    state = check['state']
    tone = ' is-ok' if state == 'passed' else (' is-err' if state == 'failed' else '')
    badge_tone = ' on' if state == 'passed' else (' err' if state == 'failed' else ' warn')
    meta_parts = [f'<span class="state{badge_tone}">{escape(state.capitalize())}</span>']
    if check.get('account_label'):
        meta_parts.append(f'Account: <strong>{escape(check["account_label"])}</strong>')
    preview = f'<div class="tg-preview{tone}" role="status"><div class="tg-preview-meta">{" · ".join(meta_parts)}</div>'
    if check.get('simulated_reply'):
        preview += f'<p><strong>{escape(check["simulated_reply"])}</strong></p>'
    if check.get('detail'):
        preview += f'<p>{escape(check["detail"])}</p>'
    if not check.get('simulated_reply') and not check.get('detail'):
        summary = ' · '.join(escape(part) for part in (state.capitalize(), check.get('account_label', '')) if part)
        preview += f'<p>Last check: {summary}</p>'
    pending = state == 'queued' and check['requested'] >= time.time() - pool_checks.QUEUE_TTL
    if pending or state == 'running':
        url = escape(c.BASE + accounts_path(platform, general=general, refresh=True), quote=True)
        preview += f'<p><a class="inline-link-btn" href="{url}">Refresh check status</a></p>'
    return preview + '</div>', (pending or state == 'running')


def _pool_check(platform, hidden, polling, downloads, *, items=(), general=True):
    check = pool_checks.latest(platform)
    heading = '<h3>Download check</h3>' if general else (
        '<div class="section-head"><h3>Simulate Telegram request</h3>'
        '<span class="muted">Test post, reel, video, or story URL</span></div>'
    )
    body = heading
    in_flight = False
    if check:
        preview, in_flight = _render_check_preview(platform, check, general=general)
        body += preview
        if in_flight:
            return body if general else f'<section class="sim-panel" id="pool-simulator">{body}</section>'
    if not polling:
        msg = f'<p><a href="{c.BASE}">Enable Telegram polling</a> to test a download.</p>'
        return (body + msg) if general else f'<section class="sim-panel" id="pool-simulator">{body}{msg}</section>'
    if not downloads:
        msg = f'<p><a href="{c.BASE}features#download_{platform}">Enable this platform in Features</a> to test a download.</p>'
        return (body + msg) if general else f'<section class="sim-panel" id="pool-simulator">{body}{msg}</section>'

    options = ['<option value="">Pool policy (Auto)</option>']
    for account in items:
        suffix = '' if account['enabled'] else ' — Disabled'
        options.append(f'<option value="{escape(account["id"], quote=True)}">'
                       f'{escape(account["label"])}{suffix}</option>')
    selector = (f'<label class="compact-select">Account<select name="account_id">{"".join(options)}</select></label>'
                if items else '')
    scope_field = '' if general else hidden_field('scope', 'accounts')
    url_input = field('url', 'Bilibili video URL (BV, av or b23.tv)' if platform == 'bilibili' else f'{accounts.LABELS[platform]} URL (post, video, or story)', 'url',
                      attrs='required maxlength="2048" placeholder="https://…"')
    cta = button('Test download', kind='secondary') if general else button('Simulate request')
    controls = f'<div class="sim-controls">{selector}{url_input}{cta}</div>'
    rendered = body + form('pool-check/' + platform, hidden + scope_field, controls)
    return rendered if general else f'<section class="sim-panel" id="pool-simulator">{rendered}</section>'


def _add_accounts(platform, prefix, *, session_fields='', qr_session=None):
    section = '<section class="account-add-panel"><h3>Add account</h3>'
    if platform in ('instagram', 'youtube'):
        section += ('<details><summary>Add account with a browser</summary>'
                    + form('maintenance/add-profile-account', prefix,
                           field('label', 'Account name', attrs='required maxlength="60"')
                           + button('Create browser account')) + '</details>')
    if platform == 'bilibili':
        qr_open = ' open' if (qr_session and not qr_session.get('account_id')) else ''
        section += (f'<details id="bilibili-qr"{qr_open}><summary>Add account with Bilibili QR code '
                    '<span class="muted">Recommended</span></summary>'
                    + _bilibili_qr_panel(session_fields, qr_session) + '</details>')
    section += ('<details><summary>Add account with cookies</summary>'
                + _account_edit(platform, prefix + hidden_field('id', '')) + '</details>')
    return section + '</section>'


def _instagram_status(items, hidden, cooldown, health, checks):
    until, reason = cooldown
    refresh = escape(c.BASE + accounts_path('instagram', general=True, refresh=True), quote=True)
    section = '<h3>Request cooldown</h3>'
    actions = f'<a class="refresh-link" href="{refresh}">Refresh now</a>'
    if until > time.time():
        section += ('<p class="callout">Instagram requests are paused until at least '
                    + account_maintenance.date(until) + '. ' + escape(instagram_limit_message(reason, 'en')) + '.</p>')
        actions += form('instagram-cancel-cooldown', hidden + hidden_field('until', until),
                        button('Cancel cooldown', kind='secondary'))
    else:
        section += '<p>No active Instagram cooldown.</p>'
    section += f'<div class="actions">{actions}</div>'
    section += '<h3>Account status</h3>'
    if items:
        section += '<ul>'
        for item in items:
            key = ('instagram', item['id'])
            source, detail = _account_summary('instagram', item, health.get(key))
            check = checks.get(key, {})
            if (check.get('candidate_profile') and check['candidate_profile'] == item.get('owned_profile')
                    and check.get('revision') == item['revision'] and check.get('state') in _SWITCH_RESULT):
                detail += ' · Browser verification ' + check['state'].replace('_', ' ')
            url = escape(c.BASE + accounts_path('instagram', account_id=item['id']), quote=True)
            section += (f'<li><a href="{url}">{escape(item["label"])}</a> · '
                        f'{escape(source)} · {escape(detail)}</li>')
        section += '</ul>'
    else:
        section += '<p>No Instagram accounts.</p>'
    return section


def _bilibili_status(hidden, cooldown):
    until, _ = cooldown
    refresh = escape(c.BASE + accounts_path('bilibili', general=True, refresh=True), quote=True)
    section = '<h3>Request cooldown</h3>'
    actions = f'<a class="refresh-link" href="{refresh}">Refresh now</a>'
    if until > time.time():
        section += ('<p class="callout">Bilibili requests are paused until at least '
                    + account_maintenance.date(until) + '.</p>')
        actions += form('bilibili-cancel-cooldown', hidden + hidden_field('until', until),
                        button('Cancel cooldown', kind='secondary'))
    else:
        section += '<p>No active Bilibili cooldown.</p>'
    section += f'<div class="actions">{actions}</div>'
    return section


def _platform_settings(platform, pool, hidden, prefix, status):
    from ...core import features
    from . import maintenance_console

    label = accounts.LABELS[platform]
    section = (f'<section class="platform-settings"><h2>{label} settings</h2>'
               f'<p>Download settings apply to all {label} accounts.</p>' + status)
    choices = [('primary', 'Use primary account'), ('round_robin', 'Rotate enabled accounts')]
    options = ''.join(f'<option value="{value}"{" selected" if pool["policy"] == value else ""}>{title}</option>'
                      for value, title in choices)
    controls = f'<label>Account selection<select name="policy">{options}</select></label>'
    if pool['items'] and pool['policy'] == 'primary' and not pool['primary']:
        controls += '<p>Choose an enabled account as primary or switch to rotation.</p>'
    section += form('account', prefix, controls + button('Save selection', 'policy', kind='secondary'))
    section += _pool_check(platform, hidden, c.get_setting('enabled', False),
                           features.snapshot()['download_' + platform], items=pool['items'], general=True)
    if platform == 'instagram':
        section += ('<details><summary>Instagram browser shows HTTP 429?</summary>'
                    '<p>If Instagram returns HTTP 429 in noVNC, pause automated Instagram requests '
                    'for at least 15 minutes before trying again.</p>'
                    + form('instagram-pause', hidden, button('Report HTTP 429 and pause Instagram', kind='secondary'))
                    + '</details>')
    return (section + '</section><section class="service-settings"><h2>Across all platforms</h2>'
            + maintenance_console.owner_extras(prefix) + '</section>')


def _settings_link(label, platform, general, current):
    url = escape(c.BASE + accounts_path(platform, general=general), quote=True)
    selected = ' aria-current="page"' if current else ''
    return f'<a href="{url}"{selected}>{label}</a>'


def pools(hidden, selected_platform=None, scope=''):
    from ...accounts import login_health
    from . import maintenance_console

    platform = selected_platform if selected_platform in accounts.PLATFORMS else 'instagram'
    general = scope == 'general'
    data = c.rpc(c.SECRET_SOCKET, '/accounts')
    pool = data[platform]
    prefix = hidden + hidden_field('platform', platform)
    scope_tabs = (_settings_link('Account settings', platform, False, not general)
                  + _settings_link('General settings', platform, True, general))
    platform_tabs = ''.join(_settings_link(accounts.LABELS[key], key, general, key == platform)
                            for key in accounts.PLATFORMS)
    workspace = (f'<div class="accounts-workspace" id="{platform}">'
                 f'<nav class="account-scope-tabs" aria-label="Settings scope">{scope_tabs}</nav>'
                 f'<nav class="account-tabs" aria-label="Account platforms">{platform_tabs}</nav>')
    pause = ''
    cooldown = (0, '')
    if platform in ('instagram', 'bilibili'):
        cooldown = c.platform_cooldown(platform)
        until, _ = cooldown
        if not general and until > time.time():
            url = escape(c.BASE + accounts_path(platform, general=True), quote=True)
            label_name = accounts.LABELS[platform]
            pause = (f'<p class="callout">{label_name} requests are paused until at least ' + account_maintenance.date(until)
                     + f'. <a href="{url}">View {label_name} settings</a></p>')
    items = pool['items']
    health, checks = {}, {}
    if items and (not general or platform == 'instagram'):
        health = {(row['platform'], row['id']): row for row in account_maintenance.list_accounts(data)}
        checks = login_health.check_requests()
    if general:
        if platform == 'instagram':
            status = _instagram_status(items, hidden, cooldown, health, checks)
        elif platform == 'bilibili':
            status = _bilibili_status(hidden, cooldown)
        else:
            status = ''
        return workspace + _platform_settings(platform, pool, hidden, prefix, status) + '</div>'

    from ...core import features
    polling_on = c.get_setting('enabled', False)
    downloads_on = features.snapshot()['download_' + platform]
    simulator = _pool_check(platform, hidden, polling_on, downloads_on, items=items, general=False)
    count = f'{sum(item["enabled"] for item in items)} of {len(items)} enabled' if items else 'No accounts'
    section = (f'<div class="account-list-head"><h2>{accounts.LABELS[platform]} accounts</h2>'
               f'<p>{count}</p></div>' + pause + simulator)
    qr_session = _active_bilibili_qr() if platform == 'bilibili' else None
    if items:
        gateway = maintenance_console._can_connect()
        usage_map = account_usage.by_platform(platform)
        cards = (_account_record(platform, prefix, item, pool['primary'] == item['id'], health.get((platform, item['id'])),
                                 checks=checks, gateway=gateway, session_fields=hidden, platform_cooldown=cooldown,
                                 can_simulate=bool(polling_on and downloads_on), usage=usage_map.get(item['id']),
                                 qr_session=qr_session)
                 for item in items)
        section += '<div class="accounts-list">' + ''.join(cards) + '</div>'
    elif platform == 'bilibili':
        section += '<p>Anonymous downloads use publicly available formats only while this pool is empty. Adding an account requires verified sign-in for downloads.</p>'
    elif platform in ('threads', 'youtube'):
        section += '<p>Downloads can use public access while this pool is empty.</p>'
    return workspace + section + _add_accounts(platform, prefix, session_fields=hidden, qr_session=qr_session) + '</div>'


def _key_pool_section(hidden, provider, heading, empty_note, key_label, summary_label, items):
    body = f'<h3>{heading}</h3>'
    if not items:
        body += f'<p>{empty_note}</p>'
    provider_field = hidden_field('provider', provider)
    for item in items:
        entry = hidden + provider_field + hidden_field('id', item['id'])
        label = escape(item['label'])
        test_btn = form(
            'translation-test',
            hidden + hidden_field('target', f'{provider}:{item["id"]}'),
            button('Test', kind='secondary', aria_label=f'Test key {item["label"]}'),
        )
        body += ('<div class="record"><div class="record-info">'
                 + f'<strong>{label}</strong> ' + _credential_state(item['enabled'], item['primary'])
                 + '</div><div class="actions">' + test_btn
                 + form('api-key', entry, _credential_actions(item, item['primary'], 'key')) + '</div></div>')
        controls = field('label', 'Key name', value=item['label'], attrs='required maxlength="60"')
        controls += field('key', 'Replacement key (leave blank to keep the saved key)', 'password',
                          attrs='autocomplete="new-password"')
        body += (f'<details><summary aria-label="Edit key {label}">Edit key <span class="muted">{label}</span></summary>'
                 + form('api-key', entry, controls + button('Save changes', 'save',
                        aria_label=f'Save changes to {item["label"]}')) + '</details>')
    entry = hidden + provider_field + hidden_field('id', '')
    controls = field('label', 'Key name', attrs='required maxlength="60"')
    controls += field('key', key_label, 'password', attrs='required autocomplete="new-password"')
    return body + ('<details' + ('' if items else ' open') + f'><summary>{summary_label}</summary>'
                   + form('api-key', entry, controls + button('Add key', 'save')) + '</details>')


def _translation_simulator(hidden, gemini_items, openai_items, result):
    from .service_tests import DEFAULT_SAMPLE

    options = ['<option value="default">Default pipeline (Gemini → OpenAI fallback)</option>']
    for item in gemini_items:
        state_note = '' if item['enabled'] else ' (Disabled)'
        options.append(f'<option value="gemini:{escape(item["id"], quote=True)}">'
                       f'Gemini · {escape(item["label"])}{state_note}</option>')
    for item in openai_items:
        state_note = '' if item['enabled'] else ' (Disabled)'
        options.append(f'<option value="openai:{escape(item["id"], quote=True)}">'
                       f'OpenAI · {escape(item["label"])}{state_note}</option>')
    preview = ''
    sample_val = DEFAULT_SAMPLE
    if result:
        ok = bool(result.get('ok'))
        tone = ' is-ok' if ok else ' is-err'
        badge = '<span class="state on">Passed</span>' if ok else '<span class="state err">Failed</span>'
        latency = f' · {int(result.get("latency_ms", 0))} ms' if result.get('latency_ms') else ''
        provider_info = escape(str(result.get('provider', '')))
        sample_val = str(result.get('input') or DEFAULT_SAMPLE)
        preview = (f'<div class="tg-preview{tone}" role="status">'
                   f'<div class="tg-preview-meta">{badge}{latency} · {provider_info}</div>'
                   f'<p><strong>User:</strong> <code>/translate {escape(sample_val)}</code></p>'
                   f'<p><strong>Bot:</strong> {escape(str(result.get("reply", "")))}</p></div>')
    controls = (
        '<div class="sim-controls">'
        + f'<label class="compact-select">Target<select name="target">{"".join(options)}</select></label>'
        + field('text', 'Simulated Telegram message', value=sample_val,
                attrs='maxlength="500" required autocomplete="off"')
        + button('Simulate /translate')
        + '</div>'
    )
    return ('<section class="sim-panel" id="translation-test">'
            '<div class="section-head"><h2>Simulate Telegram /translate</h2>'
            '<span class="muted">Test Gemini default &amp; OpenAI fallback</span></div>'
            + preview + form('translation-test', hidden, controls) + '</section>')


def ask_settings_controls(hidden, *, post_route='ask-settings', action_name=''):
    from ...ai import ask

    cfg = ask.load_settings()
    model_opts = []
    for slug, meta in ask.ASK_MODELS.items():
        selected = ' selected' if slug == cfg['model'] else ''
        model_opts.append(f'<option value="{escape(slug, quote=True)}"{selected}>{escape(meta["label"])} ({escape(slug)})</option>')
    level_opts = []
    for lvl, title in ask.THINKING_LEVELS.items():
        selected = ' selected' if lvl == cfg['thinking_level'] else ''
        level_opts.append(f'<option value="{escape(lvl, quote=True)}"{selected}>{escape(title)}</option>')
    search_checked = 'checked' if cfg['web_search'] else ''
    controls = (
        '<div class="field-grid">'
        + f'<label>Gemini model<select name="model">{"".join(model_opts)}</select></label>'
        + f'<label>Reasoning level<select name="thinking_level">{"".join(level_opts)}</select></label>'
        + '</div>'
        + f'<label class="check"><input type="checkbox" name="web_search" value="1" {search_checked}>'
        + 'Enable Google Search web grounding (online search)</label>'
        + button('Save /ask settings', action_name, kind='secondary' if post_route == 'features' else '')
    )
    return form(post_route, hidden, controls)


def _ask_simulator(hidden, gemini_items, result):
    from ...ai import ask
    from .service_tests import DEFAULT_ASK_QUOTE, DEFAULT_ASK_SAMPLE

    cfg = ask.load_settings()
    search_badge = ('<span class="state on">Web search on</span>'
                    if cfg['web_search'] else '<span class="state">Web search off</span>')
    options = [f'<option value="default">Default Gemini pool ({escape(cfg["model"])} · {escape(cfg["effective_thinking_level"])})</option>']
    for item in gemini_items:
        state_note = '' if item['enabled'] else ' (Disabled)'
        options.append(f'<option value="gemini:{escape(item["id"], quote=True)}">'
                       f'Gemini · {escape(item["label"])}{state_note}</option>')
    preview = ''
    sample_val = DEFAULT_ASK_SAMPLE
    quote_val = DEFAULT_ASK_QUOTE
    if result:
        ok = bool(result.get('ok'))
        tone = ' is-ok' if ok else ' is-err'
        badge = '<span class="state on">Passed</span>' if ok else '<span class="state err">Failed</span>'
        latency = f' · {int(result.get("latency_ms", 0))} ms' if result.get('latency_ms') else ''
        provider_info = escape(str(result.get('provider', '')))
        sample_val = str(result.get('input') or DEFAULT_ASK_SAMPLE)
        quote_val = str(result.get('quote', ''))
        quote_line = f'<p><strong>Quote content:</strong> <code>{escape(quote_val)}</code></p>' if quote_val else ''
        queries = [str(q) for q in (result.get('search_queries') or []) if str(q).strip()]
        search_line = (f'<p class="muted"><strong>Google Search queries:</strong> {escape(" · ".join(queries))}</p>'
                       if queries else '')
        preview = (f'<div class="tg-preview{tone}" role="status">'
                   f'<div class="tg-preview-meta">{badge}{latency} · {provider_info}</div>'
                   + quote_line
                   + f'<p><strong>User:</strong> <code>/ask {escape(sample_val)}</code></p>'
                   f'<p><strong>Bot:</strong> {escape(str(result.get("reply", "")))}</p>'
                   + search_line + '</div>')
    controls = (
        '<div class="sim-controls">'
        + f'<label class="compact-select">Gemini key<select name="target">{"".join(options)}</select></label>'
        + field('quote', 'Simulated quoted message (optional)', value=quote_val,
                attrs='maxlength="500" autocomplete="off"')
        + field('text', 'Simulated /ask prompt', value=sample_val,
                attrs='maxlength="500" required autocomplete="off"')
        + button('Simulate /ask')
        + '</div>'
    )
    settings_panel = (
        '<section id="ask-settings"><div class="section-head"><h2>/ask model &amp; web search</h2>'
        f'<div class="actions"><span class="state on">{escape(cfg["model_label"])} · {escape(cfg["effective_thinking_level"])}</span>'
        f'{search_badge}</div></div>'
        '<p>Choose the active Gemini model, reasoning depth, and Google Search grounding for Telegram <code>/ask</code>.</p>'
        + ask_settings_controls(hidden)
        + '</section>'
    )
    return (settings_panel
            + '<section class="sim-panel" id="ask-test">'
            '<div class="section-head"><h2>Simulate Telegram /ask</h2>'
            f'<span class="muted">{escape(cfg["model_label"])} · {escape(cfg["effective_thinking_level"])} reasoning</span></div>'
            + preview + form('ask-test', hidden, controls) + '</section>')


def keys(hidden, *, translation_test=None, ask_test=None, local_api_test=None):
    local = c.rpc(c.SECRET_SOCKET, '/local-api/status')['credentials_set']
    status = c.rpc(c.SECRET_SOCKET, '/translation/status')
    gemini_items = status.get('gemini_keys', [])
    openai_items = status.get('keys', [])
    body = _translation_simulator(hidden, gemini_items, openai_items, translation_test)
    body += _ask_simulator(hidden, gemini_items, ask_test)
    body += '<section id="translation-keys"><h2>Translation API keys</h2>'
    body += _key_pool_section(
        hidden, 'gemini', 'Gemini API keys (Default)',
        'Add a Gemini key to power /ask, /translate, and Takaneko translation (Gemini 4 Carbon · medium by default).',
        'Gemini API key', 'Add Gemini key', gemini_items)
    body += _key_pool_section(
        hidden, 'openai', 'OpenAI API keys (Fallback)',
        'Add an OpenAI key as a fallback when Gemini is unavailable or fails.',
        'OpenAI API key', 'Add OpenAI key', openai_items)
    body += '</section>'
    state = '<span class="state on">Configured</span>' if local else '<span class="state">Not configured</span>'
    la_preview = ''
    if local_api_test:
        ok = bool(local_api_test.get('ok'))
        tone = ' is-ok' if ok else ' is-err'
        badge = '<span class="state on">Reachable</span>' if ok else '<span class="state err">Attention</span>'
        la_preview = (f'<div class="tg-preview{tone}" role="status">'
                      f'<div class="tg-preview-meta">{badge}</div>'
                      f'<p>{escape(str(local_api_test.get("detail", "")))}</p></div>')
    test_local = form('local-api-test', hidden, button('Test Local API', kind='secondary'))
    body += ('<section id="local-api"><div class="section-head"><h2>Telegram Local Bot API</h2>'
             f'<div class="actions">{state}{test_local}</div></div>' + la_preview
             + '<p>Only needed for a self-hosted Telegram Bot API server.</p>')
    controls = field('api_id', 'Telegram application ID', 'password',
                     attrs='required autocomplete="new-password" inputmode="numeric"')
    controls += field('api_hash', 'Telegram application hash', 'password', attrs='required autocomplete="new-password"')
    cred_form = form('local-api', hidden, controls + button('Replace credentials' if local else 'Save credentials'))
    if local:
        body += '<details><summary>Replace Local API credentials</summary>' + cred_form + '</details></section>'
    else:
        body += cred_form + '</section>'
    return body
