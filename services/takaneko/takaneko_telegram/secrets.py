"""Serialized producer-only session access and atomic token rotation."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import pwd
import stat
import tempfile
import threading

from media_bot.bridges.push_socket import _pack
from .credentials import normalize_credentials, normalize_session

ROOT = Path(os.getenv('TAKANEKO_CREDENTIALS_DIR', '/var/lib/telegram-takaneko-credentials'))
FILE = ROOT / 'credentials.json'
_lock = threading.Lock()


def save(data):
    with tempfile.NamedTemporaryFile(mode='w', dir=ROOT, delete=False) as stream:
        path = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
            path.replace(FILE)
            directory = os.open(ROOT, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            path.unlink(missing_ok=True)


def session_digest(session):
    return hashlib.sha256(json.dumps(session, sort_keys=True).encode()).hexdigest()


def _ordered_keys(pool, primary):
    if not isinstance(pool, list):
        return []
    valid = [
        item for item in pool
        if isinstance(item, dict) and item.get('enabled') and isinstance(item.get('id'), str)
        and item['id'] and isinstance(item.get('key'), str) and item['key']
    ]
    return sorted(valid, key=lambda item: item['id'] != primary)[:32]


def _shared_translation():
    raw_path = os.getenv('TAKANEKO_SHARED_TRANSLATION_SECRETS', '').strip()
    if not raw_path:
        return {}
    try:
        target = Path(raw_path)
        info = target.lstat()
        if info.st_uid != 0 or (info.st_mode & 0o022) or not stat.S_ISREG(info.st_mode):
            return {}
        data = json.loads(target.read_text())
    except (OSError, ValueError):
        return {}
    translation = data.get('translation') if isinstance(data, dict) else None
    return translation if isinstance(translation, dict) else {}


def _credentials_reply(value, session):
    keys = _ordered_keys(value.get('openai_keys', []), value.get('primary_key'))
    gemini_keys = _ordered_keys(value.get('gemini_keys', []), value.get('primary_gemini_key'))
    shared = _shared_translation()
    if shared:
        shared_gemini = [
            {'id': item['id'], 'key': item['key'], 'enabled': True}
            for item in _ordered_keys(shared.get('gemini_keys', []), shared.get('primary_gemini_key'))
        ]
        shared_openai = [
            {'id': item['id'], 'key': item['key'], 'enabled': True}
            for item in _ordered_keys(shared.get('openai_keys', []), shared.get('primary_key'))
        ]
        if shared_gemini and len(json.dumps(shared_gemini).encode()) <= 6 * 1024:
            gemini_keys = shared_gemini
        if shared_openai and len(json.dumps(shared_openai).encode()) <= 6 * 1024:
            keys = shared_openai
    reply = {'ok': True, 'session': session, 'openai_keys': keys}
    if gemini_keys:
        reply['gemini_keys'] = gemini_keys
    return reply


def request(uid, req, fd):
    if fd is not None:
        return {'ok': False}
    if req.get('op') == 'health':
        return {'ok': True}
    with _lock:
        try:
            value = json.loads(FILE.read_text())
        except FileNotFoundError:
            value = {}
        session = value.get('session', {})
        if req.get('op') == 'session_status':
            return {'ok': True, 'session_configured': bool(session)}
        if req.get('op') == 'get_session':
            return {'ok': True, 'session': session}
        if uid == 0 and req.get('op') == 'replace':
            save(normalize_credentials(req.get('credentials')))
            return {'ok': True}
        if req.get('op') == 'set_session':
            value['session'] = normalize_session(req.get('session'))
            save(value)
            return {'ok': True}
        if req.get('op') == 'get':
            return _credentials_reply(value, session)
        if req.get('op') in ('refresh', 'check_session'):
            probe = req['op'] == 'check_session'
            if not hmac.compare_digest(req.get('expected_session_digest', ''), session_digest(session)):
                return {'ok': True, 'current': False} if probe else {'ok': False}
            if probe and req.keys() == {'op', 'expected_session_digest'}:
                return {'ok': True, 'current': True}
            if not all(isinstance(req.get(k), str) and len(req[k]) <= 16384 for k in ('accessToken', 'refreshToken')):
                return {'ok': False}
            rotated = {k: req[k] for k in ('accessToken', 'refreshToken') if req[k]}
            merged = {**session, **rotated}
            try:
                normalize_session(merged)
                # A legacy file may contain additional fields. Check the actual
                # packet, including translation keys, before replacing the file.
                _pack(_credentials_reply(value, merged))
            except ValueError:
                return {'ok': False}
            value['session'] = merged
            save(value)
            return {'ok': True, 'current': True} if probe else {'ok': True}
    return {'ok': False}


def main():
    from media_bot.bridges.push_socket import serve
    path = os.getenv('TAKANEKO_SECRET_SOCKET', '/run/telegram-takaneko-broker/broker.sock')
    worker = pwd.getpwnam(os.getenv('TAKANEKO_WORKER_USER', 'telegram-takaneko')).pw_uid
    serve(path, {0, worker}, request)


if __name__ == '__main__':
    main()
