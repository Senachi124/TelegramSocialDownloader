"""Allowed platform URL policy, classification, and SSRF-safe redirect resolution."""
from email.utils import parsedate_to_datetime
import http.client
import ipaddress
import re
import socket
import sys
import time
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

_core = sys.modules[__package__]

TWITTER_HOSTS = {
    'x.com', 'www.x.com', 'mobile.x.com',
    'twitter.com', 'www.twitter.com', 'mobile.twitter.com', 'm.twitter.com',
}
THREADS_HOSTS = {'threads.com', 'www.threads.com', 'threads.net', 'www.threads.net'}
YOUTUBE_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'youtu.be'}
BILIBILI_SHORT_HOSTS = {'b23.tv', 'bili2233.cn'}
BILIBILI_HOSTS = {'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'} | BILIBILI_SHORT_HOSTS
HOSTS = (
    TWITTER_HOSTS | THREADS_HOSTS | YOUTUBE_HOSTS | BILIBILI_HOSTS | {
        'instagram.com', 'www.instagram.com', 'm.instagram.com',
        'tiktok.com', 'www.tiktok.com', 'm.tiktok.com', 'vm.tiktok.com', 'vt.tiktok.com',
    }
)


class ResolutionDeferred(Exception):
    """The next redirect hop belongs to a disabled download platform."""
    def __init__(self, url, platform):
        super().__init__(platform)
        self.url = url
        self.platform = platform


def validate_url(url):
    p = urlsplit(url)
    if (p.scheme != 'https' or p.hostname not in HOSTS or p.username or p.password
            or p.port not in (None, 443) or any(ord(x) < 33 for x in url) or len(url) > 2048):
        raise ValueError('只接受 Instagram／TikTok／Twitter (X)／Threads／YouTube／Bilibili HTTPS 連結')
    if p.hostname in BILIBILI_HOSTS:
        from ..platforms.bilibili import canonical
        return canonical(p)
    if p.hostname in YOUTUBE_HOSTS:
        if p.hostname != 'youtu.be' and p.path == '/watch':
            ids = parse_qs(p.query, keep_blank_values=True).get('v', [])
            video_id = ids[0] if len(ids) == 1 else ''
        else:
            prefix = '/' if p.hostname == 'youtu.be' else '/shorts/'
            match = re.fullmatch(prefix + r'([A-Za-z0-9_-]{11})/?', p.path)
            video_id = match[1] if match else ''
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise ValueError('請貼上單條 YouTube 影片或 Shorts 連結')
        return 'https://www.youtube.com/watch?v=' + video_id
    return urlunsplit(('https', p.hostname, p.path or '/', '' if p.hostname in THREADS_HOSTS else p.query, ''))


def classify(url):
    p = urlsplit(_core.validate_url(url))
    path = p.path.strip('/')
    if p.hostname in BILIBILI_HOSTS:
        return 'bilibili', 'resolve' if p.hostname in BILIBILI_SHORT_HOSTS else 'post'
    if p.hostname in YOUTUBE_HOSTS:
        return 'youtube', 'post'
    if p.hostname in THREADS_HOSTS:
        if re.fullmatch(r'share/[A-Za-z0-9_-]{1,128}', path):
            return 'threads', 'resolve'
        from ..platforms.threads import post_id
        post_id(url)
        return 'threads', 'post'
    if p.hostname in TWITTER_HOSTS:
        from ..platforms.twitter import post_id
        post_id(url)
        return 'twitter', 'post'
    platform = 'instagram' if p.hostname.endswith('instagram.com') else 'tiktok'
    if platform == 'instagram':
        if re.fullmatch(r'(p|reel|reels|tv)/[A-Za-z0-9_-]+', path):
            return platform, 'choice'
        if re.fullmatch(r'stories/[A-Za-z0-9._]+(?:/\d+)?', path):
            return platform, 'stories'
        if re.fullmatch(r'[A-Za-z0-9._]{1,30}', path) and path not in {'explore', 'accounts', 'direct', 'stories', 'reels'}:
            return platform, 'stories'
    else:
        if re.fullmatch(r'@[\w.-]+/(video|photo)/\d+', path):
            return platform, 'choice'
        if re.fullmatch(r'@[\w.-]+(?:/stories(?:/\d+)?)?', path):
            return platform, 'stories'
    return platform, 'resolve'


def extract_urls(text):
    from ..telegram.message_links import candidates
    return candidates(text)


def extract_message_urls(message):
    from ..telegram.message_links import extract
    if isinstance(message.get('text'), str):
        text, entities = message['text'], message.get('entities', [])
    else:
        text, entities = message.get('caption', ''), message.get('caption_entities', [])
    return extract(text, entities, _core.validate_url, _core.classify)


def public_https(host, timeout=20):
    """Pin a public address while retaining the hostname for TLS verification."""
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses):
        raise ValueError('連結目的地不允許')
    address = addresses[0][4][0]
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    conn._create_connection = lambda destination, timeout, source_address=None: socket.create_connection((address, 443), timeout)
    return conn


def resolve(url):
    """Pinned public address on each HTTPS hop; no cookies on redirect requests."""
    from . import features
    threads_share = urlsplit(_core.validate_url(url)).hostname in THREADS_HOSTS
    bili_share = False
    part = ''
    for _ in range(6):
        url = _core.validate_url(url)
        p = urlsplit(url)
        if threads_share and p.hostname not in THREADS_HOSTS:
            raise ValueError('Threads 分享連結目的地不允許')
        if bili_share:
            if p.hostname not in BILIBILI_HOSTS or (part and p.query and part != p.query):
                raise ValueError('Bilibili 分享連結目的地或分 P 不符')
            if part and not p.query:
                url += '?' + part
                p = urlsplit(url)
        if p.hostname in BILIBILI_SHORT_HOSTS:
            bili_share = True
            part = p.query
        platform, mode = _core.classify(url)
        if mode != 'resolve':
            return url
        if not features.download_enabled(platform):
            raise ResolutionDeferred(url, platform)
        conn = _core.public_https(p.hostname)
        try:
            conn.request('GET', p.path + ('?' + p.query if p.query else ''), headers={'User-Agent': 'Mozilla/5.0'})
            r = conn.getresponse()
            if r.status == 429:
                value = r.getheader('Retry-After', '900')
                try:
                    until = time.time() + float(value)
                except ValueError:
                    try:
                        until = parsedate_to_datetime(value).timestamp()
                    except Exception:
                        until = time.time() + 900
                until = max(time.time() + 900, until)
                if platform == 'instagram':
                    from ..platforms.instagram.limits import extend_cooldown
                    until, _ = extend_cooldown(until, 'http_429')
                else:
                    _core.setting(platform + '_cooldown', until)
                raise _core.RateLimited(until, 'http_429', platform)
            if platform == 'tiktok' and r.status in (401, 403):
                from ..platforms.tiktok import failure_message
                raise ValueError(failure_message('forbidden' if r.status == 403 else 'login_required', 'post'))
            if r.status not in (301, 302, 303, 307, 308):
                raise ValueError('無法解析分享連結，請貼上完整網址')
            url = urljoin(url, r.getheader('Location', ''))
        finally:
            conn.close()
    raise ValueError('分享連結重新導向次數過多')
