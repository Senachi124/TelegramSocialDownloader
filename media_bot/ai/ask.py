"""Answer authorized Telegram /ask prompts using Gemini 4 Carbon (medium reasoning) with quoted context and media."""
from collections import OrderedDict
import base64
import json
import logging
from pathlib import PurePath
import re
import secrets
import sqlite3
import threading
import time

import requests

from .. import core as c
from ..core import features, limits, storage
from ..telegram import access, bot_ui, command_reply, group_download
from .translations import commands as translation_commands, image_cache as media_cache
from .translations.replies import reply_chunks
from .translations.sources import actor as _actor


GEMINI_MODEL = DEFAULT_MODEL = 'gemini-4-carbon'
GEMINI_ENDPOINT = f'https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent'
THINKING_LEVEL = DEFAULT_THINKING_LEVEL = 'medium'
DEFAULT_WEB_SEARCH = True

ASK_MODELS = OrderedDict([
    ('gemini-4-carbon', {'label': 'Gemini 4 Carbon', 'levels': ('low', 'medium', 'high')}),
    ('gemini-4-hydrogen', {'label': 'Gemini 4 Hydrogen', 'levels': ('low', 'medium', 'high', 'xhigh')}),
    ('gemini-4-neon', {'label': 'Gemini 4 Neon', 'levels': ('low', 'medium', 'high', 'xhigh')}),
    ('gemini-3.8-flash', {'label': 'Gemini 3.8 Flash', 'levels': ('low', 'medium', 'high')}),
    ('gemini-3.5-flash', {'label': 'Gemini 3.5 Flash', 'levels': ('low', 'medium', 'high')}),
    ('gemini-3.5-flash-lite', {'label': 'Gemini 3.5 Flash-Lite', 'levels': ('low', 'medium', 'high')}),
    ('gemini-3.1-pro-preview', {'label': 'Gemini 3.1 Pro Preview', 'levels': ('low', 'medium', 'high')}),
    ('gemini-3-flash-preview', {'label': 'Gemini 3 Flash Preview', 'levels': ('low', 'medium', 'high')}),
])
THINKING_LEVELS = OrderedDict([
    ('low', 'Low'),
    ('medium', 'Medium'),
    ('high', 'High'),
    ('xhigh', 'Extra High (Hydrogen / Neon)'),
])

READ_TIMEOUT = 120
MAX_MEDIA_BYTES = media_cache.MAX_ASK_MEDIA_BYTES
MAX_ATTACHMENTS_PER_SECTION = 5
ALBUM_TTL = 24 * 60 * 60
ALBUM_QUIET_SECONDS = 1.5
ALBUM_MAX_WAIT_SECONDS = 4.5
ALBUM_MAX_GROUPS = 512
ALBUM_MAX_MEMBERS = 10

SESSION_TTL = 6 * 60 * 60
MAX_SESSION_TURNS = 12
MAX_STORED_TURNS = 2000
MAX_HISTORY_INLINE_B64 = 700_000
MAX_TOTAL_HISTORY_B64 = 2_000_000
_SESSION_FOOTER_RE = re.compile(r'(?:\s*<session id:\s*([A-Za-z0-9_-]{1,32})>)+\s*\Z', re.IGNORECASE)

INSTRUCTIONS = (
    '你是 Telegram 內的 Gemini AI 助理。請根據使用者提供的訊息、引文內容（Quote content）與附加媒體，準確、清楚地回答使用者的問題或完成指令。'
    '若輸入包含標記為 [Quote content] 的段落或引文媒體（Quote media），那些是使用者的引用上下文；'
    '標記為 [User prompt] 的段落與使用者媒體（User media）則是使用者本次傳送的媒體與提問。'
    '請結合引文上下文與使用者輸入作答；除非使用者指定語言，否則以使用者提問所使用的語言回覆（若無文字則預設使用繁體中文）。'
    '回覆將直接顯示於純文字 Telegram 對話框，請保持排版清晰易讀。'
)
WEB_SEARCH_NOTE = '如問題涉及即時資訊、最新動態、外部事實或需要查證，請主動運用 Google Search 連網搜尋以確保資訊準確最新。'

_COMMAND = re.compile(r'^(?ai:/ask(?:@([a-z0-9_]{1,32}))?)(?=\s|$)')
_CLOUD_MEDIA_FILE = re.compile(
    r'(?:photos|documents|videos|video_notes|animations|music|voice|stickers|thumbnails)/[A-Za-z0-9_.-]+'
)

HELP = '請輸入 /ask 加上問題，或附加媒體／回覆引文（支援引文與引文媒體）後輸入 /ask。群組請用 /ask@Bot帳號。'
PROMPT = '請在 10 分鐘內回覆這則提示，輸入你的問題或附上媒體（上限 20 MB）。'
PROCESSING = '思考中…'
EXPIRED = '這則提問提示已失效，請重新輸入 /ask。'
DISABLED = '管理員目前已停用 /ask AI 問答功能。'
BUSY = 'AI 問答忙碌中，請稍後再試。'
NO_KEY = '尚未設定可用的 Gemini API 金鑰，請管理員在後台新增或啟用。'
QUOTA_EXCEEDED = '目前所選 Gemini 模型配額不足或速率受限（HTTP 429）。請管理員在後台切換 /ask 模型（例如 Gemini 4 Hydrogen），或更換已啟用計費配額的金鑰。'
TOO_LARGE = '媒體檔案超過 20 MB 上限（單次連同引文媒體合共上限 20 MB），請傳送較小的檔案。'
UNSUPPORTED_MEDIA = '不支援這個媒體檔案格式；請傳送圖片、PDF、純文字檔、影片或音訊。'
MEDIA_READ_FAILED = '無法讀取附加或引用的媒體檔案，請重新傳送後再試。'
FAILED = '暫時無法取得 Gemini 回應，請稍後再試。'

_TEXT_SUFFIXES = frozenset({
    '.txt', '.md', '.markdown', '.csv', '.tsv', '.json', '.jsonl', '.xml', '.html', '.htm',
    '.yaml', '.yml', '.toml', '.ini', '.cfg', '.conf', '.log', '.py', '.js', '.ts', '.tsx',
    '.jsx', '.css', '.sql', '.sh', '.bash', '.c', '.cpp', '.h', '.hpp', '.go', '.rs', '.java',
    '.kt', '.swift', '.rb', '.php',
})
_TEXT_MIMES = frozenset({
    'application/json', 'application/ld+json', 'application/xml', 'application/javascript',
    'application/x-javascript', 'application/typescript', 'application/x-yaml',
    'application/yaml', 'application/toml', 'application/x-sh', 'application/sql',
})
_GEMINI_IMAGE_MIMES = frozenset({
    'image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/heic', 'image/heif',
})
_GEMINI_AUDIO_MIMES = frozenset({
    'audio/ogg', 'audio/mpeg', 'audio/mp3', 'audio/wav', 'audio/x-wav',
    'audio/flac', 'audio/x-flac', 'audio/mp4', 'audio/x-m4a', 'audio/aac', 'audio/webm',
})
_GEMINI_VIDEO_MIMES = frozenset({
    'video/mp4', 'video/quicktime', 'video/webm', 'video/mpeg', 'video/3gpp',
})
_SUFFIX_MIMES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp',
    '.gif': 'image/gif', '.heic': 'image/heic', '.heif': 'image/heif', '.pdf': 'application/pdf',
    '.mp4': 'video/mp4', '.m4v': 'video/mp4', '.mov': 'video/quicktime', '.webm': 'video/webm',
    '.mpeg': 'video/mpeg', '.mpg': 'video/mpeg', '.3gp': 'video/3gpp',
    '.ogg': 'audio/ogg', '.oga': 'audio/ogg', '.opus': 'audio/ogg', '.mp3': 'audio/mpeg',
    '.wav': 'audio/wav', '.flac': 'audio/flac', '.m4a': 'audio/mp4', '.aac': 'audio/aac',
}

_prompts = OrderedDict()
_album_lock = threading.RLock()
_albums = OrderedDict()


class MediaTooLarge(ValueError):
    pass


class UnsupportedMedia(ValueError):
    pass


class MediaReadError(ValueError):
    pass


class GeminiQuotaError(ValueError):
    pass


def gemini_endpoint(model=DEFAULT_MODEL):
    if model not in ASK_MODELS:
        raise ValueError('Unsupported Gemini model')
    return f'https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent'


def effective_thinking_level(model, level):
    supported = ASK_MODELS.get(model, ASK_MODELS[DEFAULT_MODEL])['levels']
    if level in supported:
        return level
    if level == 'xhigh' and 'high' in supported:
        return 'high'
    return DEFAULT_THINKING_LEVEL if DEFAULT_THINKING_LEVEL in supported else supported[0]


def load_settings(db=None):
    if db is None:
        try:
            with c.db() as connection:
                return load_settings(connection)
        except sqlite3.OperationalError:
            rows = {}
        else:
            rows = {}
    else:
        try:
            rows = dict(db.execute(
                "SELECT key, value FROM settings WHERE key IN ('ask_model', 'ask_thinking_level', 'ask_web_search')"
            ).fetchall())
        except sqlite3.OperationalError:
            rows = {}
    raw_model = json.loads(rows['ask_model']) if 'ask_model' in rows else DEFAULT_MODEL
    model = raw_model if raw_model in ASK_MODELS else DEFAULT_MODEL
    raw_level = json.loads(rows['ask_thinking_level']) if 'ask_thinking_level' in rows else DEFAULT_THINKING_LEVEL
    stored_level = raw_level if raw_level in THINKING_LEVELS else DEFAULT_THINKING_LEVEL
    web_search = json.loads(rows['ask_web_search']) if 'ask_web_search' in rows else DEFAULT_WEB_SEARCH
    if type(web_search) is not bool:
        web_search = DEFAULT_WEB_SEARCH
    return {
        'model': model,
        'model_label': ASK_MODELS[model]['label'],
        'thinking_level': stored_level,
        'effective_thinking_level': effective_thinking_level(model, stored_level),
        'web_search': web_search,
    }


def save_settings(*, model, thinking_level, web_search):
    if model not in ASK_MODELS:
        raise ValueError('Unknown Gemini model')
    if thinking_level not in THINKING_LEVELS:
        raise ValueError('Unknown reasoning level')
    if type(web_search) is not bool:
        raise ValueError('Invalid web search flag')
    c.setting_many({
        'ask_model': model,
        'ask_thinking_level': thinking_level,
        'ask_web_search': web_search,
    })


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS ask_turns (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        chat INTEGER NOT NULL,
        topic INTEGER NOT NULL,
        parent_turn INTEGER REFERENCES ask_turns(id) ON DELETE SET NULL,
        session_id TEXT NOT NULL DEFAULT '',
        user_parts TEXT NOT NULL,
        model_text TEXT NOT NULL,
        created REAL NOT NULL
    )''')
    cols = {row[1] for row in db.execute('PRAGMA table_info(ask_turns)').fetchall()}
    if 'session_id' not in cols:
        db.execute("ALTER TABLE ask_turns ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
    db.execute('''CREATE TABLE IF NOT EXISTS ask_bot_messages (
        chat INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        turn_id INTEGER NOT NULL REFERENCES ask_turns(id) ON DELETE CASCADE,
        created REAL NOT NULL,
        PRIMARY KEY (chat, message_id)
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS ask_turns_created ON ask_turns(created)')


def new_session_id(exclude=''):
    for _ in range(8):
        candidate = secrets.token_hex(4)
        if candidate != exclude:
            return candidate
    return secrets.token_hex(5)


def extract_session_id(text):
    if not isinstance(text, str):
        return ''
    match = _SESSION_FOOTER_RE.search(text)
    return match.group(1) if match else ''


def strip_session_footer(text):
    if not isinstance(text, str):
        return ''
    return _SESSION_FOOTER_RE.sub('', text).strip()


def append_session_footer(text, session_id):
    clean = strip_session_footer(text)
    if not session_id:
        return clean
    return f'{clean}\n\n<session id: {session_id}>'


def command(message):
    return _COMMAND.match(message.get('text') or message.get('caption') or '')


def session_turn_id(chat_id, topic, message_id, db=None, *, now=None):
    if type(chat_id) is not int or topic is None or not _positive_int(message_id):
        return None
    now = time.time() if now is None else now
    if db is None:
        try:
            with c.db() as connection:
                return session_turn_id(chat_id, topic, message_id, connection, now=now)
        except sqlite3.OperationalError:
            return None
    try:
        row = db.execute('''SELECT t.id FROM ask_bot_messages m
                            JOIN ask_turns t ON t.id = m.turn_id
                            WHERE m.chat = ? AND m.message_id = ? AND t.topic = ? AND t.created > ?''',
                         (chat_id, message_id, topic, now - SESSION_TTL)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def session_reply(message, db=None):
    """Return True when message directly replies to/quotes a recorded /ask bot reply without another command."""
    if not isinstance(message, dict) or message.get('forward_origin'):
        return False
    if command(message) or prompt_reply(message):
        return False
    if translation_commands.command(message) or translation_commands.prompt_reply(message):
        return False
    raw = (message.get('text') or message.get('caption') or '').strip()
    if raw.startswith('/'):
        return False
    download = group_download.command(message)
    if download and group_download.command_urls(message, download):
        return False
    if raw and not has_media_field(message):
        urls = c.extract_message_urls(message)
        if len(urls) == 1 and raw == urls[0]:
            return False
    parent = _safe_reply_parent(message)
    if not parent or parent.get('from', {}).get('is_bot') is not True or parent.get('forward_origin'):
        return False
    if parent.get('text') in (PROMPT, translation_commands.PROMPT):
        return False
    if not raw and not has_media_field(message):
        return False
    chat_id = message.get('chat', {}).get('id')
    topic = _topic_id(message)
    return session_turn_id(chat_id, topic, parent.get('message_id'), db=db) is not None


def prompt_reply(message):
    parent = command_reply.local_parent(message)
    if parent.get('text') != PROMPT or parent.get('from', {}).get('is_bot') is not True or parent.get('forward_origin'):
        return False
    if command(message) or translation_commands.command(message):
        return False
    download = group_download.command(message)
    if not download:
        return True
    if download.group().startswith('/'):
        return False
    addressed_here = download[1].lower() == parent['from'].get('username', '').lower()
    return not (addressed_here and group_download.command_urls(message, download))


def is_ask_item(message):
    return bool(message.get('_kind') == 'ask' or command(message) or prompt_reply(message) or session_reply(message))


def eligible(message):
    return translation_commands.eligible(message)


def authorized(message, match, username):
    if not eligible(message):
        return False
    chat = message['chat']
    if prompt_reply(message) or session_reply(message):
        sender_username = message['reply_to_message'].get('from', {}).get('username', '')
        return not sender_username or sender_username.lower() == username().lower()
    if not match:
        return False
    target = match[1]
    if chat['type'] == 'private':
        return target is None or target.lower() == username().lower()
    if chat.get('type') in ('group', 'supergroup') and chat.get('id', 0) < 0:
        if target is not None:
            return target.lower() == username().lower()
        entities = message.get('entities' if message.get('text') else 'caption_entities', [])
        return any(entity.get('type') == 'bot_command' and entity.get('offset') == 0
                   and entity.get('length') == match.end() for entity in entities)
    return False


def _receipt(message, message_id):
    thread = message.get('message_thread_id') if message.get('is_topic_message') else None
    return (message['chat']['id'], thread, _actor(message), message_id)


def _positive_int(value):
    return type(value) is int and 0 < value < 2**63


def _clean_label(value, limit=64):
    cleaned = ''.join(ch for ch in str(value or '') if ch.isprintable() and ch not in '[]\r\n')
    return cleaned[:limit]


def _topic_id(message):
    if not message.get('is_topic_message'):
        return 0
    thread = message.get('message_thread_id')
    return thread if _positive_int(thread) else None


def has_media_field(message):
    return any(key in message for key in (
        'photo', 'document', 'video', 'animation', 'video_note', 'voice', 'audio', 'sticker',
    ))


def extract_attachment(message):
    """Extract a single media descriptor from a Telegram message, if any."""
    if not isinstance(message, dict):
        return None
    photos = message.get('photo')
    if isinstance(photos, list) and photos:
        sizes = [p for p in photos if isinstance(p, dict)
                 and _positive_int(p.get('width')) and _positive_int(p.get('height'))
                 and isinstance(p.get('file_id'), str) and 0 < len(p['file_id']) <= 1024]
        if not sizes:
            raise MediaReadError('Invalid photo descriptor')
        within = [p for p in sizes if _positive_int(p.get('file_size')) and p['file_size'] <= MAX_MEDIA_BYTES]
        best = max(within or sizes, key=lambda p: p['width'] * p['height'])
        return {
            'file_id': best['file_id'],
            'file_size': best.get('file_size', 0) if _positive_int(best.get('file_size')) else 0,
            'declared_mime': 'image/jpeg',
            'filename': 'photo.jpg',
            'kind_label': 'photo',
        }

    sticker = message.get('sticker')
    if isinstance(sticker, dict):
        if sticker.get('is_animated'):
            raise UnsupportedMedia('Animated Lottie stickers are not supported')
        file_id = sticker.get('file_id')
        if not isinstance(file_id, str) or not 0 < len(file_id) <= 1024:
            raise MediaReadError('Invalid sticker descriptor')
        is_video = bool(sticker.get('is_video'))
        return {
            'file_id': file_id,
            'file_size': sticker.get('file_size', 0) if _positive_int(sticker.get('file_size')) else 0,
            'declared_mime': 'video/webm' if is_video else 'image/webp',
            'filename': 'sticker.webm' if is_video else 'sticker.webp',
            'kind_label': 'video sticker' if is_video else 'sticker',
        }

    for field_name, default_mime, default_ext in (
        ('document', '', ''),
        ('video', 'video/mp4', '.mp4'),
        ('animation', 'video/mp4', '.mp4'),
        ('video_note', 'video/mp4', '.mp4'),
        ('voice', 'audio/ogg', '.ogg'),
        ('audio', 'audio/mpeg', '.mp3'),
    ):
        obj = message.get(field_name)
        if not isinstance(obj, dict):
            continue
        file_id = obj.get('file_id')
        if not isinstance(file_id, str) or not 0 < len(file_id) <= 1024:
            raise MediaReadError(f'Invalid {field_name} descriptor')
        raw_name = obj.get('file_name')
        filename = _clean_label(PurePath(raw_name).name, 80) if isinstance(raw_name, str) and raw_name else ''
        if not filename and default_ext:
            filename = field_name + default_ext
        raw_mime = obj.get('mime_type')
        declared_mime = raw_mime.partition(';')[0].strip().lower() if isinstance(raw_mime, str) else ''
        if not declared_mime:
            declared_mime = default_mime
        label = f'{field_name} ({filename})' if filename and field_name == 'document' else field_name
        return {
            'file_id': file_id,
            'file_size': obj.get('file_size', 0) if _positive_int(obj.get('file_size')) else 0,
            'declared_mime': declared_mime,
            'filename': filename,
            'kind_label': label,
        }
    return None


def _album_group_key(message):
    group_id = message.get('media_group_id')
    if not (isinstance(group_id, str) and 0 < len(group_id) <= 128 and group_id.isprintable()):
        return None
    chat = message.get('chat')
    if not isinstance(chat, dict) or type(chat.get('id')) is not int:
        return None
    topic = _topic_id(message)
    if topic is None or not _positive_int(message.get('message_id')):
        return None
    return (chat['id'], topic, group_id)


def observe_album(db, message, now=None):
    """Index incoming media-group items in memory so /ask can include multi-item albums."""
    if not isinstance(message, dict) or message.get('has_protected_content'):
        return
    chat = message.get('chat', {})
    if isinstance(chat, dict) and chat.get('has_protected_content'):
        return
    key = _album_group_key(message)
    if not key or not features.enabled('ask', db):
        return
    now = time.time() if now is None else now
    try:
        spec = extract_attachment(message)
    except ValueError:
        spec = None
    if spec is None:
        return
    with _album_lock:
        _cleanup_albums_locked(now)
        entry = _albums.get(key)
        if entry is None:
            entry = {'created': now, 'last_member': now, 'members': {}}
            _albums[key] = entry
            while len(_albums) > ALBUM_MAX_GROUPS:
                _albums.popitem(last=False)
        else:
            _albums.move_to_end(key)
        if len(entry['members']) < ALBUM_MAX_MEMBERS and message['message_id'] not in entry['members']:
            entry['members'][message['message_id']] = spec
            entry['last_member'] = now


def _cleanup_albums_locked(now):
    cutoff = now - ALBUM_TTL
    expired = [k for k, v in _albums.items() if v['created'] <= cutoff]
    for k in expired:
        _albums.pop(k, None)


def cleanup_albums(now=None):
    with _album_lock:
        _cleanup_albums_locked(time.time() if now is None else now)


def _resolve_attachments(target_message):
    """Return ordered attachment descriptors for a message (expanding observed albums when available)."""
    key = _album_group_key(target_message)
    if key is not None:
        deadline = time.monotonic() + ALBUM_MAX_WAIT_SECONDS
        while True:
            now = time.time()
            with _album_lock:
                entry = _albums.get(key)
                if entry and target_message.get('message_id') in entry['members']:
                    wait = entry['last_member'] + ALBUM_QUIET_SECONDS - now
                    if wait <= 0 or time.monotonic() + wait > deadline:
                        ordered = [entry['members'][mid] for mid in sorted(entry['members'])]
                        return ordered[:MAX_ATTACHMENTS_PER_SECTION]
                else:
                    break
            time.sleep(min(wait, 0.4))
    single = extract_attachment(target_message)
    return [single] if single is not None else []


def detect_gemini_mime(raw, declared_mime='', filename=''):
    """Validate and normalize bytes to a Gemini-supported inlineData MIME type."""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise MediaReadError('Empty media payload')
    data = bytes(raw)
    suffix = PurePath(filename).suffix.lower() if filename else ''
    declared = (declared_mime or '').partition(';')[0].strip().lower()
    if declared in ('image/jpg', 'image/pjpeg'):
        declared = 'image/jpeg'

    magic = media_cache.image_type(data)
    if magic in _GEMINI_IMAGE_MIMES:
        return magic
    if data.startswith(b'%PDF-'):
        return 'application/pdf'
    if data.startswith(b'OggS'):
        return 'audio/ogg'
    if data.startswith(b'fLaC'):
        return 'audio/flac'
    if data.startswith(b'RIFF') and data[8:12] == b'WAVE':
        return 'audio/wav'
    if data.startswith(b'ID3') or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return 'audio/mpeg'
    if data.startswith(b'\x1aE\xdf\xa3'):
        if declared in _GEMINI_AUDIO_MIMES or suffix in ('.ogg', '.oga', '.opus'):
            return 'audio/webm'
        return 'video/webm'
    if len(data) >= 12 and data[4:8] == b'ftyp':
        brand = data[8:12]
        if brand in (b'heic', b'heix', b'hevc', b'heim', b'heis'):
            return 'image/heic'
        if brand in (b'mif1', b'msf1', b'heif'):
            return 'image/heif'
        if brand == b'qt  ':
            return 'video/quicktime'
        if brand in (b'M4A ', b'M4B ') or declared in _GEMINI_AUDIO_MIMES or suffix in ('.m4a', '.aac'):
            return 'audio/mp4'
        if brand in (b'3gp4', b'3gp5', b'3gp6', b'3g2a'):
            return 'video/3gpp'
        return 'video/mp4'

    candidate = declared or _SUFFIX_MIMES.get(suffix, '')
    if candidate in _GEMINI_IMAGE_MIMES:
        return candidate
    if candidate in _GEMINI_AUDIO_MIMES:
        return 'audio/mpeg' if candidate == 'audio/mp3' else (
            'audio/wav' if candidate == 'audio/x-wav' else (
                'audio/flac' if candidate == 'audio/x-flac' else (
                    'audio/mp4' if candidate == 'audio/x-m4a' else candidate)))
    if candidate in _GEMINI_VIDEO_MIMES:
        return candidate

    if (declared.startswith('text/') or declared in _TEXT_MIMES or suffix in _TEXT_SUFFIXES):
        if b'\x00' not in data:
            try:
                data.decode('utf-8')
            except UnicodeDecodeError:
                pass
            else:
                return 'text/plain'

    raise UnsupportedMedia('Unsupported media format')


def _local_media(path, size):
    conn = c.UnixHTTP(c.SECRET_SOCKET, timeout=15)
    try:
        conn.request('POST', '/ask/media', json.dumps({'path': path, 'size': size}),
                     {'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status != 200:
            raise MediaReadError('Local media unavailable')
        return response.read(size + 1)
    finally:
        conn.close()


def fetch_media(spec, telegram, token, *, budget_remaining):
    known_size = spec.get('file_size', 0)
    if known_size > MAX_MEDIA_BYTES or (known_size and known_size > budget_remaining):
        raise MediaTooLarge()
    local = limits.local_api_enabled()
    if local:
        storage.check(download=True)
    result = telegram('getFile', {'file_id': spec['file_id']})
    actual_size = result.get('file_size')
    if not _positive_int(actual_size):
        actual_size = known_size
    if not _positive_int(actual_size):
        raise MediaReadError('Unknown media file size')
    if known_size and actual_size != known_size:
        raise MediaReadError('Mismatched media file size')
    if actual_size > MAX_MEDIA_BYTES or actual_size > budget_remaining:
        raise MediaTooLarge()
    path = result.get('file_path')
    if not isinstance(path, str) or not path:
        raise MediaReadError('Missing Telegram file path')
    if local:
        data = _local_media(path, actual_size)
    else:
        if (not _CLOUD_MEDIA_FILE.fullmatch(path) or path.endswith(('/.', '/..'))
                or '..' in PurePath(path).parts):
            raise MediaReadError('Unexpected Telegram file path')
        try:
            bot_token = token() if callable(token) else token
        except AttributeError:
            bot_token = ''
        if not bot_token:
            bot_token = c.rpc(c.SECRET_SOCKET, '/telegram').get('token', '')
        if not bot_token:
            raise MediaReadError('Bot token unavailable')
        with requests.get(f'https://api.telegram.org/file/bot{bot_token}/{path}', stream=True,
                          timeout=(5, 30), allow_redirects=False) as response:
            if response.status_code != 200:
                raise MediaReadError('Cloud media unavailable')
            data = response.raw.read(actual_size + 1)
    if len(data) != actual_size:
        raise MediaReadError('Unexpected media byte length')
    mime = detect_gemini_mime(data, spec.get('declared_mime', ''), spec.get('filename', ''))
    return {
        'mime': mime,
        'b64': base64.b64encode(data).decode('ascii'),
        'size': actual_size,
        'label': f'{spec.get("kind_label", "media")} ({mime})',
    }


def _safe_reply_parent(message):
    """Return an unprotected same-chat reply parent, excluding forum topic root service messages."""
    parent = command_reply.local_parent(message)
    if not parent:
        return {}
    if 'forum_topic_created' in parent:
        return {}
    chat = message.get('chat', {})
    source_chat = parent.get('chat', chat)
    if (chat.get('has_protected_content') or parent.get('has_protected_content')
            or (isinstance(source_chat, dict) and source_chat.get('has_protected_content'))):
        return {}
    if message.get('is_topic_message') or parent.get('is_topic_message'):
        if (message.get('is_topic_message') is not True or parent.get('is_topic_message') is not True
                or message.get('message_thread_id') != parent.get('message_thread_id')):
            return {}
    return parent


def build_parts(*, user_text='', user_media=(), quoted_text='', quoted_media=()):
    """Build structured Gemini generateContent parts labeling quote content vs user prompt."""
    user_text = (user_text or '').strip()
    quoted_text = (quoted_text or '').strip()
    user_media = list(user_media)
    quoted_media = list(quoted_media)
    has_quote = bool(quoted_text or quoted_media)
    parts = []

    if has_quote:
        quote_header = '[Quote content]'
        if quoted_text:
            quote_header += f'\nQuoted message:\n{quoted_text}'
        else:
            quote_header += '\n(Quoted media without text)'
        parts.append({'text': quote_header})
        for index, item in enumerate(quoted_media, 1):
            parts.append({'text': f'[Quote media {index}/{len(quoted_media)}: {item["label"]}]'})
            parts.append({'inlineData': {'mimeType': item['mime'], 'data': item['b64']}})

        if user_text:
            prompt_body = user_text
        elif user_media:
            prompt_body = 'Please analyze the user media together with the quoted content above.'
        else:
            prompt_body = 'Please respond to or analyze the quoted content above.'
        parts.append({'text': f'[User prompt]\n{prompt_body}'})
        for index, item in enumerate(user_media, 1):
            parts.append({'text': f'[User media {index}/{len(user_media)}: {item["label"]}]'})
            parts.append({'inlineData': {'mimeType': item['mime'], 'data': item['b64']}})
        return parts

    if user_media:
        prompt_body = user_text or 'Please analyze or describe the uploaded media.'
        parts.append({'text': f'[User prompt]\n{prompt_body}'})
        for index, item in enumerate(user_media, 1):
            parts.append({'text': f'[User media {index}/{len(user_media)}: {item["label"]}]'})
            parts.append({'inlineData': {'mimeType': item['mime'], 'data': item['b64']}})
        return parts

    if not user_text:
        raise ValueError('Prompt is empty')
    return [{'text': user_text}]


def _compact_parts_for_storage(parts):
    compacted = []
    for part in parts:
        if 'inlineData' in part:
            inline = part['inlineData']
            data = inline.get('data', '')
            mime = inline.get('mimeType', 'application/octet-stream')
            if isinstance(data, str) and 0 < len(data) <= MAX_HISTORY_INLINE_B64:
                compacted.append({'inlineData': {'mimeType': mime, 'data': data}})
            else:
                compacted.append({'text': f'[Previously attached media ({mime}) omitted from history due to size]'})
        elif isinstance(part.get('text'), str):
            compacted.append({'text': part['text'][:32000]})
    return compacted or [{'text': '(Attachment)'}]


def load_session_history(chat_id, topic, leaf_turn_id, *, now=None, include_session_id=False):
    """Reconstruct ordered Gemini contents [{'role': 'user', ...}, {'role': 'model', ...}] up to leaf_turn_id."""
    empty = ([], '') if include_session_id else []
    if not _positive_int(leaf_turn_id):
        return empty
    now = time.time() if now is None else now
    cutoff = now - SESSION_TTL
    turns = []
    current_id = leaf_turn_id
    seen = set()
    resolved_session_id = ''
    oldest_turn_id = leaf_turn_id
    try:
        with c.db() as db:
            initialize(db)
            while current_id and current_id not in seen and len(turns) < MAX_SESSION_TURNS:
                seen.add(current_id)
                row = db.execute('''SELECT id, parent_turn, session_id, user_parts, model_text, created
                                    FROM ask_turns WHERE id = ? AND chat = ? AND topic = ?''',
                                 (current_id, chat_id, topic)).fetchone()
                if not row or row['created'] <= cutoff:
                    break
                try:
                    uparts = json.loads(row['user_parts'])
                except ValueError:
                    break
                if not isinstance(uparts, list) or not uparts or not isinstance(row['model_text'], str):
                    break
                oldest_turn_id = row['id']
                if not resolved_session_id and isinstance(row['session_id'], str) and row['session_id']:
                    resolved_session_id = row['session_id']
                turns.append((uparts, strip_session_footer(row['model_text']) or row['model_text']))
                current_id = row['parent_turn']
    except sqlite3.OperationalError:
        return empty

    if not turns:
        return empty

    if not resolved_session_id:
        resolved_session_id = f'{oldest_turn_id:08x}'

    # Budget inline base64 newest-first so the most recent turns retain full visual memory.
    remaining_b64 = MAX_TOTAL_HISTORY_B64
    processed_newest_first = []
    for uparts, mtext in turns:
        cleaned_parts = []
        for part in uparts:
            if 'inlineData' in part and isinstance(part['inlineData'], dict):
                b64 = part['inlineData'].get('data', '')
                mime = part['inlineData'].get('mimeType', 'application/octet-stream')
                if isinstance(b64, str) and len(b64) <= remaining_b64:
                    remaining_b64 -= len(b64)
                    cleaned_parts.append({'inlineData': {'mimeType': mime, 'data': b64}})
                else:
                    cleaned_parts.append({'text': f'[Earlier attached media ({mime})]' })
            elif isinstance(part.get('text'), str):
                cleaned_parts.append({'text': part['text']})
        processed_newest_first.append((cleaned_parts or [{'text': '(Message)'}], mtext))

    contents = []
    for uparts, mtext in reversed(processed_newest_first):
        contents.append({'role': 'user', 'parts': uparts})
        contents.append({'role': 'model', 'parts': [{'text': mtext}]})
    return (contents, resolved_session_id) if include_session_id else contents


def record_turn(chat_id, topic, parent_turn_id, user_parts, model_text, bot_message_ids, *,
                session_id='', seed_turn=None, seed_message_id=None):
    valid_ids = [mid for mid in (bot_message_ids or ()) if _positive_int(mid)]
    clean_model_text = strip_session_footer(model_text)
    if type(chat_id) is not int or topic is None or not clean_model_text or not valid_ids:
        return None
    stored_parts = json.dumps(_compact_parts_for_storage(user_parts), ensure_ascii=False)
    sid = session_id or new_session_id()
    now = time.time()

    def write(db):
        initialize(db)
        actual_parent = parent_turn_id
        if actual_parent is None and seed_turn is not None:
            seed_user, seed_model = seed_turn
            clean_seed_model = strip_session_footer(seed_model) or seed_model
            cur = db.execute(
                'INSERT INTO ask_turns(chat, topic, parent_turn, session_id, user_parts, model_text, created) VALUES (?,?,?,?,?,?,?)',
                (chat_id, topic, None, sid, json.dumps([{'text': seed_user}], ensure_ascii=False), clean_seed_model[:32000], now - 1),
            )
            actual_parent = cur.lastrowid
            if _positive_int(seed_message_id):
                db.execute(
                    'INSERT OR REPLACE INTO ask_bot_messages(chat, message_id, turn_id, created) VALUES (?,?,?,?)',
                    (chat_id, seed_message_id, actual_parent, now - 1),
                )
        cur = db.execute(
            'INSERT INTO ask_turns(chat, topic, parent_turn, session_id, user_parts, model_text, created) VALUES (?,?,?,?,?,?,?)',
            (chat_id, topic, actual_parent, sid, stored_parts, clean_model_text[:64000], now),
        )
        turn_id = cur.lastrowid
        db.executemany(
            'INSERT OR REPLACE INTO ask_bot_messages(chat, message_id, turn_id, created) VALUES (?,?,?,?)',
            [(chat_id, mid, turn_id, now) for mid in valid_ids],
        )
        return turn_id

    try:
        return c.retry_write(write)
    except Exception:
        logging.getLogger(__name__).warning('Could not persist /ask conversation turn')
        return None


def cleanup_sessions(now=None):
    now = time.time() if now is None else now
    cutoff = now - SESSION_TTL
    try:
        with c.db() as db:
            initialize(db)
            db.execute('DELETE FROM ask_turns WHERE created <= ?', (cutoff,))
            db.execute('''DELETE FROM ask_turns WHERE id IN (
                SELECT id FROM ask_turns ORDER BY id DESC LIMIT -1 OFFSET ?
            )''', (MAX_STORED_TURNS,))
    except sqlite3.OperationalError:
        pass


def gemini_payload(parts, *, instructions=INSTRUCTIONS, thinking_level=DEFAULT_THINKING_LEVEL,
                   web_search=DEFAULT_WEB_SEARCH, model=DEFAULT_MODEL, history_contents=()):
    if not isinstance(parts, list) or not parts:
        raise ValueError('Gemini parts required')
    level = effective_thinking_level(model, thinking_level)
    system_text = instructions + (WEB_SEARCH_NOTE if web_search else '')
    body = {
        'systemInstruction': {'parts': [{'text': system_text}]},
        'contents': [*list(history_contents), {'role': 'user', 'parts': parts}],
        'generationConfig': {
            'thinkingConfig': {'thinkingLevel': level, 'includeThoughts': False},
            'maxOutputTokens': 8192,
        },
    }
    if web_search:
        body['tools'] = [{'googleSearch': {}}]
    return body


def request_gemini_answer_with_meta(gemini_keys, payload, *, model=DEFAULT_MODEL, read_timeout=READ_TIMEOUT):
    if not gemini_keys:
        raise ValueError('No available Gemini API key')
    endpoint = gemini_endpoint(model)
    try:
        result = translation_commands._post_with_keys(
            endpoint,
            gemini_keys,
            payload,
            lambda key: {'x-goog-api-key': key},
            'Gemini',
            read_timeout=read_timeout,
        )
    except ValueError as exc:
        if str(exc) == 'No available Gemini translation key':
            raise GeminiQuotaError('Gemini quota or rate limit exceeded') from None
        raise
    candidates = result.get('candidates')
    if not isinstance(candidates, list) or not candidates:
        raise ValueError('Gemini response incomplete')
    candidate = candidates[0]
    finish_reason = candidate.get('finishReason')
    if finish_reason and finish_reason not in ('STOP', 'MAX_TOKENS'):
        raise ValueError('Gemini response incomplete')
    chunks = []
    for part in candidate.get('content', {}).get('parts', []):
        if part.get('thought') is True:
            continue
        text = part.get('text')
        if isinstance(text, str):
            chunks.append(text)
    output = ''.join(chunks).strip()
    if not output:
        raise ValueError('Gemini response empty')
    grounding = candidate.get('groundingMetadata') if isinstance(candidate.get('groundingMetadata'), dict) else {}
    queries = [q for q in (grounding.get('webSearchQueries') or []) if isinstance(q, str) and q.strip()]
    return output, {'search_queries': queries[:5], 'source_count': len(grounding.get('groundingChunks') or [])}


def request_gemini_answer(gemini_keys, payload, *, model=DEFAULT_MODEL, read_timeout=READ_TIMEOUT):
    output, _ = request_gemini_answer_with_meta(gemini_keys, payload, model=model, read_timeout=read_timeout)
    return output


def ask_gemini(gemini_keys, *, user_text='', user_media=(), quoted_text='', quoted_media=(),
               history_contents=(), model=None, thinking_level=None, web_search=None,
               read_timeout=READ_TIMEOUT, with_meta=False, return_parts=False):
    cfg = load_settings()
    chosen_model = model if model is not None else cfg['model']
    chosen_level = thinking_level if thinking_level is not None else cfg['thinking_level']
    chosen_search = cfg['web_search'] if web_search is None else bool(web_search)
    parts = build_parts(
        user_text=user_text,
        user_media=user_media,
        quoted_text=quoted_text,
        quoted_media=quoted_media,
    )
    payload = gemini_payload(
        parts,
        thinking_level=chosen_level,
        web_search=chosen_search,
        model=chosen_model,
        history_contents=history_contents,
    )
    if with_meta:
        out, meta = request_gemini_answer_with_meta(gemini_keys, payload, model=chosen_model, read_timeout=read_timeout)
        return (out, meta, parts) if return_parts else (out, meta)
    out = request_gemini_answer(gemini_keys, payload, model=chosen_model, read_timeout=read_timeout)
    return (out, parts) if return_parts else out


def _send_result(result, telegram, reply, status_id):
    sent_ids = []
    for chunk in reply_chunks(result):
        output = {'text': chunk, 'link_preview_options': {'is_disabled': True}}
        if status_id is None:
            sent = telegram('sendMessage', {**reply, **output})
            if isinstance(sent, dict) and _positive_int(sent.get('message_id')):
                sent_ids.append(sent['message_id'])
        else:
            if chunk != PROCESSING:
                try:
                    telegram('editMessageText', {'chat_id': reply['chat_id'], 'message_id': status_id, **output})
                except Exception as error:
                    if getattr(error, 'code', None) != 400:
                        raise
                    sent = telegram('sendMessage', {**reply, **output})
                    if isinstance(sent, dict) and _positive_int(sent.get('message_id')):
                        sent_ids.append(sent['message_id'])
                else:
                    if _positive_int(status_id):
                        sent_ids.append(status_id)
            status_id = None
    return sent_ids


def _group_bare_command_allowed(message, telegram):
    chat_id = message['chat']['id']
    if chat_id in c.get_setting('translation_groups', []):
        return True
    scope = {'type': 'chat', 'chat_id': chat_id}
    if bot_ui.is_owner(_actor(message)):
        scope.update(type='chat_member', user_id=_actor(message))
    commands = telegram('getMyCommands', {'scope': scope})
    return any(item.get('command') in ('ask', 'translate') for item in commands)


def _is_own_bot_reply(parent, bot_username):
    if not parent or parent.get('from', {}).get('is_bot') is not True or parent.get('forward_origin'):
        return False
    if parent.get('text') in (PROMPT, translation_commands.PROMPT):
        return False
    sender_name = parent.get('from', {}).get('username', '')
    if not sender_name:
        return True
    if bot_username is None:
        return True
    expected = bot_username() if callable(bot_username) else bot_username
    return isinstance(expected, str) and expected.lower() == sender_name.lower()


def handle(message, telegram, token, reply, *, bot_username=None, admitted=True, busy=False):
    if not c.get_setting('enabled', False) or not eligible(message):
        return False
    match = command(message)
    responding = prompt_reply(message)
    continuing_direct = False if (match or responding) else session_reply(message)
    if not match and not responding and not continuing_direct and message.get('_kind') != 'ask':
        return False
    if match and message['chat']['type'] in ('group', 'supergroup') and match[1] is None:
        if not _group_bare_command_allowed(message, telegram):
            return False
    if not admitted or not features.enabled('ask'):
        telegram('sendMessage', {**reply, 'text': DISABLED})
        return True
    if busy:
        telegram('sendMessage', {**reply, 'text': BUSY})
        return True
    if responding:
        receipt = _receipt(message, message['reply_to_message'].get('message_id'))
        if _prompts.pop(receipt, 0) <= time.monotonic():
            telegram('sendMessage', {**reply, 'text': EXPIRED})
            return True
        match = None

    raw_user = message.get('text') or message.get('caption') or ''
    user_text = raw_user[match.end():].strip() if match else raw_user.strip()

    chat_id = message['chat']['id']
    topic = _topic_id(message)
    if topic is None:
        topic = 0

    quoted_text = ''
    parent = {} if responding else _safe_reply_parent(message)
    quote = {} if responding else message.get('quote')
    q_text = command_reply.quote_text(quote).strip() if isinstance(quote, dict) else ''
    is_manual_quote = isinstance(quote, dict) and quote.get('is_manual') is True

    parent_turn_id = None
    history_contents = []
    seed_turn = None
    seed_message_id = None
    continuing_session = False
    active_session_id = ''
    expired_session_id = ''

    if parent:
        parent_mid = parent.get('message_id')
        parent_turn_id = session_turn_id(chat_id, topic, parent_mid)
        if parent_turn_id is not None:
            history_contents, active_session_id = load_session_history(
                chat_id, topic, parent_turn_id, include_session_id=True
            )
            continuing_session = bool(history_contents)
        elif match and _is_own_bot_reply(parent, bot_username):
            raw_prior = (parent.get('text') or parent.get('caption') or '').strip()
            expired_session_id = extract_session_id(raw_prior)
            prior_bot_text = strip_session_footer(raw_prior)
            if prior_bot_text:
                seed_turn = ('(Earlier prompt)', prior_bot_text)
                seed_message_id = parent_mid
                history_contents = [
                    {'role': 'user', 'parts': [{'text': '(Earlier prompt)'}]},
                    {'role': 'model', 'parts': [{'text': prior_bot_text}]},
                ]
                continuing_session = True

    if continuing_session:
        # The full assistant message is already in history_contents; only pass a quoted excerpt if manually highlighted.
        if is_manual_quote and q_text:
            quoted_text = strip_session_footer(q_text) or q_text
    else:
        if parent:
            p_text = strip_session_footer((parent.get('text') or parent.get('caption') or '').strip())
            clean_q = strip_session_footer(q_text) or q_text
            quoted_text = clean_q if (is_manual_quote and clean_q) else (p_text or clean_q)
        elif q_text:
            quoted_text = strip_session_footer(q_text) or q_text

    try:
        quoted_specs = [] if continuing_session else (_resolve_attachments(parent) if parent else [])
        user_specs = _resolve_attachments(message)
    except UnsupportedMedia:
        telegram('sendMessage', {**reply, 'text': UNSUPPORTED_MEDIA})
        return True
    except MediaTooLarge:
        telegram('sendMessage', {**reply, 'text': TOO_LARGE})
        return True
    except MediaReadError:
        telegram('sendMessage', {**reply, 'text': MEDIA_READ_FAILED})
        return True

    if not user_text and not user_specs and not quoted_text and not quoted_specs:
        if (not responding and not continuing_session and not message.get('reply_to_message')
                and 'quote' not in message and not message.get('external_reply')
                and not has_media_field(message) and message.get('text')):
            sent = telegram('sendMessage', {**reply, 'text': PROMPT, 'reply_markup': {
                'force_reply': True, 'selective': True, 'input_field_placeholder': '輸入問題或附上媒體'}})
            _prompts[_receipt(message, sent['message_id'])] = time.monotonic() + 600
            if len(_prompts) > 128:
                _prompts.popitem(last=False)
            return True
        telegram('sendMessage', {**reply, 'text': HELP})
        return True

    for spec in (*quoted_specs, *user_specs):
        if spec.get('file_size', 0) > MAX_MEDIA_BYTES:
            telegram('sendMessage', {**reply, 'text': TOO_LARGE})
            return True

    status_id = telegram('sendMessage', {**reply, 'text': PROCESSING})['message_id']
    succeeded = False
    current_user_parts = None
    try:
        key_bundle = c.rpc(c.SECRET_SOCKET, '/translation/keys')
        gemini_keys = key_bundle.get('gemini_keys', [])
        if not gemini_keys:
            result = NO_KEY
        else:
            budget = MAX_MEDIA_BYTES
            quoted_media = []
            for spec in quoted_specs:
                if not eligible(message):
                    return True
                loaded = fetch_media(spec, telegram, token, budget_remaining=budget)
                budget -= loaded['size']
                quoted_media.append(loaded)
            user_media = []
            for spec in user_specs:
                if not eligible(message):
                    return True
                loaded = fetch_media(spec, telegram, token, budget_remaining=budget)
                budget -= loaded['size']
                user_media.append(loaded)
            result, current_user_parts = ask_gemini(
                gemini_keys,
                user_text=user_text,
                user_media=user_media,
                quoted_text=quoted_text,
                quoted_media=quoted_media,
                history_contents=history_contents,
                return_parts=True,
            )
            succeeded = True
    except MediaTooLarge:
        result = TOO_LARGE
    except UnsupportedMedia:
        result = UNSUPPORTED_MEDIA
    except MediaReadError:
        result = MEDIA_READ_FAILED
    except GeminiQuotaError:
        result = QUOTA_EXCEEDED
    except Exception:
        logging.getLogger(__name__).warning('Telegram /ask Gemini request failed')
        result = FAILED

    session_id = active_session_id or (new_session_id(exclude=expired_session_id) if succeeded else '')
    clean_answer = strip_session_footer(result) if succeeded else result
    rendered = append_session_footer(clean_answer, session_id) if succeeded else result
    sent_ids = _send_result(rendered, telegram, reply, status_id)
    if succeeded and current_user_parts and sent_ids:
        record_turn(
            chat_id,
            topic,
            parent_turn_id,
            current_user_parts,
            clean_answer,
            sent_ids,
            session_id=session_id,
            seed_turn=seed_turn,
            seed_message_id=seed_message_id,
        )
    return True
