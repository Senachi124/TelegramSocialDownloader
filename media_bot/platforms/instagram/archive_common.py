"""Shared Instagram archive helpers for both browser-profile and cookie runners."""
import re
from datetime import datetime, timezone

ARCHIVE_SCOPES = ('posts', 'reels', 'stories', 'highlights', 'avatar')
ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp', 'gif', 'heic', 'heif', 'avif', 'mp4', 'webm', 'mov', 'm4v'}
METADATA_KEYS = (
    'media_id', 'post_id', 'sidecar_media_id', 'post_shortcode',
    'username', 'owner_username', 'owner_fullname', 'fullname',
    'archive_target', 'archive_target_fullname', 'subcategory',
    'highlight_title', 'description', 'caption', 'date', 'taken_at', 'timestamp',
)


def valid_username(value):
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9._]{1,30}', value) and value not in ('.', '..'):
        return value.lower()
    return ''


def valid_target_handle(value):
    if not isinstance(value, str):
        return ''
    clean = value.strip().lstrip('@').lower()
    if valid_username(clean) or re.fullmatch(r'id:\d{3,30}', clean):
        return clean
    return ''


def scope_url(handle, scope):
    if scope == 'stories':
        return f'https://www.instagram.com/stories/{handle}/'
    if scope in ('posts', 'reels', 'highlights', 'avatar'):
        return f'https://www.instagram.com/{handle}/{scope}/'
    raise ValueError('Unsupported archive scope')


def bind_target(extractor, post, requested, target_username=''):
    profile = getattr(extractor, '_user', None) or {}
    target = valid_username(profile.get('username')) or valid_username(target_username) or valid_username(requested)
    if not target and str(requested).startswith('id:') and str(post.get('owner_id')) == requested[3:]:
        target = valid_username(post.get('username'))
    if not target:
        raise ValueError('無法識別封存目標帳戶，未開始下載')
    post['archive_target'] = target
    post['archive_target_fullname'] = (profile.get('full_name') or '') if valid_username(profile.get('username')) == target else ''
    post['owner_username'] = valid_username(post.get('username'))
    post['owner_fullname'] = post.get('fullname') or ''
    return post


def expected_media_ids(raw, parsed_post):
    ids = [str(file['media_id']) for file in parsed_post.get('_files', []) if file.get('media_id') is not None]
    children = raw.get('carousel_media') or [
        edge.get('node', {}) for edge in raw.get('edge_sidecar_to_children', {}).get('edges', [])
    ]
    expected = [str(child.get('pk') or child.get('id') or '').split('_')[0] for child in children] or ids
    return [i for i in expected if i.isdigit()]


def _serialize_value(key, value):
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    limit = 6000 if key in ('description', 'caption') else 256
    return text[:limit]


def sanitize_metadata(item, *, include_captions=True):
    result = {}
    for key in METADATA_KEYS:
        if key not in item:
            continue
        if not include_captions and key in ('description', 'caption'):
            continue
        val = _serialize_value(key, item[key])
        if val is not None:
            result[key] = val
    if '_archive_post_ids' in item and isinstance(item['_archive_post_ids'], list):
        result['_archive_post_ids'] = [str(x) for x in item['_archive_post_ids'] if str(x).isdigit()][:100]
    return result


def safe_filename(item, extension):
    ext = str(extension or '').lstrip('.').lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError('Unsupported media extension')
    media_id = str(item.get('media_id') or '')
    if not re.fullmatch(r'\d{1,40}', media_id):
        raise ValueError('Invalid media_id')
    parent = str(item.get('sidecar_media_id') or item.get('post_id') or '')
    if parent and parent != media_id and re.fullmatch(r'\d{1,40}', parent) and item.get('subcategory') != 'avatar':
        return f'{parent}_{media_id}.{ext}'
    return f'{media_id}.{ext}'
