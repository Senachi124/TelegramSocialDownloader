"""Instagram browser-profile capture and archive streaming."""
from contextlib import contextmanager
import errno
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import urljoin, urlsplit

from ...core import download_size
from ...platforms.common import media_format, media_preferences
from . import common
from .common import (
    CHECK_STATES, EXTENSIONS, IG_GRAPHQL, IG_HOME, IG_WEB_USER_AGENT,
    MAX_ITEMS, MAX_METADATA, MAX_REQUESTS, _MIME_EXTENSIONS, _Stop,
    _endpoint, _http, _ig_status,
)

def _initialize_instagram(extractor):
    original_init = extractor._init

    def init():
        # gallery-dl 1.32.17 loads Chromium's cookies immediately before _init,
        # which then replaces the root csrftoken with a newly generated cookie.
        jar = extractor.cookies
        domain = extractor.cookies_domain
        original = next((cookie for cookie in jar if cookie.name == 'csrftoken'
                         and cookie.domain == domain and cookie.path == '/'), None)
        original_init()
        jar.clear(domain, '/', 'csrftoken')
        if original is not None:
            jar.set_cookie(original)
        extractor.csrf_token = original.value if original is not None else ''

    extractor._init = init
    try:
        extractor.initialize()
    finally:
        del extractor._init


@contextmanager
def _instagram_client(url, result, *, max_requests=MAX_REQUESTS):
    from requests.exceptions import RequestException
    from gallery_dl import config
    from gallery_dl.extractor.instagram import InstagramPostExtractor, InstagramStoriesExtractor

    # This module runs in a fresh process per request. No user config is loaded.
    config.clear()
    options = {'cookies': ['chromium', str(common.PROFILE), None, None, '.instagram.com'],
               'cookies-update': False, 'user-cache': 'memory', 'browser': False,
               'user-agent': 'gallery-dl', 'proxy-env': True, 'retries': 0, 'timeout': 15,
               'netrc': False, 'videos': 'merged', 'audio': False, 'previews': False}
    config.set(('extractor',), 'instagram', options)
    config.set(('cache',), 'file', ':memory:')
    cls = InstagramStoriesExtractor if '/stories/' in url else InstagramPostExtractor
    extractor = cls.from_url(url)
    _initialize_instagram(extractor)
    session = extractor.session
    adapter = session.get_adapter('https://')
    previous = vars(adapter).get('send')
    original_send = adapter.send
    verifying = [False]

    def send(request, **kwargs):
        common._tick(result, max_requests=max_requests)
        kind = _endpoint(request.url, 'instagram')
        if kind == 'site':
            common._reserve('instagram_request', 0)
        identity = verifying[0] and kind == 'site'
        if 'X-CSRFToken' in request.headers:
            # Use the token actually sent for this host/path, including any
            # provider-issued rotation. Never forward a site token to the CDN.
            cookies = request.headers.get('Cookie', '').split('; ')
            token = next((c.removeprefix('csrftoken=') for c in cookies if c.startswith('csrftoken=')), '') if kind == 'site' else ''
            if token:
                request.headers['X-CSRFToken'] = token
            else:
                del request.headers['X-CSRFToken']
        try:
            response = original_send(request, **kwargs)
        except (RequestException, OSError):
            raise _Stop('network_error', reason='transport_error') from None
        try:
            if identity and 100 <= response.status_code <= 599:
                result['profile_diagnostic']['http_status'] = response.status_code
            if 300 <= response.status_code < 400:
                location = response.headers.get('Location', '')
                if identity:
                    from ...platforms.instagram.web_client import redirect_kind
                    redirect = redirect_kind(location, base=request.url)
                    result['profile_diagnostic']['redirect'] = redirect
                    if redirect == 'invalid':
                        raise _Stop('unknown', reason='identity_redirect')
                _endpoint(urljoin(request.url, location), 'instagram')
                if identity:
                    raise _Stop('unknown', reason='identity_redirect')
            if response.status_code == 429:
                _http(429, response.headers)
            if kind == 'site' and not 300 <= response.status_code < 400:
                content = bytearray()
                for chunk in response.iter_content(65536):
                    if len(content) + len(chunk) > MAX_METADATA:
                        raise _Stop('unknown')
                    content.extend(chunk)
                # Preserve the body for the stock extractor after the bounded read.
                response._content = bytes(content)
                try:
                    if 'json' in response.headers.get('Content-Type', '').lower():
                        _ig_status(response.json())
                except ValueError:
                    if identity and response.status_code < 400:
                        raise _Stop('unknown', reason='unexpected_client_result') from None
            if identity and response.status_code >= 400 and response.status_code not in (401, 403, 404):
                raise _Stop('unknown', reason='provider_client_error')
            _http(response.status_code, response.headers)
            return response
        except (RequestException, OSError):
            response.close()
            raise _Stop('network_error', reason='transport_error') from None
        except BaseException:
            response.close()
            raise

    def verify_identity():
        verifying[0] = True
        try:
            return session.get(IG_HOME, allow_redirects=False, timeout=15)
        finally:
            verifying[0] = False

    adapter.send = send
    try:
        yield extractor, verify_identity
    finally:
        if previous is None:
            del adapter.send
        else:
            adapter.send = previous
        session.close()


class _InstagramHomeData(HTMLParser):
    """Collect executable application/json script payloads from Instagram's home page."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.inert = []
        self.capturing = False
        self.chunks = []
        self.viewers = []
        self.current_users = []
        self.dtsg = []
        self.lsd = []

    def handle_starttag(self, tag, attrs):
        if tag in {'noscript', 'template', 'iframe', 'textarea', 'style', 'title'}:
            self.inert.append(tag)
        if tag == 'script':
            attr_map = dict(attrs)
            kind = (attr_map.get('type') or '').partition(';')[0].strip().lower()
            self.capturing = not self.inert and 'src' not in attr_map and kind == 'application/json'
            self.chunks = []

    def handle_data(self, data):
        if self.capturing:
            self.chunks.append(data)

    def handle_endtag(self, tag):
        if self.inert and tag == self.inert[-1]:
            self.inert.pop()
        if tag == 'script' and self.capturing:
            self.capturing = False
            try:
                root = json.loads(''.join(self.chunks))
            except ValueError:
                return
            stack = [root]
            while stack:
                node = stack.pop()
                if isinstance(node, list):
                    if len(node) >= 3 and isinstance(node[0], str) and isinstance(node[2], dict):
                        if node[0] == 'PolarisViewer':
                            self.viewers.append(node[2])
                        elif node[0] == 'CurrentUserInitialData':
                            self.current_users.append(node[2])
                        elif node[0] == 'DTSGInitialData':
                            self.dtsg.append(node[2])
                        elif node[0] == 'LSD':
                            self.lsd.append(node[2])
                    stack.extend(node)
                elif isinstance(node, dict):
                    stack.extend(node.values())


def _instagram_numeric_id(value):
    if isinstance(value, bool) or value is None:
        return ''
    text = str(value)
    return text if re.fullmatch(r'[1-9][0-9]{0,24}', text) else ''


def _instagram_web_tokens(parser):
    fb_dtsg = next((str(entry['token']) for entry in parser.dtsg
                    if isinstance(entry.get('token'), str) and entry['token']), '')
    lsd = next((str(entry['token']) for entry in parser.lsd
                if isinstance(entry.get('token'), str) and entry['token']), '')
    av = next((_instagram_numeric_id(entry.get('IG_USER_EIMU')) for entry in parser.current_users
               if _instagram_numeric_id(entry.get('IG_USER_EIMU'))), '')
    if fb_dtsg and lsd and av:
        return {'fb_dtsg': fb_dtsg, 'lsd': lsd, 'av': av}
    return {}


def _instagram_home_state(page):
    parser = _InstagramHomeData()
    parser.feed(page)
    parser.close()
    if parser.inert:
        raise _Stop('unknown', reason='unexpected_client_result')
    identifiers = set()
    logged_out = False
    for viewer in parser.viewers:
        top_id = viewer.get('id')
        data = viewer.get('data')
        if top_id is None and data is None:
            logged_out = True
            continue
        found = set()
        if top_id is not None:
            parsed = _instagram_numeric_id(top_id)
            if not parsed:
                raise _Stop('identity_unavailable')
            found.add(parsed)
        if isinstance(data, dict):
            for key in ('pk', 'pk_id', 'id'):
                if key in data and data[key] is not None:
                    parsed = _instagram_numeric_id(data[key])
                    if not parsed:
                        raise _Stop('identity_unavailable')
                    found.add(parsed)
        if len(found) != 1:
            raise _Stop('identity_unavailable')
        identifiers.update(found)
    if len(identifiers) == 1 and not logged_out:
        return common._subject('instagram', identifiers.pop()), _instagram_web_tokens(parser)
    if identifiers:
        raise _Stop('identity_unavailable')
    if logged_out:
        raise _Stop('login_required')
    if any(str(entry.get('IG_USER_EIMU', '')) == '0' and str(entry.get('USER_ID', '')) == '0'
           for entry in parser.current_users):
        raise _Stop('login_required')
    raise _Stop('unknown', reason='unexpected_client_result')


def _instagram_home_subject(page):
    return _instagram_home_state(page)[0]


def _check_graphql_errors(payload):
    errors = payload.get('errors')
    if not isinstance(errors, list):
        return
    messages = [str(error.get('message', '')).lower() for error in errors if isinstance(error, dict)]
    if any(marker in message for message in messages for marker in ('challenge_required', 'checkpoint_required')):
        raise _Stop('challenge')
    if any('login_required' in message for message in messages):
        raise _Stop('login_required')
    if any(marker in message for message in messages
           for marker in ('feedback_required', 'please wait a few minutes', 'rate limit', 'too many requests')):
        raise _Stop('rate_limited')


def _attach_instagram_web_graphql(extractor, tokens, *, enable_profile_feeds=False, user_cache=None):
    """Route Instagram GraphQL queries through the verified browser session."""
    from gallery_dl.extractor.instagram import QUERIES
    from ...platforms.instagram.timeline import TimelineError, pages as timeline_pages
    from ...platforms.instagram.reels import ReelsError, pages as reels_pages
    from ...platforms.instagram.web_gallery import _optional_post_errors

    api = extractor.api
    if user_cache is None:
        user_cache = {}

    class GraphQLContext:
        def doc_id_graphql_query(self, doc_id, variables, referer=None, web_api=True):
            if not (tokens.get('fb_dtsg') and tokens.get('lsd') and tokens.get('av')):
                raise _Stop('unknown', reason='unexpected_client_result')
            data = {
                'doc_id': doc_id,
                'variables': json.dumps(variables, separators=(',', ':')),
                'server_timestamps': 'true',
                'fb_dtsg': tokens['fb_dtsg'],
                'lsd': tokens['lsd'],
                'av': tokens['av'],
            }
            headers = {
                'Accept': '*/*',
                'User-Agent': IG_WEB_USER_AGENT,
                'Referer': referer or IG_HOME,
                'X-IG-App-ID': '936619743392459',
                'X-CSRFToken': extractor.csrf_token or '1',
                'x-fb-lsd': tokens['lsd'],
                'sec-fetch-dest': 'empty',
                'sec-fetch-mode': 'cors',
                'sec-fetch-site': 'same-origin',
            }
            with extractor.session.post(IG_GRAPHQL, data=data, headers=headers,
                                        allow_redirects=False, timeout=15) as response:
                if 300 <= response.status_code < 400:
                    raise _Stop('unknown', reason='unexpected_client_result')
                try:
                    payload = response.json()
                except ValueError:
                    raise _Stop('unknown', reason='unexpected_client_result') from None
            if not isinstance(payload, dict):
                raise _Stop('unknown', reason='unexpected_client_result')
            _ig_status(payload)
            _check_graphql_errors(payload)
            return payload

    ctx = GraphQLContext()

    def by_web(username):
        clean = str(username or '').strip().lower()
        cached = user_cache.get(('web', clean))
        if cached is not None:
            return dict(cached)
        try:
            first = next(timeline_pages(ctx, clean, max_pages=1))
            owner = next((node.get('user') for node in first['nodes']
                          if (node.get('user') or {}).get('username', '').lower() == clean), None)
            uid = _instagram_numeric_id((owner or {}).get('pk'))
            if owner and uid:
                found = {**owner, 'id': uid}
                user_cache[('web', clean)] = found
                return dict(found)
        except TimelineError as exc:
            if str(exc) != 'empty_first_page_unverified':
                raise api.exc.AbortExtraction(str(exc)) from None
        # Fallback for valid accounts with active Stories but zero grid posts.
        if not re.fullmatch(r'[a-z0-9_.]{1,30}', clean) or clean in ('.', '..'):
            raise api.exc.NotFoundError('user')
        with extractor.session.get(f'https://www.instagram.com/{clean}/',
                                   headers={'User-Agent': IG_WEB_USER_AGENT, 'Referer': IG_HOME},
                                   allow_redirects=False, timeout=15) as response:
            if response.status_code != 200:
                raise api.exc.NotFoundError('user')
            html = response.content.decode('utf-8', errors='replace')
        match = re.search(r'"profile_id":"([1-9][0-9]{0,24})"', html)
        if not match:
            raise api.exc.NotFoundError('user')
        found = {'id': match.group(1), 'username': clean}
        user_cache[('web', clean)] = found
        return dict(found)

    def by_id(user_id):
        uid = _instagram_numeric_id(user_id)
        if not uid:
            raise api.exc.AbortExtraction('invalid_user_id')
        cached = user_cache.get(('id', uid))
        if cached is not None:
            return dict(cached)
        variables = {
            'id': uid, 'render_surface': 'PROFILE', 'enable_integrity_filters': True,
            '__relay_internal__pv__PolarisCannesGuardianExperienceEnabledrelayprovider': True,
            '__relay_internal__pv__PolarisCASB976ProfileEnabledrelayprovider': False,
            '__relay_internal__pv__PolarisRepostsConsumptionEnabledrelayprovider': False,
            '__relay_internal__pv__PolarisWebSchoolsEnabledrelayprovider': False,
        }
        payload = ctx.doc_id_graphql_query('27937681195819736', variables)
        user = (payload.get('data') or {}).get('user')
        if payload.get('errors') or not isinstance(user, dict) or _instagram_numeric_id(user.get('pk') or user.get('id')) != uid:
            raise api.exc.AbortExtraction('profile_identity_or_schema_error')
        found = {**user, 'id': uid}
        user_cache[('id', uid)] = found
        return dict(found)

    def graphql(opname, variables, **kwargs):
        payload = ctx.doc_id_graphql_query(QUERIES[opname][0], variables)
        if payload.get('errors') or not isinstance(payload.get('data'), dict):
            raise api.exc.AbortExtraction('graphql_schema_error')
        return payload['data']

    def paginate(opname, variables, fieldname, route=None):
        seen = set()
        query_vars = dict(variables)
        cursor = extractor._init_cursor()
        if cursor is not None:
            query_vars['after'] = cursor
        while True:
            data = graphql(opname, query_vars).get(fieldname)
            if isinstance(data, dict) and 'edges' not in data:
                data = next((value for value in data.values() if isinstance(value, dict) and 'edges' in value), None)
            if not isinstance(data, dict) or not isinstance(data.get('edges'), list):
                raise api.exc.AbortExtraction('missing_scope_connection')
            for edge in data['edges']:
                if isinstance(edge, dict) and isinstance(edge.get('node'), dict):
                    yield edge['node']
            info = data.get('page_info') or {}
            if not data['edges'] and info.get('has_next_page') is not True:
                return
            if info.get('has_next_page') is False:
                return
            next_cursor = info.get('end_cursor')
            if info.get('has_next_page') is not True or not next_cursor or next_cursor in seen or not data['edges']:
                raise api.exc.AbortExtraction('invalid_scope_pagination')
            seen.add(next_cursor)
            query_vars['after'] = extractor._update_cursor(next_cursor)

    def media(shortcode):
        payload = ctx.doc_id_graphql_query('27128499623469141', {
            'shortcode': shortcode,
            '__relay_internal__pv__PolarisAIGMMediaWebLabelEnabledrelayprovider': False,
        })
        items = ((payload.get('data') or {}).get('xdt_api__v1__media__shortcode__web_info') or {}).get('items')
        if not items or (payload.get('errors') and not _optional_post_errors(payload, items, shortcode)):
            raise api.exc.AbortExtraction('missing_post_media')
        return iter(items)

    api._user_by_web_impl = by_web
    api._user_by_id_impl = by_id
    api._call_graphql = graphql
    api._pagination_graphql = paginate
    if tokens.get('fb_dtsg') and tokens.get('lsd') and tokens.get('av'):
        api.media = media
    if enable_profile_feeds:
        def feed(handle):
            if handle.startswith('id:'):
                handle = api.user_by_id(handle[3:])['username']
            cursor = extractor._init_cursor()
            seen = {cursor} if cursor else set()
            try:
                while True:
                    for page in timeline_pages(ctx, handle, max_pages=10, start_cursor=cursor):
                        yield from page['nodes']
                        cursor = page['next_cursor']
                        if cursor is None:
                            return
                        if cursor in seen:
                            raise TimelineError('repeated_cursor')
                        seen.add(cursor)
                        extractor._cursor = cursor
            except TimelineError as exc:
                raise api.exc.AbortExtraction(str(exc)) from None

        def reels(handle):
            user = api.user(handle)
            username = user.get('username')
            if not username and not handle.startswith('id:'):
                username = handle
            try:
                for page in reels_pages(ctx, user['id'], username, start_cursor=extractor._init_cursor()):
                    yield from page['nodes']
                    if page['next_cursor'] is not None:
                        extractor._update_cursor(page['next_cursor'])
            except ReelsError as exc:
                raise api.exc.AbortExtraction(str(exc)) from None

        api.user_feed = feed
        api.user_reels = reels
        api.media = media


def _instagram(result, target, preferences, root, mode):
    from gallery_dl.extractor.message import Message
    from gallery_dl.extractor.instagram import InstagramStoriesExtractor
    from ...platforms.instagram.quality import prepare_post, record_selected_range
    from ...platforms.common.video import file_dynamic_range

    with _instagram_client(target or 'https://www.instagram.com/p/check/', result) as (extractor, verify_identity):
        # Fixed read-only web home route using the same configured extractor session.
        # /api/v1/accounts/current_user/ now redirects valid web sessions to '/'.
        with verify_identity() as response:
            content_type = response.headers.get('Content-Type', '').lower()
            if 'json' in content_type:
                try:
                    data = response.json()
                except ValueError:
                    raise _Stop('unknown', reason='unexpected_client_result') from None
                _ig_status(data)
                raise _Stop('unknown', reason='unexpected_client_result')
            try:
                page = response.content.decode('utf-8')
            except UnicodeDecodeError:
                raise _Stop('unknown', reason='unexpected_client_result') from None
        subject, web_tokens = _instagram_home_state(page)
        common._bind_subject(result, subject, preferences.get('_profile_subject'))
        if root is None:
            return
        result['profile_diagnostic'].pop('http_status', None)
        result['profile_diagnostic']['stage'] = 'provider_extraction'
        _attach_instagram_web_graphql(extractor, web_tokens)

        if mode == 'stories' and '/stories/' not in urlsplit(target).path:
            # The existing "author's stories" choice resolves through this same
            # account. Reject an unrelated post or an unconfirmed author.
            shortcode = urlsplit(target).path.strip('/').split('/')[-1]
            listing = extractor.api.media(shortcode)
            try:
                post = next(listing, None)
            finally:
                listing.close()
            author = (post.get('user') or {}).get('username') if post and post.get('code') == shortcode else None
            if not isinstance(author, str) or not re.fullmatch(r'[A-Za-z0-9._]{1,30}', author):
                raise _Stop('story_unavailable')
            stories = InstagramStoriesExtractor.from_url(f'https://www.instagram.com/stories/{author}/')
            stories.session = extractor.session
            _initialize_instagram(stories)
            _attach_instagram_web_graphql(stories, web_tokens)
            extractor = stories
        parse_post = extractor._parse_post
        extractor._parse_post = lambda post: parse_post(prepare_post(post, preferences))
        entries = []
        for kind, url, item in extractor:
            if kind == Message.Url:
                entries.append((url, item))
                if len(entries) > MAX_ITEMS:
                    raise _Stop('too_many_items')
        if not entries:
            raise _Stop('story_unavailable' if mode == 'stories' else 'unknown', reason='missing_output')
        images = {pos for pos, (_, item) in enumerate(entries, 1) if not item.get('video_url')}
        result['profile_diagnostic']['stage'] = 'media_transfer'
        for position, (url, item) in enumerate(entries, 1):
            url_extension = media_format.normalize_extension(item.get('extension', ''))
            if url_extension and url_extension not in EXTENSIONS:
                raise _Stop('unknown', reason='no_matching_format')
            if _endpoint(url, 'instagram') != 'media':
                raise _Stop('unknown', reason='destination_denied')
            if not media_preferences.include(preferences, position, video=bool(item.get('video_url')),
                                             total=len(entries), has_images=bool(images), image_positions=images, result=result):
                continue
            common._reserve('media', position)
            result['media_attempts'] += 1
            partial = root / f'media_{position:03d}.part'
            with extractor.session.get(url, stream=True, timeout=15) as response:
                if _endpoint(response.url, 'instagram') != 'media':
                    raise _Stop('unknown', reason='destination_denied')
                if response.status_code != 200:
                    result['profile_diagnostic']['http_status'] = response.status_code
                    raise _Stop('unknown', reason='provider_unavailable')
                media_type = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
                if not media_type.startswith(('image/', 'video/')) and media_type != 'application/octet-stream':
                    raise _Stop('unknown', reason='provider_format_restricted')
                provisional = media_format.resolve_extension(url_extension, media_type, allowed=EXTENSIONS)
                if not provisional and media_type != 'application/octet-stream':
                    raise _Stop('unknown', reason='no_matching_format')
                common._space(root, download_size.declared(response.headers))
                size = 0
                header = bytearray()
                with partial.open('xb') as out:
                    for chunk in response.iter_content(128 * 1024):
                        size += len(chunk)
                        download_size.check(size)
                        if len(header) < 128:
                            header.extend(chunk[:128 - len(header)])
                        out.write(chunk)
            extension = media_format.resolve_extension(
                url_extension, media_type, bytes(header), allowed=EXTENSIONS,
            )
            if extension not in EXTENSIONS:
                partial.unlink(missing_ok=True)
                raise _Stop('unknown', reason='no_matching_format')
            path = root / f'media_{position:03d}.{extension}'
            partial.rename(path)
            common._register(result, root, path)
            if item.get('video_url'):
                record_selected_range(result, preferences, file_dynamic_range(path))
                ceiling = media_preferences.quality(preferences)
                if ceiling and int(item.get('height') or 0) > ceiling:
                    media_preferences.record_notice(result, '來源沒有偏好的畫質，已改為下載最接近的可用畫質。')
        if mode == 'stories' and not result['files']:
            raise _Stop('story_unavailable')



class _ArchiveChannel:
    """Bidirectional frame + raw-file channel over PROFILE_BUDGET_FD."""

    def __init__(self):
        import socket
        from .. import protocol as wire
        self._wire = wire
        self._sock = socket.socket(fileno=os.dup(int(os.environ['PROFILE_BUDGET_FD'])))
        self._stream = self._sock.makefile('rb', buffering=0)

    def close(self):
        try:
            self._stream.close()
        finally:
            self._sock.close()

    def log(self, level, message):
        self._sock.sendall(self._wire.packet({
            'archive_event': 'log',
            'level': level if level in ('info', 'warning', 'error') else 'info',
            'message': str(message)[:500],
        }))

    def rpc(self, payload):
        self._sock.sendall(self._wire.packet(payload))
        return self._wire.read(self._stream)

    def send_file(self, header, path):
        self._sock.sendall(self._wire.packet(header))
        with path.open('rb') as src:
            while block := src.read(256 * 1024):
                self._sock.sendall(block)
        return self._wire.read(self._stream)


def _archive_instagram_body(result, op, root, channel):
    from gallery_dl import exception
    from gallery_dl.extractor.message import Message
    from gallery_dl.extractor.instagram import (
        InstagramAvatarExtractor, InstagramHighlightsExtractor,
        InstagramPostsExtractor, InstagramReelsExtractor, InstagramStoriesExtractor,
    )
    from ...platforms.instagram.avatar import avatar_posts
    from ...platforms.instagram.archive_common import (
        ALLOWED_EXTENSIONS, bind_target, expected_media_ids, safe_filename, sanitize_metadata, scope_url,
    )
    from ...platforms.instagram.quality import prepare_post

    extractors = {
        'posts': InstagramPostsExtractor,
        'reels': InstagramReelsExtractor,
        'stories': InstagramStoriesExtractor,
        'highlights': InstagramHighlightsExtractor,
        'avatar': InstagramAvatarExtractor,
    }
    preferences = {'prefer_hdr': True}
    user_cache = {}
    with _instagram_client('https://www.instagram.com/p/check/', result, max_requests=1200) as (base_ext, verify_identity):
        with verify_identity() as response:
            content_type = response.headers.get('Content-Type', '').lower()
            if 'json' in content_type:
                try:
                    data = response.json()
                except ValueError:
                    raise _Stop('unknown', reason='unexpected_client_result') from None
                _ig_status(data)
                raise _Stop('unknown', reason='unexpected_client_result')
            try:
                page = response.content.decode('utf-8')
            except UnicodeDecodeError:
                raise _Stop('unknown', reason='unexpected_client_result') from None
        subject, web_tokens = _instagram_home_state(page)
        common._bind_subject(result, subject, op.get('subject'))
        result['profile_diagnostic'].pop('http_status', None)
        result['profile_diagnostic']['stage'] = 'provider_extraction'
        channel.log('info', '已驗證瀏覽器登入身分，開始使用 Telegram Downloader 引擎擷取')

        media_seq = 0
        handle = op['username']
        target_username = op.get('target_username', '')
        include_captions = bool(op.get('captions', True))

        for scope in op['includes']:
            url_target = scope_url(handle, scope)
            scope_ext = extractors[scope].from_url(url_target)
            scope_ext.session = base_ext.session
            _initialize_instagram(scope_ext)
            _attach_instagram_web_graphql(scope_ext, web_tokens, enable_profile_feeds=True, user_cache=user_cache)
            if scope == 'avatar':
                scope_ext.posts = lambda ext=scope_ext: avatar_posts(ext, target_username=target_username)

            original_parse = scope_ext._parse_post

            def wrapped_parse(raw, _orig=original_parse, _ext=scope_ext, _scope=scope):
                parsed = _orig(prepare_post(raw, preferences))
                parsed = bind_target(_ext, parsed, handle, target_username)
                expected = expected_media_ids(raw, parsed)
                parsed['_archive_post_ids'] = expected
                meta = sanitize_metadata(parsed, include_captions=include_captions)
                reply = channel.rpc({
                    'archive_event': 'post_check',
                    'subcategory': _scope,
                    'post_id': str(parsed.get('post_id') or ''),
                    'media_ids': expected,
                    'pinned': bool(parsed.get('pinned')),
                    'target': parsed.get('archive_target', ''),
                    'full_check': bool(op.get('full_check', False)),
                    'metadata': meta,
                })
                action = reply.get('action')
                if action == 'cancel':
                    raise _Stop('cancelled')
                if action == 'stop_scope':
                    channel.log('info', f'{_scope}：已遇到完整保存的貼文，停止往更舊內容抓取')
                    raise exception.StopExtraction()
                return parsed

            scope_ext._parse_post = wrapped_parse
            channel.log('info', f'開始掃描 {scope}（{handle}）')
            try:
                for kind, media_url, item in scope_ext:
                    if kind != Message.Url:
                        continue
                    url_extension = media_format.normalize_extension(item.get('extension', ''))
                    if (url_extension and url_extension not in EXTENSIONS) or _endpoint(media_url, 'instagram') != 'media':
                        continue
                    media_id = str(item.get('media_id') or '')
                    if not media_id.isdigit():
                        continue
                    meta = sanitize_metadata(item, include_captions=include_captions)
                    meta.setdefault('subcategory', scope)
                    reply = channel.rpc({
                        'archive_event': 'media_check',
                        'media_id': media_id,
                        'subcategory': scope,
                        'metadata': meta,
                    })
                    action = reply.get('action')
                    if action == 'cancel':
                        raise _Stop('cancelled')
                    if action == 'skip':
                        continue
                    if action != 'download':
                        raise _Stop('unknown', reason='unexpected_client_result')
                    media_seq += 1
                    common._reserve('media', min(media_seq, MAX_ITEMS))
                    result['media_attempts'] += 1
                    partial = root / f'archive_{media_seq:05d}.part'
                    path = None
                    try:
                        with scope_ext.session.get(media_url, stream=True, timeout=30) as response:
                            if _endpoint(response.url, 'instagram') != 'media' or response.status_code != 200:
                                raise _Stop('unknown')
                            media_type = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
                            if not media_type.startswith(('image/', 'video/')) and media_type != 'application/octet-stream':
                                raise _Stop('unknown')
                            common._space(root, download_size.declared(response.headers))
                            size = 0
                            header = bytearray()
                            with partial.open('xb') as out:
                                for chunk in response.iter_content(128 * 1024):
                                    size += len(chunk)
                                    download_size.check(size)
                                    if len(header) < 128:
                                        header.extend(chunk[:128 - len(header)])
                                    out.write(chunk)
                        if not size:
                            raise _Stop('unknown')
                        extension = media_format.resolve_extension(
                            url_extension, media_type, bytes(header), allowed=ALLOWED_EXTENSIONS,
                        )
                        if extension not in ALLOWED_EXTENSIONS:
                            raise _Stop('unknown', reason='no_matching_format')
                        filename = safe_filename(item, extension)
                        path = root / filename
                        partial.rename(path)
                        ack = channel.send_file({
                            'archive_event': 'media_file',
                            'media_id': media_id,
                            'filename': filename,
                            'size': size,
                            'subcategory': scope,
                            'highlight_title': str(item.get('highlight_title') or '')[:120],
                            'metadata': meta,
                        }, path)
                        if not ack.get('ok'):
                            raise _Stop('cancelled' if ack.get('cancel') else 'storage_error')
                        result['saved_count'] += 1
                        if ack.get('cancel'):
                            raise _Stop('cancelled')
                    finally:
                        partial.unlink(missing_ok=True)
                        if path is not None:
                            path.unlink(missing_ok=True)
            except exception.StopExtraction:
                pass
            except (exception.NotFoundError, exception.AbortExtraction) as exc:
                channel.log('error', f'{scope} 失敗：{type(exc).__name__}')
                raise _Stop('extractor_error', reason='provider_client_error') from None


def archive_instagram(op, root):
    result = {
        'code': 1, 'engine': 'profile', 'failure': 'unknown', 'auth_required': False,
        'subject': '', 'retry_at': 0, 'wait_reason': '', 'files': [], 'requests': 0,
        'media_attempts': 0, 'saved_count': 0,
        'profile_diagnostic': {'stage': 'admission', 'reason': 'unclassified'},
    }
    diagnostic = result['profile_diagnostic']
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    channel = None
    try:
        root = common._scratch(root)
        if not re.fullmatch(r'[0-9a-f]{64}', op.get('subject') or ''):
            raise _Stop('account_mismatch')
        if not common.PROFILE.is_dir() or common.PROFILE.resolve() != common.PROFILE:
            raise _Stop('unknown', reason='profile_unavailable')
        channel = _ArchiveChannel()
        diagnostic['stage'] = 'account_verification'
        _archive_instagram_body(result, op, root, channel)
        if not result['subject']:
            raise _Stop('unknown')
        result.update(code=0, failure='')
        diagnostic.update(stage='complete', reason='complete')
    except _Stop as exc:
        result['failure'] = 'unsupported_media' if exc.state in {'unsupported_target', 'too_many_items'} else exc.state
        result['retry_at'] = exc.retry_at
        diagnostic['reason'] = exc.reason or {
            'challenge': 'human_verification', 'login_required': 'upstream_login', 'rate_limited': 'upstream_limit',
            'forbidden': 'upstream_forbidden', 'unavailable': 'provider_unavailable', 'storage_error': 'storage_error',
            'account_mismatch': 'account_mismatch', 'identity_unavailable': 'identity_unavailable',
            'quota': 'quota_refused', 'unsupported_target': 'unsupported_target',
        }.get(exc.state, 'unclassified')
    except download_size.DownloadTooLarge:
        download_size.mark(result)
        diagnostic['reason'] = 'size_limit'
    except OSError as exc:
        if exc.errno in {errno.ENOSPC, errno.EACCES, errno.EROFS}:
            result['failure'] = 'storage_error'
            diagnostic['reason'] = 'storage_error'
        else:
            diagnostic['reason'] = 'os_error'
    except Exception:
        diagnostic['reason'] = 'unexpected_client_result'
    finally:
        if channel is not None:
            try:
                channel.close()
            except OSError:
                pass
        logging.disable(previous)
    result['auth_required'] = result['failure'] in ('login_required', 'account_mismatch')
    if result['failure'] == 'rate_limited':
        result.update(retry_at=max(result['retry_at'], time.time() + 900), wait_reason='platform')
    if result['failure'] == 'quota':
        result['wait_reason'] = 'quota'
    state = result['failure'] if result['code'] else 'verified'
    result['state'] = state if state in CHECK_STATES else 'unknown'
    return result
