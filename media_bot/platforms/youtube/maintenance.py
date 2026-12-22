"""Renew an existing YouTube session only after a signed-in first-party response."""
import codecs
from collections import Counter
from contextlib import suppress
from datetime import datetime
from email.utils import parsedate_to_datetime
import http.client
from http.cookiejar import CookieJar
import json
import socket
import threading
import time
from urllib.request import Request
from zoneinfo import ZoneInfo

from ... import core
from ...core import features
from ...accounts import login_health
from ...accounts.pool_checks import frozen
from . import cookies as youtube_cookies
from .bootstrap import ConfigParser

HOST = 'www.youtube.com'
URL = 'https://' + HOST + '/'
MAX_HEAD = 4 * 1024 * 1024
MAX_RETRY_AT = datetime.max.replace(tzinfo=ZoneInfo('Asia/Hong_Kong'), microsecond=0).timestamp()
TIMEOUT = 15


def _signed_in(response, deadline):
    config = ConfigParser()
    decoder = codecs.getincrementaldecoder('utf-8')()
    remaining = MAX_HEAD
    while remaining and not config.done and time.monotonic() < deadline:
        block = response.read1(min(65536, remaining))
        if not block:
            break
        config.feed(decoder.decode(block))
        remaining -= len(block)
    # HTMLParser can buffer short trailing chunks after a large script. Process
    # those bytes at EOF or the cap, still requiring a complete closing script tag.
    config.close()
    return config.signed_in


def extend_cooldown(retry_after):
    """Extend the YouTube cooldown atomically and return the effective deadline."""
    now = time.time()
    try:
        if retry_after and retry_after.isascii() and retry_after.isdecimal():
            until = now + int(retry_after)
        else:
            until = parsedate_to_datetime(retry_after).timestamp()
        # The job status date must remain representable in Hong Kong time.
        if not 0 < until <= MAX_RETRY_AT:
            raise ValueError
    except (ValueError, OverflowError, TypeError, AttributeError, OSError):
        until = now + 900
    until = max(now + 900, until)

    def extend(db):
        db.execute("""INSERT INTO settings(key,value) VALUES ('youtube_cooldown',?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value
                      WHERE CAST(settings.value AS REAL) < CAST(excluded.value AS REAL)""", (json.dumps(until),))
        value = db.execute("SELECT value FROM settings WHERE key='youtube_cooldown'").fetchone()[0]
        return json.loads(value)
    return core.retry_write(extend)


def available():
    return (not frozen() and core.get_setting('enabled', False) and features.download_enabled('youtube')
            and core.get_setting('youtube_cooldown', 0) <= time.time())


def _end_request(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def check_session(cookies):
    """Return ('valid', scoped cookies) or a fixed failure code and None. Never follow redirects."""
    if not available():
        return 'deferred', None
    jar = CookieJar()
    request = Request(URL, headers={
        'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
        'Accept': 'text/html', 'Accept-Encoding': 'identity', 'Accept-Language': 'en',
    })
    try:
        youtube_cookies.load_into(jar, cookies)
        jar.add_cookie_header(request)
    except (TypeError, ValueError):
        expiry = youtube_cookies.auth_cookie_deadline(cookies)
        if expiry is not None and expiry <= time.time():
            return 'login_required', None
        return 'invalid_cookies', None
    names = {pair.partition('=')[0].strip() for pair in request.get_header('Cookie', '').split(';')}
    if not names.intersection(youtube_cookies.AUTH_NAMES):
        return 'invalid_cookies', None
    deadline = time.monotonic() + TIMEOUT
    connection = http.client.HTTPSConnection(HOST, timeout=TIMEOUT)
    timer = None
    try:
        connection.connect()
        # A socket inactivity timeout alone can be kept alive by trickling headers/body.
        timer = threading.Timer(max(0, deadline - time.monotonic()), _end_request, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        connection.request('GET', '/', headers=dict(request.header_items()))
        with connection.getresponse() as response:
            if response.status == 429:
                extend_cooldown(response.getheader('Retry-After'))
                return 'rate_limited', None
            if response.status == 401:
                return 'login_required', None
            if response.status != 200:
                return 'unverified', None
            content_type = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
            if content_type != 'text/html' or response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                return 'unverified', None
            signed_in = _signed_in(response, deadline)
            if signed_in is False:
                return 'login_required', None
            if signed_in is not True:
                return 'unverified', None
            try:
                return 'valid', youtube_cookies.apply_response(cookies, URL, response.headers)
            except ValueError:
                return 'invalid_cookies', None
    except (OSError, http.client.HTTPException, UnicodeError, ValueError, RecursionError):
        return 'unverified', None
    finally:
        if timer:
            timer.cancel()
        connection.close()


def run(account_id=None, revision=None):
    if not available():
        return {'deferred': 1}
    counts = Counter()
    pool = core.rpc(core.SECRET_SOCKET, '/accounts')['youtube']
    if account_id is None and (queued := login_health.queue_bound_profiles('youtube', pool['items'])):
        counts['profile_checks_queued'] = queued
    for item in pool['items']:
        if not item['enabled'] or not item['cookie_set']:
            continue
        if account_id is not None and (item['id'] != account_id or item['revision'] != revision):
            continue
        if not available():
            counts['deferred'] += 1
            break
        lookup = {'id': item['id']}
        if item.get('last_result') == 'auth_required':
            lookup.update(revision=item['revision'], failed_at=item['last_result_at'])
        snapshot = core.rpc(core.SECRET_SOCKET, '/youtube-refresh/snapshot', lookup)
        if not snapshot or (account_id is not None and snapshot['revision'] != revision):
            counts['superseded'] += 1
            continue
        started = time.time()
        status, fresh = check_session(snapshot['cookies'])
        if status == 'valid':
            if not available():
                counts['deferred'] += 1
                break
            if not login_health.recover_verified('youtube', item, snapshot['revision']):
                counts['superseded'] += 1
                continue
            result = core.rpc(core.SECRET_SOCKET, '/youtube-refresh/result',
                              {'id': snapshot['id'], 'revision': snapshot['revision'], 'cookies': fresh})
            status = result.get('status')
            if status in ('updated', 'unchanged'):
                login_health.record('youtube', item['id'], result['revision'], verified=True, observed=started)
            elif status != 'superseded':
                status = 'broker_error'
        elif status == 'login_required':
            login_health.record('youtube', item['id'], snapshot['revision'], verified=False, observed=started)
        counts[status] += 1
        if status in ('deferred', 'rate_limited'):
            break
    return dict(counts)
