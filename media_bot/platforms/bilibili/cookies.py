"""Bilibili cookie parsing, expiry/health tracking, /nav verification, and QR login."""
import json
import math
import re
import time
from urllib.parse import unquote, urlencode, urlsplit

from . import client, qr_svg
from .client import (
    ALLOWED_COOKIES, AUX_COOKIES, COOKIE_ERROR, COOKIE_EXPIRE_DAYS,
    COOKIE_FRESH_DAYS, LoginExpired, NAV, QR_GENERATE, QR_POLL,
    QR_SESSION_TTL, _session, _valid_cookie_value,
)

def sessdata_expires_at(sessdata):
    """Extract the server-issued Unix expiry embedded in Bilibili SESSDATA (<id>%2C<ts>%2C<sig>)."""
    if not isinstance(sessdata, str) or not sessdata:
        return 0
    parts = unquote(sessdata).split(',')
    if len(parts) >= 3 and re.fullmatch(r'[1-9][0-9]{8,11}', parts[1]):
        return int(parts[1])
    return 0


def cookie_deadline(cookies):
    if not isinstance(cookies, dict) or not cookies.get('SESSDATA'):
        return None
    exp = cookies.get('expires')
    if type(exp) is int and exp > 0:
        return exp
    embedded = sessdata_expires_at(cookies.get('SESSDATA', ''))
    return embedded if embedded > 0 else None


def cookie_health_summary(cookies, *, updated=0, last_result='', now=None):
    """Compute OmniGet-style 7d/28d freshness plus exact cookie deadline health."""
    now = float(now if now is not None else time.time())
    if not isinstance(cookies, dict) or not cookies.get('SESSDATA'):
        return {
            'status': 'empty',
            'age_days': 0,
            'expires_in_days': None,
            'cookie_count': 0,
            'expires_at': None,
        }
    cookie_count = sum(1 for name in cookies if name in ALLOWED_COOKIES)
    expires_at = cookie_deadline(cookies)
    age_days = max(0, int((now - updated) // 86400)) if updated and updated > 0 else 0
    if last_result == 'auth_required' or (expires_at and expires_at <= now):
        status = 'expired'
    elif not expires_at and updated and updated > 0 and age_days >= COOKIE_EXPIRE_DAYS:
        status = 'expired'
    elif ((expires_at and expires_at - now <= COOKIE_FRESH_DAYS * 86400)
          or (updated and updated > 0 and age_days >= COOKIE_FRESH_DAYS)):
        status = 'aging'
    else:
        status = 'fresh'
    if expires_at:
        expires_in_days = max(0, int((expires_at - now) // 86400))
    elif updated and updated > 0:
        expires_in_days = max(0, COOKIE_EXPIRE_DAYS - age_days)
    else:
        expires_in_days = None
    return {
        'status': status,
        'age_days': age_days,
        'expires_in_days': expires_in_days,
        'cookie_count': cookie_count,
        'expires_at': expires_at,
    }


def parse_cookies(text):
    if not isinstance(text, str) or len(text) > 131072 or '\x00' in text:
        raise ValueError(COOKIE_ERROR)
    cookies = {}
    aux = {}

    def add_sessdata(value, expiry=0):
        item = {'SESSDATA': value}
        if expiry:
            item['expires'] = expiry
        _session(item)
        if cookies and item != cookies:
            raise ValueError(COOKIE_ERROR)
        cookies.update(item)

    def add_aux(name, value):
        if not _valid_cookie_value(name, value):
            raise ValueError(COOKIE_ERROR)
        if name in aux and aux[name] != value:
            raise ValueError(COOKIE_ERROR)
        aux[name] = value

    stripped = text.lstrip('\ufeff').lstrip()
    if stripped.startswith(('[', '{')):
        try:
            loaded = json.loads(stripped)
        except ValueError:
            raise ValueError(COOKIE_ERROR) from None
        if isinstance(loaded, dict):
            rows = loaded['cookies'] if isinstance(loaded.get('cookies'), list) else [loaded]
        elif isinstance(loaded, list):
            rows = loaded
        else:
            raise ValueError(COOKIE_ERROR)
        now = time.time()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(COOKIE_ERROR)
            name = row.get('name')
            value = row.get('value')
            if not isinstance(name, str) or not isinstance(value, str):
                continue
            if name.lower() in ('sessionid', 'auth_token', 'sapisid'):
                raise ValueError(COOKIE_ERROR)
            if name not in ALLOWED_COOKIES:
                continue
            raw_dom = str(row.get('domain') or '').strip().lower()
            host_only = row.get('hostOnly')
            path = str(row.get('path') or '/')
            is_session = bool(row.get('session'))
            raw_exp = 0 if is_session else row.get('expirationDate', row.get('expires', 0))
            if raw_exp in (None, ''):
                exp = 0
            elif (isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool)
                  and math.isfinite(raw_exp) and 0 <= raw_exp < 10**12):
                exp = int(raw_exp)
            else:
                raise ValueError(COOKIE_ERROR)
            if name == 'SESSDATA':
                if (raw_dom != '.bilibili.com' or host_only is True
                        or path != '/' or row.get('secure', True) is not True):
                    raise ValueError(COOKIE_ERROR)
                if ',' in value and sessdata_expires_at(value) > 0:
                    value = value.replace(',', '%2C')
                add_sessdata(value, exp)
            else:
                if raw_dom != '.bilibili.com' or host_only is True or path != '/':
                    continue
                if exp and exp <= now:
                    continue
                if _valid_cookie_value(name, value):
                    aux[name] = value
    elif '\t' in text:
        now = time.time()
        for line in text.splitlines():
            if line.startswith('#HttpOnly_'):
                line = line[10:]
            elif not line.strip() or line.startswith('#'):
                continue
            fields = line.split('\t')
            if len(fields) != 7:
                raise ValueError(COOKIE_ERROR)
            domain, subdomains, path, secure, expiry, name, value = fields
            if name not in ALLOWED_COOKIES:
                continue
            # A host-only export cannot authorize both www and api.
            if (domain.lower() != '.bilibili.com' or subdomains != 'TRUE' or path != '/'
                    or not re.fullmatch(r'[0-9]{1,12}', expiry)):
                raise ValueError(COOKIE_ERROR)
            exp = int(expiry)
            if name == 'SESSDATA':
                if secure != 'TRUE':
                    raise ValueError(COOKIE_ERROR)
                add_sessdata(value, exp)
            else:
                if secure not in ('TRUE', 'FALSE'):
                    raise ValueError(COOKIE_ERROR)
                if exp and exp <= now:
                    continue
                if _valid_cookie_value(name, value):
                    aux[name] = value
    else:
        text = text.strip()
        if text.lower().startswith('cookie:'):
            text = text[7:].lstrip(' ')
        if any(ord(char) < 32 or ord(char) > 126 for char in text):
            raise ValueError(COOKIE_ERROR)
        for field in text.split(';'):
            if not field.strip():
                continue
            name, sep, value = field.strip().partition('=')
            if not sep or not re.fullmatch(r'[\w.-]+', name) or name.lower() in (
                    'domain', 'path', 'expires', 'max-age', 'sessionid', 'auth_token', 'sapisid'):
                raise ValueError(COOKIE_ERROR)
            if name == 'SESSDATA':
                add_sessdata(value)
            elif name in AUX_COOKIES:
                add_aux(name, value)
    _session(cookies)
    cookies.update(aux)
    _session(cookies)
    return cookies



def verify_login(downloader, cookies):
    from yt_dlp.networking import Request
    _session(cookies)
    response = downloader.urlopen(Request(NAV))
    try:
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024 or response.status != 200:
            raise ValueError('Invalid login response')
        data = json.loads(raw)
    finally:
        response.close()
    code = data.get('code')
    nav_payload = data.get('data') if isinstance(data.get('data'), dict) else None
    logged_in = nav_payload.get('isLogin') if nav_payload else None
    if type(code) is int and (code == -101 or (code == 0 and logged_in is False)):
        raise LoginExpired(COOKIE_ERROR)
    if type(code) is not int or code != 0 or logged_in is not True:
        raise ValueError('Could not verify login')
    client.cache_wbi_from_nav(nav_payload)


def fetch_account_info(cookies):
    """Probe /x/web-interface/nav like OmniGet auth::fetch_account_info."""
    _session(cookies)
    risk = client.ensure_risk_cookies(user_cookies=cookies)
    data = client._api_json_request('GET', NAV, cookie_hdr=client.cookie_header(cookies, risk), strict=True)
    if not isinstance(data, dict):
        raise ValueError('Invalid Bilibili account response')
    code = data.get('code')
    payload = data.get('data') if isinstance(data.get('data'), dict) else None
    logged_in = payload.get('isLogin') if payload else None
    if payload:
        client.cache_wbi_from_nav(payload)
    if type(code) is int and (code == -101 or (code == 0 and logged_in is False)):
        raise LoginExpired(COOKIE_ERROR)
    if type(code) is not int or code != 0 or logged_in is not True:
        raise ValueError('Could not verify Bilibili sign-in')
    uname = ''.join(ch for ch in str(payload.get('uname') or '') if ord(ch) >= 32).strip()[:60]
    mid = payload.get('mid')
    mid_val = mid if type(mid) is int and mid > 0 else 0
    vip_status = payload.get('vipStatus')
    is_vip = bool(type(vip_status) is int and vip_status == 1)
    vip_due_raw = payload.get('vip_due_date') or payload.get('vipDueDate')
    vip_due_at = int(vip_due_raw // 1000) if type(vip_due_raw) is int and vip_due_raw > 0 else 0
    return {
        'uname': uname,
        'mid': mid_val,
        'is_vip': is_vip,
        'vip_due_at': vip_due_at,
        'checked_at': int(time.time()),
    }


def _extract_qr_cookies(redirect_url, risk_cookies=None):
    parts = urlsplit(redirect_url)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or not (
        host in ('bilibili.com', 'biligame.com')
        or host.endswith(('.bilibili.com', '.biligame.com'))
    ):
        raise ValueError('Invalid Bilibili QR callback URL')
    raw_params = {}
    for pair in parts.query.split('&'):
        if '=' in pair:
            key, val = pair.split('=', 1)
            if key and key not in raw_params:
                raw_params[key] = val
    cookies = {}
    for key in ('SESSDATA', 'bili_jct', 'DedeUserID', 'DedeUserID__ckMd5', 'sid'):
        raw_val = raw_params.get(key)
        if raw_val:
            if key == 'SESSDATA' and ',' in raw_val:
                raw_val = raw_val.replace(',', '%2C')
            if _valid_cookie_value(key, raw_val):
                cookies[key] = raw_val
    if 'SESSDATA' not in cookies:
        raise ValueError('QR callback did not include SESSDATA')
    now = int(time.time())
    exp_param = raw_params.get('Expires') or raw_params.get('expires')
    embedded = sessdata_expires_at(cookies['SESSDATA'])
    resolved_exp = 0
    if isinstance(exp_param, str) and re.fullmatch(r'[1-9][0-9]{1,10}', exp_param):
        val = int(exp_param)
        # Bilibili crossDomain URLs pass either a Unix timestamp (>1e9) or max-age seconds.
        candidate = val if val > 1_000_000_000 else now + val
        if candidate > now:
            resolved_exp = candidate
    if not resolved_exp:
        resolved_exp = embedded if embedded > now else now + 180 * 86400
    cookies['expires'] = resolved_exp
    if isinstance(risk_cookies, dict):
        for name, val in risk_cookies.items():
            if name in AUX_COOKIES and name not in cookies and _valid_cookie_value(name, val):
                cookies[name] = val
    _session(cookies)
    return cookies


def qr_generate():
    """Generate a Bilibili Passport Web QR login session (OmniGet bilibili/auth/qr.rs)."""
    risk = client.ensure_risk_cookies()
    raw = client._api_json_request('GET', QR_GENERATE, cookie_hdr=client.cookie_header({}, risk), strict=True)
    if not isinstance(raw, dict) or raw.get('code') != 0 or not isinstance(raw.get('data'), dict):
        raise ValueError('Bilibili refused QR session generation')
    data = raw['data']
    qrcode_key = data.get('qrcode_key')
    login_url = data.get('url')
    if (not isinstance(qrcode_key, str) or not re.fullmatch(r'[A-Za-z0-9]{16,64}', qrcode_key)
            or not isinstance(login_url, str) or len(login_url) > 256):
        raise ValueError('Invalid Bilibili QR session payload')
    parsed = urlsplit(login_url)
    host = (parsed.hostname or '').lower()
    if parsed.scheme != 'https' or not (host == 'bilibili.com' or host.endswith('.bilibili.com')):
        raise ValueError('Unexpected Bilibili QR login URL')
    # Validate SVG renderability upfront.
        qr_svg.encode_matrix(login_url)
    return {
        'qrcode_key': qrcode_key,
        'login_url': login_url,
        'created_at': int(time.time()),
    }


def qr_poll(qrcode_key):
    """Poll Bilibili Passport QR login status and extract verified account cookies on success."""
    if not isinstance(qrcode_key, str) or not re.fullmatch(r'[A-Za-z0-9]{16,64}', qrcode_key):
        raise ValueError('Invalid QR session key')
    risk = client.ensure_risk_cookies()
    poll_url = f'{QR_POLL}?{urlencode({"qrcode_key": qrcode_key, "source": "main-fe-header"})}'
    raw = client._api_json_request('GET', poll_url, cookie_hdr=client.cookie_header({}, risk), strict=True)
    if not isinstance(raw, dict) or raw.get('code') != 0 or not isinstance(raw.get('data'), dict):
        raise ValueError('Invalid Bilibili QR poll response')
    data = raw['data']
    code = data.get('code')
    if code == 86101:
        return {'status': 'pending'}
    if code == 86090:
        return {'status': 'scanned'}
    if code == 86038:
        return {'status': 'expired'}
    if code in (86039, 86087):
        return {'status': 'cancelled'}
    if code != 0:
        raise ValueError('Unexpected Bilibili QR status')
    redirect_url = data.get('url')
    if not isinstance(redirect_url, str) or not redirect_url:
        raise ValueError('Missing Bilibili QR redirect URL')
    cookies = _extract_qr_cookies(redirect_url, risk)
    profile = fetch_account_info(cookies)
    return {
        'status': 'success',
        'cookies': cookies,
        'profile': profile,
    }


def clear_cooldown(expected_until=None):
    """Clear active Bilibili cooldown and release cooldown-deferred Bilibili jobs."""
    from ... import core
    expected = None
    if expected_until is not None:
        try:
            expected = float(expected_until)
        except (ValueError, TypeError, OverflowError):
            raise ValueError('Invalid Bilibili cooldown deadline.') from None
        if isinstance(expected_until, bool) or not math.isfinite(expected) or expected <= 0:
            raise ValueError('Invalid Bilibili cooldown deadline.')
        if expected <= time.time():
            return False

    def clear(db):
        row = db.execute("SELECT value FROM settings WHERE key='bilibili_cooldown'").fetchone()
        current = json.loads(row[0]) if row else 0
        if expected is not None:
            if expected <= time.time() or current != expected:
                return False
        elif not isinstance(current, (int, float)) or current <= time.time():
            return False
        db.execute("DELETE FROM settings WHERE key='bilibili_cooldown'")
        db.execute(
            "UPDATE jobs SET retry_at=0 WHERE platform='bilibili' AND state='cooldown' AND cancel=0"
        )
        return True

    return core.retry_write(clear)


