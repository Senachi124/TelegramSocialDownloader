"""One operation in an isolated UID with a single service-owned browser profile."""
import errno
import logging
import re
import time

from ...core import download_size
from ...platforms.common import media_preferences
from . import common, instagram, youtube
from .common import (
    CHANNEL, CHECK_STATES, EXTENSIONS, IDENTITY_KEY, IG_GRAPHQL, IG_HOME,
    IG_WEB_USER_AGENT, MAX_ITEMS, MAX_METADATA, MAX_REQUESTS, PROFILE,
    YT_ACCOUNT, YT_SETTINGS, _MIME_EXTENSIONS, _NoChannelId, _Stop,
    _bind_subject, _endpoint, _http, _ig_status, _register, _reserve,
    _scratch, _space, _subject, _target, _tick, _viewer_digest,
)
from .instagram import (
    _ArchiveChannel, _archive_instagram_body, _attach_instagram_web_graphql,
    _check_graphql_errors, _initialize_instagram, _instagram,
    _instagram_client, _instagram_home_state, _instagram_home_subject,
    _instagram_numeric_id, _instagram_web_tokens, archive_instagram,
)
from .youtube import (
    _SettingsData, _owner_page, _viewer_settings_subject, _youtube,
    _youtube_subject,
)

def _run(platform, target=None, mode=None, preferences=None, root=None):
    result = {'code': 1, 'engine': 'profile', 'failure': 'unknown', 'auth_required': False, 'subject': '',
              'retry_at': 0, 'wait_reason': '', 'files': [], 'requests': 0, 'media_attempts': 0,
              'profile_diagnostic': {'stage': 'admission', 'reason': 'unclassified'}}
    diagnostic = result['profile_diagnostic']
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if platform not in {'instagram', 'youtube'}:
            raise _Stop('unsupported_target')
        if target is not None:
            root = common._scratch(root)
            preferences = media_preferences.effective(preferences, target, mode, platform=platform, result=result)
            target = common._target(platform, target, mode, preferences)
            if not re.fullmatch(r'[0-9a-f]{64}', preferences.get('_profile_subject') or ''):
                raise _Stop('account_mismatch')
        if not common.PROFILE.is_dir() or common.PROFILE.resolve() != common.PROFILE:
            raise _Stop('unknown', reason='profile_unavailable')
        diagnostic['stage'] = 'account_verification'
        if platform == 'youtube':
            _youtube(result, target, preferences or {}, root)
        else:
            _instagram(result, target, preferences or {}, root, mode)
        if not result['subject'] or (root is not None and not result['files']):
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
        # Upstream messages can contain URLs, provider metadata or session details.
        diagnostic['reason'] = 'unexpected_client_result'
    finally:
        logging.disable(previous)
    if result['code']:
        result['files'] = []
    result['auth_required'] = result['failure'] == 'login_required'
    if result['failure'] == 'rate_limited':
        result.update(retry_at=max(result['retry_at'], time.time() + 900), wait_reason='platform')
    if result['failure'] == 'quota':
        result['wait_reason'] = 'quota'
    state = result['failure'] if result['code'] else 'verified'
    result['state'] = state if state in CHECK_STATES else 'unknown'
    if not ((platform == 'youtube' and target is not None) or
            (platform == 'instagram' and result['code'])):
        result.pop('profile_diagnostic')
    return result


def check(platform):
    result = _run(platform)
    check_result = {'state': result['state'], 'subject': result['subject']}
    if result['state'] == 'rate_limited':
        check_result['retry_at'] = result['retry_at']
    if 'profile_diagnostic' in result:
        check_result['profile_diagnostic'] = result['profile_diagnostic']
    return check_result


def capture(platform, canonical_url, mode, preferences, root):
    if not isinstance(canonical_url, str) or not canonical_url:
        canonical_url = 'invalid'
    return _run(platform, canonical_url, mode, preferences, root)


