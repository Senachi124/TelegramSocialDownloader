"""Local Unix-socket bridge exposing Telegram Downloader's Instagram pool & engine to social-archive."""
from contextlib import contextmanager, suppress
import json
import logging
import os
from pathlib import Path
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time

from ..accounts import usage as account_usage, pool as accounts, login_health
from .. import core as c
from ..core import local_socket
from ..browser import client as profile_client, protocol as wire
from ..platforms.instagram import limits as instagram_limits
from ..platforms.instagram.archive_common import ARCHIVE_SCOPES, valid_target_handle, valid_username
from ..platforms.instagram.limit_messages import describe as instagram_limit_message


ARCHIVE_LOCK = threading.Lock()


def bridge_socket_path():
    raw = os.environ.get('MEDIA_BOT_ARCHIVE_BRIDGE_SOCKET', '').strip()
    return Path(raw) if raw else None


def allowed_peer(conn):
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
    _, uid, gid = struct.unpack('3i', creds)
    if uid == os.geteuid():
        return True
    allowed_uid = os.environ.get('MEDIA_BOT_ARCHIVE_BRIDGE_UID', '').strip()
    if allowed_uid and uid == int(allowed_uid):
        return True
    allowed_gid = os.environ.get('MEDIA_BOT_ARCHIVE_BRIDGE_GID', '').strip()
    if allowed_gid and gid == int(allowed_gid):
        return True
    return False


def instagram_pool_status():
    pool = c.rpc(c.SECRET_SOCKET, '/accounts')['instagram']
    checks = login_health.observations()
    requests = login_health.check_requests()
    until, reason = instagram_limits.active_cooldown()
    now = time.time()
    items = []
    for item in pool['items']:
        check = checks.get(('instagram', item['id'], item['revision']))
        req = requests.get(('instagram', item['id'])) or {}
        verified_at = (check['verified_at'] if check else None) or None
        failed_at = (check['login_failed_at'] if check else 0) or 0
        if item.get('pending_profile'):
            status = 'pending_profile'
        elif not item['enabled']:
            status = 'disabled'
        elif item.get('last_result') == 'auth_required' or failed_at > (verified_at or 0):
            status = 'auth_required'
        elif verified_at or item.get('last_result') in ('login_verified', 'success'):
            status = 'ready'
        else:
            status = 'unverified'
        usable = bool(
            item['enabled'] and not item.get('pending_profile')
            and (item.get('cookie_set') or item.get('browser_profile'))
            and item.get('last_result') != 'auth_required'
        )
        items.append({
            'id': item['id'],
            'label': item['label'],
            'enabled': bool(item['enabled']),
            'revision': item['revision'],
            'credential_mode': item.get('credential_mode') or ('browser' if item.get('browser_profile') else 'cookie'),
            'browser_profile': item.get('browser_profile', ''),
            'owned_profile': item.get('owned_profile', ''),
            'browser_state': item.get('browser_state', ''),
            'pending_profile': bool(item.get('pending_profile')),
            'cookie_set': bool(item.get('cookie_set')),
            'last_used': item.get('last_used') or 0,
            'updated': item.get('updated') or 0,
            'last_result': item.get('last_result', 'unknown'),
            'last_result_at': item.get('last_result_at') or 0,
            'verified_at': verified_at or 0,
            'check_state': req.get('state') or '',
            'status': status,
            'usable': usable,
        })
    return {
        'ok': True,
        'policy': pool.get('policy', 'primary'),
        'primary': pool.get('primary', ''),
        'managed_browsers': bool(pool.get('managed_browsers')),
        'cooldown_until': until if until > now else 0,
        'cooldown_reason': reason if until > now else '',
        'cooldown_message': instagram_limit_message(reason) if until > now else '',
        'accounts': items,
    }


def _report_outcome(credential, result):
    if not credential or not credential.get('id'):
        return
    if result.get('failure') == 'cancelled':
        return
    if result.get('retry_at') and result.get('wait_reason') in ('quota', 'profile_busy'):
        return
    ig_reason = instagram_limits.result_reason(result)
    if ig_reason == 'local_request_budget' or result.get('instagram_cooldown_active'):
        return
    failure = result.get('failure')
    if result.get('retry_at'):
        if ig_reason in ('unknown', 'local_media_quota'):
            return
        outcome = ig_reason if ig_reason in ('http_429', 'upstream_restriction') else 'failed'
    elif result.get('auth_required') or failure in ('login_required', 'account_mismatch'):
        outcome = 'auth_required'
    elif failure == 'forbidden':
        outcome = 'access_error'
    elif result.get('code'):
        outcome = 'failed'
    else:
        outcome = 'success'
    with suppress(Exception):
        c.rpc(c.SECRET_SOCKET, '/report', {
            'platform': 'instagram', 'id': credential['id'],
            'revision': credential['revision'], 'outcome': outcome,
        })
    if outcome == 'success':
        with suppress(Exception):
            login_health.record('instagram', credential['id'], credential['revision'], verified=True)
    elif outcome == 'auth_required':
        with suppress(Exception):
            login_health.record('instagram', credential['id'], credential['revision'], verified=False)


def _relay_stream(client_sock, client_stream, msg, source_stream):
    """Forward one archive_event frame (and raw bytes for media_file) to social-archive."""
    client_sock.sendall(wire.packet(msg))
    if msg.get('archive_event') == 'media_file':
        remaining = int(msg.get('size') or 0)
        while remaining > 0:
            block = source_stream.read(min(remaining, 256 * 1024))
            if not block:
                raise ValueError('Incomplete media stream')
            client_sock.sendall(block)
            remaining -= len(block)
    if msg.get('archive_event') == 'log':
        return None
    return wire.read(client_stream)


def _run_cookie_archive(credential, req, client_sock, client_stream):
    parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    env = dict(os.environ, ARCHIVE_EVENT_FD=str(child_sock.fileno()))
    proc = subprocess.Popen(
        [sys.executable, '-m', 'media_bot.platforms.instagram.archive_runner'],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        pass_fds=(child_sock.fileno(),),
        env=env,
        start_new_session=True,
        text=True,
    )
    child_sock.close()
    try:
        payload = {
            'cookies': credential['cookies'],
            'username': req['username'],
            'target_username': req.get('target_username', ''),
            'includes': req['includes'],
            'captions': req['captions'],
            'full_check': req['full_check'],
            'min_media_sleep': req.get('min_media_sleep', 0.0),
        }
        proc.stdin.write(json.dumps(payload))
        proc.stdin.close()
        parent_sock.settimeout(1800)
        with parent_sock.makefile('rb', buffering=0) as child_stream:
            while True:
                msg = wire.read(child_stream)
                if 'archive_event' in msg:
                    reply = _relay_stream(client_sock, client_stream, msg, child_stream)
                    if msg['archive_event'] != 'log':
                        parent_sock.sendall(wire.packet(reply if isinstance(reply, dict) else {'action': 'cancel'}))
                    continue
                if msg.get('archive_done'):
                    return msg
                raise ValueError('Unexpected cookie runner frame')
    finally:
        parent_sock.close()
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            if proc.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
        with suppress(Exception):
            proc.wait(timeout=5)


def _handle_archive(request, conn, client_stream):
    handle = valid_target_handle(request.get('username'))
    if not handle:
        conn.sendall(wire.packet({'archive_done': True, 'code': 1, 'failure': 'invalid_target', 'message': 'Instagram 用戶格式無效'}))
        return
    raw_includes = request.get('includes')
    if not isinstance(raw_includes, list) or not raw_includes or any(s not in ARCHIVE_SCOPES for s in raw_includes):
        conn.sendall(wire.packet({'archive_done': True, 'code': 1, 'failure': 'invalid_scopes', 'message': '請至少選擇一種有效的封存內容'}))
        return
    includes = list(dict.fromkeys(raw_includes))
    target_username = valid_username(request.get('target_username') or '')
    requested_account = str(request.get('account_id') or '').strip()
    min_media_sleep = max(0.0, min(30.0, float(request.get('min_media_sleep') or 0.0)))

    with ARCHIVE_LOCK:
        until, reason = instagram_limits.active_cooldown()
        if until > time.time():
            conn.sendall(wire.packet({
                'archive_done': True, 'code': 1, 'failure': 'rate_limited',
                'retry_at': until, 'wait_reason': 'platform',
                'instagram_limit_reason': reason,
                'message': instagram_limit_message(reason),
            }))
            return
        credential = c.rpc(c.SECRET_SOCKET, '/select', {'platform': 'instagram', 'id': requested_account})
        if credential.get('waiting_account'):
            conn.sendall(wire.packet({
                'archive_done': True, 'code': 1, 'failure': 'login_required',
                'auth_required': True, 'message': accounts.BROWSER_WAIT,
            }))
            return
        if not (credential.get('cookies') or credential.get('browser_profile')):
            conn.sendall(wire.packet({
                'archive_done': True, 'code': 1, 'failure': 'no_account',
                'auth_required': True,
                'message': 'Telegram Downloader Instagram 帳號池沒有可用的登入帳號，請到 /media-bot/accounts 檢查',
            }))
            return

        pool = c.rpc(c.SECRET_SOCKET, '/accounts')['instagram']
        meta = next((a for a in pool['items'] if a['id'] == credential['id']), None) or {}
        mode = 'browser' if credential.get('browser_profile') else 'cookie'
        conn.sendall(wire.packet({
            'archive_event': 'account_selected',
            'account_id': credential['id'],
            'label': meta.get('label', credential['id']),
            'credential_mode': mode,
            'browser_profile': credential.get('browser_profile', ''),
            'revision': credential['revision'],
        }))

        if mode == 'browser':
            op = {
                'username': handle,
                'target_username': target_username,
                'includes': includes,
                'captions': bool(request.get('captions', True)),
                'full_check': bool(request.get('full_check', False)),
            }
            if credential.get('profile_generation'):
                op['generation'] = credential['profile_generation']
            result = profile_client.archive(
                credential['browser_profile'],
                op,
                subject=credential['browser_subject'],
                on_event=lambda msg, src: _relay_stream(conn, client_stream, msg, src),
                min_media_sleep=min_media_sleep,
            )
        else:
            result = _run_cookie_archive(
                credential,
                {
                    'username': handle, 'target_username': target_username,
                    'includes': includes, 'captions': bool(request.get('captions', True)),
                    'full_check': bool(request.get('full_check', False)),
                    'min_media_sleep': min_media_sleep,
                },
                conn, client_stream,
            )

        _report_outcome(credential, result)
        account_usage.record_capture('instagram', credential, result, source='archive', mode=', '.join(includes))
        failure = result.get('failure') or ''
        message = ''
        if result.get('retry_at'):
            reason = 'profile_busy' if result.get('wait_reason') == 'profile_busy' else instagram_limits.result_reason(result)
            message = '伺服器正在處理另一個瀏覽器工作' if reason == 'profile_busy' else instagram_limit_message(reason)
        elif result.get('auth_required') or failure in ('login_required', 'account_mismatch'):
            if mode == 'browser':
                message = 'Instagram 瀏覽器帳號需要重新登入驗證，請到 /media-bot/accounts 開啟對應 noVNC 瀏覽器登入並驗證'
            else:
                message = 'Instagram Cookie 需要更新，請到 /media-bot/accounts 更新帳號池憑證'
        elif failure == 'challenge':
            message = 'Instagram 要求人手驗證，請到 /media-bot/accounts 開啟對應 noVNC 瀏覽器檢查'
        elif failure == 'cancelled':
            message = '工作已取消'
        conn.sendall(wire.packet({
            'archive_done': True,
            'code': int(result.get('code', 1)),
            'failure': failure,
            'auth_required': bool(result.get('auth_required')),
            'retry_at': float(result.get('retry_at') or 0),
            'wait_reason': str(result.get('wait_reason') or ''),
            'instagram_limit_reason': instagram_limits.result_reason(result) if result.get('retry_at') else '',
            'saved_count': int(result.get('saved_count') or 0),
            'account_id': credential['id'],
            'account_label': meta.get('label', credential['id']),
            'credential_mode': mode,
            'message': message,
        }))


class _BridgeHandler(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(30)
        if not allowed_peer(conn):
            with suppress(OSError):
                conn.sendall(wire.packet({'ok': False, 'error': 'forbidden'}))
            return
        with conn.makefile('rb', buffering=0) as stream:
            try:
                req = wire.read(stream)
            except (OSError, ValueError):
                return
            op = req.get('op')
            try:
                if op == 'status':
                    conn.sendall(wire.packet(instagram_pool_status()))
                elif op == 'archive':
                    conn.settimeout(1800)
                    _handle_archive(req, conn, stream)
                else:
                    conn.sendall(wire.packet({'ok': False, 'error': 'unknown_op'}))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                logging.getLogger(__name__).warning('Archive bridge error (%s)', type(exc).__name__)
                with suppress(OSError):
                    conn.sendall(wire.packet({'archive_done': True, 'code': 1, 'failure': 'bridge_error', 'message': 'Instagram 下載橋接發生錯誤'}))


class _UnixThreadingServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


@contextmanager
def serving():
    path = bridge_socket_path()
    if path is None:
        yield
        return
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    with local_socket.reserve(path), _UnixThreadingServer(str(path), _BridgeHandler) as server:
        os.chmod(path, 0o660)
        thread = threading.Thread(target=server.serve_forever, daemon=True, name='archive-bridge')
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(timeout=5)
            path.unlink(missing_ok=True)
