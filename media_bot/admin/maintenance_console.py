"""Scoped web routes for the paired maintenance computer."""
import os
import secrets
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import core as c, login_health
from . import maintenance_access as access, views
from .actions import resume_accounts

PAIR_CSRF = 'mb_maintenance_csrf'
START = 'maintenance/'


def _cookie(name, value, seconds):
    return ('Set-Cookie', f'{name}={value}; Path={c.BASE}{START}; Max-Age={seconds}; Secure; HttpOnly; SameSite=Strict')


def _form(action, csrf, title, fields=''):
    return views.form(START + action, views.hidden_field('csrf', csrf), fields + views.button(title))


def _page(handler, title, body, headers=()):
    return handler.respond(200, views.page(title, body), headers)


def _when(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).astimezone(ZoneInfo('Asia/Hong_Kong')).strftime('%Y-%m-%d %H:%M HKT')


def _entry(handler, cookies):
    csrf = secrets.token_urlsafe(32)
    headers = [_cookie(PAIR_CSRF, csrf, access.PAIR_SECONDS)]
    token = cookies.get(access.DEVICE_COOKIE, '')
    device = access.device(token)
    if device is None:
        body = ('<p>Request access from the computer NotSena will use. The service owner approves this device.</p>'
                + _form('pair', csrf, 'Request device pairing'))
    elif device['approved'] is None:
        code = access.pair_code(token)
        body = (f'<p>Ask the service owner to approve code <strong>{code[:6]}-{code[6:]}</strong> '
                f'before {_when(device["expires"])}. Keep this page open on the same computer.</p>'
                + _form('sign-in', csrf, 'Sign in after approval'))
    else:
        body = (f'<p>This device is paired until {_when(device["expires"])}.</p>'
                + _form('sign-in', csrf, 'Sign in as NotSena'))
    body += f'<p><a href="{c.BASE}login">Service owner sign-in</a></p>'
    return _page(handler, 'Maintenance sign-in', body, headers)


def _owner_controls(csrf):
    fields = views.field('code', 'Pairing code from the NotSena computer',
                         attrs='required minlength="12" maxlength="13" autocomplete="off"')
    body = '<section><h2>NotSena devices</h2><p>Approve only the code shown on the intended computer.</p>'
    body += _form('approve', csrf, 'Approve device', fields)
    for device in access.authorized_devices():
        detail = f'Paired {_when(device["approved"])} · expires {_when(device["expires"])}'
        body += _form('revoke', csrf, 'Revoke device', f'<p>{detail}</p>' + views.hidden_field('device', device['id']))
    return body + '</section>'


def _can_connect():
    return Path(os.environ.get('MEDIA_BOT_MAINTENANCE_GATEWAY', '/run/tsm-gateway/web.sock')).is_socket()


def _account_controls(row, csrf, requests, owner):
    fields = views.hidden_field('platform', row['platform']) + views.hidden_field('id', row['id'])
    check = requests.get((row['platform'], row['id']))
    body = ''
    if check:
        status = escape(check['state'].replace('_', ' ').capitalize())
        body += f'<p>Downloader sign-in check: {status} · {_when(check["requested_at"])}'
        if check.get('finished_at'):
            body += f' · finished {_when(check["finished_at"])}'
        if check.get('retry_at'):
            body += f' · next check allowed {_when(check["retry_at"])}'
        body += '</p>'
    if owner and row['status'] == 'login_required':
        body += f'<p>Update this downloader account in <a href="{c.BASE}accounts">Account pools</a>, then check again.</p>'
    available = not check or (check['state'] not in ('queued', 'running') and
                              (check.get('retry_at') or 0) <= time.time())
    if row['enabled'] and available:
        body += _form('check', csrf, 'Check downloader sign-in', fields)
    if row['status'] == 'verified':
        body += _form('retry', csrf, 'Retry eligible jobs', fields)
    return body


def _dashboard(csrf, owner, paired_access):
    from . import account_maintenance
    from .. import maintenance_incidents

    try:
        rows = account_maintenance.list_accounts()
    except (OSError, ValueError, KeyError):
        rows = None
    body = '<section><h2>Server browser sign-in</h2>'
    if _can_connect():
        if paired_access:
            instructions = ('<li>Open the assigned platform below from your paired computer.</li>'
                            '<li>When the platform asks you to sign in, the owner takes control and completes '
                            'the password and verification steps in the remote browser.</li>')
        else:
            instructions = ('<li>Open Instagram or YouTube below.</li><li>Sign in to that platform in the remote '
                            'browser and complete any verification it requests.</li>')
        body += ('<ol>' + instructions + '<li>Close the remote tab when finished. Reopen the same platform '
                 'to check the saved sign-in.</li></ol>')
        for platform, label in [('instagram', 'Instagram'), ('youtube', 'YouTube')]:
            body += f'<p><a href="{c.BASE}{START}desktop/{platform}/">Open {label} in noVNC</a></p>'
    else:
        body += '<p>The server browser gateway is offline or has not been installed.</p>'
    body += '</section>'
    body += ('<section><h2>Downloader accounts</h2><p>Each check verifies the credentials saved for that downloader '
             'account. The remote browser maintains its own sign-in.</p>')
    if rows is None:
        body += '<p role="alert">The account service is unavailable. Try again after it recovers.</p>'
    else:
        requests = login_health.check_requests()
        body += account_maintenance.render_accounts(rows, lambda row: _account_controls(row, csrf, requests, owner))
    if owner:
        body += f'<p><a href="{c.BASE}accounts">Import or update downloader cookies over HTTPS</a></p>'
    body += '</section><section><h2>Login incident history</h2>'
    incidents = maintenance_incidents.recent()
    if not incidents:
        body += '<p>No login incidents have been recorded.</p>'
    for event in incidents:
        state = 'Open' if event['closed'] is None else 'Resolved ' + _when(event['closed'])
        delivery = f' · webhook {escape(event["notification"])}' if paired_access else ''
        body += (f'<p>{escape(event["platform"].title())} · {state} · opened {_when(event["opened"])} · '
                 f'{escape(event["id"])}{delivery}</p>')
    body += '</section>'
    if owner:
        if paired_access:
            body += _owner_controls(csrf)
        return body + f'<p><a href="{c.BASE}">Return to the service homepage</a></p>'
    return body


def get(handler, route, cookies, owner):
    if not c.ORIGIN.startswith('https://'):
        return handler.respond(403, 'HTTPS origin required')
    paired_access = access.paired_access_enabled()
    operator = access.session(cookies) if paired_access else None
    if route.startswith(START + 'desktop-auth/'):
        platform = route.removeprefix(START + 'desktop-auth/')
        if platform not in access.PLATFORMS:
            return handler.respond(404)
        return handler.respond(204 if owner or operator else 403)
    if route != START:
        return handler.respond(404)
    if not (owner or operator):
        if not paired_access:
            return handler.redirect(c.BASE + 'login?maintenance=1')
        return _entry(handler, cookies)
    csrf = (owner or operator)['csrf']
    return handler.respond(200, views.page('Account maintenance', _dashboard(csrf, bool(owner), paired_access),
                           signed_in=True, maintenance_only=not owner, route=START,
                           session_fields=views.hidden_field('csrf', csrf)))


def post(handler, route, form, cookies, owner, csrf_matches):
    if not c.ORIGIN.startswith('https://'):
        return handler.respond(403)
    action = route.removeprefix(START)
    paired_access = access.paired_access_enabled()
    if not paired_access and action not in ('check', 'retry'):
        return handler.respond(404)
    operator = access.session(cookies) if paired_access else None
    if action in ('pair', 'sign-in'):
        if not csrf_matches(form.get('csrf'), cookies.get(PAIR_CSRF)):
            return handler.respond(403, 'Expired form')
        if action == 'pair':
            current = access.device(cookies.get(access.DEVICE_COOKIE, ''))
            if current is not None:
                return handler.redirect(c.BASE + START)
            try:
                token = access.request_device(handler._rate_key())
            except ValueError:
                return handler.respond(429, 'Try again later.')
            headers = [_cookie(access.DEVICE_COOKIE, token, access.DEVICE_SECONDS)]
        else:
            token = access.sign_in(cookies.get(access.DEVICE_COOKIE, ''))
            if token is None:
                return handler.respond(403, 'The device has not been approved. Return to maintenance sign-in.')
            headers = [_cookie(access.SESSION_COOKIE, token, access.SESSION_SECONDS)]
        return handler.redirect(c.BASE + START, headers + [_cookie(PAIR_CSRF, '', 0)])
    principal = owner or operator
    if not principal:
        return handler.respond(401)
    if not csrf_matches(form.get('csrf'), principal['csrf']):
        return handler.respond(403, 'Expired form')
    if action in ('approve', 'revoke'):
        if not owner:
            return handler.respond(403)
        done = access.approve(form.get('code', '')) if action == 'approve' else access.revoke(form.get('device', ''))
        if not done:
            return handler.respond(400, 'Unknown device or expired pairing code.')
    elif action == 'logout' and operator:
        access.sign_out(operator)
        return handler.redirect(c.BASE + START, [_cookie(access.SESSION_COOKIE, '', 0)])
    elif action == 'check':
        platform, key = form.get('platform'), form.get('id')
        if platform not in access.PLATFORMS or not key:
            return handler.respond(400)
        try:
            login_health.request_check(platform, key)
        except ValueError:
            return handler.respond(409, 'The account cannot be checked now. Review its status in maintenance.')
    elif action == 'retry':
        from . import account_maintenance
        platform, key = form.get('platform'), form.get('id')
        if platform not in access.PLATFORMS or not key:
            return handler.respond(400)
        rows = account_maintenance.list_accounts()
        if not any(r['platform'] == platform and r['id'] == key and r['enabled'] and
                   r['status'] == 'verified' for r in rows):
            return handler.respond(409, 'Verify the current downloader credential before retrying its jobs.')
        resume_accounts(platform, key, only_assigned=True)
    else:
        return handler.respond(404)
    return handler.redirect(c.BASE + START)
