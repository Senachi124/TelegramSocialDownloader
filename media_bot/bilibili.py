"""Single-video Bilibili policy. Login material stays out of yt-dlp's cookie jar."""
import gzip
import hashlib
import hmac
import http.client
import io
import json
import math
import os
import re
import secrets
import time
import uuid
import zlib
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit

BV = r'BV[0-9A-Za-z]{10}'
VIDEO = re.compile(r'/video/(' + BV + r'|av[1-9][0-9]{0,18})/?')
SHARE_VIDEO = re.compile(r'/(?:s/)?video/(' + BV + r'|av[1-9][0-9]{0,18})/?')
SHORT_HOSTS = frozenset({'b23.tv', 'bili2233.cn'})
NAV = 'https://api.bilibili.com/x/web-interface/nav'
WBI_VIEW = 'https://api.bilibili.com/x/web-interface/wbi/view'
FINGER_SPI = 'https://api.bilibili.com/x/frontend/finger/spi'
GEN_TICKET = 'https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket'
EXCLIMB = 'https://api.bilibili.com/x/internal/gaia-gateway/ExClimbWuzhi'
QR_GENERATE = (
    'https://passport.bilibili.com/x/passport-login/web/qrcode/generate'
    '?source=main-fe-header&go_url=https%3A%2F%2Fwww.bilibili.com%2F&web_location=333.1007'
)
QR_POLL = 'https://passport.bilibili.com/x/passport-login/web/qrcode/poll'
QR_SESSION_TTL = 180
COOKIE_FRESH_DAYS = 7
COOKIE_EXPIRE_DAYS = 28
DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
)
# Public Bilibili web-client constant used to sign anonymous GenWebTicket timestamps.
_TICKET_HMAC_KEY = b'XgwSnGZ1p'
WBI_TTL = 30 * 60
TICKET_TTL = 3 * 24 * 3600
_WBI_MIXIN_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
AUX_COOKIES = frozenset({
    'bili_jct', 'DedeUserID', 'DedeUserID__ckMd5', 'sid',
    'buvid3', 'buvid4', 'buvid_fp', 'b_nut', 'b_lsid', '_uuid',
    'bili_ticket', 'bili_ticket_expires', 'CURRENT_FNVAL', 'CURRENT_QUALITY',
})
ALLOWED_COOKIES = frozenset({'SESSDATA'}) | AUX_COOKIES
_COOKIE_ORDER = (
    'SESSDATA', 'bili_jct', 'DedeUserID', 'DedeUserID__ckMd5', 'sid',
    '_uuid', 'b_lsid', 'b_nut', 'buvid_fp', 'buvid3', 'buvid4',
    'bili_ticket', 'bili_ticket_expires', 'CURRENT_FNVAL', 'CURRENT_QUALITY',
)
CDN_SUFFIXES = ('.bilivideo.com', '.bilivideo.cn', '.hdslb.com')
MAX_METADATA = 8 * 1024 * 1024
COOKIE_ERROR = '請提供有效的 Bilibili 登入 Cookie。'


class LoginExpired(ValueError):
    pass


class UnsupportedVideo(ValueError):
    pass


def canonical(parts):
    if parts.username is not None or parts.netloc.lower() not in (parts.hostname, parts.hostname + ':443'):
        raise ValueError('Bilibili 網址無效')
    pages = parse_qs(parts.query, keep_blank_values=True).get('p', [])
    if pages and (len(pages) != 1 or not re.fullmatch(r'[1-9][0-9]{0,3}', pages[0])):
        raise ValueError('請指定有效的 Bilibili 分 P')
    suffix = '?p=' + pages[0] if pages else ''
    if parts.hostname in SHORT_HOSTS:
        if not re.fullmatch(r'/[A-Za-z0-9_-]{1,128}/?', parts.path):
            raise ValueError('Bilibili 短連結無效')
        return f'https://{parts.hostname}' + parts.path.rstrip('/') + suffix
    match = SHARE_VIDEO.fullmatch(parts.path)
    if not match:
        raise ValueError('請貼上單條 Bilibili BV 或 av 影片連結')
    return 'https://www.bilibili.com/video/' + match[1] + suffix


def _valid_cookie_value(name, value):
    if not isinstance(value, str) or re.search(r'%(?![A-Fa-f0-9]{2})', value):
        return False
    if name == 'SESSDATA':
        return bool(re.fullmatch(r'[A-Za-z0-9._~%*+=/-]{1,4096}', value))
    if name in AUX_COOKIES:
        return bool(re.fullmatch(r'[A-Za-z0-9._~%*+=/:-]{1,4096}', value))
    return False


def _session(cookies):
    # Require a valid SESSDATA while permitting scoped .bilibili.com risk/browser cookies.
    if not isinstance(cookies, dict) or set(cookies) - (ALLOWED_COOKIES | {'expires'}):
        raise LoginExpired(COOKIE_ERROR)
    value, expiry = cookies.get('SESSDATA'), cookies.get('expires', 0)
    if (not _valid_cookie_value('SESSDATA', value)
            or type(expiry) is not int or (expiry and expiry <= time.time())):
        raise LoginExpired(COOKIE_ERROR)
    for name, item in cookies.items():
        if name not in ('SESSDATA', 'expires') and not _valid_cookie_value(name, item):
            raise LoginExpired(COOKIE_ERROR)
    return value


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


def _origin(parts):
    host = parts.hostname or ''
    if (parts.scheme != 'https' or parts.netloc.lower() not in (host, host + ':443')
            or not re.fullmatch(r'[a-z0-9.-]+', host) or '..' in host):
        raise ValueError('Invalid HTTPS destination')
    if host == 'www.bilibili.com' and VIDEO.fullmatch(parts.path):
        return 'page'
    if host == 'api.bilibili.com' and (
        parts.path.startswith('/x/')
        or parts.path == '/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket'
    ):
        return 'api'
    if host == 'passport.bilibili.com' and parts.path in (
        '/x/passport-login/web/qrcode/generate',
        '/x/passport-login/web/qrcode/poll',
    ):
        return 'passport'
    if host.endswith(CDN_SUFFIXES) or host == 'upos-hz-mirrorakam.akamaized.net':
        return 'media'
    raise ValueError('Unexpected Bilibili destination')


def is_media_url(url):
    if not isinstance(url, str) or not url:
        return False
    try:
        return _origin(urlsplit(url)) == 'media'
    except ValueError:
        return False


def is_pcdn_url(url):
    host = (urlsplit(url).hostname or '').lower()
    return 'mcdn' in host or host == 'szbdyd.com' or host.endswith('.szbdyd.com')


def ordered_media_urls(primary, backups=()):
    """Prefer official port-443 UPOS/Akamai mirrors over PCDN/MCDN nodes."""
    candidates = []
    if isinstance(primary, str) and primary:
        candidates.append(primary)
    if isinstance(backups, (list, tuple)):
        candidates.extend(u for u in backups if isinstance(u, str) and u)
    official, pcdn, seen = [], [], set()
    for url in candidates:
        if url in seen or not is_media_url(url):
            continue
        seen.add(url)
        (pcdn if is_pcdn_url(url) else official).append(url)
    return official + pcdn


class _MediaStream:
    """Keep the pinned HTTPSConnection open until the caller closes the media stream."""

    def __init__(self, raw, conn):
        self._raw = raw
        self._conn = conn
        self._closed = False

    @property
    def closed(self):
        return self._closed or bool(getattr(self._raw, 'closed', False))

    def readable(self):
        return True

    def read(self, *args):
        return self._raw.read(*args)

    def readinto(self, buf):
        if hasattr(self._raw, 'readinto'):
            return self._raw.readinto(buf)
        chunk = self._raw.read(len(buf))
        size = len(chunk)
        buf[:size] = chunk
        return size

    def readline(self, *args):
        return self._raw.readline(*args)

    def tell(self):
        return self._raw.tell()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self._raw.close()
        finally:
            self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _metadata_response(raw, url):
    """Bound both wire bytes and decoded bytes, even without Content-Length."""
    from yt_dlp.networking import Response
    from yt_dlp.networking.exceptions import TransportError
    try:
        headers = {k: v for k, v in raw.headers.items() if k.lower() not in
                   ('content-encoding', 'content-length', 'transfer-encoding')}
        encoding = ','.join(v for k, v in raw.headers.items() if k.lower() == 'content-encoding').strip().lower()
        body = b''
        # Preserve HTTP failures and Retry-After even if the error body is malformed.
        if 200 <= raw.status < 300:
            length = next((v.strip() for k, v in raw.headers.items() if k.lower() == 'content-length'), None)
            if length is not None and (not length.isdecimal() or len(length) > 20 or int(length) > MAX_METADATA):
                raise TransportError('Invalid Bilibili metadata length')
            body = raw.read(MAX_METADATA + 1)
            if len(body) > MAX_METADATA:
                raise TransportError('Bilibili metadata too large')
            if length is not None and len(body) != int(length):
                raise TransportError('Incomplete Bilibili metadata')
            if encoding == 'gzip':
                if not body:
                    raise TransportError('Empty Bilibili gzip response')
                with gzip.GzipFile(fileobj=io.BytesIO(body), mode='rb') as stream:
                    body = stream.read(MAX_METADATA + 1)
                if len(body) > MAX_METADATA:
                    raise TransportError('Decoded Bilibili metadata too large')
            elif encoding not in ('', 'identity'):
                raise TransportError('Unsupported Bilibili encoding')
        headers['Content-Length'] = str(len(body))
        return Response(io.BytesIO(body), url, headers, raw.status)
    except (EOFError, gzip.BadGzipFile, zlib.error):
        raise TransportError('Invalid Bilibili gzip response') from None
    finally:
        raw.close()


def _client_state_path():
    from . import core
    root = getattr(core, 'DATA', None)
    if not root or not root.is_dir() or root.is_symlink():
        return None
    return root / 'bilibili_client_state.json'


def _load_client_state():
    path = _client_state_path()
    if path is None or path.is_symlink() or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_client_state(updates):
    path = _client_state_path()
    if path is None or not isinstance(updates, dict):
        return
    merged = {**_load_client_state(), **updates}
    tmp = path.with_name(f'.bilibili_client_state.{secrets.token_hex(8)}.tmp')
    try:
        with tmp.open('x', encoding='utf-8') as stream:
            os.chmod(tmp, 0o600)
            json.dump(merged, stream, sort_keys=True)
        tmp.replace(path)
    except OSError:
        tmp.unlink(missing_ok=True)


def _extract_mixin_key(img_url, sub_url):
    if not isinstance(img_url, str) or not isinstance(sub_url, str):
        return ''
    img_key = img_url.rsplit('/', 1)[-1].split('.', 1)[0]
    sub_key = sub_url.rsplit('/', 1)[-1].split('.', 1)[0]
    combined = img_key + sub_key
    if len(combined) < 64 or not re.fullmatch(r'[A-Za-z0-9_-]{64,128}', combined):
        return ''
    return ''.join(combined[idx] for idx in _WBI_MIXIN_TAB[:32])


def cache_wbi_from_nav(nav_data):
    if not isinstance(nav_data, dict):
        return ''
    wbi = nav_data.get('wbi_img') if isinstance(nav_data.get('wbi_img'), dict) else nav_data
    img_url = wbi.get('img_url') or wbi.get('img')
    sub_url = wbi.get('sub_url') or wbi.get('sub')
    mixin = _extract_mixin_key(img_url, sub_url)
    if mixin:
        _save_client_state({'wbi_key': mixin, 'wbi_ts': time.time()})
    return mixin


def cached_wbi_key():
    state = _load_client_state()
    key = state.get('wbi_key')
    ts = state.get('wbi_ts')
    if (isinstance(key, str) and len(key) == 32 and re.fullmatch(r'[A-Za-z0-9_-]{32}', key)
            and isinstance(ts, (int, float)) and 0 < time.time() - ts < WBI_TTL):
        return key, float(ts)
    return '', 0.0


def sign_wbi_params(params, mixin_key, *, now=None):
    stamped = {str(k): re.sub(r"[!'()*]", '', str(v)) for k, v in params.items()}
    stamped['wts'] = str(int(now if now is not None else time.time()))
    ordered = sorted(stamped.items())
    encoded = urlencode(ordered, quote_via=quote)
    digest = hashlib.md5((encoded + mixin_key).encode('utf-8')).hexdigest()
    return dict(ordered, w_rid=digest)


def _seed_local_risk_cookies(state=None, *, now_ms=None):
    state = state if isinstance(state, dict) else {}
    ms = int(now_ms if now_ms is not None else time.time() * 1000)
    sec_str = str(ms // 1000)
    client_uuid = state.get('_uuid')
    if not _valid_cookie_value('_uuid', client_uuid):
        client_uuid = f'{str(uuid.uuid4()).upper()}{ms % 100000:05d}infoc'
    b_nut = state.get('b_nut')
    if not _valid_cookie_value('b_nut', b_nut):
        b_nut = sec_str
    buvid_fp = state.get('buvid_fp')
    if not _valid_cookie_value('buvid_fp', buvid_fp):
        buvid_fp = hashlib.md5((DEFAULT_UA + '|bilibili-fp').encode('utf-8')).hexdigest()
    b_lsid = f'{secrets.token_hex(4).upper()}_{ms:X}'
    out = {
        '_uuid': client_uuid,
        'b_lsid': b_lsid,
        'b_nut': b_nut,
        'buvid_fp': buvid_fp,
        'CURRENT_FNVAL': '4048',
        'CURRENT_QUALITY': '0',
    }
    for key in ('buvid3', 'buvid4', 'bili_ticket', 'bili_ticket_expires'):
        val = state.get(key)
        if _valid_cookie_value(key, val):
            out[key] = val
    return out


def cached_risk_cookies():
    state = _load_client_state()
    if not state:
        return None
    exp = int(state.get('bili_ticket_expires') or 0) if str(state.get('bili_ticket_expires', '')).isdigit() else 0
    seeded = _seed_local_risk_cookies(state)
    if exp and exp <= time.time():
        seeded.pop('bili_ticket', None)
        seeded.pop('bili_ticket_expires', None)
    return seeded


def _api_json_request(method, url, *, cookie_hdr='', body=b'', content_type='', strict=False):
    from . import core
    parts = urlsplit(url)
    if _origin(parts) not in ('api', 'passport'):
        raise ValueError('Unexpected Bilibili API URL')
    headers = {
        'User-Agent': DEFAULT_UA,
        'Accept': 'application/json, text/plain, */*',
        'Accept-Encoding': 'identity',
        'Connection': 'close',
        'Referer': 'https://www.bilibili.com/',
        'Origin': 'https://www.bilibili.com',
    }
    if cookie_hdr:
        headers['Cookie'] = cookie_hdr
    if method == 'POST':
        headers['Content-Length'] = str(len(body))
        if content_type:
            headers['Content-Type'] = content_type
    conn = core.public_https(parts.hostname, timeout=15 if strict else 10)
    try:
        target = parts.path + ('?' + parts.query if parts.query else '')
        conn.request(method, target, body=body if method == 'POST' else None, headers=headers)
        raw = conn.getresponse()
        status = raw.status
        resp = _metadata_response(raw, url)
        try:
            if status != 200:
                if strict:
                    raise ValueError(f'Bilibili HTTP {status}')
                return None
            return json.loads(resp.read(MAX_METADATA))
        finally:
            resp.close()
    finally:
        conn.close()


def ensure_risk_cookies(*, user_cookies=None, force=False):
    """Ensure browser-consistent Bilibili risk cookies (buvid3/buvid4/bili_ticket)."""
    user_cookies = user_cookies if isinstance(user_cookies, dict) else {}
    state = _load_client_state()
    risk = _seed_local_risk_cookies(state)
    if not force and user_cookies.get('buvid3') and user_cookies.get('bili_ticket'):
        return risk
    exp_raw = risk.get('bili_ticket_expires', '0')
    exp = int(exp_raw) if exp_raw.isdigit() else 0
    has_buvid = bool(user_cookies.get('buvid3') or risk.get('buvid3'))
    has_ticket = bool(user_cookies.get('bili_ticket') or (risk.get('bili_ticket') and time.time() < exp - 3600))
    if not force and has_buvid and has_ticket:
        return risk

    changed = False
    try:
        spi = _api_json_request('GET', FINGER_SPI, cookie_hdr=cookie_header({}, risk))
        spi_data = spi.get('data') if isinstance(spi, dict) and spi.get('code') == 0 else None
        if isinstance(spi_data, dict):
            b3, b4 = spi_data.get('b_3'), spi_data.get('b_4')
            if _valid_cookie_value('buvid3', b3):
                risk['buvid3'] = b3
                changed = True
            if _valid_cookie_value('buvid4', b4):
                risk['buvid4'] = b4
                changed = True
    except Exception:
        pass

    try:
        ts = int(time.time())
        hexsign = hmac.new(_TICKET_HMAC_KEY, f'ts{ts}'.encode('ascii'), hashlib.sha256).hexdigest()
        t_url = f'{GEN_TICKET}?key_id=ec02&hexsign={hexsign}&context%5Bts%5D={ts}&csrf='
        t_res = _api_json_request(
            'POST', t_url, cookie_hdr=cookie_header({}, risk),
            body=b'', content_type='application/x-www-form-urlencoded',
        )
        t_data = t_res.get('data') if isinstance(t_res, dict) and t_res.get('code') == 0 else None
        if isinstance(t_data, dict):
            ticket = t_data.get('ticket')
            created = t_data.get('created_at') if isinstance(t_data.get('created_at'), int) else ts
            ttl = t_data.get('ttl') if isinstance(t_data.get('ttl'), int) and t_data.get('ttl') > 0 else TICKET_TTL
            exp_str = str(created + ttl)
            if _valid_cookie_value('bili_ticket', ticket) and _valid_cookie_value('bili_ticket_expires', exp_str):
                risk['bili_ticket'] = ticket
                risk['bili_ticket_expires'] = exp_str
                changed = True
            if isinstance(t_data.get('nav'), dict):
                cache_wbi_from_nav(t_data['nav'])
    except Exception:
        pass

    if changed and risk.get('buvid3'):
        try:
            ack = json.dumps({
                'payload': {
                    '3064': 1,
                    '5062': str(int(time.time() * 1000)),
                    '03bf': 'https://www.bilibili.com/',
                    '39c8': '333.999.fp.risk',
                    'df35': risk['_uuid'],
                    '07a4': 'zh-CN',
                },
            }).encode('utf-8')
            _api_json_request(
                'POST', EXCLIMB, cookie_hdr=cookie_header({}, risk),
                body=ack, content_type='application/json',
            )
        except Exception:
            pass

    if changed:
        persist = {k: risk[k] for k in ('_uuid', 'b_nut', 'buvid_fp', 'buvid3', 'buvid4', 'bili_ticket', 'bili_ticket_expires') if k in risk}
        _save_client_state(persist)
    return risk


def cookie_header(cookies, risk_cookies=None):
    merged = {}
    if isinstance(risk_cookies, dict):
        for name, value in risk_cookies.items():
            if name in AUX_COOKIES and _valid_cookie_value(name, value):
                merged[name] = value
    if cookies:
        _session(cookies)
        for name, value in cookies.items():
            if name in ALLOWED_COOKIES:
                merged[name] = value
    if not merged:
        return ''
    ordered = [f'{k}={merged[k]}' for k in _COOKIE_ORDER if k in merged]
    ordered.extend(f'{k}={v}' for k, v in merged.items() if k not in _COOKIE_ORDER)
    return '; '.join(ordered)


def open_request(request, cookies, *, risk_cookies=None):
    """GET over pinned HTTPS. Rebuild the headers on every hop, ignoring Set-Cookie."""
    from yt_dlp.networking import Response
    from yt_dlp.utils.networking import std_headers
    from yt_dlp.networking.exceptions import HTTPError, TransportError
    from . import core
    url = request.url
    if request.method != 'GET':
        raise ValueError('Unexpected Bilibili request')
    origin = _origin(urlsplit(url))
    active_risk = risk_cookies
    retried_risk = False
    hop = 0
    while hop < 6:
        parts = urlsplit(url)
        if _origin(parts) != origin:
            raise ValueError('Unexpected Bilibili redirect')
        headers = {'User-Agent': request.headers.get('User-Agent') or std_headers.get('User-Agent') or DEFAULT_UA,
                   'Accept-Encoding': 'identity', 'Connection': 'close',
                   'Referer': 'https://www.bilibili.com/'}
        if origin in ('api', 'media'):
            headers['Origin'] = 'https://www.bilibili.com'
        for name in ('Accept', 'Accept-Language', 'Origin', 'Range', 'Referer'):
            if request.headers.get(name):
                headers[name] = request.headers[name]
        if origin != 'media' and (cookies or active_risk):
            hdr = cookie_header(cookies, active_risk)
            if hdr:
                headers['Cookie'] = hdr
        conn = core.public_https(parts.hostname, timeout=30)
        handed_off = False
        try:
            conn.request('GET', parts.path + ('?' + parts.query if parts.query else ''), headers=headers)
            raw = conn.getresponse()
            if raw.status in (301, 302, 303, 307, 308):
                location = raw.getheader('Location')
                raw.close()
                if origin == 'api' or not location:
                    raise ValueError('Unexpected API redirect')
                url = urljoin(url, location)
                hop += 1
                continue
            if origin == 'media':
                if not 200 <= raw.status < 300:
                    resp_headers, status = raw.headers, raw.status
                    raw.close()
                    raise HTTPError(Response(io.BytesIO(), url, resp_headers, status))
                stream = _MediaStream(raw, conn)
                handed_off = True
                return Response(stream, url, raw.headers, raw.status)
            response = _metadata_response(raw, url)
            if not 200 <= raw.status < 300:
                if (active_risk is not None and not retried_risk
                        and (raw.status == 412 or 500 <= raw.status <= 599)
                        and not response.headers.get('Retry-After')):
                    response.close()
                    retried_risk = True
                    active_risk = ensure_risk_cookies(user_cookies=cookies, force=True)
                    time.sleep(0.6)
                    continue
                raise HTTPError(response)
            return response
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError('Bilibili connection failed', cause=exc) from None
        finally:
            # Only close immediately when ownership was not transferred to _MediaStream;
            # HTTP/1.1 servers omitting Connection: close otherwise close raw.fp here.
            if not handed_off:
                conn.close()
    raise ValueError('Too many redirects')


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
    cache_wbi_from_nav(nav_payload)


def fetch_account_info(cookies):
    """Probe /x/web-interface/nav like OmniGet auth::fetch_account_info."""
    _session(cookies)
    risk = ensure_risk_cookies(user_cookies=cookies)
    data = _api_json_request('GET', NAV, cookie_hdr=cookie_header(cookies, risk), strict=True)
    if not isinstance(data, dict):
        raise ValueError('Invalid Bilibili account response')
    code = data.get('code')
    payload = data.get('data') if isinstance(data.get('data'), dict) else None
    logged_in = payload.get('isLogin') if payload else None
    if payload:
        cache_wbi_from_nav(payload)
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
    risk = ensure_risk_cookies()
    raw = _api_json_request('GET', QR_GENERATE, cookie_hdr=cookie_header({}, risk), strict=True)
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
    from . import qr_svg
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
    risk = ensure_risk_cookies()
    poll_url = f'{QR_POLL}?{urlencode({"qrcode_key": qrcode_key, "source": "main-fe-header"})}'
    raw = _api_json_request('GET', poll_url, cookie_hdr=cookie_header({}, risk), strict=True)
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
    from . import core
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


def _preview(info):
    return (any(info.get(key) for key in ('is_preview', 'isPreview', 'preview', 'is_trial', 'is_trailer'))
            or info.get('play_video_type') in ('preview', 'PLAY_PREVIEW')
            or any('试看' in str(s) or '試看' in str(s) for s in info.get('accept_description') or ()))


class _FallbackToWebpage(Exception):
    pass


def extractor(verified, page, *, cookies=None, risk_state=None):
    from yt_dlp.extractor.bilibili import BiliBiliIE as Base
    from yt_dlp.networking.exceptions import TransportError
    from yt_dlp.utils import ExtractorError

    class BiliBiliIE(Base):
        # Keep the pinned extractor key and archive ID namespace.
        @property
        def is_logged_in(self):
            return verified

        def _get_wbi_key(self, video_id):
            cached, ts = cached_wbi_key()
            if cached:
                self._wbi_key_cache.update({'key': cached, 'ts': ts})
                return cached
            key = super()._get_wbi_key(video_id)
            if isinstance(key, str) and len(key) == 32:
                _save_client_state({'wbi_key': key, 'wbi_ts': time.time()})
            return key

        def _extract_via_wbi_api(self, url):
            parts = urlsplit(url)
            match = VIDEO.fullmatch(parts.path)
            if not match:
                raise _FallbackToWebpage()
            requested = match[1]
            query = {'bvid': requested} if requested.startswith('BV') else {'aid': requested[2:]}
            headers = {'Referer': url, 'Origin': 'https://www.bilibili.com'}
            try:
                signed = self._sign_wbi(dict(query), requested)
                view_raw = self._download_json(
                    WBI_VIEW, requested, query=signed, headers=headers,
                    note='Downloading video metadata via WBI API',
                )
            except (KeyError, TransportError, ExtractorError):
                raise _FallbackToWebpage() from None
            if not isinstance(view_raw, dict):
                raise _FallbackToWebpage()
            code = view_raw.get('code')
            if code == -101:
                raise LoginExpired(COOKIE_ERROR)
            if code in (-404, -403, -400, 62002, 6002003, 62004):
                raise UnsupportedVideo()
            if code != 0 or not isinstance(view_raw.get('data'), dict):
                raise _FallbackToWebpage()

            video = view_raw['data']
            bvid = video.get('bvid')
            if not isinstance(bvid, str) or not re.fullmatch(BV, bvid):
                raise UnsupportedVideo()
            if (video.get('is_upower_exclusive') or (video.get('rights') or {}).get('is_stein_gate')
                    or video.get('redirect_url') or _preview(video)):
                raise UnsupportedVideo()

            pages = video.get('pages') or []
            if pages:
                if len(pages) < page or not pages[page - 1].get('cid') or pages[page - 1].get('page') != page:
                    raise UnsupportedVideo()
                self.page_duration = pages[page - 1].get('duration')
                self.page_cid = cid = pages[page - 1]['cid']
                is_anthology = len(pages) > 1
                part_title = str(pages[page - 1].get('part') or '')
            else:
                if page > 1 or not video.get('cid'):
                    raise UnsupportedVideo()
                self.page_duration = video.get('duration')
                self.page_cid = cid = video['cid']
                is_anthology = False
                part_title = ''

            play_query = {'try_look': 1} if not self.is_logged_in else None
            play_info = self._download_playinfo(bvid, cid, headers=headers, query=play_query, fatal=True)
            formats = self.extract_formats(play_info)
            if not play_info.get('dash') and formats:
                seen_qns = {fmt.get('quality') for fmt in formats if fmt.get('quality') is not None}
                for qn in play_info.get('accept_quality') or ():
                    if isinstance(qn, int) and qn not in seen_qns:
                        extra = self._download_playinfo(bvid, cid, headers=headers, query={'qn': qn}, fatal=False)
                        if extra:
                            for fmt in self.extract_formats(extra):
                                if fmt.get('quality') not in seen_qns:
                                    formats.append(fmt)
                                    seen_qns.add(fmt.get('quality'))
                non_frag = [fmt for fmt in formats if not fmt.get('fragments')]
                if non_frag:
                    formats = non_frag

            explicit_p = parse_qs(parts.query).get('p', [None])[-1]
            part_id = int(explicit_p) if explicit_p and explicit_p.isdigit() else (1 if is_anthology else None)
            title = str(video.get('title') or bvid)
            if is_anthology:
                title += f' p{(part_id or 1):02d} {part_title}'
            aid = video.get('aid')
            timelength = play_info.get('timelength')
            duration = (timelength / 1000.0 if isinstance(timelength, (int, float)) and timelength > 0
                        else float(self.page_duration or video.get('duration') or 0))
            owner = video.get('owner') if isinstance(video.get('owner'), dict) else {}
            return {
                'id': f'{bvid}_p{part_id}' if part_id else bvid,
                '_old_archive_ids': [f'bilibili {aid}_part{part_id or 1}'] if aid is not None else None,
                'title': title,
                'description': video.get('desc') if isinstance(video.get('desc'), str) else None,
                'uploader': owner.get('name') if isinstance(owner.get('name'), str) else None,
                'uploader_id': str(owner['mid']) if owner.get('mid') else None,
                'timestamp': video.get('pubdate') if isinstance(video.get('pubdate'), int) else None,
                'duration': duration,
                'formats': formats,
                'http_headers': {'Referer': url},
            }

        def _real_extract(self, url):
            if isinstance(risk_state, dict):
                risk_state['cookies'] = ensure_risk_cookies(user_cookies=cookies)
            cached, ts = cached_wbi_key()
            if cached:
                self._wbi_key_cache.update({'key': cached, 'ts': ts})
            try:
                return self._extract_via_wbi_api(url)
            except _FallbackToWebpage:
                return super()._real_extract(url)

        def _search_json(self, start_pattern, string, name, *args, **kwargs):
            data = super()._search_json(start_pattern, string, name, *args, **kwargs)
            if name == 'initial state' and data and data.get('videoData'):
                video = data['videoData']
                pages = video.get('pages') or []
                if (video.get('is_upower_exclusive') or (video.get('rights') or {}).get('is_stein_gate')
                        or video.get('redirect_url') or _preview(video)):
                    raise UnsupportedVideo()
                if page > 1 or pages:
                    if len(pages) < page or not pages[page - 1].get('cid') or pages[page - 1].get('page') != page:
                        raise UnsupportedVideo()
                    self.page_duration = pages[page - 1].get('duration')
                    self.page_cid = pages[page - 1]['cid']
                    self.require_play_api = video.get('cid') != self.page_cid
            if name == 'play info' and getattr(self, 'require_play_api', False):
                # A page may embed a different part. Fetch only the selected CID.
                return None
            return data

        def _download_playinfo(self, bvid, cid, headers=None, query=None, fatal=True):
            if not cid or cid != getattr(self, 'page_cid', cid):
                raise UnsupportedVideo()
            merged = {'fnver': 0, 'fourk': 1, **(query or {})}
            if self.is_logged_in and 'qn' not in merged:
                merged['qn'] = 127
            return super()._download_playinfo(bvid, cid, headers=headers, query=merged, fatal=fatal)

        def extract_formats(self, play_info):
            if (not play_info or _preview(play_info) or
                    (play_info.get('cid') and play_info['cid'] != getattr(self, 'page_cid', play_info['cid']))):
                raise UnsupportedVideo()
            duration = getattr(self, 'page_duration', None)
            if duration and (play_info.get('timelength') or 0) < (duration - 2) * 1000:
                raise UnsupportedVideo()
            normalized, backup_map = _normalize_play_info(play_info)
            formats = super().extract_formats(normalized)
            for fmt in formats:
                backups = backup_map.get(fmt.get('url'))
                if backups:
                    fmt['backup_urls'] = list(backups)
            return formats

    return BiliBiliIE()


def _rewrite_stream_entry(entry, backup_map, *, durl=False):
    if not isinstance(entry, dict):
        return entry
    primary = entry.get('url') if durl else (entry.get('baseUrl') or entry.get('base_url') or entry.get('url'))
    backups = entry.get('backup_url') if durl else (entry.get('backupUrl') or entry.get('backup_url') or ())
    urls = ordered_media_urls(primary, backups)
    if not urls:
        return entry
    updated = dict(entry)
    best = urls[0]
    if durl:
        updated['url'] = best
    else:
        updated['baseUrl'] = best
        if 'base_url' in updated:
            updated['base_url'] = best
        if 'url' in updated:
            updated['url'] = best
    if len(urls) > 1:
        existing = backup_map.setdefault(best, [])
        for alt in urls[1:]:
            if alt not in existing:
                existing.append(alt)
    return updated


def _normalize_play_info(play_info):
    """Promote official UPOS/Akamai backupUrl mirrors ahead of MCDN/PCDN baseUrl entries."""
    if not isinstance(play_info, dict):
        return play_info, {}
    backup_map = {}
    normalized = dict(play_info)
    dash = play_info.get('dash')
    if isinstance(dash, dict):
        new_dash = dict(dash)
        for field in ('video', 'audio'):
            if isinstance(dash.get(field), list):
                new_dash[field] = [_rewrite_stream_entry(item, backup_map) for item in dash[field]]
        dolby = dash.get('dolby')
        if isinstance(dolby, dict) and isinstance(dolby.get('audio'), list):
            new_dash['dolby'] = {**dolby, 'audio': [_rewrite_stream_entry(item, backup_map) for item in dolby['audio']]}
        flac = dash.get('flac')
        if isinstance(flac, dict) and isinstance(flac.get('audio'), dict):
            new_dash['flac'] = {**flac, 'audio': _rewrite_stream_entry(flac['audio'], backup_map)}
        normalized['dash'] = new_dash
    if isinstance(play_info.get('durl'), list):
        normalized['durl'] = [_rewrite_stream_entry(item, backup_map, durl=True) for item in play_info['durl']]
    return normalized, backup_map


def validate_info(info, requested, page):
    if (not isinstance(info, dict) or info.get('_type', 'video') != 'video' or 'entries' in info
            or info.get('partial') or info.get('is_upower_exclusive') or info.get('is_interactive')
            or info.get('extractor_key') != 'BiliBili' or info.get('extractor') != 'BiliBili'
            or info.get('ie_key') or info.get('is_live') or info.get('live_status') not in (None, 'not_live')
            or _preview(info) or info.get('has_drm') or not info.get('formats')
            or info.get('availability') in ('premium_only','subscriber_only','needs_auth','private')
            or not 0 < float(info.get('duration') or 0) < math.inf):
        raise UnsupportedVideo()
    match = re.fullmatch('(' + BV + r')(?:_p([1-9][0-9]{0,3}))?', info.get('id') or '')
    if not match or int(match[2] or 1) != page:
        raise UnsupportedVideo()
    if requested.startswith('BV'):
        if match[1] != requested:
            raise UnsupportedVideo()
    elif info.get('_old_archive_ids') != [f'bilibili {requested[2:]}_part{page}']:
        raise UnsupportedVideo()
    if any(_preview(fmt) for fmt in info['formats']):
        raise UnsupportedVideo()
    valid_formats = [
        fmt for fmt in info['formats']
        if not fmt.get('fragments') and fmt.get('protocol') in (None, 'https')
        and is_media_url(fmt.get('url'))
    ]
    if not valid_formats:
        raise UnsupportedVideo()
    info['formats'] = valid_formats
    for download in info.get('requested_downloads') or ():
        streams = download.get('requested_formats') or [download]
        for fmt in streams:
            if (_preview(fmt) or fmt.get('fragments') or fmt.get('protocol') not in (None, 'https')
                    or (fmt.get('url') is not None and not is_media_url(fmt.get('url')))):
                raise UnsupportedVideo()
    return info['id']


def resolution(fmt):
    # Match yt-dlp's res sort, including formats with only one known dimension.
    return min((n for n in (fmt.get('width'), fmt.get('height'))
                if type(n) is int and n > 0), default=0)


def mark_resolution(formats):
    for fmt in formats:
        if side := resolution(fmt):
            fmt['bili_resolution'] = side


def selected_format(info):
    """Use only the confirmed download or its video track, never the candidate list."""
    download = info['requested_downloads'][0]
    streams = download.get('requested_formats') or info.get('requested_formats')
    if streams:
        fmt = next((s for s in streams if s.get('vcodec') != 'none'), {})
    else:
        # yt-dlp removes fields shared with the parent from requested_downloads.
        fmt = {**info, **download}
    selected = {k: fmt[k] for k in ('width', 'height') if type(fmt.get(k)) is int and fmt[k] > 0}
    fps = fmt.get('fps')
    if type(fps) in (int, float) and 0 < fps < math.inf:
        selected['fps'] = fps
    return selected


def format_details(selected):
    width, height, fps = (selected.get(k) for k in ('width', 'height', 'fps'))
    details = []
    if all(type(n) is int and n > 0 for n in (width, height)):
        details.append(f'{width}×{height}')
    if type(fps) in (int, float) and 0 < fps < math.inf:
        details.append(f'{int(fps) if fps == int(fps) else fps} fps')
    return ' · '.join(details)


def selector(preferences, merge):
    from . import media_preferences
    expression = media_preferences.selector(preferences, merge=merge, prefer_mp4=True)
    cap = media_preferences.quality(preferences)
    if not cap:
        return expression
    # yt-dlp's res sort uses the shorter side. Filter on the same dimension.
    return expression.replace('[height<=', '[bili_resolution<=')


def complete(path, duration):
    from . import video
    actual = video.attributes(path).get('duration')
    return bool(actual and abs(actual - duration) <= 2 and video.file_has_audio(path) is True)


def failure_message(reason):
    return {
        'login_required': 'Bilibili 影片需要登入或額外觀看權限。',
        'network_error': 'Bilibili 連線失敗或暫時無法核實登入，請稍後重試。',
        'forbidden': 'Bilibili 拒絕存取，請確認觀看權限。',
        'unsupported_video': '只支援可完整觀看的 Bilibili 一般影片，請確認影片及分 P。',
        'too_large': 'Bilibili 影片超過 2000 MB。',
    }.get(reason, 'Bilibili 未能取得完整影片，請確認連結、分 P 及觀看權限。')
