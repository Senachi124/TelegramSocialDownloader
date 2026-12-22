"""Scoped web routes for the paired maintenance computer."""
import os
import re
import secrets
import time
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from ...accounts import pool as accounts, login_health
from ... import core as c
from ...browser import profiles as browser_profiles
from . import maintenance_access as access, views
from .actions import destination, resume_accounts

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


def _owner_controls(session_fields):
    fields = views.field('code', 'Pairing code from the NotSena computer',
                         attrs='required minlength="12" maxlength="13" autocomplete="off"')
    body = '<section><h2>NotSena devices</h2><p>Approve only the code shown on the intended computer.</p>'
    body += views.form(START + 'approve', session_fields, fields + views.button('Approve device'))
    for device in access.authorized_devices():
        detail = f'Paired {_when(device["approved"])} · expires {_when(device["expires"])}'
        body += views.form(START + 'revoke', session_fields + views.hidden_field('device', device['id']),
                           f'<p>{detail}</p>' + views.button('Revoke device'))
    return body + '</section>'


def _can_connect():
    return Path(os.environ.get('MEDIA_BOT_MAINTENANCE_GATEWAY', '/run/tsm-gateway/web.sock')).is_socket()


def account_checks(row, session_fields, requests, owner):
    fields = views.hidden_field('platform', row['platform']) + views.hidden_field('id', row['id'])
    can_check = row['status'] != 'pending_profile' and (row['platform'] != 'instagram' or bool(row.get('browser_profile')))
    check = requests.get((row['platform'], row['id']))
    if check and check.get('revision') != row.get('revision'):
        check = None
    body = ''
    if check and (can_check or check.get('candidate_profile')):
        status = escape(check['state'].replace('_', ' ').capitalize())
        if check.get('candidate_profile'):
            body += f'<p>Browser sign-in verification: {status} · {_when(check["requested_at"])}'
        else:
            body += f'<p>Downloader sign-in check: {status} · {_when(check["requested_at"])}'
        if check.get('candidate_profile'):
            explanation = {
                'identity_unavailable': 'The provider did not identify the active account. Open this profile in noVNC to confirm which account or channel is signed in.',
                'identity_mismatch': 'Another account is signed in. Switch back to the account originally linked to this profile.',
                'challenge': 'The provider requested additional verification. Open this profile in noVNC to review it.',
                'http_429': 'Instagram limited requests. Wait before retrying and keep this account’s current sign-in method.',
                'forbidden': 'The provider refused the sign-in check from this server.',
                'unverified': 'The downloader could not confirm the account in this browser profile.',
            }.get(check['state'])
            if explanation:
                body += ' · ' + explanation
        details = views._verification_details(check) if check.get('revision') == row.get('revision') else ''
        if details:
            body += ' · ' + escape(details)
        if check.get('finished_at'):
            body += f' · finished {_when(check["finished_at"])}'
        if check.get('retry_at'):
            body += f' · next check allowed {_when(check["retry_at"])}'
        body += '</p>'
    if owner and row['status'] == 'login_required' and row.get('browser_profile'):
        body += '<p>Sign in again in the bound browser profile and check this downloader account.</p>'
    elif owner and row['status'] == 'login_required' and not can_check:
        body += '<p>Import fresh Instagram cookies for the next download.</p>'
    elif owner and row['status'] == 'login_required':
        body += '<p>Import fresh cookies for this downloader account, then check again.</p>'
    available = not check or (check['state'] not in ('queued', 'running') and
                              (check.get('retry_at') or 0) <= time.time())
    if can_check and row['enabled'] and available:
        body += views.form(START + 'check', session_fields + fields, views.button('Check downloader sign-in', kind='secondary'))
    if row['status'] == 'verified':
        body += views.form(START + 'retry', session_fields + fields, views.button('Retry eligible jobs', kind='secondary'))
    return body


def incident_history(paired_access):
    from ...accounts import maintenance_incidents

    body = '<details><summary>Login incident history</summary>'
    incidents = maintenance_incidents.recent()
    if not incidents:
        body += '<p>No login incidents have been recorded.</p>'
    for event in incidents:
        state = 'Open' if event['closed'] is None else 'Resolved ' + _when(event['closed'])
        delivery = f' · webhook {escape(event["notification"])}' if paired_access else ''
        body += (f'<p>{escape(event["platform"].title())} · {state} · opened {_when(event["opened"])} · '
                 f'{escape(event["id"])}{delivery}</p>')
    return body + '</details>'


def owner_extras(session_fields):
    paired_access = access.paired_access_enabled()
    return incident_history(paired_access) + (_owner_controls(session_fields) if paired_access else '')


def _operator_dashboard(csrf):
    from . import account_maintenance

    body = '<section><h2>Downloader accounts</h2>'
    try:
        pools = c.rpc(c.SECRET_SOCKET, '/accounts')
        rows = account_maintenance.list_accounts(pools)
        requests = login_health.check_requests()
        session_fields = views.hidden_field('csrf', csrf)
        body += account_maintenance.render_accounts(rows, lambda row: account_checks(row, session_fields, requests, False))
        if _can_connect():
            profiles = browser_profiles.configured()
            for platform in access.PLATFORMS:
                if (platform not in profiles and not pools[platform].get('managed_browsers')
                        and not any(row.get('browser_profile') == platform for row in rows)):
                    body += f'<p><a href="{c.BASE}{START}desktop/{platform}/">Open {accounts.LABELS[platform]} in noVNC</a></p>'
    except (OSError, ValueError, KeyError):
        body += '<p role="alert">Account information is temporarily unavailable.</p>'
    return body + '</section>' + incident_history(True)


def _desktop_authorization(handler, slot, owner, operator):
    platform = slot.partition('-')[0]
    if not browser_profiles.valid_slot(platform, slot):
        return handler.respond(404)
    if not (owner or operator):
        return handler.respond(403)
    try:
        profiles = browser_profiles.configured()
        pool = c.rpc(c.SECRET_SOCKET, '/accounts')[platform]
    except (OSError, ValueError, KeyError):
        return handler.respond(403)
    profile = profiles.get(slot)
    generation = handler.headers.get('X-Maintenance-Generation', '')
    assigned = [item for item in pool['items'] if slot in (item.get('owned_profile'), item.get('browser_profile'))]
    if generation:
        permitted = (owner and profile and re.fullmatch('[0-9a-f]{32}', generation)
                     and len(assigned) == 1 and assigned[0].get('owned_profile') == slot
                     and assigned[0].get('browser_state') == 'ready'
                     and assigned[0].get('profile_generation') == generation)
        return handler.respond(204 if permitted else 403)
    if profile or assigned or pool.get('managed_browsers'):
        return handler.respond(403)
    # Pre-registry pilot deployments had only the two platform-named desktops.
    if slot != platform:
        return handler.respond(404)
    return handler.respond(204)


def get(handler, route, cookies, owner):
    if not c.ORIGIN.startswith('https://'):
        return handler.respond(403, 'HTTPS origin required')
    paired_access = access.paired_access_enabled()
    operator = access.session(cookies) if paired_access else None
    if route.startswith(START + 'desktop-auth/'):
        slot = route.removeprefix(START + 'desktop-auth/')
        return _desktop_authorization(handler, slot, owner, operator)
    if route != START:
        return handler.respond(404)
    if not (owner or operator):
        if not paired_access:
            return handler.redirect(c.BASE + 'login?maintenance=1')
        return _entry(handler, cookies)
    if owner:
        return handler.redirect(c.BASE + 'accounts')
    csrf = operator['csrf']
    return handler.respond(200, views.page('Account maintenance', _operator_dashboard(csrf),
                           signed_in=True, maintenance_only=True, route=START,
                           session_fields=views.hidden_field('csrf', csrf)))


def post(handler, route, form, cookies, owner, csrf_matches):
    if not c.ORIGIN.startswith('https://'):
        return handler.respond(403)
    action = route.removeprefix(START)
    paired_access = access.paired_access_enabled()
    if not paired_access and action not in ('check', 'retry', 'add-profile-account', 'use-profile', 'verify-profile'):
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
    if action in ('add-profile-account', 'use-profile', 'verify-profile'):
        if not owner:
            return handler.respond(403)
        platform = form.get('platform')
        if platform not in access.PLATFORMS:
            return handler.respond(400, 'Unknown browser platform.')
        if action == 'add-profile-account':
            from .actions import edit_account
            edit_account({'action': 'add-pending-profile', 'platform': platform, 'label': form.get('label', '')})
        else:
            from ...browser import jobs as profile_jobs
            key = form.get('id', '')
            row = next((item for item in c.rpc(c.SECRET_SOCKET, '/accounts')[platform]['items']
                        if item['id'] == key), None)
            if not row or not row.get('owned_profile') or row.get('browser_state') != 'ready':
                return handler.respond(409, 'The browser for this account is unavailable.')
            slot = row['owned_profile']
            if 'slot' in form and form['slot'] != slot:
                return handler.respond(400, 'This browser does not belong to the account.')
            try:
                revision = int(form.get('revision', ''))
                generation = row.get('profile_generation', '')
                if revision != row['revision'] or form.get('generation') != generation:
                    raise ValueError
                if action == 'use-profile':
                    profile_jobs.choose_browser(platform, key, slot, revision, generation)
                else:
                    if not (row.get('pending_profile') or row.get('browser_profile') == slot):
                        raise ValueError
                    profile_jobs.request_update(platform, key, slot, revision)
            except ValueError:
                return handler.respond(409, 'Reload this account to see its current browser selection and verification status.')
    elif action in ('approve', 'revoke'):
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
    if owner:
        return handler.redirect(c.BASE + destination(route, form))
    return handler.redirect(c.BASE + START)
