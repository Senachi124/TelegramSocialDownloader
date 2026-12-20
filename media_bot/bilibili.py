"""Single-video Bilibili policy. Login material stays out of yt-dlp's cookie jar."""
import gzip
import http.client
import io
import json
import math
import re
import time
import zlib
from urllib.parse import parse_qs, urljoin, urlsplit

BV = r'BV[0-9A-Za-z]{10}'
VIDEO = re.compile(r'/video/(' + BV + r'|av[1-9][0-9]{0,18})/?')
SHARE_VIDEO = re.compile(r'/(?:s/)?video/(' + BV + r'|av[1-9][0-9]{0,18})/?')
SHORT_HOSTS = frozenset({'b23.tv', 'bili2233.cn'})
NAV = 'https://api.bilibili.com/x/web-interface/nav'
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


def _session(cookies):
    # This read-only extractor never needs a CSRF token, user ID or tracking ID.
    if not isinstance(cookies, dict) or set(cookies) - {'SESSDATA', 'expires'}:
        raise LoginExpired(COOKIE_ERROR)
    value, expiry = cookies.get('SESSDATA'), cookies.get('expires', 0)
    if (not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9._~%+=/-]{1,4096}', value)
            or re.search(r'%(?![A-Fa-f0-9]{2})', value)
            or type(expiry) is not int or (expiry and expiry <= time.time())):
        raise LoginExpired(COOKIE_ERROR)
    return value


def parse_cookies(text):
    if not isinstance(text, str) or len(text) > 131072 or '\x00' in text:
        raise ValueError(COOKIE_ERROR)
    cookies = {}

    def add(value, expiry=0):
        item = {'SESSDATA': value}
        if expiry:
            item['expires'] = expiry
        _session(item)
        if cookies and item != cookies:
            raise ValueError(COOKIE_ERROR)
        cookies.update(item)

    if '\t' in text:
        for line in text.splitlines():
            if line.startswith('#HttpOnly_'):
                line = line[10:]
            elif not line.strip() or line.startswith('#'):
                continue
            fields = line.split('\t')
            if len(fields) != 7:
                raise ValueError(COOKIE_ERROR)
            domain, subdomains, path, secure, expiry, name, value = fields
            if name != 'SESSDATA':
                continue
            # A host-only export cannot authorize both www and api.
            if (domain.lower() != '.bilibili.com' or subdomains != 'TRUE' or path != '/'
                    or secure != 'TRUE' or not re.fullmatch(r'[0-9]{1,12}', expiry)):
                raise ValueError(COOKIE_ERROR)
            add(value, int(expiry))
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
                add(value)
    _session(cookies)
    return cookies


def _origin(parts):
    host = parts.hostname or ''
    if (parts.scheme != 'https' or parts.netloc.lower() not in (host, host + ':443')
            or not re.fullmatch(r'[a-z0-9.-]+', host) or '..' in host):
        raise ValueError('Invalid HTTPS destination')
    if host == 'www.bilibili.com' and VIDEO.fullmatch(parts.path):
        return 'page'
    if host == 'api.bilibili.com' and parts.path.startswith('/x/'):
        return 'api'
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


def open_request(request, cookies):
    """GET over pinned HTTPS. Rebuild the headers on every hop, ignoring Set-Cookie."""
    from yt_dlp.networking import Response
    from yt_dlp.utils.networking import std_headers
    from yt_dlp.networking.exceptions import HTTPError, TransportError
    from . import core
    url = request.url
    if request.method != 'GET':
        raise ValueError('Unexpected Bilibili request')
    origin = _origin(urlsplit(url))
    for _ in range(6):
        parts = urlsplit(url)
        if _origin(parts) != origin:
            raise ValueError('Unexpected Bilibili redirect')
        headers = {'User-Agent': request.headers.get('User-Agent') or std_headers['User-Agent'],
                   'Accept-Encoding': 'identity', 'Connection': 'close',
                   'Referer': 'https://www.bilibili.com/'}
        if origin in ('api', 'media'):
            headers['Origin'] = 'https://www.bilibili.com'
        for name in ('Accept', 'Accept-Language', 'Origin', 'Range', 'Referer'):
            if request.headers.get(name):
                headers[name] = request.headers[name]
        if cookies and origin != 'media':
            headers['Cookie'] = 'SESSDATA=' + _session(cookies)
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
    logged_in = data['data'].get('isLogin') if isinstance(data.get('data'), dict) else None
    if type(code) is int and (code == -101 or (code == 0 and logged_in is False)):
        raise LoginExpired(COOKIE_ERROR)
    if type(code) is not int or code != 0 or logged_in is not True:
        raise ValueError('Could not verify login')


def _preview(info):
    return (any(info.get(key) for key in ('is_preview', 'isPreview', 'preview', 'is_trial', 'is_trailer'))
            or info.get('play_video_type') in ('preview', 'PLAY_PREVIEW')
            or any('试看' in str(s) or '試看' in str(s) for s in info.get('accept_description') or ()))


def extractor(verified, page):
    from yt_dlp.extractor.bilibili import BiliBiliIE as Base

    class BiliBiliIE(Base):
        # Keep the pinned extractor key and archive ID namespace.
        @property
        def is_logged_in(self):
            return verified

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
