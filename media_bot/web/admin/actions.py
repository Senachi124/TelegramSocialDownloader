"""Apply authenticated web console operations."""
import re
import time

from ...accounts import pool as accounts, pool_checks
from ... import core as c
from ...core import features
from ...telegram import access
from .forms import FormConflict, FormError

ACCOUNT_RESUME_MAX_AGE = 30 * 60


def resume_accounts(platform,account_id='', *, only_assigned=False, browser_wait_only=False):
    # Age is measured from the original request, never the Cookie update or
    # last retry. One write transaction prevents expired jobs becoming runnable.
    cutoff = time.time() - ACCOUNT_RESUME_MAX_AGE
    eligible = """platform=? AND state='paused' AND cancel=0
          AND (account_id='' OR account_id=?)
          AND NOT EXISTS(SELECT 1 FROM files WHERE job=jobs.id AND state='uncertain')"""
    if browser_wait_only:
        eligible += " AND account_id<>'' AND message=?"
        reasons = (accounts.BROWSER_WAIT,)
    elif only_assigned:
        # The delegated operator can only resume account-bound sign-in failures.
        # Match existing pause messages as older jobs predate the maintenance console.
        eligible += """ AND account_id<>'' AND message IN (
            ?, ?, ?)"""
        label = accounts.LABELS[platform]
        reasons = (label+' 此工作帳號的 Cookie 需在帳號池更新',
                   label+' 帳號池沒有可用 Cookie，請管理員更新或啟用已綁定帳號',
                   label+' 此工作帳號不可用，請更新或啟用已綁定帳號')
    else:
        eligible += " AND COALESCE(message,'')<>?"
        reasons = (accounts.BROWSER_WAIT,)
    params = (platform, account_id, *reasons, cutoff)
    with c.db() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("""UPDATE jobs SET state='cancelled',cancel=1,retry_at=0,
          message='工作建立已超過 30 分鐘，更新帳號後自動撤銷；如仍需要請重新傳送連結。'
          WHERE """ + eligible + ' AND created<?', params)
        db.execute("""UPDATE jobs SET state='queued' WHERE """ + eligible + """
          AND created>=?
          AND (mode='batch' OR NOT EXISTS(SELECT 1 FROM files WHERE job=jobs.id))""",
          params)


# All redirect paths and notices are derived from known administrative operations.
ACTIONS = {
    'settings': ('', '', 'Bot settings saved.'),
    'bot-options': ('', 'bot-operation', 'Bot settings saved.'),
    'media-limits': ('', 'media-limits', 'Media limits saved.'),
    'bot-token': ('', 'bot-token', 'Bot token saved.'),
    'check': ('', 'connection-status', 'Connection check complete.'),
    'features': ('features', '', 'Feature setting updated.'),
    'access': ('users', 'user-access', 'User access updated.'),
    'admission': ('users', 'approval-policy', 'Approval policy saved.'),
    'groups': ('users', 'translation-groups', 'Group settings saved.'),
    'account': ('accounts', '', 'Account pool updated.'),
    'instagram-pause': ('accounts', 'instagram', 'Instagram pause updated.'),
    'instagram-cancel-cooldown': ('accounts', 'instagram', 'Instagram cooldown cancelled.'),
    'bilibili-cancel-cooldown': ('accounts', 'bilibili', 'Bilibili cooldown cancelled.'),
    'bilibili-verify-account': ('accounts', 'bilibili', 'Bilibili sign-in verified.'),
    'bilibili-qr': ('accounts', 'bilibili', 'Bilibili QR sign-in updated.'),
    'pool-check': ('accounts', '', 'Download check queued.'),
    'api-key': ('keys', 'translation-keys', 'Translation keys updated.'),
    'translation-test': ('keys', 'translation-test', 'Translation test complete.'),
    'ask-settings': ('keys', 'ask-settings', 'Gemini /ask settings saved.'),
    'ask-test': ('keys', 'ask-test', 'Gemini /ask test complete.'),
    'local-api': ('keys', 'local-api', 'Local API credentials saved.'),
    'local-api-test': ('keys', 'local-api', 'Local API check complete.'),
    'subscriptions': ('subscriptions', '', 'Subscription settings saved.'),
}


def accounts_path(platform, *, general=False, account_id='', refresh=False):
    scope = '&scope=general' if general else ''
    # Changing the document URL makes a refresh fetch even when its fragment is already selected.
    fresh = f'&refresh={time.time_ns()}' if refresh else ''
    anchor = platform
    if not general and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', account_id):
        anchor = 'account-' + account_id
    return f'accounts?platform={platform}{scope}{fresh}#{anchor}'


def destination(route, form):
    action = (route or '').split('/', 1)[0]
    page, anchor, _ = ACTIONS.get(action, ('', '', ''))
    if route in ('instagram-pause', 'instagram-cancel-cooldown'):
        return accounts_path('instagram', general=True)
    if route == 'bilibili-cancel-cooldown':
        return accounts_path('bilibili', general=True)
    if route == 'bilibili-verify-account':
        return accounts_path('bilibili', account_id=form.get('id', ''))
    if route == 'bilibili-qr':
        account_id = (form.get('id') or '').strip()
        if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', account_id):
            return accounts_path('bilibili', account_id=account_id)
        return 'accounts?platform=bilibili#bilibili-qr'
    if route in ('maintenance/approve', 'maintenance/revoke'):
        platform = form.get('platform')
        return accounts_path(platform if platform in accounts.PLATFORMS else 'instagram', general=True)
    if route == 'fanclub-test':
        return 'subscriptions#fanclub-connection'
    if route == 'translation-test':
        return 'keys#translation-test'
    if route == 'ask-settings':
        return 'keys#ask-settings'
    if route == 'ask-test':
        return 'keys#ask-test'
    if route == 'local-api-test':
        return 'keys#local-api'
    if action in ('account', 'pool-check') or route in ('maintenance/add-profile-account', 'maintenance/use-profile',
                                                         'maintenance/verify-profile', 'maintenance/check', 'maintenance/retry'):
        platform = route.removeprefix('pool-check/') if action == 'pool-check' else form.get('platform')
        if platform in accounts.PLATFORMS:
            general = (action == 'pool-check' and form.get('scope') != 'accounts') or (
                action == 'account' and form.get('action') == 'policy'
            )
            account_id = '' if form.get('action') == 'delete' else form.get('id', '')
            if action == 'pool-check' and not general and not account_id:
                return f'accounts?platform={platform}#pool-simulator'
            return accounts_path(platform, general=general, account_id=account_id)
    if action == 'access' and re.fullmatch(r'[1-9][0-9]{0,6}', form.get('offset', '')):
        page += '?offset=' + form['offset']
    if action == 'subscriptions' and re.fullmatch(r'[a-z][a-z0-9-]{0,47}', form.get('provider', '')):
        anchor = 'provider-' + form['provider']
    if action == 'features' and (form.get('feature') in features.LABELS or form.get('feature') == 'takaneko'):
        anchor = form['feature']
    return page + ('#' + anchor if anchor else '')


def _media_limits(form):
    try:
        # Older forms omit the new platform. Preserve its existing limit in that case.
        limits = {p + '_media_limit': int(form[p + '_media_limit']) for p in accounts.PLATFORMS
                  if p != 'bilibili' or 'bilibili_media_limit' in form}
    except (KeyError, ValueError):
        limits = {}
    if not limits or not all(1 <= value <= 1000 for value in limits.values()):
        raise FormError('Enter a limit from 1 to 1000 for every platform.')
    return limits


def edit_account(payload):
    try:
        return c.rpc(c.SECRET_SOCKET, '/accounts', payload)
    except ValueError as error:
        if str(error) == 'No clean browser is currently available for this platform':
            raise FormError('All dedicated browsers for this platform are assigned or being prepared. Try again when a browser is available.') from None
        raise


def save_ask_settings_form(form):
    from ...ai import ask
    model = (form.get('model') or '').strip()
    level = (form.get('thinking_level') or '').strip()
    if model not in ask.ASK_MODELS:
        raise FormError('Choose a supported Gemini model for /ask.')
    if level not in ask.THINKING_LEVELS:
        raise FormError('Choose a valid reasoning level for /ask.')
    ask.save_settings(model=model, thinking_level=level, web_search=(form.get('web_search') == '1'))


def manage(route, form):
    """Apply an authenticated administrative change and return its redirect route."""
    if route=='features':
        if form.get('action') == 'ask-settings':
            save_ask_settings_form(form)
            return 'features#ask'
        from . import feature_controls
        feature_controls.update(form)
    elif route == 'ask-settings':
        save_ask_settings_form(form)
    elif route in ('settings', 'bot-options', 'media-limits', 'bot-token'):
        changes = _media_limits(form) if route in ('settings', 'media-limits') else {}
        if route in ('settings', 'bot-options'):
            changes.update(enabled=form.get('enabled')=='1', failure_alerts=form.get('failure_alerts')=='1')
        if route == 'bot-token' and not form.get('token','').strip():
            raise FormError('Enter a BotFather token to save it.')
        if route in ('bot-token', 'settings') and form.get('token'):
            c.rpc(c.SECRET_SOCKET, '/settings', {'token': form['token']})
        if changes:
            c.setting_many(changes)
    elif route=='check':
        from ...telegram.api import telegram
        me = telegram('getMe',{})
        hook = telegram('getWebhookInfo',{})
        handle = (' (@' + me['username'] + ')') if isinstance(me, dict) and me.get('username') else ''
        c.setting('telegram_health', f'Webhook configured{handle}; remove it to poll' if hook.get('url') else f'Connected{handle}')
    elif route=='access':
        access.decide(int(form.get('user_id','0')),form.get('action',''))
    elif route=='admission':
        c.setting('auto_approve_users',form.get('enabled')=='1')
    elif route=='groups':
        values = [v.strip() for v in form.get('groups','').split(',') if v.strip()]
        if len(values)>200 or any(not re.fullmatch(r'-[1-9][0-9]{0,15}',v) for v in values):
            raise FormError('Supply negative numeric Telegram group IDs.')
        c.setting('translation_groups',list(dict.fromkeys(map(int,values))))
    elif route=='instagram-pause':
        from ...platforms.instagram.limits import pause_after_browser_limit
        pause_after_browser_limit()
    elif route=='instagram-cancel-cooldown':
        from ...platforms.instagram.limits import clear_cooldown
        try:
            cleared = clear_cooldown(form.get('until', ''))
        except ValueError:
            raise FormError('Reload Instagram settings to get the current cooldown.') from None
        if not cleared:
            raise FormConflict('The cooldown changed. Return to Instagram settings to see its current status.')
    elif route=='bilibili-cancel-cooldown':
        from ...platforms import bilibili
        try:
            cleared = bilibili.clear_cooldown(form.get('until', ''))
        except ValueError:
            raise FormError('Reload Bilibili settings to get the current cooldown.') from None
        if not cleared:
            raise FormConflict('The cooldown changed. Return to Bilibili settings to see its current status.')
    elif route=='bilibili-verify-account':
        from ...accounts import usage as account_usage
        from ...platforms import bilibili
        account_id = (form.get('id') or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', account_id):
            raise FormError('Select a Bilibili account to verify.')
        selected = c.rpc(c.SECRET_SOCKET, '/select', {'platform': 'bilibili', 'id': account_id, 'admin_test': True})
        if not selected.get('cookies'):
            raise FormError(selected.get('reason') or 'Enable this Bilibili account and save cookies before verifying.')
        try:
            profile = bilibili.fetch_account_info(selected['cookies'])
        except bilibili.LoginExpired:
            c.rpc(c.SECRET_SOCKET, '/report', {
                'platform': 'bilibili', 'id': account_id, 'revision': selected['revision'],
                'outcome': 'auth_required', 'bili_profile': {},
            })
            account_usage.record('bilibili', account_id, 'signin_check', 'login_required',
                                 mode='cookie_check', method='cookies', detail='Bilibili -101 session expired')
            raise FormError(
                'Bilibili reported that these cookies have expired (-101). Refresh with QR code or import new cookies.'
            ) from None
        except (ValueError, OSError):
            raise FormError('Could not reach Bilibili to verify sign-in right now. Try again shortly.') from None
        c.rpc(c.SECRET_SOCKET, '/report', {
            'platform': 'bilibili', 'id': account_id, 'revision': selected['revision'],
            'outcome': 'login_verified', 'bili_profile': profile,
        })
        bilibili.clear_cooldown()
        resume_accounts('bilibili', account_id)
        detail = f"UID {profile['mid']}" if profile.get('mid') else 'Session valid'
        if profile.get('is_vip'):
            detail += ' · VIP'
        account_usage.record('bilibili', account_id, 'signin_check', 'verified',
                             mode='cookie_check', method='cookies', detail=detail)
    elif route=='bilibili-qr':
        from ...accounts import usage as account_usage
        from ...platforms import bilibili
        qr_action = (form.get('action') or '').strip()
        if qr_action == 'cancel':
            c.setting('bilibili_qr_session', None)
            return destination(route, form)
        if qr_action == 'generate':
            target_id = (form.get('id') or '').strip()
            label = ''.join(ch for ch in (form.get('label') or '') if ord(ch) >= 32).strip()[:60]
            pool = c.rpc(c.SECRET_SOCKET, '/accounts')['bilibili']
            if target_id:
                item = next((row for row in pool['items'] if row['id'] == target_id), None)
                if not item:
                    raise FormError('Unknown Bilibili account.')
                if not label:
                    label = item['label']
            elif len(pool['items']) >= 32:
                raise FormError('Each platform supports up to 32 accounts.')
            try:
                qr = bilibili.qr_generate()
            except (ValueError, OSError):
                raise FormError('Could not generate a Bilibili QR code right now. Try again shortly.') from None
            c.setting('bilibili_qr_session', {**qr, 'account_id': target_id, 'label': label, 'phase': 'pending'})
            return accounts_path('bilibili', account_id=target_id) if target_id else 'accounts?platform=bilibili#bilibili-qr'
        if qr_action == 'poll':
            sess = c.get_setting('bilibili_qr_session')
            if (not isinstance(sess, dict) or not isinstance(sess.get('qrcode_key'), str)
                    or not 0 <= time.time() - float(sess.get('created_at') or 0) < bilibili.QR_SESSION_TTL):
                c.setting('bilibili_qr_session', None)
                raise FormError('The Bilibili QR code expired. Generate a new QR code.')
            target_id = str(sess.get('account_id') or '').strip()
            if target_id:
                form['id'] = target_id
            try:
                res = bilibili.qr_poll(sess['qrcode_key'])
            except bilibili.LoginExpired:
                c.setting('bilibili_qr_session', None)
                raise FormError('Bilibili rejected the QR session cookies. Generate a new QR code.') from None
            except (ValueError, OSError):
                raise FormError('Could not check Bilibili QR status right now. Try again shortly.') from None
            if res['status'] in ('pending', 'scanned'):
                sess['phase'] = res['status']
                c.setting('bilibili_qr_session', sess)
                if target_id:
                    return accounts_path('bilibili', account_id=target_id, refresh=True)
                return f'accounts?platform=bilibili&refresh={time.time_ns()}#bilibili-qr'
            if res['status'] in ('expired', 'cancelled'):
                c.setting('bilibili_qr_session', None)
                raise FormError('The Bilibili QR code expired or was cancelled in the app. Generate a new QR code.')
            profile = res.get('profile') or {}
            pool = c.rpc(c.SECRET_SOCKET, '/accounts')['bilibili']
            existing = next((row for row in pool['items'] if row['id'] == target_id), None) if target_id else None
            if target_id and not existing:
                c.setting('bilibili_qr_session', None)
                raise FormError('The target Bilibili account was removed. Generate a new QR code to add an account.')
            raw_label = (
                existing['label'] if existing else (
                    str(sess.get('label') or '').strip()
                    or profile.get('uname')
                    or (f"Bilibili {profile['mid']}" if profile.get('mid') else 'Bilibili account')
                )
            )
            clean_label = ''.join(ch for ch in str(raw_label) if ord(ch) >= 32).strip()[:60] or 'Bilibili account'
            saved = edit_account({
                'platform': 'bilibili', 'action': 'save', 'id': target_id, 'label': clean_label,
                'cookies_dict': res['cookies'], 'bili_profile': profile, 'verified': True,
            })
            c.setting('bilibili_qr_session', None)
            bilibili.clear_cooldown()
            saved_id = saved.get('id') or target_id
            resume_accounts('bilibili', saved_id)
            detail = f"UID {profile['mid']}" if profile.get('mid') else 'QR sign-in'
            if profile.get('is_vip'):
                detail += ' · VIP'
            account_usage.record('bilibili', saved_id, 'signin_check', 'verified',
                                 mode='qr_login', method='cookies', detail=detail)
            return accounts_path('bilibili', account_id=saved_id)
        raise FormError('Unknown Bilibili QR operation.')
    elif route=='account':
        if form.get('action') not in (
            'save', 'import-cookies', 'save-cookies-only', 'restore-cookies', 'use-imported-cookies',
            'enable', 'disable', 'delete', 'primary', 'policy',
        ):
            raise FormError('Unknown account operation.')
        payload = {k: form.get(k, '') for k in ('platform', 'action', 'id', 'label', 'cookie', 'policy', 'use_cookies')}
        if 'revision' in form:
            payload['revision'] = int(form['revision'])
        if payload['action'] in ('restore-cookies', 'use-imported-cookies'):
            if payload['platform'] not in ('instagram', 'youtube') or not payload['id'] or 'revision' not in payload:
                raise FormError('Reload this account before choosing its saved cookies.')
            from ...browser import jobs as profile_jobs
            try:
                restored = edit_account({key: payload[key] for key in ('platform', 'action', 'id', 'revision')})
            except ValueError as exc:
                if 'Import cookies first' in str(exc):
                    raise FormError('Import cookies first before switching this account to cookie sign-in.') from None
                raise FormConflict('The saved cookies or account selection changed. Reload this account.') from None
            if restored.get('usable'):
                profile_jobs.resume_browser_waits(payload['platform'], payload['id'])
                resume_accounts(payload['platform'], payload['id'])
            return destination(route, form)
        if payload['action'] in ('import-cookies', 'save-cookies-only'):
            if payload['platform'] not in ('instagram', 'youtube') or not payload['id'] or 'revision' not in payload:
                raise FormError('Reload Accounts before importing cookies.')
            if not payload['cookie'].strip():
                raise FormError('Paste cookies or choose a cookies.txt file.')
            if payload['action'] == 'save-cookies-only':
                payload.update(action='save', save_backup_only='1')
            else:
                payload.update(action='save', use_cookies='1')
        if payload['action'] == 'delete':
            if payload['platform'] not in accounts.PLATFORMS or 'revision' not in payload:
                raise FormError('Reload Accounts before confirming deletion.')
            pool = c.rpc(c.SECRET_SOCKET, '/accounts')[payload['platform']]
            item = next((row for row in pool['items'] if row['id'] == payload['id']), None)
            if (not item or item['enabled'] or item['id'] == pool['primary'] or item['revision'] != payload['revision']
                    or form.get('confirm_label') != item['label']):
                raise FormError('Disable the account, then type its current name to confirm deletion.')
        result = edit_account(payload)
        if payload['action'] == 'delete':
            from ...accounts import usage as account_usage
            account_usage.purge(payload['platform'], payload['id'])
        if payload['action'] in ('save','enable','primary'):
            if form.get('platform') == 'bilibili' and payload['action'] in ('save', 'enable'):
                from ...platforms import bilibili
                bilibili.clear_cooldown()
            resume_accounts(form['platform'],result.get('id',''))
    elif route.startswith('pool-check/'):
        platform = route[len('pool-check/'):]
        if platform not in accounts.PLATFORMS:
            return None
        target_account = (form.get('account_id') or form.get('id') or '').strip()
        try:
            if target_account:
                pool_checks.start(platform, form.get('url', ''), target_account)
            else:
                pool_checks.start(platform, form.get('url', ''))
        except ValueError as exc:
            if str(exc) in pool_checks.FORM_ERRORS.values() or str(exc) == 'Invalid account selection.':
                raise FormError(str(exc)) from None
            raise
    elif route=='api-key':
        c.rpc(c.SECRET_SOCKET,'/translation/keys',{k:form.get(k,'') for k in ('id','label','key','action','provider')})
    elif route=='local-api':
        c.rpc(c.SECRET_SOCKET,'/local-api',{k:form.get(k,'') for k in ('api_id','api_hash')})
    elif route=='subscriptions':
        from ...telegram import push
        push.web_post(form)
    else:
        return None
    return destination(route, form)
