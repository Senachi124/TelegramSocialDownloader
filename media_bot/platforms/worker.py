"""Platform download workers and main process supervisor.

Telegram delivery uncertainty is never auto-retried.
"""
import contextlib
from datetime import datetime
from functools import partial
import json
import logging
import re
import signal
import threading
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..accounts import usage as account_usage, pool as accounts, pool_checks
from ..bridges import archive_bridge
from .. import core as c
from ..core import error_log, features, limits, links, notifications, storage
from ..browser import jobs as profile_jobs
from ..telegram import access, group_menu, inbox, polling, preferences
from ..telegram.api import TelegramError
from ..telegram.delivery import send_files
from . import bilibili, threads, tiktok, twitter
from .common import capture as capture_process, video
from .common.capture import CaptureStorageError, CaptureTimeout, disk_ok
from .instagram import limits as instagram_limits
from .instagram.limit_messages import describe as instagram_limit_message

STOP = threading.Event()
WAKE = polling.WAKE


def cancelled(job):
    current = c.job_by_id(job['id'])
    return not current or bool(current['cancel']) or not access.allowed(job['chat'])


def _register_files(db, job_id, files):
    db.executemany(
        """INSERT INTO files(job,path,name,size,force_document,supports_streaming) VALUES (?,?,?,?,?,?)
           ON CONFLICT(job,path) DO UPDATE SET name=excluded.name, size=excluded.size,
             force_document=max(files.force_document,excluded.force_document),
             supports_streaming=max(files.supports_streaming,excluded.supports_streaming)
           WHERE files.state='pending'""",
        [(job_id, f['path'], f['name'], f['size'], bool(f.get('force_document')),
          bool(f.get('supports_streaming'))) for f in files],
    )


def add_files(job, files):
    with c.db() as db:
        _register_files(db, job['id'], files)


def _cancel_oversized(job, result):
    if not (result.get('oversize') or result.get('failure') == 'too_large'
            or any(f.get('size', 0) > limits.MAX_DOWNLOAD_BYTES for f in result.get('files', []))):
        return False
    c.update(job['id'], state='cancelled', cancel=1, retry_at=0)
    polling.status(job, '單一檔案超過 2000 MB，已立即取消下載；不會傳送，現有檔案保留待管理員處理。')
    return True


def capture(job, cookies, *, root=None, should_cancel=None, timeout=1800):
    if should_cancel is None:
        should_cancel = partial(cancelled, job)
    return capture_process.run(job, cookies, root=root, should_cancel=should_cancel,
                               stop=STOP, timeout=timeout)


def _select_account(job, platform):
    credential = c.rpc(c.SECRET_SOCKET, '/select', {'platform': platform, 'id': job.get('account_id', '')})
    cookies = credential.get('cookies', {})
    job.pop('browser_profile', None)
    job.pop('browser_subject', None)
    job.pop('profile_generation', None)
    job.pop('account_revision', None)
    if platform == 'bilibili' and (
            credential.get('browser_profile')
            or (cookies and (not credential.get('id') or type(credential.get('revision')) is not int))
            or (job.get('account_id') and job['account_id'] != credential.get('id'))):
        return {}, {}
    if platform in accounts.OPTIONAL_POOLS and credential.get('public') and not job.get('account_id'):
        if platform == 'bilibili' and (cookies or credential.get('id') or credential.get('cookies') != {}):
            return {}, {}
        return None, {}
    if credential.get('browser_profile'):
        job['browser_profile'] = credential['browser_profile']
        job['browser_subject'] = credential['browser_subject']
        job['profile_generation'] = credential['profile_generation']
    if cookies or job.get('browser_profile'):
        c.update(job['id'], account_id=credential['id'])
        job['account_id'] = credential['id']
        if platform in ('youtube', 'bilibili'):
            job['account_revision'] = credential['revision']
    return credential, cookies


def _pause_for_browser(job, account_id):
    job['account_id'] = account_id
    notifications.record_context(job, stage='account', message=accounts.BROWSER_WAIT)
    polling.transition(job, accounts.BROWSER_WAIT, state='paused', account_id=account_id)


def _accept_capture(job, credential, result):
    platform = job['platform']
    if platform == 'bilibili':
        if credential is None and c.rpc(c.SECRET_SOCKET, '/accounts')[platform]['items'] != []:
            notifications.record_context(job, stage='download', credential=credential, result=result,
                                         message='Bilibili 帳號設定已變更，請重試。')
            polling.transition(job, 'Bilibili 帳號設定已變更，請重試。', state='paused')
            return False
        if result.get('code') == 0 and (
                result.get('cookie_used') is not bool(credential)
                or result.get('login_verified') is not bool(credential)
                or len(result.get('files') or []) != 1
                or result.get('partial') or result.get('error') or result.get('failure')):
            result.update(code=1, failure='unsupported_video')
        if result.get('code'):
            result['files'] = []
    if platform not in ('instagram', 'youtube', 'bilibili') or not credential or not credential.get('id'):
        return True
    pool = c.rpc(c.SECRET_SOCKET, '/accounts')[platform]
    item = next((a for a in pool['items'] if a['id'] == credential['id']), None)
    if item and (item.get('pending_profile') or (item.get('browser_profile') and not credential.get('browser_profile'))):
        _pause_for_browser(job, credential['id'])
        return False
    if item and item['enabled']:
        if credential.get('browser_profile'):
            if item.get('browser_profile') == credential['browser_profile'] and item['revision'] == credential['revision']:
                return True
        elif item['cookie_set']:
            revision = credential['revision']
            if platform == 'youtube' and result.get('youtube_updated_revision') == revision + 1:
                revision += 1
            if item['revision'] == revision:
                return True
    notifications.record_context(job, stage='download', credential=credential, result=result,
                                 message='Download sign-in method or account changed. Retry the job.')
    polling.transition(job, 'Download sign-in method or account changed. Retry the job.', state='paused')
    return False


def _login_message(label, credential):
    if credential and credential.get('browser_profile'):
        return label + ' 請在帳戶對應的 noVNC 瀏覽器重新登入原帳戶，然後在維護頁驗證。'
    return label + ' 此工作帳號的 Cookie 需在帳號池更新'


def _profile_failure(platform, result):
    reason = result.get('failure')
    if platform == 'youtube':
        from ..browser.messages import youtube_profile_media_error
        message = youtube_profile_media_error(result)
        if message:
            return message
        if reason in ('extractor_error', 'unsupported_media'):
            return '瀏覽器下載器未能取得這條 YouTube 影片。'
    return {
        'challenge': '平台要求人手驗證。請開啟這個帳戶對應的 noVNC 瀏覽器檢查。',
        'account_mismatch': '此 noVNC 瀏覽器登入了其他帳戶。請切回已配對的帳戶再驗證。',
        'unknown': '下載器未能確認此 noVNC 瀏覽器的帳戶或完成下載。請在維護頁檢查。',
        'storage_error': '此瀏覽器的下載暫存空間不足。',
    }.get(reason, '')


def _report_account(platform, credential, result):
    if credential is None or (result['retry_at'] and result.get('wait_reason') in ('quota', 'profile_busy')):
        return
    failure = result.get('failure')
    if platform == 'threads' and failure == 'quoted_post_unavailable':
        return
    ig_reason = instagram_limits.result_reason(result) if platform == 'instagram' else None
    if ig_reason == 'local_request_budget' or result.get('instagram_cooldown_active'):
        return
    if platform == 'instagram' and result['retry_at']:
        if ig_reason in ('unknown', 'local_media_quota'):
            return
        outcome = ig_reason if ig_reason in ('http_429', 'upstream_restriction') else 'failed'
    elif result['retry_at']:
        outcome = 'rate_limited'
    elif result.get('auth_required') or (failure == 'login_required' and platform != 'bilibili'):
        outcome = 'auth_required'
    elif failure in ('forbidden', 'login_required'):
        outcome = 'access_error'
    elif result['code'] and failure != 'conversion_failed':
        outcome = 'failed'
    else:
        outcome = 'success'
    revision = credential['revision']
    if platform == 'youtube' and result.get('youtube_updated_revision') == revision + 1:
        revision += 1
    with contextlib.suppress(Exception):
        c.rpc(c.SECRET_SOCKET, '/report', {
            'platform': platform, 'id': credential['id'], 'revision': revision, 'outcome': outcome,
        })


def _start_download(job):
    # Serialize the start of an item with the admin switch. A pause after this
    # commit leaves this item in flight. A pause before it preserves its checkpoint.
    with c.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if not features.download_enabled(job['platform'], db):
            return False
        return bool(db.execute("""UPDATE jobs SET state='running'
            WHERE id=? AND platform=? AND state IN ('queued','running','cooldown')
            AND cancel=0 AND retry_at<=?""", (job['id'], job['platform'], time.time())).rowcount)


def _wait_for_retry(job, platform, until, reason):
    if reason == 'profile_busy':
        message = '伺服器正在處理另一個瀏覽器工作'
    elif platform == 'instagram':
        message = instagram_limit_message(reason)
    elif reason == 'quota':
        message = accounts.LABELS[platform] + ' 每分鐘媒體配額已用完'
    else:
        message = accounts.LABELS[platform] + ' 冷卻中'
    retry_time = datetime.fromtimestamp(until, ZoneInfo('Asia/Hong_Kong')).strftime('%m-%d %H:%M:%S')
    polling.transition(job, f'{message}，將於 {retry_time}（香港時間）自動續作', state='cooldown', retry_at=until)
    if platform == 'instagram' and reason != 'profile_busy':
        error_log.record_instagram_wait(reason, until)


def _defer_active_cooldown(job):
    platform = job['platform']
    until, reason = c.platform_cooldown(platform)
    if until <= time.time():
        return False
    _wait_for_retry(job, platform, until, reason)
    return True


def _defer_capture(job, result):
    if not result['retry_at']:
        return False
    platform = job['platform']
    reason = instagram_limits.result_reason(result) if platform == 'instagram' else result.get('wait_reason')
    if result.get('wait_reason') == 'profile_busy':
        reason = 'profile_busy'
    _wait_for_retry(job, platform, result['retry_at'], reason)
    return True


def _capture_status(platform, label, cookies):
    if platform == 'bilibili':
        return 'Bilibili 正在核實登入' if cookies else 'Bilibili 匿名下載中，僅限公開可用畫質'
    return label + ' 下載中（使用已保存 Cookie）' if platform == 'tiktok' and cookies else label + ' 下載中'


def download(job):
    if cancelled(job) or not _start_download(job):
        return False
    platform = job['platform']
    label = accounts.LABELS[platform]
    if _defer_active_cooldown(job):
        return False
    credential, cookies = _select_account(job, platform)
    if credential and credential.get('waiting_account'):
        _pause_for_browser(job, credential['waiting_account'])
        return False
    if credential is not None and not (cookies or job.get('browser_profile')):
        msg = label + ' 帳號池沒有可用的登入資料，請管理員更新或啟用已綁定帳號'
        notifications.record_context(job, stage='account', credential=credential, message=msg)
        polling.transition(job, msg, state='paused')
        return False
    disk_ok()
    polling.status(job, _capture_status(platform, label, cookies))
    result = capture(job, cookies)
    if result is None or cancelled(job):
        return False
    if not _accept_capture(job, credential, result):
        return False
    preferences.record_notice(job['id'], result.get('preference_notice'))
    if _cancel_oversized(job, result):
        return False
    _report_account(platform, credential, result)
    account_usage.record_capture(platform, credential, result, source='telegram', mode=job.get('mode', ''))
    if _defer_capture(job, result):
        return False
    if platform in ('instagram', 'twitter', 'threads', 'youtube', 'bilibili') and credential is not None and result['auth_required']:
        msg = _login_message(label, credential)
        notifications.record_context(job, stage='download', credential=credential, result=result, message=msg)
        polling.transition(job, msg, state='paused')
        return False
    add_files(job, result['files'])
    reason = tiktok.failure_message(result.get('failure'), job['mode']) if platform == 'tiktok' and result['code'] else ''
    if platform == 'instagram' and result.get('failure') == 'story_unavailable':
        reason = '指定的限時動態已過期或目前無法存取。'
    if platform == 'instagram' and instagram_limits.result_reason(result) == 'local_request_budget':
        reason = instagram_limit_message('local_request_budget')
    if platform == 'twitter' and result['code']:
        reason = twitter.failure_message(result.get('failure'))
    if platform == 'threads' and result['code']:
        reason = threads.failure_message(result.get('failure'))
    if platform == 'bilibili' and result['code']:
        reason = bilibili.failure_message(result.get('failure'))
    if platform == 'youtube' and result['code']:
        from .common.yt_runner import youtube_failure_message
        reason = youtube_failure_message(result.get('failure'))
    if job.get('browser_profile'):
        reason = _profile_failure(platform, result) or reason
    if result.get('failure') == 'conversion_failed':
        reason = '影片播放版轉換失敗，原檔保留並按文件交付。'
    if platform in ('twitter', 'threads') and result.get('no_media'):
        polling.transition(job, '此 ' + label + ' 貼文沒有圖片或影片', state='completed', delivered=time.time())
        return False
    if result['code'] and not result['files']:
        msg = reason or label + ' 擷取失敗；請檢查 Cookie、網址或平台限制'
        notifications.record_context(job, stage='download', credential=credential, result=result, message=msg)
        polling.transition(job, msg, state='failed')
        return False
    if result['code']:
        notifications.record_context(job, stage='download', credential=credential, result=result, message=reason)
    c.setting('partial:' + job['id'], bool(result['code']))
    c.setting('partial_reason:' + job['id'], reason)
    return True


def _batch_next(job):
    """Hand off only after all writes for the current item have committed."""
    with c.db() as db:
        row = db.execute(
            "SELECT platform FROM batch_items WHERE job=? AND state='pending' ORDER BY position LIMIT 1",
            (job['id'],),
        ).fetchone()
        if row:
            db.execute(
                "UPDATE jobs SET platform=?,state='queued',retry_at=0,account_id='' WHERE id=?",
                (row['platform'], job['id']),
            )
    if row:
        WAKE[row['platform']].set()
    return bool(row)


def _batch_notify_errors(job):
    with c.db() as db:
        message = db.execute('SELECT message_id FROM batch_requests WHERE job=?', (job['id'],)).fetchone()
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM batch_items WHERE job=? AND state='failed' AND error_notified=0 ORDER BY position",
            (job['id'],),
        )]
    for item in rows:
        if cancelled(job):
            return False
        # Mark before sending: a transport failure has an unknown outcome and
        # must not automatically duplicate a message after a worker restart.
        with c.db() as db:
            changed = db.execute(
                "UPDATE batch_items SET error_notified=1 WHERE job=? AND position=? AND error_notified=0",
                (job['id'], item['position']),
            ).rowcount
        if not changed:
            continue
        data = {**polling._job_reply(job), 'text': '連結處理失敗：\n' + item['original_url'] + '\n' + item['error']}
        if not job.get('group_chat_id') and message and message['message_id']:
            data['reply_parameters'] = {'message_id': message['message_id'], 'allow_sending_without_reply': True}
        try:
            polling.telegram('sendMessage', data)
        except TelegramError as error:
            with c.db() as db:
                db.execute('UPDATE batch_items SET error_notified=0 WHERE job=? AND position=?',
                           (job['id'], item['position']))
            c.update(job['id'], state='cooldown' if error.code == 429 else 'paused',
                     retry_at=time.time() + max(5, error.retry))
            polling.status(job, '錯誤訊息尚未送出，工作保留待重試')
            return False
        except Exception:
            # Retain the uncertain marker for operator review; continue with
            # other links and deliver their successfully downloaded media.
            continue
        with c.db() as db:
            db.execute('UPDATE batch_items SET error_notified=2 WHERE job=? AND position=?',
                       (job['id'], item['position']))
    return True


def _resolve_download(url):
    try:
        url = c.resolve(url)
    except c.ResolutionDeferred as hop:
        return hop.url, hop.platform, 'resolve'
    platform, mode = c.classify(url)
    if mode == 'resolve':
        raise ValueError('不支援的分享連結')
    return url, platform, mode


def process_batch(job):
    """Process one durable item, then hand the parent to its next platform."""
    if cancelled(job):
        c.update(job['id'], state='cancelled', cancel=1)
        return
    with c.db() as db:
        row = db.execute(
            "SELECT * FROM batch_items WHERE job=? AND state='pending' ORDER BY position LIMIT 1",
            (job['id'],),
        ).fetchone()
    if not row:
        if not _batch_notify_errors(job):
            return
        with c.db() as db:
            failed = db.execute(
                "SELECT count(*) FROM batch_items WHERE job=? AND state='failed'",
                (job['id'],),
            ).fetchone()[0]
            uncertain = db.execute(
                "SELECT count(*) FROM batch_items WHERE job=? AND error_notified=1",
                (job['id'],),
            ).fetchone()[0]
        c.setting('partial:' + job['id'], bool(failed or uncertain))
        c.setting('partial_reason:' + job['id'], '錯誤訊息傳送結果未明，請管理員確認。' if uncertain else '')
        deliver(job)
        return
    item = dict(row)
    # A handoff can survive a crash between committing an item and scheduling
    # the next platform, or be reached following an administrator retry.
    if item['platform'] != job['platform']:
        _batch_next(job)
        return
    if not _start_download(job):
        return
    try:
        if _defer_active_cooldown(job):
            return
        if item['mode'] == 'resolve':
            polling.status(job, '正在解析分享連結')
            url, platform, mode = _resolve_download(item['url'])
            mode, notice = preferences.route(
                platform, mode, url, json.loads(job.get('preferences') or '{}').get(platform, {}),
            )
            preferences.record_notice(job['id'], notice)
            if mode == 'choice':
                mode = 'post'
            with c.db() as db:
                db.execute('UPDATE batch_items SET url=?,platform=?,mode=? WHERE job=? AND position=?',
                           (url, platform, mode, job['id'], item['position']))
            _batch_next(job)
            return
        platform = item['platform']
        label = accounts.LABELS[platform]
        credential, cookies = _select_account(job, platform)
        if credential and credential.get('waiting_account'):
            _pause_for_browser(job, credential['waiting_account'])
            return
        if credential is not None and not (cookies or job.get('browser_profile')):
            if platform in accounts.OPTIONAL_POOLS:
                msg = label + ' 此工作帳號不可用，請更新或啟用已綁定帳號'
                notifications.record_context(job, stage='batch', credential=credential, item=item, message=msg)
                polling.transition(job, msg, state='paused')
                return
            raise ValueError(label + ' 帳號池沒有可用 Cookie，請管理員更新')
        try:
            disk_ok()
        except ValueError as error:
            notifications.record_context(job, stage='batch', credential=credential, item=item, error=error, message=str(error))
            polling.transition(job, str(error), state='paused')
            return
        except OSError as error:
            notifications.record_context(job, stage='batch', credential=credential, item=item, error=error,
                                         message='媒體儲存空間不可用，已保留工作待恢復')
            polling.transition(job, '媒體儲存空間不可用，已保留工作待恢復', state='paused')
            return
        polling.status(job, _capture_status(platform, label, cookies))
        capture_job = dict(job, url=item['url'], platform=platform, mode=item['mode'], _batch_position=item['position'])
        try:
            result = capture(capture_job, cookies)
        except OSError as error:
            notifications.record_context(job, stage='batch', credential=credential, item=item, error=error,
                                         message='媒體儲存空間不可用，已保留工作待恢復')
            polling.transition(job, '媒體儲存空間不可用，已保留工作待恢復', state='paused')
            return
        except ValueError as error:
            if isinstance(error, (CaptureTimeout, CaptureStorageError)) or str(error) == '下載逾時或磁碟空間不足，已保留檔案':
                notifications.record_context(job, stage='batch', credential=credential, item=item, error=error, message=str(error))
                polling.transition(job, str(error), state='paused')
                return
            raise
        if result is None or cancelled(job):
            return
        if not _accept_capture(job, credential, result):
            return
        preferences.record_notice(job['id'], result.get('preference_notice'))
        if _cancel_oversized(job, result):
            return
        _report_account(platform, credential, result)
        account_usage.record_capture(platform, credential, result, source='telegram_batch', mode=item.get('mode', ''))
        if _defer_capture(job, result):
            return
        if platform in accounts.OPTIONAL_POOLS and credential is not None and result.get('auth_required'):
            msg = _login_message(label, credential)
            notifications.record_context(job, stage='batch', credential=credential, result=result, item=item, message=msg)
            polling.transition(job, msg, state='paused')
            return
        reason = ''
        if result.get('auth_required'):
            reason = threads.failure_message('login_required') if platform == 'threads' else _login_message(label, credential)
        elif result.get('failure') == 'conversion_failed':
            reason = '影片播放版轉換失敗，原檔保留並按文件交付。'
        elif platform == 'instagram' and result.get('failure') == 'story_unavailable':
            reason = '指定的限時動態已過期或目前無法存取。'
        elif platform == 'instagram' and instagram_limits.result_reason(result) == 'local_request_budget':
            reason = instagram_limit_message('local_request_budget')
        elif job.get('browser_profile') and (detail := _profile_failure(platform, result)):
            reason = detail
        elif result.get('no_media'):
            reason = '此貼文沒有圖片或影片'
        elif platform == 'bilibili' and result['code']:
            reason = bilibili.failure_message(result.get('failure'))
        elif platform == 'youtube' and result['code']:
            from .common.yt_runner import youtube_failure_message
            reason = youtube_failure_message(result.get('failure'))
        elif result['code']:
            reason = (
                tiktok.failure_message(result.get('failure'), item['mode']) if platform == 'tiktok'
                else twitter.failure_message(result.get('failure')) if platform == 'twitter'
                else threads.failure_message(result.get('failure')) if platform == 'threads'
                else label + ' 擷取失敗；請檢查網址或平台限制'
            )
        elif not result['files']:
            reason = '沒有目前可見的媒體'
        if reason:
            notifications.record_context(
                job, stage='batch', credential=credential, result=result,
                item={**item, 'error': reason}, message=reason,
            )
        # Files and completion are committed together. A crash before this
        # transaction safely resumes from the item's own download directory.
        with c.db() as db:
            _register_files(db, job['id'], result['files'])
            db.execute('UPDATE batch_items SET state=?,error=? WHERE job=? AND position=?',
                       ('failed' if reason else 'done', reason, job['id'], item['position']))
    except c.RateLimited as error:
        _wait_for_retry(job, error.platform or job['platform'], error.until, error.reason)
        return
    except Exception as error:
        if c.is_busy(error):
            raise
        reason = str(error) if isinstance(error, ValueError) else '下載服務暫時失敗，請管理員重試'
        notifications.record_context(job, stage='batch', error=error, item={**item, 'error': reason}, message=reason)
        with c.db() as db:
            db.execute("UPDATE batch_items SET state='failed',error=? WHERE job=? AND position=?",
                       (reason, job['id'], item['position']))
    # No writes after handing the parent to another platform worker.
    if not _batch_next(job):
        c.update(job['id'], state='queued', retry_at=0, account_id='')
        WAKE[job['platform']].set()


def deliver(job):
    if cancelled(job):
        c.update(job['id'], state='cancelled', cancel=1)
        return
    if job.get('mode') == 'batch':
        with c.db() as db:
            pending = db.execute(
                "SELECT 1 FROM batch_items WHERE job=? AND state='pending' LIMIT 1",
                (job['id'],),
            ).fetchone()
        if pending:
            _batch_next(job)
            return
    c.update(job['id'], state='sending')
    polling.status(job, '正在傳送媒體')
    with c.db() as db:
        files = [dict(r) for r in db.execute('SELECT * FROM files WHERE job=? ORDER BY id', (job['id'],))]
    if _cancel_oversized(job, {'files': files}):
        return
    if not send_files(job, files, polling._job_reply(job), send=polling.telegram, status=polling.status, cancelled=cancelled):
        return
    if cancelled(job):
        return
    preview_failed = any(f['state'] == 'preview_failed' for f in files)
    partial = preview_failed or c.get_setting('partial:' + job['id'], False)
    if partial:
        message = '部分下載成功，已傳送可用內容。' if files else '沒有可傳送的媒體。'
        message += c.get_setting('partial_reason:' + job['id'], '')
        if preview_failed:
            message += '播放版無法以影片傳送。'
    else:
        message = f'完成，共 {len(files)} 個檔案' if files else '沒有目前可見的限時動態／媒體'
    polling.transition(
        job, message + preferences.notice_text(job['id']),
        state='partial' if partial else 'completed', delivered=time.time(),
    )


def _next_job(db, platform, now):
    # A disabled capture must not block outstanding sends, batch finalization
    # or a handoff left between item completion and the next worker after a crash.
    eligible = ''
    if not features.download_enabled(platform, db):
        eligible = """AND (state='sending' OR (mode='batch' AND platform IS NOT (
            SELECT b.platform FROM batch_items b WHERE b.job=jobs.id AND b.state='pending'
            ORDER BY b.position LIMIT 1)))"""
    return db.execute("""SELECT * FROM jobs WHERE platform=? AND retry_at<=?
        AND state IN ('queued','running','cooldown','sending') """ + eligible +
        ' ORDER BY created LIMIT 1', (platform, now)).fetchone()


def platform_loop(platform, stop=None):
    stop = stop or threading.Event()
    while not stop.is_set():
        job = None
        WAKE[platform].clear()
        try:
            with c.db() as db:
                needs_cancel = db.execute(
                    "SELECT 1 FROM jobs WHERE cancel=1 AND state IN ('choice','queued','running','cooldown','sending','paused') LIMIT 1"
                ).fetchone()
            if needs_cancel:
                c.retry_write(lambda db: db.execute(
                    "UPDATE jobs SET state='cancelled' WHERE cancel=1 AND state IN ('choice','queued','running','cooldown','sending','paused')"
                ))
            with c.db() as db:
                row = _next_job(db, platform, time.time())
                check = db.execute(
                    "SELECT requested,state FROM admin_pool_checks WHERE platform=? AND state IN ('queued','running')",
                    (platform,),
                ).fetchone()
            if check and check['state'] == 'running':
                pool_checks.recover(platform)
                continue
            if check and (not row or (row['state'] == 'queued' and row['created'] > check['requested'])
                          or not c.get_setting('enabled', False)):
                pool_checks.run_next(platform)
                continue
            if not row or not c.get_setting('enabled', False):
                WAKE[platform].wait(0.5)
                continue
            job = dict(row)
            if cancelled(job):
                c.update(job['id'], state='cancelled', cancel=1)
                continue
            if job['mode'] == 'batch' and job['state'] != 'sending':
                process_batch(job)
                continue
            if job['state'] == 'sending':
                deliver(job)
                continue
            if job['mode'] == 'resolve':
                if not _start_download(job):
                    continue
                if _defer_active_cooldown(job):
                    continue
                polling.status(job, '正在解析分享連結')
                url, provider, mode = _resolve_download(job['url'])
                mode, notice = preferences.route(
                    provider, mode, url, json.loads(job.get('preferences') or '{}').get(provider, {}),
                )
                if job.get('group_chat_id') and mode == 'choice':
                    mode = 'post'
                if mode != 'resolve' and '/share/' in urlsplit(job['url']).path and provider == 'instagram':
                    notice = notice or (
                        '已將 Instagram 分享連結識別為'
                        + ('限時動態' if mode == 'stories' else '貼文分享連結')
                        + '，按可確認內容下載。'
                    )
                preferences.record_notice(job['id'], notice)
                c.update(job['id'], url=url, platform=provider, mode=mode, bridge_id=None,
                         state='choice' if mode == 'choice' else 'queued')
                if mode == 'choice':
                    polling.choice(c.job_by_id(job['id']))
                continue
            done = download(job)
            if cancelled(job):
                c.update(job['id'], state='cancelled')
            elif done:
                deliver(job)
            time.sleep(0.2)
        except c.RateLimited as error:
            try:
                if job is not None:
                    _wait_for_retry(job, error.platform or platform, error.until, error.reason)
            except Exception as failure:
                polling._report_worker_error('Download cooldown checkpoint', failure)
        except Exception as error:
            if c.is_busy(error):
                polling._report_worker_error('Download database', error)
            else:
                try:
                    if job is not None:
                        msg = str(error) if isinstance(error, ValueError) else '下載服務暫時失敗，請管理員重試'
                        stage = 'resolve' if job.get('mode') == 'resolve' else 'download'
                        notifications.record_context(job, stage=stage, error=error, message=msg)
                        polling.transition(job, msg, state='failed')
                except Exception as failure:
                    polling._report_worker_error('Download failure checkpoint', failure)
                polling._report_worker_error('Download worker', error)
            stop.wait(2 if c.is_busy(error) else 5)


def _ensure_workers(workers):
    from ..core import notifications as admin_notifications
    from ..accounts import login_health, maintenance_incidents
    specs = [('telegram-poll', polling.poll, (STOP,))]
    specs += [('telegram-translation', polling._translation_loop, ())]
    specs += [('admin-notifications', admin_notifications.run, (polling.telegram, STOP))]
    specs += [('maintenance-incidents', maintenance_incidents.run, (STOP,))]
    specs += [('maintenance-checks', login_health.run_requests, (STOP,))]
    specs += [('telegram-inbox-' + str(i), inbox.loop, (partial(polling.handle_update, from_inbox=True), STOP)) for i in range(4)]
    specs += [('download-' + p, platform_loop, (p, STOP)) for p in accounts.DOWNLOAD_PLATFORMS]
    for name, target, args in specs:
        previous = workers.get(name)
        if previous is not None and previous.is_alive():
            continue
        if previous is not None:
            logging.getLogger(__name__).warning('%s thread stopped; restarting', name)
        thread = threading.Thread(target=target, args=args, daemon=True, name=name)
        thread.start()
        workers[name] = thread


def maintenance(workers):
    _ensure_workers(workers)
    for name, action in (
        ('media cleanup', c.cleanup),
        ('inbox cleanup', inbox.cleanup),
        ('pool test cleanup', pool_checks.cleanup_pending),
        ('browser verification waits', profile_jobs.reconcile_browser_waits),
        ('telegram command menu sync', partial(group_menu.sync_all, polling.telegram)),
    ):
        try:
            action()
        except Exception as error:
            logging.getLogger(__name__).warning('%s failed (%s); retry next pass', name, type(error).__name__)


def main():
    storage.check(download=True)
    STOP.clear()
    c.initialize()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, lambda *_: STOP.set())
    try:
        with c.db_keeper(), links.serving(), archive_bridge.serving():
            _run_main()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _recover_playback_scratch():
    # Recover killed encodes before disk_ok() can block the next capture. Only
    # generated job and batch directories can own encoder staging files.
    for job_dir in (c.DATA / 'media').iterdir():
        if (not re.fullmatch(r'[0-9a-f]{16}', job_dir.name)
                or job_dir.is_symlink() or not job_dir.is_dir()):
            continue
        base_dirs = [job_dir]
        for item_dir in job_dir.glob('item-*'):
            if (re.fullmatch(r'item-[0-9]+', item_dir.name)
                    and not item_dir.is_symlink() and item_dir.is_dir()):
                base_dirs.append(item_dir)
        for base_dir in base_dirs:
            video.cleanup_playback_scratch(base_dir)
            for session_dir in base_dir.glob('session-*'):
                if (re.fullmatch(r'session-[0-9a-f]{64}', session_dir.name)
                        and not session_dir.is_symlink() and session_dir.is_dir()):
                    video.cleanup_playback_scratch(session_dir)


def _run_main():
    _recover_playback_scratch()
    pool_checks.recover()
    # Completed local files survive restart; uncertain Telegram sends need review.
    with c.db() as db:
        db.execute(
            "UPDATE jobs SET state='partial',message='上次傳送結果未明，請管理員確認' "
            "WHERE id IN (SELECT job FROM files WHERE state='uncertain')"
        )
    inbox.recover()
    workers = {}
    try:
        while not STOP.is_set():
            maintenance(workers)
            STOP.wait(30)
    finally:
        STOP.set()
        notifications.WAKE.set()
        for event in WAKE.values():
            event.set()
        inbox.READY.set()
        deadline = time.monotonic() + 12
        for name, thread in workers.items():
            if name.startswith('download-'):
                thread.join(max(0, deadline - time.monotonic()))


if __name__ == '__main__':
    main()
