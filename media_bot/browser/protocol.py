"""Finite operations and result types for the private, per-profile Unix socket."""
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from .. import core
from ..core import limits

STATES = {'verified', 'identity_unavailable', 'forbidden', 'login_required', 'challenge', 'rate_limited', 'unknown'}
FAILURES = {'', 'identity_unavailable', 'challenge', 'bot_verification', 'login_required', 'rate_limited', 'region_restricted',
            'network_error', 'unavailable', 'unknown', 'storage_error', 'extractor_error', 'unsupported_media',
            'too_large', 'account_mismatch', 'stale_profile', 'forbidden', 'live_unsupported', 'story_unavailable', 'quota', 'busy',
            'cancelled'}
EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.heic', '.heif', '.avif', '.mp4', '.webm', '.mkv', '.mov', '.m4v'}
MAX_FILES = 100
MAX_TOTAL = 3 * 1024**3
LINE_LIMIT = 32 * 1024
STAGES = {'admission', 'account_verification', 'provider_extraction', 'format_selection',
          'quota', 'media_transfer', 'file_validation', 'service', 'complete'}
REASONS = {'unclassified', 'complete', 'unsupported_target', 'profile_unavailable', 'identity_unavailable',
           'account_mismatch', 'human_verification', 'upstream_login', 'upstream_limit', 'upstream_forbidden',
           'provider_unavailable', 'destination_denied', 'transport_error', 'provider_format_restricted',
           'no_direct_formats', 'no_matching_format', 'local_format_processing', 'local_runtime_unavailable',
           'protected_formats', 'live_unsupported',
           'provider_client_error', 'unexpected_client_result', 'missing_output', 'size_limit',
           'storage_error', 'os_error', 'quota_refused', 'child_exit', 'invalid_outcome', 'identity_redirect'}


def capture_diagnostic(data):
    """Project private diagnostics onto allowed finite values at each IPC boundary."""
    if not isinstance(data, dict):
        return {}
    stage, reason = data.get('stage'), data.get('reason')
    if isinstance(stage, str) and isinstance(reason, str) and stage in STAGES and reason in REASONS:
        diagnostic = {'stage': stage, 'reason': reason}
        status = data.get('http_status')
        if type(status) is int and 100 <= status <= 599:
            diagnostic['http_status'] = status
            redirect = data.get('redirect')
            if (stage == 'account_verification' and 300 <= status < 400
                    and redirect in ('home', 'login', 'verification', 'same_origin', 'external', 'invalid')):
                diagnostic['redirect'] = redirect
        return {'profile_diagnostic': diagnostic}
    return {}


def slot_platform(slot):
    match = re.fullmatch(r'(youtube|instagram)(?:-([2-9]|[12][0-9]|3[0-2]))?', slot or '')
    if not match:
        raise ValueError('Invalid service browser')
    return match[1]


def request(platform, value):
    fenced = {}
    if isinstance(value, dict) and 'generation' in value:
        value = dict(value)
        generation = value.pop('generation')
        if not isinstance(generation, str) or not re.fullmatch('[0-9a-f]{32}', generation):
            raise ValueError('Invalid profile generation')
        fenced['generation'] = generation
    if value == {'op': 'check'}:
        return dict(value, **fenced)
    if isinstance(value, dict) and value.get('op') == 'archive':
        from ..platforms.instagram.archive_common import ARCHIVE_SCOPES, valid_target_handle, valid_username
        if platform != 'instagram':
            raise ValueError('Unsupported archive platform')
        allowed_keys = {'op', 'username', 'includes', 'captions', 'full_check', 'subject', 'target_username'}
        if not set(value).issubset(allowed_keys) or not {'op', 'username', 'includes', 'subject'}.issubset(value):
            raise ValueError('Invalid archive operation')
        handle = valid_target_handle(value.get('username'))
        if not handle:
            raise ValueError('Unsupported archive target')
        raw_includes = value.get('includes')
        if not isinstance(raw_includes, list) or not raw_includes:
            raise ValueError('Archive scopes required')
        includes = []
        for scope in raw_includes:
            if scope not in ARCHIVE_SCOPES:
                raise ValueError('Unsupported archive scope')
            if scope not in includes:
                includes.append(scope)
        if not re.fullmatch('[0-9a-f]{64}', value.get('subject') or ''):
            raise ValueError('Missing account identity')
        target_username = valid_username(value.get('target_username') or '')
        return dict(
            op='archive', username=handle, includes=includes,
            captions=bool(value.get('captions', True)),
            full_check=bool(value.get('full_check', False)),
            subject=value['subject'], target_username=target_username,
            **fenced,
        )
    if not isinstance(value, dict) or set(value) != {'op', 'url', 'mode', 'preferences', 'subject'} or value['op'] != 'capture':
        raise ValueError('Invalid browser operation')
    url = core.validate_url(value['url'])
    provider, kind = core.classify(url)
    mode = value['mode']
    if provider != platform or kind not in ('post', 'choice', 'stories') or mode not in ('stories', 'post'):
        raise ValueError('Unsupported link')
    if platform == 'youtube' and mode != 'post' or kind == 'stories' and mode != 'stories':
        raise ValueError('Unsupported capture mode')
    if platform == 'instagram':
        parts = urlsplit(url)
        path = parts.path.strip('/')
        if len(path) > 160 or '%' in path or any(part in ('.', '..') for part in path.split('/')):
            raise ValueError('Unsupported link')
        indices = parse_qs(parts.query).get('img_index', [])
        url = 'https://www.instagram.com/' + path + '/'
        if len(indices) == 1 and re.fullmatch('[1-9][0-9]{0,2}|1000', indices[0]):
            url += '?img_index=' + indices[0]
    if not re.fullmatch('[0-9a-f]{64}', value['subject'] or ''):
        raise ValueError('Missing account identity')
    from ..telegram.preferences import normalize
    prefs = normalize({platform: value['preferences']})[platform]
    return dict(op='capture', mode=mode, url=url, preferences=prefs, subject=value['subject'], **fenced)


def packet(value):
    data = json.dumps(value, separators=(',', ':'), allow_nan=False).encode('ascii') + b'\n'
    if len(data) > LINE_LIMIT:
        raise ValueError('Profile operation exceeds limit')
    return data


def read(stream):
    line = stream.readline(LINE_LIMIT + 1)
    if len(line) > LINE_LIMIT or not line.endswith(b'\n'):
        raise ValueError('Incomplete profile operation')
    obj = json.loads(line)
    if not isinstance(obj, dict):
        raise ValueError('Invalid profile operation')
    return obj


def manifest(entries):
    if not isinstance(entries, list) or len(entries) > MAX_FILES:
        raise ValueError('Invalid media manifest')
    size = 0
    names = set()
    for entry in entries:
        name, count = entry['name'], entry['size']
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,120}\.[A-Za-z0-9]{2,5}', name)
                or Path(name).suffix.lower() not in EXTENSIONS or name in names
                or type(count) is not int or not 0 < count <= limits.MAX_DOWNLOAD_BYTES):
            raise ValueError('Invalid media file')
        size += count
        names.add(name)
    if size > MAX_TOTAL:
        raise ValueError('Profile job exceeds media storage limit')
    return entries
