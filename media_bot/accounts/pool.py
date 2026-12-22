"""Credential pool operations, called only by the serialized credential broker.

Only public_summary may be returned to the web UI. Cookies stay in secrets.json.
"""
import hmac
import re
import secrets
import time
from ..browser import ownership as profile_ownership, profiles as browser_profiles

PLATFORMS=('instagram','tiktok','twitter','threads','youtube','bilibili')
DOWNLOAD_PLATFORMS=PLATFORMS
OPTIONAL_POOLS=('threads','youtube','bilibili')
LABELS={'instagram':'Instagram','tiktok':'TikTok','twitter':'Twitter / X','threads':'Threads','youtube':'YouTube','bilibili':'Bilibili'}
LEGACY={'instagram':'instagram_cookies','tiktok':'cookies','twitter':'twitter_cookies','threads':'threads_cookies'}
PUBLIC=('id','label','enabled','revision','updated','last_used','last_result','last_result_at')
BROWSER_WAIT = '等待此帳戶所選瀏覽器完成驗證。'


def normalize(data):
    data.setdefault('token','');data.setdefault('cookies',{})
    pools=data.setdefault('account_pools',{})
    for platform in PLATFORMS:
        if platform not in pools:
            cookies=data.get(LEGACY[platform],{}) if platform in LEGACY else {}
            items=[]
            if cookies:
                items=[dict(id='legacy-'+platform,label='Imported account',enabled=True,cookies=cookies,
                            revision=1,updated=0,last_used=0,last_result='unknown',last_result_at=0)]
            pools[platform]={'primary':items[0]['id'] if items else '', 'policy':'primary','items':items}
    return data


def pool(data,platform):
    if platform not in PLATFORMS:raise ValueError('Invalid platform')
    return normalize(data)['account_pools'][platform]


def sync_legacy(data):
    # Compatibility for old diagnostic callers, never an alternate credential pool.
    for platform in LEGACY:
        p=pool(data,platform)
        a=next((a for a in p['items'] if a['id']==p['primary'] and a['enabled']),None)
        data[LEGACY[platform]]=a['cookies'] if a else {}


def _sanitize_bili_profile(raw):
    if not isinstance(raw, dict):
        return {}
    uname = ''.join(ch for ch in str(raw.get('uname') or '') if ord(ch) >= 32).strip()[:60]
    mid = raw.get('mid')
    vip_due = raw.get('vip_due_at')
    checked = raw.get('checked_at')
    out = {
        'uname': uname,
        'mid': mid if type(mid) is int and mid > 0 else 0,
        'is_vip': bool(raw.get('is_vip') is True),
        'vip_due_at': vip_due if type(vip_due) is int and vip_due > 0 else 0,
        'checked_at': checked if type(checked) is int and checked > 0 else 0,
    }
    return out if (out['uname'] or out['mid'] or out['checked_at']) else {}


def public_summary(data):
    from ..platforms import bilibili
    from ..platforms.youtube import cookies as youtube_cookies

    def summarize(platform, account):
        public = {key: account[key] for key in PUBLIC}
        public['cookie_set'] = bool(account['cookies'])
        if platform in ('instagram', 'youtube'):
            public['browser_profile'] = account.get('browser_profile', '')
            public['pending_profile'] = bool(account.get('pending_profile'))
            public['stored_cookie_set'] = bool(account.get('saved_cookie_source'))
            public['cookie_backup_set'] = bool(
                account.get('cookie_backup') or account.get('saved_cookie_source') or account.get('cookies')
            )
            public.update(profile_ownership.summary(data, account))
        if platform == 'youtube':
            public['auth_cookie_expires_at'] = youtube_cookies.auth_cookie_deadline(account['cookies'])
        if platform == 'bilibili':
            health = bilibili.cookie_health_summary(
                account['cookies'],
                updated=account.get('updated') or 0,
                last_result=account.get('last_result') or '',
            )
            public['auth_cookie_expires_at'] = health['expires_at']
            public['cookie_count'] = health['cookie_count']
            public['cookie_health'] = {
                'status': health['status'],
                'age_days': health['age_days'],
                'expires_in_days': health['expires_in_days'],
            }
            prof = _sanitize_bili_profile(account.get('bili_profile'))
            if prof:
                public['bili_profile'] = prof
        return public

    return {platform:{'primary':p['primary'],'policy':p['policy'],
            **({'managed_browsers': any(browser_profiles.valid_slot(platform, slot) for slot in data.get('profile_slots', {}))}
               if platform in profile_ownership.PLATFORMS else {}),
            'items':[summarize(platform, a) for a in p['items']]}
            for platform in PLATFORMS for p in [pool(data,platform)]}


def edit(data,request,parse):
    p=pool(data,request.get('platform'));action=request.get('action')
    key=request.get('id','');now=time.time()
    a=next((a for a in p['items'] if a['id']==key),None)
    if action == 'bind-profile':
        return _bind_profile(data, p, a, request)
    if a and 'revision' in request and (type(request['revision']) is not int or a['revision'] != request['revision']):
        raise ValueError('Account changed. Reload its settings.')
    if action in ('choose-browser', 'restore-cookies', 'use-imported-cookies'):
        if request.get('platform') not in profile_ownership.PLATFORMS or not a or 'revision' not in request:
            raise ValueError('Reload the account settings before changing its sign-in method')
        if action == 'choose-browser':
            slot = request.get('browser_profile')
            ownership = profile_ownership.summary(data, a)
            if (not a['enabled'] or not browser_profiles.valid_slot(request['platform'], slot)
                    or slot not in browser_profiles.configured() or ownership['owned_profile'] != slot
                    or ownership['browser_state'] != 'ready'
                    or request.get('profile_generation') != ownership['profile_generation']):
                raise ValueError('Browser assignment changed. Reload this account.')
            if not (a.get('pending_profile') or a.get('browser_profile')):
                if not a['cookies']:
                    raise ValueError('No current cookie credential')
                a['cookie_backup'] = dict(a['cookies'])
                a['saved_cookie_source'] = {k:a[k] for k in ('cookies','updated','last_result','last_result_at')}
                a['pending_browser'] = {'slot': slot, 'generation': ownership['profile_generation']}
                a.update(cookies={}, pending_profile=True, updated=now, last_result='unknown', last_result_at=0,
                         revision=a['revision']+1)
        elif action == 'restore-cookies':
            if not a.get('pending_profile') or not a.get('saved_cookie_source'):
                raise ValueError('No pending browser selection with retained cookies')
            a.update(a.pop('saved_cookie_source'))
            a.pop('pending_profile')
            a.pop('pending_browser', None)
            a['revision'] += 1
        else:
            if a.get('pending_profile') and a.get('saved_cookie_source'):
                a.update(a.pop('saved_cookie_source'))
                a.pop('pending_profile')
                a.pop('pending_browser', None)
                a['revision'] += 1
            elif (a.get('browser_profile') or a.get('pending_profile')) and a.get('cookie_backup'):
                a.pop('browser_profile', None)
                a.pop('pending_browser', None)
                saved = a.pop('saved_cookie_source', None)
                if a.pop('pending_profile', None) and not saved:
                    a['enabled'] = True
                    if not p['primary']:
                        p['primary'] = a['id']
                a.update(cookies=dict(a['cookie_backup']), revision=a['revision'] + 1,
                         updated=now, last_result='unknown', last_result_at=0)
            else:
                raise ValueError('Import cookies first before switching to cookie sign-in')
    elif action in ('save','add-pending-profile'):
        label=request.get('label','').strip();raw=request.get('cookie','').strip()
        if not label or len(label)>60 or any(ord(x)<32 for x in label):raise ValueError('Supply an account label of up to 60 characters')
        if key and not a:raise ValueError('Unknown account')
        pending = action == 'add-pending-profile'
        if pending and (key or raw or not any(slot['platform'] == request['platform'] for slot in browser_profiles.configured().values())):
            raise ValueError('Choose an installed browser platform')
        if request.get('platform') == 'bilibili' and isinstance(request.get('cookies_dict'), dict):
            from ..platforms import bilibili
            bilibili._session(request['cookies_dict'])
            cookies = dict(request['cookies_dict'])
        else:
            cookies = parse(raw, request['platform']+'.com') if raw else None
        bili_prof = _sanitize_bili_profile(request.get('bili_profile')) if request.get('platform') == 'bilibili' else {}
        init_result = 'login_verified' if (request.get('platform') == 'bilibili' and request.get('verified') is True and cookies) else 'unknown'
        init_result_at = now if init_result == 'login_verified' else 0
        if a is None:
            if not (cookies or pending):raise ValueError('A new account requires cookies')
            if len(p['items'])>=32:raise ValueError('Each platform supports up to 32 accounts')
            a=dict(id=secrets.token_hex(12),label=label,enabled=not pending,cookies=cookies or {},
                   revision=1,updated=0 if pending else now,last_used=0,last_result=init_result,last_result_at=init_result_at)
            if bili_prof:
                a['bili_profile'] = bili_prof
            if cookies:
                a['cookie_backup'] = dict(cookies)
            if request['platform'] in profile_ownership.PLATFORMS:
                inventory = browser_profiles.configured()
                if inventory and not profile_ownership.reserve(data, inventory, request['platform'], a):
                    raise profile_ownership.CapacityError('No clean browser is currently available for this platform')
            if pending:
                a['pending_profile'] = True
            p['items'].append(a)
            if not p['primary'] and not pending:p['primary']=a['id']
        else:
            if cookies:
                a['cookie_backup'] = dict(cookies)
            backup_only = request.get('save_backup_only') == '1' and (a.get('browser_profile') or a.get('pending_profile'))
            if cookies and not backup_only and (a.get('browser_profile') or a.get('pending_profile')):
                if request.get('use_cookies') != '1' or 'revision' not in request:
                    raise ValueError('Confirm the switch to saved cookies')
                a.pop('browser_profile', None)
                a.pop('pending_browser', None)
                saved = a.pop('saved_cookie_source', None)
                if a.pop('pending_profile', None) and not saved:
                    a['enabled'] = True
                    if not p['primary']:
                        p['primary'] = a['id']
            if not cookies and a['label'] != label and request['platform'] in ('instagram', 'youtube', 'bilibili'):
                a['revision'] += 1
            a['label']=label
            if cookies and not backup_only:
                a.update(cookies=cookies,revision=a['revision']+1,updated=now,last_result=init_result,last_result_at=init_result_at)
                if request.get('platform') == 'bilibili':
                    if bili_prof:
                        a['bili_profile'] = bili_prof
                    else:
                        a.pop('bili_profile', None)
            elif cookies and backup_only:
                a['revision'] += 1
    elif action in ('enable','disable','primary','delete'):
        if a is None:raise ValueError('Unknown account')
        if action=='primary':
            if not a['enabled']:raise ValueError('Enable the account first')
            p['primary']=key
        elif action=='delete':
            if a['enabled'] or p['primary']==key:raise ValueError('Disable the account first')
            if a.get('owned_profile') and 'revision' not in request:
                raise ValueError('Reload this account before removing its browser')
            profile_ownership.retire(data, a)
            p['items'].remove(a)
        else:
            enabled = action == 'enable'
            if enabled and a.get('pending_profile') and not a.get('saved_cookie_source'):
                raise ValueError('Verify the browser profile first')
            if request['platform'] in ('instagram', 'youtube', 'bilibili') and a['enabled'] != enabled:
                a['revision'] += 1
            a['enabled'] = enabled
            if action=='disable' and p['primary']==key:p['primary']=''
    elif action=='policy':
        value=request.get('policy')
        if value not in ('primary','round_robin'):raise ValueError('Invalid allocation policy')
        p['policy']=value
    else:raise ValueError('Invalid action')
    sync_legacy(data)
    if action in ('restore-cookies', 'use-imported-cookies'):
        return {'ok': True, 'id': key, 'usable': bool(a['enabled'] and a['cookies'] and a['last_result'] != 'auth_required')}
    return {'ok':True,'id':a['id'] if a else ''}


def _bind_profile(data, pool, account, request):
    slot, subject = request.get('browser_profile'), request.get('browser_subject')
    revision, compare = request.get('revision'), request.get('compare_only', False)
    if (not browser_profiles.valid_slot(request['platform'], slot)
            or type(revision) is not int or revision <= 0 or type(compare) is not bool
            or not isinstance(subject, str) or not re.fullmatch('[0-9a-f]{64}', subject)):
        raise ValueError('Invalid profile verification')
    current = account and account['revision'] == revision
    if not current or account.get('owned_profile') != slot or (compare and account.get('browser_profile') != slot):
        return {'ok': False, 'reason': 'superseded'}
    owned = data.get('profile_slots', {}).get(slot, {})
    if (owned.get('state') != 'assigned' or owned.get('owner') != account['id']
            or request.get('profile_generation', '') != owned['generation']):
        return {'ok': False, 'reason': 'superseded'}
    candidate = account.get('pending_browser')
    if candidate and candidate != {'slot': slot, 'generation': owned['generation']}:
        return {'ok': False, 'reason': 'superseded'}
    if compare and 'expected_result_at' in request and account['last_result_at'] != request['expected_result_at']:
        return {'ok': False, 'reason': 'superseded'}
    if slot not in browser_profiles.configured():
        raise ValueError('Profile or account is unavailable')
    if account.get('browser_subject') and not hmac.compare_digest(account['browser_subject'], subject):
        return {'ok': False, 'reason': 'identity_mismatch'}
    if account.get('browser_profile') == slot:
        if not account.get('browser_subject'):
            return {'ok': False, 'reason': 'identity_mismatch'}
        return {'ok': True, 'id': account['id'], 'revision': revision, 'browser_profile': slot, 'changed': False}
    if (not (account['enabled'] or (account.get('pending_profile') and not account.get('saved_cookie_source')))
            or any(other.get('browser_profile') == slot for other in pool['items'])):
        raise ValueError('Profile or account is unavailable')
    pending = account.pop('pending_profile', False)
    account.pop('pending_browser', None)
    account.pop('saved_cookie_source', None)
    now = time.time()
    account.update(cookies={}, browser_profile=slot, browser_subject=subject, enabled=True,
                   revision=revision + 1, updated=now, last_result='login_verified', last_result_at=now)
    if pending and not pool['primary']:
        pool['primary'] = account['id']
    sync_legacy(data)
    return {'ok': True, 'id': account['id'], 'revision': revision + 1, 'browser_profile': slot, 'changed': True}


def update_primary(data,platform,cookies,*,bootstrap=False):
    p=pool(data,platform)
    a=next((a for a in p['items'] if a['id']==p['primary']),None)
    if a:
        if a.get('browser_profile') or a.get('pending_profile'):
            raise ValueError('Switch to saved cookies in the account editor')
        a['cookie_backup'] = dict(cookies)
        a.update(cookies=cookies,revision=a['revision']+1,updated=time.time(),last_result='unknown',last_result_at=0)
    else:
        if len(p['items'])>=32:raise ValueError('Select a primary account')
        a=dict(id=secrets.token_hex(12),label='Primary account',enabled=True,cookies=cookies,
               cookie_backup=dict(cookies),
               revision=1,updated=time.time(),last_used=0,last_result='unknown',last_result_at=0)
        if platform in profile_ownership.PLATFORMS:
            inventory = browser_profiles.configured()
            if inventory and not profile_ownership.reserve(data, inventory, platform, a) and not bootstrap:
                raise profile_ownership.CapacityError('No clean browser is currently available for this platform')
        p['items'].append(a);p['primary']=a['id']
    sync_legacy(data)


def select(data,request):
    p=pool(data,request.get('platform'));key=request.get('id','')
    admin_test = bool(request.get('admin_test') and key)
    # An empty optional pool is public mode. A configured or pinned
    # account that becomes unavailable must never silently downgrade to public.
    if request.get('platform') in OPTIONAL_POOLS and not key and p['items']==[] and not p['primary']:
        return {'cookies':{},'public':True}
    scoped=p['items']
    if key:
        scoped=[a for a in scoped if a['id']==key]
        if admin_test and not scoped:
            return {'cookies': {}, 'reason': 'Selected account was not found.'}
        if admin_test and not scoped[0]['enabled']:
            return {'cookies': {}, 'reason': f'Account “{scoped[0]["label"]}” is disabled. Enable it before testing.'}
        if scoped and scoped[0].get('pending_profile'):
            return {'cookies': {}, 'waiting_account': key}
    elif p['policy']=='primary':scoped=[a for a in scoped if a['id']==p['primary']]
    scoped=[a for a in scoped if a['enabled']]
    candidates=[a for a in scoped if not a.get('pending_profile') and
                (a['cookies'] or a.get('browser_profile')) and (admin_test or a['last_result']!='auth_required')]
    if not candidates:
        waiting = next((a for a in scoped if a.get('pending_profile')), None)
        if waiting:
            return {'cookies': {}, 'waiting_account': waiting['id']}
    if not candidates:return {'cookies':{},'reason':'No eligible account. Check its credentials and allocation policy.'}
    a=min(candidates,key=lambda x:(x['last_used'],x['id']))
    a['last_used']=time.time()
    selected = {k:a[k] for k in ('id','revision','cookies')}
    if a.get('browser_profile'):
        selected.update(browser_profile=a['browser_profile'], browser_subject=a['browser_subject'], cookies={},
                        profile_generation=profile_ownership.summary(data, a)['profile_generation'])
    return selected


def report(data,request):
    p=pool(data,request.get('platform'))
    a=next((a for a in p['items'] if a['id']==request.get('id')),None)
    outcome=request.get('outcome')
    allowed = ('success', 'login_verified', 'auth_required', 'access_error', 'failed', 'rate_limited')
    if request.get('platform') == 'instagram':
        allowed += ('http_429', 'upstream_restriction')
    if outcome not in allowed:raise ValueError('Invalid status')
    if 'expected_result_at' in request and (not a or a['revision'] != request.get('revision')
            or a['last_result_at'] != request['expected_result_at']):
        return {'ok': False, 'reason': 'superseded'}
    # A result from an in-flight old Cookie must not poison a newly updated Cookie.
    if a and a['revision']==request.get('revision'):
        a.update(last_result=outcome,last_result_at=time.time())
        if request.get('platform') == 'bilibili' and 'bili_profile' in request:
            prof = _sanitize_bili_profile(request.get('bili_profile'))
            if prof:
                a['bili_profile'] = prof
            else:
                a.pop('bili_profile', None)
    return {'ok':True}


def failed_login(data, platform, request):
    """Match exactly the enabled account failure observed before a sign-in check."""
    if (platform not in ('instagram', 'youtube') or type(request.get('revision')) is not int
            or type(request.get('failed_at')) not in (int, float) or request['failed_at'] <= 0):
        return None
    return next((item for item in pool(data, platform)['items'] if
                 item['id'] == request.get('id') and item['enabled'] and (item['cookies'] or item.get('browser_profile')) and
                 item['revision'] == request['revision'] and item['last_result'] == 'auth_required'
                 and item['last_result_at'] == request['failed_at']), None)
