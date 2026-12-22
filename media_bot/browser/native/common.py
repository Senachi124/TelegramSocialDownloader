"""One operation in an isolated UID with a single service-owned browser profile."""
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import errno
import hashlib
import hmac
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from ...core import download_size
from ...platforms.common import media_format, media_preferences


PROFILE = Path('/profile/chromium/Default')
IDENTITY_KEY = Path('/profile-identity.key')
IG_HOME = 'https://www.instagram.com/'
IG_GRAPHQL = 'https://www.instagram.com/api/graphql'
IG_WEB_USER_AGENT = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36'
YT_SETTINGS = 'https://www.youtube.com/account_advanced?hl=en'
YT_ACCOUNT = 'https://www.youtube.com/account?hl=en'
MAX_METADATA = 8 * 1024 * 1024
MAX_ITEMS = 100
MAX_REQUESTS = 350
CHANNEL = re.compile(r'UC[A-Za-z0-9_-]{22}')
EXTENSIONS = {'mp4', 'm4v', 'mov', 'webm', 'mkv', 'jpg', 'jpeg', 'png', 'gif', 'webp', 'heic', 'heif', 'avif'}
_MIME_EXTENSIONS = media_format.MIME_EXTENSIONS
CHECK_STATES = {'verified', 'login_required', 'challenge', 'rate_limited', 'forbidden', 'identity_unavailable', 'unknown'}


class _Stop(BaseException):
    """Escape the clients' broad retry and fallback handlers."""

    def __init__(self, state, retry_at=0, reason=''):
        self.state = state
        self.retry_at = retry_at
        self.reason = reason


class _NoChannelId(_Stop):
    """The signed-in settings page contained no candidate channel identifier."""


def _subject(platform, identifier):
    return hashlib.sha256(f'{platform}:{identifier}'.encode('ascii')).hexdigest()


def _viewer_digest(email):
    # Per-slot keyed comparisons allow an owner to pin a viewer without making
    # a guessed email address testable against the stored digest.
    try:
        fd = os.open(IDENTITY_KEY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027 or info.st_size != 32:
                raise _Stop('identity_unavailable')
            key = stream.read(33)
        if len(key) != 32:
            raise _Stop('identity_unavailable')
    except OSError:
        raise _Stop('identity_unavailable') from None
    return hmac.new(key, b'youtube:viewer:' + email.lower().encode('ascii'), hashlib.sha256).hexdigest()


def _scratch(root):
    path = Path(root)
    direct = path.parent == Path('/tmp') and re.fullmatch(r'capture-[\w-]+', path.name)
    nested = (path.name == 'media' and path.parent.parent == Path('/tmp')
              and re.fullmatch(r'profile-job-[\w-]+', path.parent.name))
    if not (direct or nested) or path.resolve(strict=True) != path or not path.is_dir():
        raise _Stop('storage_error')
    if nested and (path.parent.stat().st_uid != os.geteuid() or path.parent.stat().st_mode & 0o077):
        raise _Stop('storage_error')
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077 or any(path.iterdir()):
        raise _Stop('storage_error')
    return path


def _target(platform, url, mode, preferences):
    if len(url) > 2048 or any(ord(char) < 33 for char in url):
        raise _Stop('unsupported_target')
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None
            or parsed.port not in (443, None)):
        raise _Stop('unsupported_target')
    if platform == 'youtube' and mode == 'post':
        if parsed.hostname not in {'www.youtube.com', 'm.youtube.com', 'youtube.com', 'youtu.be'}:
            raise _Stop('unsupported_target')
        if parsed.path == '/watch' and parsed.hostname != 'youtu.be':
            values = parse_qs(parsed.query, keep_blank_values=True).get('v', ())
            video_id = values[0] if len(values) == 1 else ''
        else:
            pattern = r'/([^/]+)/?' if parsed.hostname == 'youtu.be' else r'/shorts/([^/]+)/?'
            match = re.fullmatch(pattern, parsed.path)
            video_id = match[1] if match else ''
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video_id):
            raise _Stop('unsupported_target')
        return 'https://www.youtube.com/watch?v=' + video_id
    if platform != 'instagram' or parsed.hostname not in {'instagram.com', 'www.instagram.com'}:
        raise _Stop('unsupported_target')
    post = re.fullmatch(r'/(p|reels?|tv)/([A-Za-z0-9_-]{1,28})/?', parsed.path)
    if mode in {'post', 'stories'} and post:
        return 'https://www.instagram.com' + parsed.path
    if mode == 'stories':
        story = re.fullmatch(r'/(?:stories/)?([A-Za-z0-9._]{1,30})(?:/([0-9]{1,22}))?/?', parsed.path)
        if story and story[1].lower() not in {'.', '..', 'accounts', 'challenge', 'direct', 'explore', 'reels', 'stories'}:
            item = (story[2] + '/') if story[2] and preferences.get('story_scope') == 'single' else ''
            return f'https://www.instagram.com/stories/{story[1]}/{item}'
    raise _Stop('unsupported_target')


def _endpoint(url, platform):
    """Only the site's normal HTTPS origins and provider media CDNs."""
    parsed = urlsplit(url)
    host = parsed.hostname or ''
    if parsed.scheme != 'https' or parsed.username is not None or parsed.password is not None or parsed.port not in (443, None):
        raise _Stop('unknown', reason='destination_denied')
    if host in {'accounts.google.com', 'consent.youtube.com', 'consent.google.com'}:
        raise _Stop('challenge' if 'challenge' in parsed.path or host.startswith('consent.') else 'login_required')
    if host in {'www.google.com', 'google.com'} and parsed.path.startswith('/sorry/'):
        raise _Stop('challenge')
    first_party = ({'www.youtube.com', 'youtube.com', 'youtubei.googleapis.com'} if platform == 'youtube'
                   else {'www.instagram.com', 'instagram.com', 'i.instagram.com'})
    if host in first_party:
        if re.search(r'/(?:challenge|checkpoint|sorry)(?:[/?]|$)', parsed.path):
            raise _Stop('challenge')
        if re.search(r'/(?:accounts/login|signin)(?:[/?]|$)', parsed.path):
            raise _Stop('login_required')
        return 'site'
    domains = ('googlevideo.com',) if platform == 'youtube' else ('cdninstagram.com', 'fbcdn.net')
    if any(host == domain or host.endswith('.' + domain) for domain in domains):
        return 'media'
    raise _Stop('unknown', reason='destination_denied')


def _http(code, headers):
    if code == 429:
        now = time.time()
        value = headers.get('Retry-After', '')
        try:
            until = (now + int(value) if str(value).isascii() and str(value).isdecimal()
                     else parsedate_to_datetime(value).timestamp())
        except (ValueError, TypeError, OverflowError):
            until = 0
        raise _Stop('rate_limited', max(now + 900, min(253402300799, until)))
    if code in (401, 403, 404):
        raise _Stop({401: 'login_required', 403: 'forbidden', 404: 'unavailable'}[code])
    if code >= 400:
        raise _Stop('unknown')


def _ig_status(data):
    if not isinstance(data, dict):
        return
    message = str(data.get('message', '')).lower()
    if (any(data.get(k) for k in ('challenge', 'checkpoint_url', 'checkpoint_required'))
            or message in {'challenge_required', 'checkpoint_required', 'captcha_required'}):
        raise _Stop('challenge')
    if data.get('login_required') or message == 'login_required':
        raise _Stop('login_required')
    if (data.get('error_type') == 'rate_limit_error' or
            any(word in message for word in ('feedback_required', 'please wait a few minutes', 'rate limit', 'too many requests'))):
        raise _Stop('rate_limited')


def _reserve(kind, position):
    from ..budget import reserve, ProfileBudgetLimited

    try:
        reserve(kind, position)
    except ProfileBudgetLimited as exc:
        # The worker retains the authoritative cooldown and reason.
        raise _Stop('quota') from exc


def _tick(result, *, max_requests=MAX_REQUESTS):
    result['requests'] += 1
    if result['requests'] > max_requests:
        raise _Stop('unknown')


def _space(root, size):
    download_size.check(size)
    if size and size > shutil.disk_usage(root).free:
        raise _Stop('storage_error')


def _register(result, root, path):
    if (path.parent != root or path.is_symlink() or not path.is_file()
            or path.suffix[1:].lower() not in EXTENSIONS):
        raise _Stop('unknown')
    size = path.stat().st_size
    download_size.check(size)
    if not size:
        raise _Stop('unknown')
    result['files'].append({'name': path.name, 'size': size, 'path': str(path)})


def _bind_subject(result, subject, expected):
    result['subject'] = subject
    if expected and (not isinstance(expected, str) or not hmac.compare_digest(expected, subject)):
        raise _Stop('account_mismatch')


