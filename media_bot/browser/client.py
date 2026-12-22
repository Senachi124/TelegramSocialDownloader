"""Worker peer for account-scoped operations. Only status and media cross this socket."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import time

from .. import core
from . import protocol as wire

SOCKET_DIR = Path('/run/tsm-profile-ops')


def cooldown(platform, retry_at=0):
    delay = max(900, min(86400, math.ceil(retry_at - time.time())))
    if platform == 'youtube':
        from ..platforms.youtube.maintenance import extend_cooldown
        return extend_cooldown(str(delay))
    from ..platforms.instagram.limits import extend_cooldown
    return extend_cooldown(time.time() + delay, 'http_429')[0]


def _reserve(platform, root, msg):
    pos = msg.get('position')
    if msg.get('budget') == 'media' and root and type(pos) is int and 1 <= pos <= wire.MAX_FILES:
        key = str(root / ('profile-media-' + str(pos)))
        # Keep the isolated carousel and its completed items alive across a quota
        # window; restarting each time would repeatedly download its first items.
        while True:
            try:
                core.reserve_media(platform, key)
                return
            except core.RateLimited as error:
                delay = error.until - time.time()
                if delay > 61:
                    raise
                time.sleep(max(.05, delay))
    elif msg.get('budget') == 'instagram_request' and platform == 'instagram' and pos == 0:
        from ..platforms.instagram.policy import RequestWindow
        RequestWindow(core.DATA / 'instagram-api-rate.sqlite3',
                      policy={'windowMinutes': 1, 'maxRequests': 10, 'minIntervalSeconds': 6}).reserve()
    else:
        raise ValueError('Invalid budget reservation')


def _files(stream, root, entries):
    wire.manifest(entries)
    with tempfile.TemporaryDirectory(prefix='.profile-', dir=root) as temp:
        staged = []
        for entry in entries:
            name, size = entry['name'], entry['size']
            path = Path(temp) / name
            remaining = size
            with path.open('xb') as dst:
                while remaining:
                    block = stream.read(min(remaining, 256 * 1024))
                    if not block:
                        raise ValueError('Incomplete profile media')
                    dst.write(block)
                    remaining -= len(block)
            staged.append((path, root / name, size))
        # Compare retries before publishing any newly received media.
        for path, target, _ in staged:
            if target.is_symlink():
                raise ValueError('Invalid job file')
            if target.exists():
                with path.open('rb') as left, target.open('rb') as right:
                    if hashlib.file_digest(left, 'sha256').digest() != hashlib.file_digest(right, 'sha256').digest():
                        raise ValueError('Existing job file differs')
        for path, target, _ in staged:
            if not target.exists():
                os.link(path, target)
        return [dict(path=str(target), name=target.name, size=size) for _, target, size in staged]


def operate(platform, slot, operation, *, root=None, subject=None):
    if wire.slot_platform(slot) != platform:
        raise ValueError('Browser platform mismatch')
    if root is not None:
        operation = dict(operation, subject=subject)
    operation = wire.request(platform, operation)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(100 if root is None else 1800)
        sock.connect(str(SOCKET_DIR / (slot + '.sock')))
        sock.sendall(wire.packet(operation))
        with sock.makefile('rb') as stream:
            limited = None
            for _ in range(512):
                result = wire.read(stream)
                if 'budget' not in result:
                    break
                from ..platforms.instagram.policy import WindowBlocked
                try:
                    _reserve(platform, root, result)
                except (core.RateLimited, WindowBlocked) as error:
                    limited = error
                sock.sendall(wire.packet({'allow': limited is None}))
                if limited:
                    return {'state': 'rate_limited', 'failure': 'quota', 'files': [], 'code': 1,
                            'auth_required': False, 'retry_at': limited.until,
                            'wait_reason': 'quota' if isinstance(limited, core.RateLimited) else 'platform'}
            else:
                raise ValueError('Profile request budget exceeded')
            if result.get('failure') == 'busy':
                return dict(state='busy', failure='busy', code=1, auth_required=False, files=[],
                            retry_at=time.time() + 30, wait_reason='profile_busy')
            state = result.get('state')
            if state not in wire.STATES:
                raise ValueError('Invalid browser status')
            fingerprint = result.get('subject') or ''
            if fingerprint and not re.fullmatch('[0-9a-f]{64}', fingerprint):
                raise ValueError('Invalid browser identity')
            if state == 'rate_limited':
                until = cooldown(platform, result.get('retry_at', 0))
            else:
                until = 0
            if root is None:
                return {'state': state, 'subject': fingerprint, **wire.capture_diagnostic(result.get('profile_diagnostic'))}
            failure = result.get('failure') or ''
            if failure not in wire.FAILURES:
                failure = 'unknown'
            if state != 'verified':
                failure = failure or state
            if state == 'verified' and (not fingerprint or fingerprint != subject):
                failure = 'account_mismatch'
            files = _files(stream, root, result['files']) if not failure else []
            if not (files or failure):
                failure = 'extractor_error'
            return dict(code=int(bool(failure)), retry_at=until, auth_required=failure in ('login_required', 'account_mismatch'),
                        failure=failure, wait_reason='platform' if until else '', files=files,
                        cookie_used=state == 'verified', oversize=failure == 'too_large',
                        **wire.capture_diagnostic(result.get('profile_diagnostic')))


def check(platform, slot, generation=''):
    try:
        return operate(platform, slot, {'op': 'check', 'generation': generation} if generation else {'op': 'check'})
    except (OSError, ValueError, KeyError) as exc:
        result = {'state': 'unknown', 'subject': ''}
        if platform == 'instagram':
            reason = 'transport_error' if isinstance(exc, OSError) else 'invalid_outcome'
            result['profile_diagnostic'] = {'stage': 'service', 'reason': reason}
        return result


def _reserve_archive(msg, *, min_media_sleep=0.0):
    from ..platforms.instagram.limits import active_cooldown
    from ..platforms.instagram.policy import RequestWindow, WindowBlocked
    until, reason = active_cooldown()
    if until > time.time():
        raise WindowBlocked(until, reason)
    budget = msg.get('budget')
    if budget == 'instagram_request':
        RequestWindow(core.DATA / 'instagram-api-rate.sqlite3',
                      policy={'windowMinutes': 1, 'maxRequests': 10, 'minIntervalSeconds': 6}).reserve()
        return
    if budget == 'media':
        if min_media_sleep > 0:
            time.sleep(min(min_media_sleep, 30.0))
        return
    raise ValueError('Invalid budget reservation')


def archive(slot, operation, *, subject, on_event, min_media_sleep=0.0):
    """Stream an Instagram archive operation through one verified browser profile."""
    if wire.slot_platform(slot) != 'instagram':
        raise ValueError('Browser platform mismatch')
    req = wire.request('instagram', dict(operation, op='archive', subject=subject))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1800)
        sock.connect(str(SOCKET_DIR / (slot + '.sock')))
        sock.sendall(wire.packet(req))
        with sock.makefile('rb', buffering=0) as stream:
            for _ in range(20000):
                msg = wire.read(stream)
                if 'budget' in msg:
                    from ..platforms.instagram.policy import WindowBlocked
                    limited = None
                    try:
                        _reserve_archive(msg, min_media_sleep=min_media_sleep)
                    except (core.RateLimited, WindowBlocked) as error:
                        limited = error
                    sock.sendall(wire.packet({'allow': limited is None}))
                    if limited:
                        return {
                            'code': 1, 'state': 'rate_limited', 'failure': 'rate_limited',
                            'auth_required': False, 'retry_at': limited.until,
                            'wait_reason': 'platform',
                            'instagram_limit_reason': getattr(limited, 'reason', 'unknown'),
                            'saved_count': 0,
                        }
                    continue
                if 'archive_event' in msg:
                    reply = on_event(msg, stream)
                    if msg['archive_event'] != 'log':
                        sock.sendall(wire.packet(reply if isinstance(reply, dict) else {'action': 'cancel'}))
                    continue
                if msg.get('failure') == 'busy':
                    return {
                        'code': 1, 'state': 'busy', 'failure': 'busy',
                        'auth_required': False, 'retry_at': time.time() + 30,
                        'wait_reason': 'profile_busy', 'saved_count': 0,
                    }
                state = msg.get('state')
                if state not in wire.STATES:
                    raise ValueError('Invalid browser status')
                fingerprint = msg.get('subject') or ''
                if fingerprint and not re.fullmatch('[0-9a-f]{64}', fingerprint):
                    raise ValueError('Invalid browser identity')
                until = cooldown('instagram', msg.get('retry_at', 0)) if state == 'rate_limited' else 0
                failure = msg.get('failure') or ''
                if failure not in wire.FAILURES:
                    failure = 'unknown'
                if state != 'verified' and failure != 'cancelled':
                    failure = failure or state
                if state == 'verified' and not failure and (not fingerprint or fingerprint != subject):
                    failure = 'account_mismatch'
                return {
                    'code': int(bool(failure)),
                    'state': state,
                    'retry_at': until,
                    'auth_required': failure in ('login_required', 'account_mismatch'),
                    'failure': failure,
                    'wait_reason': 'platform' if until else '',
                    'saved_count': int(msg.get('saved_count') or 0),
                    'cookie_used': state == 'verified',
                    **wire.capture_diagnostic(msg.get('profile_diagnostic')),
                }
            raise ValueError('Archive event limit exceeded')


def main():
    data = json.load(sys.stdin)
    root = Path(data['root'])
    try:
        op = dict(op='capture', url=data['url'], mode=data['mode'], preferences=data['preferences'])
        if data.get('profile_generation'):
            op['generation'] = data['profile_generation']
        result = operate(data['platform'], data['browser_profile'], op, root=root, subject=data['browser_subject'])
    except (OSError, ValueError, TypeError, KeyError):
        result = dict(code=1, retry_at=0, auth_required=False, failure='network_error', files=[])
    (root / 'result.json').write_text(json.dumps(result), encoding='utf-8')


if __name__ == '__main__':
    main()
