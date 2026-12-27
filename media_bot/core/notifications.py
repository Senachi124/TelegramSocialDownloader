"""Owner alerts with a durable, content-free send checkpoint and rich live debug details."""
from collections import Counter
from datetime import datetime
import json
import logging
import re
import shutil
import threading
import time
from zoneinfo import ZoneInfo

from .. import core as c
from . import error_log
from ..platforms.instagram.limit_messages import describe as instagram_limit_message

INTERVAL = 5
RESERVE = 5 * 1024 ** 3
HEALTH_DELAY = 120
HKT = ZoneInfo('Asia/Hong_Kong')
MAX_ALERT_CHARS = 3800
MAX_CONTEXT = 64
CONTEXT_TTL = 3600
_SENSITIVE_KEY = re.compile(r'(cookie|token|secret|password|passwd|auth|session|header|csrf|api[_-]?key|credential)', re.I)

WAKE = threading.Event()
_CONTEXT_LOCK = threading.Lock()
_CONTEXT = {}

PLATFORMS = ('instagram', 'threads', 'tiktok', 'twitter', 'youtube', 'bilibili', 'batch')
REASONS = {
    'account': ('cookie', 'login', '登入', '帳號', 'account'),
    'storage': ('storage', 'disk', 'ssd', '空間', '磁碟', '暫存'),
    'rate_limit': ('rate limit', '429', 'cooldown', '限流', '配額'),
    'size_limit': ('oversize', 'too large', '上限', '過大'),
    'unavailable': ('unavailable', 'not found', 'deleted', '找不到', '不存在', '無法觀看'),
    'access': ('forbidden', '403', '拒絕', '權限'),
    'network': ('timeout', 'network', '連線', '逾時'),
    'format': ('unsupported', 'format', '格式', '不支援'),
}
MESSAGES = {
    'ig_scan_limit': instagram_limit_message('local_request_budget', 'en') + '.',
    'account': 'The download account requires attention. Check its login and cookies.',
    'storage': 'The storage check failed or free space is low.',
    'rate_limit': 'The platform is limiting requests.',
    'size_limit': 'The media exceeds the configured size limit.',
    'unavailable': 'The source content is unavailable.',
    'access': 'The platform denied access.',
    'network': 'The platform connection failed or timed out.',
    'format': 'The downloader could not process this format.',
    'uncertain': 'Telegram delivery could not be confirmed. Check before retrying.',
    'failed': 'The download could not be completed.',
    'paused': 'Processing paused and requires attention.',
    'partial': 'Part of the request could not be completed.',
    'user': 'A new user registered with the bot.',
    'telegram': 'Telegram polling has been unhealthy for two minutes.',
    'storage_health': 'Available storage has been low for two minutes.',
    'recovered': 'The service has recovered.',
    'previous': 'An earlier operation requires attention.',
}


def safe_reason(message, state='failed', uncertain=False):
    if uncertain:
        return MESSAGES['uncertain']
    text = str(message or '').lower()
    code = next((code for code, words in REASONS.items() if any(w in text for w in words)), state)
    return MESSAGES.get(code, MESSAGES['failed'])


def _clean_text(value, limit=240):
    text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]+', ' ', str(value or '')).strip()
    if len(text) > limit:
        return text[:limit - 1] + '…'
    return text


def _sanitize_diagnostic(data):
    if not isinstance(data, dict):
        return {}
    clean = {}
    for key, value in list(data.items())[:16]:
        name = _clean_text(key, 48)
        if not name or _SENSITIVE_KEY.search(name):
            continue
        if isinstance(value, bool):
            clean[name] = value
        elif isinstance(value, (int, float)):
            clean[name] = value
        elif isinstance(value, str) and value.strip():
            clean[name] = _clean_text(value, 160)
        elif isinstance(value, list):
            scalars = [_clean_text(v, 40) for v in value[:8] if isinstance(v, (str, int, float, bool))]
            if scalars:
                clean[name] = scalars
    return clean


def _prune_context_locked(now=None):
    now = time.monotonic() if now is None else now
    expired = [k for k, v in _CONTEXT.items() if now - v.get('_recorded', 0) > CONTEXT_TTL]
    for key in expired:
        _CONTEXT.pop(key, None)
    while len(_CONTEXT) > MAX_CONTEXT:
        oldest = next(iter(_CONTEXT))
        _CONTEXT.pop(oldest, None)


def clear_context(job_id=None):
    with _CONTEXT_LOCK:
        if job_id is None:
            _CONTEXT.clear()
        else:
            _CONTEXT.pop(job_id, None)


def record_context(job, *, stage='', credential=None, result=None, error=None, item=None, message=''):
    """Record a sanitized, credential-free in-memory debug snapshot for an owner alert."""
    if not isinstance(job, dict) or not job.get('id'):
        return
    job_id = str(job['id'])
    now = time.monotonic()
    entry = {
        '_recorded': now,
        'id': job_id,
        'platform': _clean_text(job.get('platform', ''), 32),
        'mode': _clean_text(job.get('mode', ''), 32),
        'url': _clean_text(job.get('url', ''), 500),
        'chat': job.get('chat'),
        'group_chat_id': job.get('group_chat_id'),
        'message_thread_id': job.get('message_thread_id'),
        'account_id': _clean_text(job.get('account_id', ''), 64),
        'browser_profile': _clean_text(job.get('browser_profile', ''), 64),
        'preferences': job.get('preferences') or '{}',
        'stage': _clean_text(stage, 32),
        'message': _clean_text(message or job.get('message', ''), 320),
    }
    if credential is None and stage in ('download', 'batch') and result is not None:
        entry['auth_method'] = 'anonymous'
    elif isinstance(credential, dict):
        if credential.get('id'):
            entry['account_id'] = _clean_text(credential['id'], 64)
        if credential.get('browser_profile'):
            entry['browser_profile'] = _clean_text(credential['browser_profile'], 64)
            entry['auth_method'] = 'browser'
        elif credential.get('cookies'):
            entry['auth_method'] = 'cookies'
        elif credential.get('public'):
            entry['auth_method'] = 'anonymous'
    if isinstance(result, dict):
        http_errors = [x for x in (result.get('http_errors') or [])[:10] if type(x) is int]
        entry['result'] = {
            'code': result.get('code') if type(result.get('code')) is int else None,
            'failure': _clean_text(result.get('failure', ''), 64),
            'wait_reason': _clean_text(result.get('wait_reason', ''), 64),
            'auth_required': bool(result.get('auth_required')),
            'cookie_used': result.get('cookie_used') if isinstance(result.get('cookie_used'), bool) else None,
            'login_verified': result.get('login_verified') if isinstance(result.get('login_verified'), bool) else None,
            'http_errors': http_errors,
            'requests': result.get('requests') if type(result.get('requests')) is int else None,
            'media_attempts': result.get('media_attempts') if type(result.get('media_attempts')) is int else None,
            'files_count': len(result.get('files') or []) if isinstance(result.get('files'), list) else None,
            'partial': bool(result.get('partial')),
            'no_media': bool(result.get('no_media')),
            'oversize': bool(result.get('oversize')),
            'instagram_diagnostic': _sanitize_diagnostic(result.get('instagram_diagnostic')),
            'profile_diagnostic': _sanitize_diagnostic(result.get('profile_diagnostic')),
        }
    if error is not None:
        err_info = {'type': type(error).__name__}
        if type(getattr(error, 'code', None)) is int:
            err_info['code'] = error.code
        if type(getattr(error, 'http_status', None)) is int:
            err_info['http_status'] = error.http_status
        entry['error'] = err_info
    if isinstance(item, dict):
        entry['item'] = {
            'position': item.get('position'),
            'platform': _clean_text(item.get('platform', ''), 32),
            'mode': _clean_text(item.get('mode', ''), 32),
            'url': _clean_text(item.get('url') or item.get('original_url', ''), 500),
            'error': _clean_text(item.get('error', ''), 240),
        }
    with _CONTEXT_LOCK:
        _prune_context_locked(now)
        existing = _CONTEXT.get(job_id)
        if existing:
            items = list(existing.get('items') or [])
            if entry.get('item'):
                items.append(entry['item'])
                entry['items'] = items[-8:]
            elif items:
                entry['items'] = items
            if not entry.get('result') and existing.get('result'):
                entry['result'] = existing['result']
            if not entry.get('account_id') and existing.get('account_id'):
                entry['account_id'] = existing['account_id']
            if not entry.get('browser_profile') and existing.get('browser_profile'):
                entry['browser_profile'] = existing['browser_profile']
            if not entry.get('auth_method') and existing.get('auth_method'):
                entry['auth_method'] = existing['auth_method']
        elif entry.get('item'):
            entry['items'] = [entry['item']]
        _CONTEXT[job_id] = entry
    WAKE.set()


def _migrate_pending_push_alerts(db):
    if not db.execute("SELECT 1 FROM admin_alert_queue WHERE state='pending' AND platform='push' LIMIT 1").fetchone():
        return
    # Previous releases stored a provider health key in the same transaction
    # as the unscoped alert. Keep attempted notification checkpoints intact.
    has_takaneko = db.execute("SELECT 1 FROM settings WHERE key='push_health.takaneko'").fetchone()
    if has_takaneko:
        other = db.execute("""SELECT 1 FROM settings WHERE key GLOB 'push_health.*'
                              AND key!='push_health.takaneko' LIMIT 1""").fetchone()
        if other:
            db.execute("DELETE FROM admin_alert_queue WHERE state='pending' AND platform='push' AND reason='uncertain'")
        else:
            db.execute("DELETE FROM admin_alert_queue WHERE state='pending' AND platform='push'")
    db.execute("UPDATE admin_alert_queue SET platform='push_provider' WHERE state='pending' AND platform='push'")


def initialize():
    # Build a CASE expression from fixed, trusted literals. Triggers also run
    # on connections opened outside Python. Never copy raw error text or URLs
    # into admin_alert_queue or admin_errors.
    scan_limit = instagram_limit_message('local_request_budget').replace("'", "''")
    partial_scan_limit = ' OR '.join(
        f"instr(NEW.message,'{prefix}{scan_limit}')=1"
        for prefix in ('部分下載成功，已傳送可用內容。', '沒有可傳送的媒體。'))
    conditions = [f"WHEN NEW.platform='instagram' AND (NEW.message='{scan_limit}' OR "
                  f"(NEW.state='partial' AND ({partial_scan_limit}))) THEN 'ig_scan_limit'"]
    for code, words in REASONS.items():
        predicates = ' OR '.join(f"instr(lower(NEW.message),'{word}')>0" for word in words)
        conditions.append(f"WHEN {predicates} THEN '{code}'")
    reason = "CASE WHEN EXISTS(SELECT 1 FROM files WHERE job=NEW.id AND state='uncertain') THEN 'uncertain' " + ' '.join(conditions) + ' ELSE NEW.state END'
    platform = "CASE WHEN NEW.platform IN ('instagram','threads','tiktok','twitter','youtube','bilibili') THEN NEW.platform ELSE 'batch' END"
    # These fixed conditions must precede the general "access denied" match.
    uncertain = "EXISTS(SELECT 1 FROM files WHERE job=NEW.id AND state='uncertain')"
    rejected = "NEW.message='Telegram 拒絕傳送，檔案保留待重試'"
    diagnostic_source = f"CASE WHEN {uncertain} OR {rejected} THEN 'download_telegram' ELSE {platform} END"
    send_cases = ' '.join(f"WHEN '{message}' THEN '{code}'" for code, message in error_log.DOWNLOAD_SEND_MESSAGES.items())
    uncertain_reason = f"CASE NEW.message {send_cases} ELSE 'download_receipt' END"
    diagnostic_reason = (f"CASE WHEN {uncertain} THEN {uncertain_reason} WHEN {rejected} THEN 'send_rejected' "
                         + ' '.join(conditions) + ' ELSE NEW.state END')
    diagnostic = ("INSERT INTO admin_errors(observed,source,reason) "
                  f"VALUES (strftime('%s','now'),{diagnostic_source},{diagnostic_reason});")
    with c.db() as db:
        db.executescript(f"""
            BEGIN IMMEDIATE;
            {error_log.SCHEMA}
            CREATE TABLE IF NOT EXISTS admin_alert_queue(
              id INTEGER PRIMARY KEY, reason TEXT NOT NULL, platform TEXT NOT NULL DEFAULT '',
              state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
              next_attempt REAL NOT NULL DEFAULT 0, job_id TEXT NOT NULL DEFAULT '');
            CREATE INDEX IF NOT EXISTS admin_alert_due ON admin_alert_queue(state,next_attempt,id);
            CREATE TABLE IF NOT EXISTS admin_alert_health(
              name TEXT PRIMARY KEY, bad INTEGER NOT NULL, since REAL NOT NULL, alerted INTEGER NOT NULL);
        """)
        if 'job_id' not in {row[1] for row in db.execute('PRAGMA table_info(admin_alert_queue)')}:
            db.execute("ALTER TABLE admin_alert_queue ADD COLUMN job_id TEXT NOT NULL DEFAULT ''")
        db.executescript(f"""
            BEGIN IMMEDIATE;
            DROP TRIGGER IF EXISTS admin_notice_new_job;
            DROP TRIGGER IF EXISTS admin_notice_job_state;
            DROP TRIGGER IF EXISTS admin_notice_new_user;
            DROP TRIGGER IF EXISTS admin_notice_new_tk;
            DROP TRIGGER IF EXISTS admin_notice_tk_state;
            DROP TRIGGER IF EXISTS admin_alert_job_transition;
            DROP TRIGGER IF EXISTS admin_alert_job_insert;
            DROP TRIGGER IF EXISTS admin_error_job_transition;
            DROP TRIGGER IF EXISTS admin_error_job_insert;
            CREATE TRIGGER IF NOT EXISTS admin_alert_job_transition AFTER UPDATE OF state ON jobs
              WHEN OLD.state IS NOT NEW.state AND NEW.state IN ('failed','partial','paused')
              AND COALESCE((SELECT value FROM settings WHERE key='failure_alerts'),'true')='true'
              BEGIN INSERT INTO admin_alert_queue(reason,platform,job_id) VALUES ({reason},{platform},NEW.id); END;
            CREATE TRIGGER IF NOT EXISTS admin_alert_job_insert AFTER INSERT ON jobs
              WHEN NEW.state IN ('failed','partial','paused')
              AND COALESCE((SELECT value FROM settings WHERE key='failure_alerts'),'true')='true'
              BEGIN INSERT INTO admin_alert_queue(reason,platform,job_id) VALUES ({reason},{platform},NEW.id); END;
            CREATE TRIGGER IF NOT EXISTS admin_alert_registration AFTER INSERT ON bot_users
              WHEN NEW.state != 'owner'
              BEGIN INSERT INTO admin_alert_queue(reason) VALUES ('user'); END;
            CREATE TRIGGER IF NOT EXISTS admin_error_job_transition AFTER UPDATE OF state ON jobs
              WHEN OLD.state IS NOT NEW.state AND NEW.state IN ('failed','partial','paused')
              BEGIN {diagnostic} END;
            CREATE TRIGGER IF NOT EXISTS admin_error_job_insert AFTER INSERT ON jobs
              WHEN NEW.state IN ('failed','partial','paused')
              BEGIN {diagnostic} END;
        """)
        if 'retry_at' not in {row[1] for row in db.execute('PRAGMA table_info(admin_errors)')}:
            db.execute('ALTER TABLE admin_errors ADD COLUMN retry_at REAL')
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS admin_error_ig_wait
                      ON admin_errors(reason,coalesce(status,0),retry_at)
                      WHERE source='instagram' AND retry_at IS NOT NULL""")
        error_log.import_health(db)
        _migrate_pending_push_alerts(db)
        old = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # Retain previous delivery checkpoints separately from live queues and authorizations.
        if 'release_preview_outbox' in old or 'admin_notification_outbox' in old:
            db.execute("""CREATE TABLE IF NOT EXISTS retired_release_receipts(
                       event_key TEXT PRIMARY KEY, state TEXT, message_id TEXT)""")
            for table in ('release_preview_outbox', 'admin_notification_outbox'):
                if table in old:
                    db.execute(f"""INSERT OR IGNORE INTO retired_release_receipts
                               SELECT event_key,state,message_id FROM {table}
                               WHERE event_key GLOB 'release-preview:*' AND state!='pending'""")
            db.execute('DROP TABLE IF EXISTS release_preview_outbox')
        if db.execute("SELECT 1 FROM settings WHERE key GLOB 'release_announcement:*' LIMIT 1").fetchone():
            db.execute('CREATE TABLE IF NOT EXISTS retired_release_announcements(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("""INSERT OR IGNORE INTO retired_release_announcements
                       SELECT key,value FROM settings WHERE key GLOB 'release_announcement:*'""")
            db.execute("DELETE FROM settings WHERE key GLOB 'release_announcement:*'")
        if 'admin_notification_outbox' in old:
            db.execute("""INSERT INTO admin_alert_queue(reason,state,attempts,next_attempt)
                       SELECT 'previous',state,attempts,next_attempt FROM admin_notification_outbox
                       WHERE event_key NOT GLOB 'release-preview:*' AND state IN ('pending','uncertain')""")
            db.execute('DROP TABLE admin_notification_outbox')
        if 'admin_notification_dirty' in old:
            db.execute("""INSERT INTO admin_alert_queue(reason,platform)
                    SELECT j.state,CASE WHEN j.platform IN ('instagram','tiktok','twitter','threads','youtube','bilibili')
                          THEN j.platform ELSE 'batch' END FROM admin_notification_dirty d
                    JOIN jobs j ON d.kind='job' AND d.item=j.id WHERE j.state IN ('failed','partial','paused')""")
            db.execute('DROP TABLE admin_notification_dirty')
        db.execute('DROP TABLE IF EXISTS admin_notification_subjects')


def _check_health(db, name, bad, now):
    row = db.execute('SELECT bad,since,alerted FROM admin_alert_health WHERE name=?', (name,)).fetchone()
    if row is None or row['bad'] != bad:
        if row and row['alerted'] and not bad:
            db.execute("INSERT INTO admin_alert_queue(reason) VALUES ('recovered')")
        db.execute('INSERT OR REPLACE INTO admin_alert_health VALUES (?,?,?,0)', (name, bad, now))
    elif bad and not row['alerted'] and now - row['since'] >= HEALTH_DELAY:
        db.execute('INSERT INTO admin_alert_queue(reason) VALUES (?)', (name,))
        db.execute('UPDATE admin_alert_health SET alerted=1 WHERE name=?', (name,))


def _snapshot_job(db, job_id):
    if not job_id:
        return None
    row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    if not row:
        return None
    job = dict(row)
    user = None
    if job.get('chat') is not None:
        user_row = db.execute('SELECT id,name,username,state FROM bot_users WHERE id=?', (job['chat'],)).fetchone()
        if user_row:
            user = dict(user_row)
    batch_rows = [dict(r) for r in db.execute(
        'SELECT position,platform,mode,original_url,url,state,error FROM batch_items WHERE job=? ORDER BY position',
        (job_id,),
    )]
    file_states = Counter(r[0] for r in db.execute('SELECT state FROM files WHERE job=?', (job_id,)))
    partial_row = db.execute('SELECT value FROM settings WHERE key=?', ('partial_reason:' + job_id,)).fetchone()
    partial_reason = ''
    if partial_row:
        try:
            partial_reason = str(json.loads(partial_row[0]) or '')
        except (TypeError, ValueError):
            partial_reason = ''
    return {
        'job': job,
        'user': user,
        'batch_items': batch_rows,
        'file_states': dict(file_states),
        'partial_reason': partial_reason,
    }


def _format_preferences(raw_prefs, platform):
    if not raw_prefs:
        return ''
    try:
        parsed = json.loads(raw_prefs) if isinstance(raw_prefs, str) else raw_prefs
    except (TypeError, ValueError):
        return ''
    if not isinstance(parsed, dict):
        return ''
    scoped = parsed.get(platform) if platform and isinstance(parsed.get(platform), dict) else parsed
    if not isinstance(scoped, dict) or not scoped:
        return ''
    parts = []
    for key, value in list(scoped.items())[:8]:
        if isinstance(value, dict):
            sub = ', '.join(f'{k}={v}' for k, v in list(value.items())[:4] if v not in (None, ''))
            if sub:
                parts.append(f'{key}({sub})')
        elif value not in (None, ''):
            parts.append(f'{key}={value}')
    return _clean_text(', '.join(parts), 180)


def _format_requester(chat_id, user, group_chat_id, thread_id):
    if user:
        bits = []
        if user.get('name'):
            bits.append(_clean_text(user['name'], 48))
        if user.get('username'):
            bits.append('@' + _clean_text(user['username'], 32))
        if user.get('id') is not None:
            bits.append(str(user['id']))
        who = ' '.join(bits) if bits else str(chat_id)
    elif chat_id is not None:
        who = str(chat_id)
    else:
        return ''
    if group_chat_id is not None:
        scope = f'群組 {group_chat_id}'
        if thread_id is not None:
            scope += f' / 話題 {thread_id}'
    else:
        scope = '私聊'
    return f'{who} · {scope}'


def _format_job_alert(header, alert, snapshot, context, now):
    if not snapshot and not context:
        return header
    job = (snapshot or {}).get('job') or {}
    ctx = context or {}
    job_id = job.get('id') or ctx.get('id') or alert['job_id']
    platform = job.get('platform') or ctx.get('platform') or alert['platform']
    mode = job.get('mode') or ctx.get('mode') or ''
    state = job.get('state') or alert['reason']
    url = job.get('url') or ctx.get('url') or ''
    chat_id = job.get('chat') if job.get('chat') is not None else ctx.get('chat')
    group_chat_id = job.get('group_chat_id') if job.get('group_chat_id') is not None else ctx.get('group_chat_id')
    thread_id = job.get('message_thread_id') if job.get('message_thread_id') is not None else ctx.get('message_thread_id')
    account_id = job.get('account_id') or ctx.get('account_id') or ''
    browser_profile = ctx.get('browser_profile') or ''
    auth_method = ctx.get('auth_method') or ('browser' if browser_profile else '')
    user = (snapshot or {}).get('user')
    batch_items = (snapshot or {}).get('batch_items') or []
    file_states = (snapshot or {}).get('file_states') or {}
    partial_reason = _clean_text((snapshot or {}).get('partial_reason', ''), 240)
    user_message = _clean_text(job.get('message') or ctx.get('message', ''), 320)

    timestamp = datetime.fromtimestamp(now, HKT).strftime('%Y-%m-%d %H:%M:%S HKT')
    lines = [header, '', '[請求資訊]']
    lines.append(f'• Job: #{job_id[:8]} ({state} · {timestamp})')

    if mode == 'batch' or batch_items:
        total_items = len(batch_items) or len(ctx.get('items') or [])
        failed_items = [it for it in batch_items if it.get('state') == 'failed']
        batch_summary = f'{platform} / batch' if platform else 'batch'
        if total_items:
            batch_summary += f'（共 {total_items} 個連結，失敗 {len(failed_items)} 個）'
        lines.append(f'• 平台 / 模式: {batch_summary}')
    elif platform or mode:
        lines.append(f'• 平台 / 模式: {platform or "unknown"}' + (f' / {mode}' if mode else ''))

    requester = _format_requester(chat_id, user, group_chat_id, thread_id)
    if requester:
        lines.append(f'• 請求者: {requester}')

    if url and mode != 'batch':
        lines.append(f'• 連結: {_clean_text(url, 400)}')

    if account_id or browser_profile or auth_method:
        if browser_profile:
            method_desc = f'browser: {browser_profile}'
        elif auth_method:
            method_desc = auth_method
        else:
            method_desc = ''
        acct = account_id or ('匿名' if auth_method == 'anonymous' else '')
        if acct and method_desc:
            lines.append(f'• 帳號 / 方式: {acct} ({method_desc})')
        else:
            lines.append(f'• 帳號 / 方式: {acct or method_desc}')

    prefs = _format_preferences(job.get('preferences') or ctx.get('preferences'), platform)
    if prefs:
        lines.append(f'• 偏好設定: {prefs}')

    failed_batch = [it for it in batch_items if it.get('state') == 'failed']
    if not failed_batch and ctx.get('items'):
        failed_batch = [it for it in ctx['items'] if it.get('error')]
    if failed_batch:
        lines.append('')
        lines.append('[失敗項目]')
        for idx, it in enumerate(failed_batch[:6], 1):
            it_url = _clean_text(it.get('original_url') or it.get('url', ''), 260)
            it_tag = '/'.join(x for x in (it.get('platform'), it.get('mode')) if x)
            prefix = f'{idx}. ' + (f'[{it_tag}] ' if it_tag else '')
            lines.append(f'{prefix}{it_url or "(no url)"}')
            if it.get('error'):
                lines.append(f'   → {_clean_text(it["error"], 220)}')
        if len(failed_batch) > 6:
            lines.append(f'…其餘 {len(failed_batch) - 6} 個失敗項目已省略')

    detail_lines = []
    if user_message:
        detail_lines.append(f'• 使用者訊息: {user_message}')
    if partial_reason and partial_reason not in user_message:
        detail_lines.append(f'• 部分失敗原因: {partial_reason}')
    if ctx.get('stage'):
        detail_lines.append(f'• 階段: {ctx["stage"]}')

    res = ctx.get('result') or {}
    if res:
        bits = []
        if res.get('failure'):
            bits.append(res['failure'])
        if res.get('code') is not None:
            bits.append(f'exit={res["code"]}')
        if res.get('auth_required'):
            bits.append('auth_required=true')
        if res.get('wait_reason'):
            bits.append(f'wait={res["wait_reason"]}')
        if res.get('http_errors'):
            bits.append('http=' + ','.join(str(x) for x in res['http_errors']))
        if res.get('requests') is not None:
            bits.append(f'req={res["requests"]}')
        if res.get('media_attempts') is not None:
            bits.append(f'attempts={res["media_attempts"]}')
        if res.get('files_count') is not None:
            bits.append(f'files={res["files_count"]}')
        if res.get('cookie_used') is not None:
            bits.append(f'cookie_used={str(res["cookie_used"]).lower()}')
        if res.get('login_verified') is not None:
            bits.append(f'login_verified={str(res["login_verified"]).lower()}')
        if bits:
            detail_lines.append('• 擷取狀態: ' + ' | '.join(bits))
        for label, diag_key in (('IG 診斷', 'instagram_diagnostic'), ('瀏覽器診斷', 'profile_diagnostic')):
            diag = res.get(diag_key)
            if diag:
                pairs = ', '.join(f'{k}={v}' for k, v in diag.items())
                detail_lines.append(f'• {label}: {_clean_text(pairs, 300)}')

    if file_states:
        total_files = sum(file_states.values())
        breakdown = ', '.join(f'{k}={v}' for k, v in sorted(file_states.items()))
        detail_lines.append(f'• 檔案狀態: 總計 {total_files}（{breakdown}）')

    err = ctx.get('error') or {}
    if err:
        err_bits = [err['type']]
        if err.get('code') is not None:
            err_bits.append(f'code={err["code"]}')
        if err.get('http_status') is not None:
            err_bits.append(f'http={err["http_status"]}')
        if err.get('detail'):
            err_bits.append(err['detail'])
        detail_lines.append('• 例外: ' + ' | '.join(err_bits))

    if detail_lines:
        lines.append('')
        lines.append('[錯誤詳情]')
        lines.extend(detail_lines)

    text = '\n'.join(lines)
    if len(text) > MAX_ALERT_CHARS:
        text = text[:MAX_ALERT_CHARS - 12] + '\n…（內容過長已截斷）'
    return text


def tick(send, now=None):
    now = time.time() if now is None else now
    enabled = c.get_setting('enabled', False)
    last_poll = c.get_setting('telegram_last_poll', None)
    try:
        low = shutil.disk_usage(c.DATA).free < RESERVE
    except OSError:
        low = True
    snapshot = None
    with c.db() as db:
        db.execute('BEGIN IMMEDIATE')
        owner = db.execute("SELECT id FROM bot_users WHERE state='owner'").fetchone()
        if not owner:
            return
        if c.get_setting('failure_alerts', True):
            _check_health(db, 'storage_health', low, now)
            _check_health(db, 'telegram', bool(enabled and isinstance(last_poll, (int, float)) and now - last_poll > 120), now)
        _migrate_pending_push_alerts(db)
        alert = db.execute("""SELECT * FROM admin_alert_queue WHERE state='pending'
                            AND next_attempt<=? ORDER BY id LIMIT 1""", (now,)).fetchone()
        if not alert:
            return
        job_id = alert['job_id'] if 'job_id' in alert.keys() else ''
        if job_id:
            snapshot = _snapshot_job(db, job_id)
        db.execute("UPDATE admin_alert_queue SET state='uncertain',attempts=attempts+1 WHERE id=?", (alert['id'],))
    message = MESSAGES.get(alert['reason'], MESSAGES['previous'])
    if alert['platform'] == 'takaneko':
        detail = error_log.FANCLUB.get(alert['reason'])
        if not detail:
            status = error_log.provider_http_status(alert['reason'])
            if status:
                operation = 'inventory' if status[1] == 'fanclub_poll' else 'content'
                detail = f'The Fanclub {operation} request failed (HTTP {status[2]}).'
        message = 'Takaneko Fanclub · ' + (detail or MESSAGES['previous'])
    elif alert['platform'] in ('push', 'push_provider'):
        from ..telegram.push import HEALTH
        message = 'Push · ' + HEALTH.get(alert['reason'], MESSAGES['previous'])
    elif alert['platform'] == 'instagram' and alert['reason'] == 'rate_limit':
        message = 'Instagram · ' + instagram_limit_message('unknown', 'en') + '.'
    elif alert['platform'] in PLATFORMS:
        message = f"{alert['platform'].capitalize()} · {message}"
    mem_context = None
    if job_id:
        with _CONTEXT_LOCK:
            _prune_context_locked()
            mem_context = _CONTEXT.get(job_id)
        message = _format_job_alert(message, alert, snapshot, mem_context, now)
    try:
        result = send('sendMessage', {'chat_id': owner['id'], 'text': message})
        if not isinstance(result, dict) or type(result.get('message_id')) is not int or result['message_id'] <= 0:
            return
    except Exception as exc:
        code = getattr(exc, 'code', None)
        if code in (401, 409, 429):
            delay = max(float(getattr(exc, 'retry', 0) or 0), min(3600, 30 * 2 ** min(alert['attempts'], 7)))
            c.retry_write(lambda db: db.execute(
                "UPDATE admin_alert_queue SET state='pending',next_attempt=? WHERE id=?",
                (now + delay, alert['id']),
            ))
        elif type(code) is int and 400 <= code < 500:
            if job_id:
                clear_context(job_id)
            c.retry_write(lambda db: db.execute('DELETE FROM admin_alert_queue WHERE id=?', (alert['id'],)))
        return
    if job_id:
        clear_context(job_id)
    c.retry_write(lambda db: db.execute('DELETE FROM admin_alert_queue WHERE id=?', (alert['id'],)))


def run(send, stop=None):
    stop = stop or threading.Event()
    while not stop.is_set():
        try:
            tick(send)
        except Exception as error:
            logging.getLogger(__name__).warning('Owner alert delayed (%s)', type(error).__name__)
        if WAKE.wait(INTERVAL):
            WAKE.clear()
