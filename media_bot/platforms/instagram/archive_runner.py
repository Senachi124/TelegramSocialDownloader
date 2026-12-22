"""Isolated Cookie-mode Instagram archive runner speaking the archive stream protocol.

Credentials stay on stdin. Uses media_bot.instagram.web_gallery + quality + limits
(the exact same Instagram download logic as Telegram Downloader).
"""
import json
import os
from pathlib import Path
import requests
import socket
import sys
import tempfile
import time

from ... import core as c
from ...core import download_size
from ...browser import protocol as wire
from ..common import media_format
from . import install as install_instagram, options as instagram_options
from .archive_common import (
    ALLOWED_EXTENSIONS, bind_target, expected_media_ids,
    safe_filename, sanitize_metadata, scope_url,
)
from .avatar import avatar_posts
from .limits import active_cooldown, extend_cooldown
from .quality import cdn_url, prepare_post


class _Stop(BaseException):
    def __init__(self, failure, *, auth_required=False, retry_at=0, reason=''):
        self.failure = failure
        self.auth_required = auth_required
        self.retry_at = retry_at
        self.reason = reason


class _EventChannel:
    def __init__(self):
        fd = int(os.environ['ARCHIVE_EVENT_FD'])
        self._sock = socket.socket(fileno=os.dup(fd))
        self._stream = self._sock.makefile('rb', buffering=0)

    def close(self):
        try:
            self._stream.close()
        finally:
            self._sock.close()

    def log(self, level, message):
        self._sock.sendall(wire.packet({
            'archive_event': 'log',
            'level': level if level in ('info', 'warning', 'error') else 'info',
            'message': str(message)[:500],
        }))

    def rpc(self, payload):
        self._sock.sendall(wire.packet(payload))
        return wire.read(self._stream)

    def send_file(self, header, path):
        self._sock.sendall(wire.packet(header))
        with path.open('rb') as src:
            while block := src.read(256 * 1024):
                self._sock.sendall(block)
        return wire.read(self._stream)

    def send_done(self, payload):
        self._sock.sendall(wire.packet(dict(payload, archive_done=True)))


def _classify_abort(message, result):
    lower = str(message or '').lower()
    diag = result.get('instagram_diagnostic') or {}
    kind = diag.get('kind')
    if kind == 'rate_limited' or '429' in lower or 'cooldown' in lower or 'restriction' in lower:
        return 'rate_limited', False
    if kind == 'auth_required' or any(m in lower for m in ('authrequired', 'login_required', 'login required', 'challenge', 'checkpoint')):
        return 'login_required', True
    if kind == 'upstream_redirect' or 'upstream_redirect' in lower:
        return 'extractor_error', False
    if kind == 'local_request_budget':
        return 'rate_limited', False
    return 'extractor_error', False


def main():
    from gallery_dl import config, exception
    from gallery_dl.extractor.message import Message
    from gallery_dl.extractor.instagram import (
        InstagramAvatarExtractor, InstagramHighlightsExtractor,
        InstagramPostsExtractor, InstagramReelsExtractor, InstagramStoriesExtractor,
    )
    from .web_gallery import install_web_graphql

    req = json.load(sys.stdin)
    cookies = req.get('cookies') or {}
    handle = req['username']
    target_username = req.get('target_username', '')
    includes = req['includes']
    include_captions = bool(req.get('captions', True))
    full_check = bool(req.get('full_check', False))
    min_media_sleep = float(req.get('min_media_sleep') or 0.0)
    preferences = {'prefer_hdr': True}

    result = {
        'code': 1, 'retry_at': 0, 'auth_required': False, 'failure': '',
        'http_errors': [], 'cookie_used': bool(cookies), 'requests': 0,
        'media_attempts': 0, 'wait_reason': '', 'saved_count': 0,
    }
    channel = _EventChannel()
    restore_web = lambda: None
    extractors = {
        'posts': InstagramPostsExtractor,
        'reels': InstagramReelsExtractor,
        'stories': InstagramStoriesExtractor,
        'highlights': InstagramHighlightsExtractor,
        'avatar': InstagramAvatarExtractor,
    }
    try:
        opts = instagram_options(cookies)
        opts['include'] = includes
        config.clear()
        config.set((), 'extractor', {
            'sleep': 0, 'sleep-request': 0, 'retries': 1, 'timeout': 30,
            'instagram': opts,
        })
        config.set((), 'output', {'progress': False})
        restore_web = install_web_graphql(result, max_requests=600)
        channel.log('info', '已載入 Telegram Downloader Cookie 引擎，開始擷取')

        with tempfile.TemporaryDirectory(prefix='ig-archive-cookie-') as tmpdir, requests.Session() as media_session:
            media_session.trust_env = False
            media_session.headers.update({'User-Agent': 'Mozilla/5.0'})
            root = Path(tmpdir)
            for scope in includes:
                until, reason = active_cooldown()
                if until > time.time():
                    result.update(retry_at=until, wait_reason='platform', instagram_limit_reason=reason, instagram_cooldown_active=True)
                    raise _Stop('rate_limited', retry_at=until, reason=reason)

                ext = extractors[scope].from_url(scope_url(handle, scope))
                ext.initialize()
                if scope == 'avatar':
                    ext.posts = lambda e=ext: avatar_posts(e, target_username=target_username)
                original_parse = ext._parse_post

                def wrapped_parse(raw, _orig=original_parse, _ext=ext, _scope=scope):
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
                        'full_check': full_check,
                        'metadata': meta,
                    })
                    action = reply.get('action')
                    if action == 'cancel':
                        raise _Stop('cancelled')
                    if action == 'stop_scope':
                        channel.log('info', f'{_scope}：已遇到完整保存的貼文，停止往更舊內容抓取')
                        raise exception.StopExtraction()
                    return parsed

                ext._parse_post = wrapped_parse
                channel.log('info', f'開始掃描 {scope}（{handle}）')
                try:
                    for kind, media_url, item in ext:
                        if kind != Message.Url:
                            continue
                        url_extension = media_format.normalize_extension(item.get('extension', ''))
                        if (url_extension and url_extension not in ALLOWED_EXTENSIONS) or not cdn_url(media_url):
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
                            raise _Stop('extractor_error')
                        if min_media_sleep > 0:
                            time.sleep(min(min_media_sleep, 30.0))
                        result['media_attempts'] += 1
                        partial = root / f'archive_{result["media_attempts"]:05d}.part'
                        path = None
                        try:
                            with media_session.get(media_url, stream=True, timeout=30) as response:
                                if response.status_code == 429:
                                    until, _ = extend_cooldown(time.time() + 900, 'http_429')
                                    result.update(retry_at=until, wait_reason='platform', instagram_limit_reason='http_429')
                                    raise _Stop('rate_limited', retry_at=until, reason='http_429')
                                if response.status_code != 200 or not cdn_url(response.url):
                                    raise _Stop('extractor_error')
                                media_type = response.headers.get('Content-Type', '').partition(';')[0].strip().lower()
                                if not media_type.startswith(('image/', 'video/')) and media_type != 'application/octet-stream':
                                    raise _Stop('extractor_error')
                                download_size.declared(response.headers)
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
                                raise _Stop('extractor_error')
                            extension = media_format.resolve_extension(
                                url_extension, media_type, bytes(header), allowed=ALLOWED_EXTENSIONS,
                            )
                            if extension not in ALLOWED_EXTENSIONS:
                                raise _Stop('extractor_error')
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
                    failure, auth_req = _classify_abort(str(exc), result)
                    channel.log('error', f'{scope} 失敗：{str(exc)[:200]}')
                    raise _Stop(failure, auth_required=auth_req, retry_at=result.get('retry_at', 0)) from None
                finally:
                    ext.finalize(0)
        result['code'] = 0
        result['failure'] = ''
    except _Stop as exc:
        result['code'] = 1
        result['failure'] = exc.failure
        result['auth_required'] = exc.auth_required
        if exc.retry_at:
            result['retry_at'] = max(result.get('retry_at', 0), exc.retry_at)
            result['wait_reason'] = 'platform'
    except download_size.DownloadTooLarge:
        download_size.mark(result)
    except Exception as exc:
        result['code'] = 1
        result['failure'] = 'extractor_error'
        channel.log('error', f'擷取例外：{type(exc).__name__}')
    finally:
        restore_web()
        try:
            channel.send_done(result)
        except OSError:
            pass
        channel.close()


if __name__ == '__main__':
    main()
