"""Server-rendered Telegram service management pages."""
import re
import time
from datetime import datetime
from html import escape
from importlib.resources import files
from urllib.parse import urlencode

from .. import accounts, browser_profiles, core as c, error_log, pool_checks
from ..instagram.limit_messages import describe as instagram_limit_message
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
        rail = (f'<aside class="rail"><a class="product" href="{home}">{product}</a>'
                f'<nav aria-label="Service settings">{"".join(links)}</nav>{signout}</aside>')
        feedback = f'<p class="notice" role="status">{escape(notice)}</p>' if notice else ''
        content = ('<a class="skip" href="#main-content">Skip to content</a><div class="shell">' + rail
                   + f'<main id="main-content" tabindex="-1"><h1>{title}</h1>{feedback}{body}</main></div>')
    else:
        content = (f'<main class="entry"><p class="product">{product}</p>'
                   f'<div class="entry-card"><h1>{title}</h1>{body}</div></main>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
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
    history = ('<section id="recent-errors"><div class="section-head"><h2>Recent errors</h2>'
               f'<a href="{c.BASE}errors">View error history</a></div>'
               + errors(error_log.recent(5)) + '</section>')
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
    token_status = 'Configured' if token_set else f'<a href="#bot-token">Add bot token</a>'
    summary = ('<section id="connection-status"><div class="section-head"><h2>Connection status</h2>'
               + check + '</div><dl class="metrics"><div><dt>Polling</dt><dd>'
               + ('Enabled' if enabled else 'Paused') + '</dd></div><div><dt>Bot token</dt>'
               + f'<dd>{token_status}</dd></div><div><dt>Last API result</dt><dd>{escape(health)}</dd></div></dl></section>')
    options = (f'<label class="check"><input type="checkbox" name="enabled" value="1" {"checked" if enabled else ""}>'
               'Enable Telegram polling and processing</label>'
               f'<label class="check"><input type="checkbox" name="failure_alerts" value="1" {"checked" if alerts else ""}>'
               'Notify the owner about failures and their causes</label>')
    settings = '<section id="bot-operation"><h2>Bot operation</h2>' + form('bot-options', hidden,
                options + button('Save bot settings')) + '</section>'
    limits = []
    for platform in accounts.PLATFORMS:
        key = platform + '_media_limit'
        limits.append(field(key, accounts.LABELS[platform], 'number', value=c.get_setting(key, 20),
                            attrs='min="1" max="1000" required'))
    quota = ('<section id="media-limits"><h2>Media limits</h2><p>Media items per minute for each platform.</p>'
             + form('media-limits', hidden, '<div class="field-grid">' + ''.join(limits) + '</div>'
                    + button('Save media limits')) + '</section>')
    token_action = 'Replace bot token' if token_set else 'Save bot token'
    token = ('<section id="bot-token"><h2>Bot token</h2>' + form('bot-token', hidden,
             field('token', 'New bot token' if token_set else 'BotFather token', 'password',
                   attrs='required autocomplete="new-password" spellcheck="false"') + button(token_action)) + '</section>')
    return summary + history + (settings + quota + token if token_set else token + settings + quota)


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
    controls = (hidden_field('label', item['label']) if importing else
                field('label', 'Account name', value=item['label'] if item else '', attrs='maxlength="60" required'))
    if platform == 'youtube':
        hint = ('Paste a Netscape cookies.txt export or select the file below. '
                'Active sessions save verified cookie updates automatically. If sign-in expires, upload a new export.')
    elif platform == 'instagram':
        hint = 'Paste a Cookie header or select a Netscape cookies.txt file.'
    elif platform == 'twitter':
        hint = 'Paste a Cookie header, browser cookie JSON or Netscape cookies.txt export.'
    else:
        hint = 'Paste a Cookie header or Netscape cookies.txt export.'
    if importing:
        hint += ' Saving these cookies makes them the download sign-in method for this account.'
    elif item:
        hint += ' Leave blank to keep the saved cookies.'
    required = ' required' if item is None and platform not in ('instagram', 'youtube') else ''
    hint_id = f'cookie-format-{platform}-{item["id"] if item else "new"}'
    controls += (f'<label>Cookies<textarea name="cookie" rows="3" autocomplete="off" spellcheck="false" '
                 f'aria-describedby="{escape(hint_id,quote=True)}"{required}></textarea></label>'
                 f'<p class="muted" id="{escape(hint_id,quote=True)}">{hint}</p>')
    if platform in ('instagram', 'youtube'):
        controls += field(f'{platform}_cookie_file', 'Upload cookies.txt', 'file', attrs='accept=".txt,text/plain"')
    if importing:
        controls += button('Save and use imported cookies', 'import-cookies')
    else:
        action_label = f'Save changes to {item["label"]}' if item else f'Add account for {label}'
        controls += button('Save changes' if item else 'Add account', 'save', aria_label=action_label)
    return form('account', entry, controls, multipart=(platform in ('instagram', 'youtube')))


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
    from .. import profile_protocol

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


def _browser_controls(platform, item, entry, gateway, check, platform_cooldown):
    slot = item.get('owned_profile', '')
    generation = item.get('profile_generation', '')
    if not browser_profiles.valid_slot(platform, slot):
        return '<p class="muted">A dedicated browser is currently unavailable for this account.</p>'
    refresh = escape(c.BASE + accounts_path(platform, account_id=item['id'], refresh=True), quote=True)
    if item.get('browser_state') == 'waiting':
        return f'<p class="muted">Preparing this account’s browser. <a href="{refresh}">Refresh status</a></p>'
    if (item.get('browser_state') != 'ready' or not isinstance(generation, str)
            or not re.fullmatch('[0-9a-f]{32}', generation)):
        return '<p class="muted">This browser is currently unavailable.</p>'
    browser_name = f'{accounts.LABELS[platform]} {slot.partition("-")[2] or "1"}'
    if gateway:
        url = f'{c.BASE}maintenance/desktop/{slot}/{generation}/'
        controls = f'<a class="browser-link" href="{url}" target="_blank" rel="noopener">Open {browser_name} in noVNC ↗</a>'
    else:
        controls = '<p class="muted">The browser gateway is offline.</p>'
    fields = entry + hidden_field('generation', generation)
    if not item.get('pending_profile'):
        if item['enabled'] and not item.get('browser_profile'):
            controls += form('maintenance/use-profile', fields, button(f'Switch to browser · {browser_name}'))
            controls += '<p class="muted">Switching pauses downloads for this account until you verify its browser.</p>'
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


def _account_record(platform, prefix, item, primary, maintenance=None, *, checks=None, gateway=False, session_fields='',
                    platform_cooldown=(0, '')):
    from . import maintenance_console

    entry = prefix + hidden_field('id', item['id']) + hidden_field('revision', item['revision'])
    label = escape(item['label'])
    key = escape(item['id'], quote=True)
    state = _credential_state(item['enabled'], primary)
    if item.get('pending_profile') and not item.get('stored_cookie_set') and not item['enabled']:
        state = '<span class="state">Awaiting verification</span>'
    body = (f'<article class="account-card" id="account-{key}" aria-labelledby="name-{key}">'
            f'<header class="account-card-head"><h3 class="account-identity" id="name-{key}">{label}</h3>'
            + state + '</header>')
    source, detail = _account_summary(platform, item, maintenance)
    has_browser = platform in ('instagram', 'youtube')
    facts = [f'<div><dt>Download sign-in method</dt><dd>{source}</dd></div>']
    slot = item.get('owned_profile', '')
    if has_browser and not (item.get('pending_profile') or item.get('browser_profile')) and browser_profiles.valid_slot(platform, slot):
        ordinal = slot.partition('-')[2] or '1'
        facts.append(f'<div><dt>Dedicated browser</dt><dd>{accounts.LABELS[platform]} {ordinal}</dd></div>')
    facts.append(f'<div><dt>Latest status</dt><dd>{escape(detail)}</dd></div>')
    if has_browser:
        body += '<div class="account-signin" role="group" aria-label="Download sign-in method">'
    body += '<dl class="account-facts">' + ''.join(facts) + '</dl>'
    if has_browser:
        check = (checks or {}).get((platform, item['id']), {})
        body += ('<div class="account-browser-tools">'
                 + _browser_controls(platform, item, entry, gateway, check, platform_cooldown) + '</div>')
        switching = item.get('browser_profile') or item.get('pending_profile')
        if item.get('pending_profile'):
            body += '<p>Downloads for this account are paused until its browser is verified.</p>'
        if switching and item.get('stored_cookie_set'):
            body += form('account', entry, button('Use saved cookies', 'restore-cookies', kind='secondary'))
        title = 'Switch to imported cookies' if switching else 'Update imported cookies'
        body += (f'<details class="cookie-method"><summary>{title}</summary>'
                 + _account_edit(platform, entry, item) + '</details></div>')
    body += '<div class="account-details">'
    if maintenance:
        heading = 'Credential dates' if platform == 'instagram' and not item.get('browser_profile') else 'Sign-in checks and dates'
        body += (f'<details><summary>{heading}</summary><div class="account-checks">'
                 + maintenance_console.account_checks(maintenance, session_fields, checks or {}, True)
                 + '</div>' + account_maintenance.dates(maintenance) + '</details>')
    body += '<details class="account-settings"><summary>Manage account</summary>'
    if has_browser:
        rename = field('label', 'Account name', value=item['label'], attrs='maxlength="60" required')
        body += form('account', entry, rename + button('Save name', 'save'))
    else:
        body += _account_edit(platform, entry, item)
    controls = _credential_actions(item, primary, 'account')
    if controls:
        body += form('account', entry, controls)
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


def _pool_check(platform, hidden, polling, downloads):
    import time

    check = pool_checks.latest(platform)
    body = '<h3>Download check</h3>'
    if check:
        result = ' · '.join(escape(part) for part in
                            (check['state'].capitalize(), check['account_label'], check['detail']) if part)
        body += f'<p>Last check: {result}</p>'
        pending = check['state'] == 'queued' and check['requested'] >= time.time() - pool_checks.QUEUE_TTL
        if pending or check['state'] == 'running':
            url = escape(c.BASE + accounts_path(platform, general=True, refresh=True), quote=True)
            return body + f'<a href="{url}">Refresh check status</a>'
    if not polling:
        return body + f'<p><a href="{c.BASE}">Enable Telegram polling</a> to test a download.</p>'
    if not downloads:
        return body + f'<p><a href="{c.BASE}features#download_{platform}">Enable this platform in Features</a> to test a download.</p>'
    controls = field('url', f'{accounts.LABELS[platform]} post URL', 'url', attrs='required maxlength="2048"')
    controls += button('Test download', kind='secondary')
    return body + form('pool-check/' + platform, hidden, controls)


def _add_accounts(platform, prefix):
    section = '<section class="account-add-panel"><h3>Add account</h3>'
    if platform in ('instagram', 'youtube'):
        section += ('<details><summary>Add account with a browser</summary>'
                    + form('maintenance/add-profile-account', prefix,
                           field('label', 'Account name', attrs='required maxlength="60"')
                           + button('Create browser account')) + '</details>')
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


def _platform_settings(platform, pool, hidden, prefix, status):
    from .. import features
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
    section += _pool_check(platform, hidden, c.get_setting('enabled', False), features.snapshot()['download_' + platform])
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
    from .. import login_health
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
    if platform == 'instagram':
        cooldown = c.platform_cooldown(platform)
        until, _ = cooldown
        if not general and until > time.time():
            url = escape(c.BASE + accounts_path(platform, general=True), quote=True)
            pause = ('<p class="callout">Instagram requests are paused until at least ' + account_maintenance.date(until)
                     + f'. <a href="{url}">View Instagram settings</a></p>')
    items = pool['items']
    health, checks = {}, {}
    if items and (not general or platform == 'instagram'):
        health = {(row['platform'], row['id']): row for row in account_maintenance.list_accounts(data)}
        checks = login_health.check_requests()
    if general:
        status = _instagram_status(items, hidden, cooldown, health, checks) if platform == 'instagram' else ''
        return workspace + _platform_settings(platform, pool, hidden, prefix, status) + '</div>'

    count = f'{sum(item["enabled"] for item in items)} of {len(items)} enabled' if items else 'No accounts'
    section = (f'<div class="account-list-head"><h2>{accounts.LABELS[platform]} accounts</h2>'
               f'<p>{count}</p></div>' + pause)
    if items:
        gateway = maintenance_console._can_connect()
        cards = (_account_record(platform, prefix, item, pool['primary'] == item['id'], health.get((platform, item['id'])),
                                 checks=checks, gateway=gateway, session_fields=hidden, platform_cooldown=cooldown)
                 for item in items)
        section += '<div class="accounts-list">' + ''.join(cards) + '</div>'
    elif platform in ('threads', 'youtube'):
        section += '<p>Downloads can use public access while this pool is empty.</p>'
    return workspace + section + _add_accounts(platform, prefix) + '</div>'


def _key_pool_section(hidden, provider, heading, empty_note, key_label, summary_label, items):
    body = f'<h3>{heading}</h3>'
    if not items:
        body += f'<p>{empty_note}</p>'
    provider_field = hidden_field('provider', provider)
    for item in items:
        entry = hidden + provider_field + hidden_field('id', item['id'])
        label = escape(item['label'])
        body += ('<div class="record"><div class="record-info">'
                 + f'<strong>{label}</strong> ' + _credential_state(item['enabled'], item['primary'])
                 + '</div>' + form('api-key', entry, _credential_actions(item, item['primary'], 'key')) + '</div>')
        controls = field('label', 'Key name', value=item['label'], attrs='required maxlength="60"')
        controls += field('key', 'Replacement key (leave blank to keep the saved key)', 'password',
                          attrs='autocomplete="new-password"')
        body += (f'<details><summary aria-label="Edit key {label}">Edit key</summary>'
                 + form('api-key', entry, controls + button('Save changes', 'save',
                        aria_label=f'Save changes to {item["label"]}')) + '</details>')
    entry = hidden + provider_field + hidden_field('id', '')
    controls = field('label', 'Key name', attrs='required maxlength="60"')
    controls += field('key', key_label, 'password', attrs='required autocomplete="new-password"')
    return body + ('<details' + ('' if items else ' open') + f'><summary>{summary_label}</summary>'
                   + form('api-key', entry, controls + button('Add key', 'save')) + '</details>')


def keys(hidden):
    local = c.rpc(c.SECRET_SOCKET, '/local-api/status')['credentials_set']
    status = c.rpc(c.SECRET_SOCKET, '/translation/status')
    body = '<section id="translation-keys"><h2>Translation API keys</h2>'
    body += _key_pool_section(
        hidden, 'gemini', 'Gemini API keys (Default)',
        'Add a Gemini key to translate text and images in Telegram (used by default).',
        'Gemini API key', 'Add Gemini key', status.get('gemini_keys', []))
    body += _key_pool_section(
        hidden, 'openai', 'OpenAI API keys (Fallback)',
        'Add an OpenAI key as a fallback when Gemini is unavailable or fails.',
        'OpenAI API key', 'Add OpenAI key', status.get('keys', []))
    body += '</section>'
    state = '<span class="state on">Configured</span>' if local else '<span class="state">Not configured</span>'
    body += ('<section id="local-api"><div class="section-head"><h2>Telegram Local Bot API</h2>'
             + state + '</div><p>Only needed for a self-hosted Telegram Bot API server. '
             'Enter the application ID and hash together.</p>')
    controls = field('api_id', 'Telegram application ID', 'password',
                     attrs='required autocomplete="new-password" inputmode="numeric"')
    controls += field('api_hash', 'Telegram application hash', 'password', attrs='required autocomplete="new-password"')
    return body + form('local-api', hidden, controls + button('Replace credentials' if local else 'Save credentials')) + '</section>'
