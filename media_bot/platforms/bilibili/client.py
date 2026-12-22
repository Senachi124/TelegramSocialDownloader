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
    from ... import core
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
    from ... import core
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
    from ... import core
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


