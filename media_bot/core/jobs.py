"""Durable job queue, batch admission, platform cooldowns, and media budget."""
import json
import secrets
import sys
import time

_core = sys.modules[__package__]


class RateLimited(ValueError):
    def __init__(self, until, reason='unknown', platform=None):
        self.until, self.reason, self.platform = until, reason, platform
        super().__init__('平台限流，等待冷卻後續作')


def update(job, **fields):
    allowed = {
        'state', 'message', 'status_id', 'bridge_id', 'retry_at',
        'delivered', 'cancel', 'url', 'mode', 'platform', 'account_id',
    }
    if not fields or not set(fields) <= allowed:
        raise ValueError('Invalid update')
    with _core.db() as c:
        c.execute('UPDATE jobs SET ' + ','.join(k + '=?' for k in fields) + ' WHERE id=?',
                  (*fields.values(), job))


def job_by_id(job):
    with _core.db() as c:
        row = c.execute('SELECT * FROM jobs WHERE id=?', (job,)).fetchone()
    return dict(row) if row else None


def platform_cooldown(platform):
    if platform == 'instagram':
        from ..platforms.instagram.limits import active_cooldown
        return active_cooldown()
    return _core.get_setting(platform + '_cooldown', 0), None


def reserve_media(platform, item, at=None):
    """Reserve one new media download in a persistent rolling 60-second window.

    Network retries of the same job/file reuse its reservation within the window.
    Existing completed files never reach this function (gallery-dl skips them).
    """
    now = time.time() if at is None else at
    item = _core.digest(item)
    limit = int(_core.get_setting(platform + '_media_limit', 20))
    with _core.db() as con:
        con.execute('BEGIN IMMEDIATE')
        con.execute('DELETE FROM media_budget WHERE time<=?', (now - 60,))
        if con.execute('SELECT 1 FROM media_budget WHERE platform=? AND item=?', (platform, item)).fetchone():
            return False
        row = con.execute('SELECT count(*),min(time) FROM media_budget WHERE platform=?', (platform,)).fetchone()
        if row[0] >= limit:
            raise _core.RateLimited(row[1] + 60, 'local_media_quota', platform)
        con.execute('INSERT INTO media_budget VALUES (?,?,?)', (platform, item, now))
    return True


def _serialized_preferences(value):
    if value is None:
        return '{}'
    try:
        if not isinstance(value, dict):
            raise ValueError()
        result = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(result.encode('utf-8')) > 16384:
            raise ValueError()
        return result
    except (ValueError, TypeError):
        raise ValueError('下載偏好格式無效') from None


def _group_destination(group_chat_id, message_id, thread_id):
    if group_chat_id is None:
        return None, None, None
    if type(group_chat_id) is not int or group_chat_id >= 0 or type(message_id) is not int or message_id <= 0:
        raise ValueError('群組或原訊息無效')
    if thread_id is not None and (type(thread_id) is not int or thread_id <= 0):
        raise ValueError('群組話題無效')
    return group_chat_id, message_id, thread_id


def enqueue(key, chat, url, *, preferences=None, group_chat_id=None, original_message_id=None, message_thread_id=None):
    from . import features
    from ..telegram import access
    url = _core.validate_url(url)
    platform, mode = _core.classify(url)
    snapshot = _serialized_preferences(preferences)
    destination = _group_destination(group_chat_id, original_message_id, message_thread_id)
    notice = ''
    if preferences is not None:
        from ..telegram.preferences import route
        mode, notice = route(platform, mode, url, preferences.get(platform, {}))
    if group_chat_id is not None and mode == 'choice':
        mode = 'post'
    with _core.db() as c:
        c.execute('BEGIN IMMEDIATE')
        if not access.allowed(chat, c):
            raise ValueError('此帳號尚未獲准使用')
        old = c.execute('SELECT id FROM jobs WHERE update_key=?', (key,)).fetchone()
        if old:
            return old[0]
        features.require_downloads((platform,), c)
        count = c.execute(
            "SELECT count(*) FROM jobs WHERE state IN ('choice','queued','running','cooldown','sending','paused')"
        ).fetchone()[0]
        if count >= 100:
            raise ValueError('佇列已滿，請等待現有工作完成')
        job = secrets.token_hex(8)
        c.execute(
            '''INSERT INTO jobs(id,update_key,chat,url,platform,mode,state,created,preferences,message,
               group_chat_id,original_message_id,message_thread_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (job, key, chat, url, platform, mode, 'choice' if mode == 'choice' else 'queued',
             time.time(), snapshot, notice, *destination),
        )
        if notice:
            c.execute('INSERT INTO settings(key,value) VALUES (?,?)',
                      ('preference_notice:' + job, json.dumps([str(notice)[:500]])))
    return job


def enqueue_batch(key, chat, urls, message_id, *, preferences=None, group_chat_id=None, message_thread_id=None):
    """Create one durable task, including independently invalid links, atomically.

    Batch post links download the post; single-link enqueue retains its choice UI.
    Duplicate URLs remain distinct items in their original order.
    """
    from . import features
    from ..telegram import access
    if not urls:
        raise ValueError('請貼上下載連結')
    if len(urls) > 50:
        raise ValueError('每個工作最多支援 50 個連結，請分成多則訊息')
    snapshot = _serialized_preferences(preferences)
    destination = _group_destination(group_chat_id, message_id, message_thread_id)
    items = []
    notices = []
    for position, original in enumerate(urls, 1):
        try:
            url = _core.validate_url(original)
            platform, mode = _core.classify(url)
            if preferences is not None:
                from ..telegram.preferences import route
                mode, notice = route(platform, mode, url, preferences.get(platform, {}))
                if notice:
                    notices.append(f'第 {position} 個連結：' + str(notice)[:500])
            items.append((url if platform == 'bilibili' else original, url, platform,
                          'post' if mode == 'choice' else mode, 'pending', ''))
        except ValueError:
            # URL parsing exceptions can include untrusted data; use a fixed message.
            items.append((original, original, '', '', 'failed', '連結格式無效或不受支援'))
    first = next((item for item in items if item[4] == 'pending'), None)
    with _core.db() as con:
        con.execute('BEGIN IMMEDIATE')
        if not access.allowed(chat, con):
            raise ValueError('此帳號尚未獲准使用')
        old = con.execute('SELECT id FROM jobs WHERE update_key=?', (key,)).fetchone()
        if old:
            return old[0]
        features.require_downloads((item[2] for item in items if item[4] == 'pending'), con)
        count = con.execute(
            "SELECT count(*) FROM jobs WHERE state IN ('choice','queued','running','cooldown','sending','paused')"
        ).fetchone()[0]
        if count >= 100:
            raise ValueError('佇列已滿，請等待現有工作完成')
        job = secrets.token_hex(8)
        con.execute(
            '''INSERT INTO jobs(id,update_key,chat,url,platform,mode,state,created,preferences,
               group_chat_id,original_message_id,message_thread_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
            (job, key, chat, first[1] if first else '', first[2] if first else 'instagram',
             'batch', 'queued', time.time(), snapshot, *destination),
        )
        if notices:
            con.execute('INSERT INTO settings(key,value) VALUES (?,?)',
                        ('preference_notice:' + job, json.dumps(notices)))
        con.execute('INSERT INTO batch_requests(job,message_id) VALUES (?,?)', (job, message_id))
        con.executemany(
            'INSERT INTO batch_items(job,position,original_url,url,platform,mode,state,error) VALUES (?,?,?,?,?,?,?,?)',
            [(job, n, *item) for n, item in enumerate(items)],
        )
    return job
