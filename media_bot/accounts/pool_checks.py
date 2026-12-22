"""Admin-triggered, single-post download checks executed by the platform worker."""
import json
import logging
import re
import secrets
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from . import usage as account_usage, pool as accounts
from .. import core as c
from ..core import features, storage
from ..platforms.common import video
from ..platforms.instagram.limits import result_reason
from ..platforms.instagram.limit_messages import describe as instagram_limit_message
from ..browser.messages import youtube_profile_media_error


FORM_ERRORS = {
    'link': 'Enter an HTTPS post or video URL for this platform.',
    'missing': 'Enter a media post URL for this platform.',
    'disabled': 'Enable the downloader before testing.',
    'busy': 'Another check is already in progress.',
    'feature': 'Enable downloads for this platform in Features before testing.',
}
def frozen():
    import os
    flag = os.environ.get('MEDIA_BOT_FREEZE_FILE')
    return bool(flag and Path(flag).exists())

QUEUE_TTL = 600
CAPTURE_TIMEOUT = 120
PUBLIC_LABEL = 'Public access'
PROBE_FORMATS = {**video.VIDEO_DEMUXERS, '.jpg': 'jpeg_pipe', '.jpeg': 'jpeg_pipe',
                 '.png': 'png_pipe', '.webp': 'webp_pipe', '.gif': 'gif',
                 '.heic': 'mov', '.heif': 'mov', '.avif': 'mov'}


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS admin_pool_checks(
        platform TEXT PRIMARY KEY, id TEXT NOT NULL, url TEXT NOT NULL, explicit INTEGER NOT NULL,
        state TEXT NOT NULL,
        requested REAL NOT NULL, started REAL, finished REAL,
        account_label TEXT NOT NULL DEFAULT '', revision INTEGER, detail TEXT NOT NULL DEFAULT '',
        target_account_id TEXT NOT NULL DEFAULT '', simulated_reply TEXT NOT NULL DEFAULT '')''')
    columns = {row[1] for row in db.execute('PRAGMA table_info(admin_pool_checks)')}
    if 'target_account_id' not in columns:
        db.execute("ALTER TABLE admin_pool_checks ADD COLUMN target_account_id TEXT NOT NULL DEFAULT ''")
    if 'simulated_reply' not in columns:
        db.execute("ALTER TABLE admin_pool_checks ADD COLUMN simulated_reply TEXT NOT NULL DEFAULT ''")
    db.execute('''CREATE TABLE IF NOT EXISTS admin_pool_check_scratch(
        id TEXT PRIMARY KEY, platform TEXT NOT NULL)''')

    db.execute("UPDATE admin_pool_checks SET url='' WHERE state NOT IN ('queued','running') AND url!=''")


def _parse_target(platform, value):
    try:
        url = c.validate_url(value.strip())
        provider, mode = c.classify(url)
        if provider != platform or (mode not in ('post', 'choice', 'stories')
                                        and not (platform == 'bilibili' and mode == 'resolve')):
            raise ValueError
        parts = urlsplit(url)
        normalized = url if platform in ('youtube','bilibili') else urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))
        capture_mode = 'stories' if mode == 'stories' else 'post'
        single_story = bool(platform == 'instagram' and capture_mode == 'stories'
                            and re.fullmatch(r'stories/[A-Za-z0-9._]+/\d+', parts.path.strip('/')))
        return normalized, capture_mode, single_story
    except (AttributeError, TypeError, ValueError):
        raise ValueError(FORM_ERRORS['link']) from None


def _post(platform, value):
    return _parse_target(platform, value)[0]


def start(platform, url='', account_id=''):
    if platform not in accounts.DOWNLOAD_PLATFORMS:
        raise ValueError(FORM_ERRORS['link'])
    account_id = (account_id or '').strip()
    if account_id and not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', account_id):
        raise ValueError('Invalid account selection.')
    target = _post(platform, url) if url and url.strip() else ''
    explicit = bool(target)
    if frozen() or not c.get_setting('enabled', False):
        raise ValueError(FORM_ERRORS['disabled'])
    with c.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if not features.download_enabled(platform, db):
            raise ValueError(FORM_ERRORS['feature'])
        previous = db.execute('SELECT url,explicit,state,requested,target_account_id FROM admin_pool_checks WHERE platform=?',
                              (platform,)).fetchone()
        now = time.time()
        if previous:
            if previous['state'] == 'running' or (
                    previous['state'] == 'queued' and previous['requested'] >= now - QUEUE_TTL):
                if target and (target != previous['url'] or account_id != (previous['target_account_id'] or '')):
                    raise ValueError(FORM_ERRORS['busy'])
                return
        if not target:
            raise ValueError(FORM_ERRORS['missing'])
        db.execute("""INSERT INTO admin_pool_checks(platform,id,url,explicit,state,requested,target_account_id,simulated_reply)
            VALUES (?,?,?,?,'queued',?,?,'') ON CONFLICT(platform) DO UPDATE SET id=excluded.id,
            url=excluded.url,explicit=excluded.explicit,state='queued',requested=excluded.requested,
            started=NULL,finished=NULL,account_label='',revision=NULL,detail='',
            target_account_id=excluded.target_account_id,simulated_reply=''""",
            (platform, secrets.token_hex(12), target, explicit, now, account_id))


def latest(platform):
    with c.db() as db:
        row = db.execute('''SELECT state,requested,started,finished,account_label,revision,detail,
                            target_account_id,simulated_reply
                            FROM admin_pool_checks WHERE platform=?''', (platform,)).fetchone()
    return dict(row) if row else None


def _scratch(check_id):
    if not re.fullmatch(r'[0-9a-f]{24}', check_id):
        raise ValueError('Invalid check ID')
    return c.DATA / 'media' / ('.pool-check-' + check_id)


def _remove_scratch(check_id):
    root = _scratch(check_id)
    if root.is_symlink():
        raise ValueError('Invalid check directory')
    try:
        shutil.rmtree(root)
    except FileNotFoundError:
        pass
    c.retry_write(lambda db: db.execute('DELETE FROM admin_pool_check_scratch WHERE id=?', (check_id,)))


def cleanup_pending():
    with c.db() as db:
        rows = db.execute("""SELECT s.id FROM admin_pool_check_scratch s WHERE NOT EXISTS(
            SELECT 1 FROM admin_pool_checks p WHERE p.platform=s.platform AND p.id=s.id AND p.state='running')
            ORDER BY s.rowid LIMIT 16""").fetchall()
    for row in rows:
        try:
            _remove_scratch(row['id'])
        except (OSError, ValueError):
            logging.getLogger(__name__).warning('Could not clean registered pool check directory')


def recover(platform=None):
    # On startup, or when this platform's sole worker is idle after a failed checkpoint.
    query = "SELECT id FROM admin_pool_checks WHERE state='running'"
    parameters = ()
    if platform is not None:
        query += ' AND platform=?'
        parameters = (platform,)
    with c.db() as db:
        rows = db.execute(query, parameters).fetchall()
    for row in rows:
        c.retry_write(lambda db: db.execute("""UPDATE admin_pool_checks SET state='interrupted',url='',finished=?,detail=?
            WHERE id=? AND state='running'""",
            (time.time(), 'The check was interrupted. Submit a new check to retry.', row['id'])))
    cleanup_pending()


def run_next(platform):
    def claim(db):
        row = db.execute("SELECT * FROM admin_pool_checks WHERE platform=? AND state='queued'",
                         (platform,)).fetchone()
        if row:
            db.execute("UPDATE admin_pool_checks SET state='running',started=? WHERE id=?",
                       (time.time(), row['id']))
            return dict(row)

    check = c.retry_write(claim)
    if not check:
        return False
    if check['requested'] < time.time() - QUEUE_TTL:
        state, detail, sim = 'skipped', 'The check expired while waiting for the platform worker.', ''
    else:
        try:
            outcome = _run(check)
            state, detail, sim = (*outcome, '')[:3]
        except Exception:
            state, detail, sim = 'failed', 'The worker could not complete the check.', ''
    c.retry_write(lambda db: db.execute("""UPDATE admin_pool_checks SET state=?,url='',detail=?,simulated_reply=?,finished=?
        WHERE platform=? AND id=? AND state='running'""", (state, detail, sim, time.time(), platform, check['id'])))
    return True


def _current(platform, selected):
    pool = c.rpc(c.SECRET_SOCKET, '/accounts')[platform]
    item = next((item for item in pool['items'] if item['id'] == selected.get('id')), None)
    return pool, item


def _unavailable(pool):
    items = pool['items']
    if not items:
        return 'No credentials are configured.'
    if pool['policy'] == 'primary':
        items = [item for item in items if item['id'] == pool['primary']]
        if not items:
            return 'Select a primary account first.'
    enabled = [item for item in items if item['enabled']]
    if not enabled:
        return 'All eligible accounts are disabled.'
    if all(item.get('last_result') == 'auth_required' for item in enabled):
        return 'Sign in to the platform again and update the cookies.'
    return 'No eligible account has cookies.'


def _eligible(selected, item):
    return (item and item['enabled'] and (item.get('cookie_set') or item.get('browser_profile')) and
            (selected.get('browser_profile') or '') == (item.get('browser_profile') or '') and
            item['revision'] == selected['revision'])


def _until(timestamp):
    return datetime.fromtimestamp(timestamp, ZoneInfo('Asia/Hong_Kong')).strftime('%m-%d %H:%M:%S')


def _run(check):
    from ..platforms import worker

    platform = check['platform']
    if frozen() or not c.get_setting('enabled', False):
        return 'skipped', FORM_ERRORS['disabled']
    if not features.download_enabled(platform):
        return 'skipped', FORM_ERRORS['feature']
    until, reason = c.platform_cooldown(platform)
    if until > time.time():
        message = instagram_limit_message(reason, 'en') if platform == 'instagram' else 'The platform is cooling down'
        return 'skipped', message + '. Retry after ' + _until(until) + ' HKT.'
    try:
        storage.check(download=True)
        worker.disk_ok()
    except (OSError, ValueError) as error:
        if isinstance(error, worker.CaptureStorageError) or error.args == ('SSD 可用空間不足 5 GiB；保留工作',):
            return 'skipped', 'Free space is below the 5 GiB reserve.'
        if error.args == ('Bot 暫存已達 3 GiB，請管理員處理未交付工作',):
            return 'skipped', 'Pending downloads have reached the 3 GiB working limit.'
        return 'skipped', 'The service filesystem or temporary directory is unavailable.'

    target_id = (check.get('target_account_id') or '').strip()
    try:
        selected = c.rpc(c.SECRET_SOCKET, '/select',
                         {'platform': platform, 'id': target_id, 'admin_test': bool(target_id)})
        pool, item = _current(platform, selected)
    except (OSError, ValueError, KeyError):
        return 'failed', 'The credential broker is unavailable.'
    public = (platform in accounts.OPTIONAL_POOLS and selected.get('public')
              and not selected.get('cookies') and not pool['items'] and not target_id)
    if platform == 'bilibili' and (selected.get('browser_profile')
            or (public and (selected.get('id') or selected.get('cookies') != {}))
            or (target_id and target_id != selected.get('id') and not selected.get('reason'))):
        return 'skipped', 'The selected Bilibili account is unavailable.'
    if public:
        label, revision, method_tag = PUBLIC_LABEL, None, 'Public'
    elif selected.get('waiting_account'):
        return ('skipped', 'The selected account is waiting for browser verification.',
                'Bot → User: 等待此帳戶所選瀏覽器完成驗證。')
    elif target_id and selected.get('reason'):
        return 'skipped', selected['reason'], f'Bot → User: 此指定帳號目前無法使用（{selected["reason"]}）'
    elif not (selected.get('cookies') or selected.get('browser_profile')):
        reason = _unavailable(pool)
        return 'skipped', reason, f'Bot → User: 帳號池無可用憑證（{reason}）'
    elif not _eligible(selected, item):
        return 'skipped', 'Account or cookie settings changed. Run the check again.'
    else:
        label, revision = item['label'], selected['revision']
        if sum(account['label'] == label for account in pool['items']) > 1:
            label += ' (account …' + item['id'][-8:] + ')'
        method_tag = f'Browser ({selected["browser_profile"]})' if selected.get('browser_profile') else 'Cookies'
    with c.db() as db:
        db.execute("UPDATE admin_pool_checks SET account_label=?,revision=? WHERE id=? AND state='running'",
                   (label, revision, check['id']))

    # A test uses the normal adapter and rate budgets, without a Telegram job or delivery.
    root = _scratch(check['id'])
    with c.db() as db:
        db.execute('INSERT INTO admin_pool_check_scratch(id,platform) VALUES (?,?)', (check['id'], platform))
        root.mkdir(mode=0o700)
    try:
        target_url, capture_mode, single_story = _parse_target(platform, check['url'])
        if platform == 'bilibili' and c.classify(target_url)[1] == 'resolve':
            try:
                target_url = c.resolve(target_url)
            except (c.RateLimited, c.ResolutionDeferred):
                return 'skipped', 'Bilibili is paused or cooling down.'
            if c.classify(target_url) != ('bilibili', 'post'):
                return 'failed', FORM_ERRORS['link']
        job = {'id': check['id'], 'platform': platform, 'url': target_url, 'mode': capture_mode}
        if single_story:
            job['preferences'] = json.dumps({'instagram': {'story_scope': 'single'}})
        if selected.get('browser_profile'):
            job['browser_profile'] = selected['browser_profile']
            job['browser_subject'] = selected['browser_subject']
            job['profile_generation'] = selected['profile_generation']
        if platform in ('youtube','bilibili') and not public:
            job.update(account_id=selected['id'], account_revision=revision)
        deadline = time.monotonic() + CAPTURE_TIMEOUT
        result = worker.capture(job, selected.get('cookies', {}), root=root,
                                should_cancel=lambda: frozen() or not c.get_setting('enabled', False),
                                timeout=CAPTURE_TIMEOUT)
        if result is None:
            if not public and selected.get('id'):
                account_usage.record(
                    platform, selected['id'], 'admin_test', 'interrupted',
                    mode=capture_mode, method='browser' if selected.get('browser_profile') else 'cookies',
                    browser_profile=selected.get('browser_profile', ''), detail=FORM_ERRORS['disabled'],
                )
            return 'interrupted', FORM_ERRORS['disabled']
        state, detail = _outcome(result, root, platform=platform, public=bool(public),
                                 deadline=deadline, mode=capture_mode)
        if not public and selected.get('id'):
            account_usage.record(
                platform, selected['id'], 'admin_test',
                state if state in account_usage.OUTCOMES else 'failed',
                mode=capture_mode, method='browser' if selected.get('browser_profile') else 'cookies',
                browser_profile=selected.get('browser_profile', ''),
                media_count=len(result.get('files') or ()), detail=detail,
            )
        if platform == 'youtube' and not public and result.get('youtube_updated_revision') == revision + 1:
            selected = dict(selected, revision=revision + 1)
        try:
            pool, item = _current(platform, selected)
        except (OSError, ValueError, KeyError):
            return 'failed', 'Account settings could not be verified after the check.'
        if (public and pool['items']) or (not public and not _eligible(selected, item)):
            return 'skipped', 'Account settings changed during the check. Try again.'
        if platform == 'bilibili':
            if public:
                method_tag = 'Public · 匿名下載'
            elif result.get('auth_required'):
                method_tag = 'Cookies · 登入失效'
                worker._report_account(platform, selected, result)
            elif result.get('login_verified') is True:
                method_tag = 'Cookies · 已驗證登入'
            else:
                method_tag = 'Cookies · 未能核實登入'
            if state == 'passed':
                from ..platforms import bilibili
                details = bilibili.format_details(result.get('selected_format') or {})
                if details:
                    method_tag += ' · ' + details
        sim = _format_simulated_reply(state, detail, result, capture_mode=capture_mode,
                                      label=label, method_tag=method_tag, pinned=bool(target_id))
        return state, detail, sim
    except (TimeoutError, worker.CaptureTimeout):
        if not public and selected.get('id'):
            account_usage.record(
                platform, selected['id'], 'admin_test', 'failed',
                mode=capture_mode, method='browser' if selected.get('browser_profile') else 'cookies',
                browser_profile=selected.get('browser_profile', ''), detail='Download timed out (2 min limit).',
            )
        return ('failed', 'The download exceeded the two-minute timeout.',
                f'Bot → User: ⚠️ 下載逾時（2 分鐘上限） · Account: {label} ({method_tag})')
    except worker.CaptureStorageError:
        if not public and selected.get('id'):
            account_usage.record(
                platform, selected['id'], 'admin_test', 'failed',
                mode=capture_mode, method='browser' if selected.get('browser_profile') else 'cookies',
                browser_profile=selected.get('browser_profile', ''), detail='Free space fell below 5 GiB reserve.',
            )
        return 'failed', 'Free space fell below the 5 GiB reserve during the check.'
    finally:
        _remove_scratch(check['id'])


FAILURES = {
    'login_required': 'The platform requires sign-in or account verification.',
    'forbidden': 'The platform refused access to this post.',
    'unavailable': 'The post was deleted or is unavailable.',
    'challenge': 'The platform requested an additional verification step.',
    'bot_verification': 'The platform requested human verification.',
    'region_restricted': 'This content is region-restricted.',
    'network_error': 'The platform connection failed or timed out.',
    'conversion_failed': 'Video conversion failed.',
    'identity_unavailable': 'The browser is signed in, but its account identity could not be confirmed.',
    'account_mismatch': 'A different account is signed in to the assigned browser.',
    'busy': 'Another browser operation is in progress. Try again shortly.',
    'unknown': 'The selected browser session could not be verified.',
    'unsupported_media': 'This media format is unsupported.',
    'quoted_post_unavailable': 'Threads did not provide the quoted post. Try its own link if you can open it.',
    'unsupported_video': 'This video format is unsupported.',
    'live_unsupported': 'The video is live, upcoming, or still processing.',
    'storage_error': 'The download filesystem check failed.',
    'too_large': 'The file exceeds the 2000 MB download limit.',
    'empty_unconfirmed': 'The platform did not supply a verifiable list of media.',
    'extractor_error': 'The downloader could not parse the platform response.',
}


def _has_visual_stream(path, demuxer, timeout):
    # Pin a local demuxer just as the delivery worker does for video metadata.
    probe = subprocess.run(
        ['ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', demuxer,
         '-threads', '1', '-max_pixels', '67108864', '-i', str(path), '-select_streams', 'V:0',
         '-read_intervals', '%+#32', '-count_frames', '-show_entries', 'stream=width,height,nb_read_frames',
         '-of', 'json'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=timeout)
    if probe.returncode:
        return False
    streams = json.loads(probe.stdout).get('streams', [])
    return bool(streams and streams[0].get('width', 0) > 0 and streams[0].get('height', 0) > 0
                and str(streams[0].get('nb_read_frames', '')).isdecimal() and int(streams[0]['nb_read_frames']) > 0)


def _format_bytes(size):
    if type(size) is not int or size <= 0:
        return '0 B'
    if size >= 1024 * 1024:
        return f'{size / (1024 * 1024):.1f} MB'
    return f'{max(1, round(size / 1024))} KB'


def _format_simulated_reply(state, detail, result, *, capture_mode, label, method_tag, pinned):
    selection = 'Pinned account' if pinned else 'Pool policy'
    scope = 'Story' if capture_mode == 'stories' else 'Post / Video'
    files = result.get('files') or []
    if state == 'passed':
        if not files and capture_mode == 'stories':
            return (f'Bot → User: ℹ️ 目前沒有可下載的限時動態（帳號認證正常） · '
                    f'{selection}: {label} [{method_tag}] · Scope: {scope}')
        items = []
        for entry in files[:5]:
            suffix = Path(entry.get('path', '')).suffix.lower()
            kind = 'photo' if suffix in ('.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.avif') else 'video'
            items.append(f'{kind} ({_format_bytes(entry.get("size", 0))})')
        more = f' +{len(files) - 5} more' if len(files) > 5 else ''
        return (f'Bot → User: ✅ 傳送 {len(files)} 個媒體項目 [{", ".join(items)}{more}] · '
                f'{selection}: {label} [{method_tag}] · Scope: {scope}')
    return f'Bot → User: ⚠️ {detail} · {selection}: {label} [{method_tag}] · Scope: {scope}'


def _outcome(result, root, *, platform, public, deadline, mode='post'):
    diagnostic = result.get('instagram_diagnostic') or {}
    status = diagnostic.get('status')
    redirect = diagnostic.get('redirect')
    if result.get('retry_at'):
        state, reason = 'skipped', 'The platform requested a cooldown'
        if platform == 'instagram':
            code = result_reason(result)
            reason = instagram_limit_message(code, 'en')
            if code.startswith('http_') and code != 'http_429':
                state = 'failed'
        elif result.get('wait_reason') == 'quota':
            reason = 'The per-minute media limit was reached'
        elif 429 in (result.get('http_errors') or []):
            reason = 'The platform returned HTTP 429'
        return state, reason + '. Retry after ' + _until(result['retry_at']) + ' HKT.'
    if platform == 'instagram' and result_reason(result) == 'local_request_budget':
        return 'failed', instagram_limit_message('local_request_budget', 'en') + '.'
    if type(status) is int and 300 <= status < 400:
        target = {'home': 'home page', 'login': 'login page', 'verification': 'verification page'}.get(redirect)
        if target:
            source = 'home page' if diagnostic.get('endpoint') == 'home' else 'request'
            return 'failed', f'Instagram {source} returned HTTP {status} and redirected to the {target}.'
        return 'failed', f'Instagram redirected the request (HTTP {status}).'
    if type(status) is int and 400 <= status <= 599:
        return 'failed', f'Instagram returned HTTP {status}.'
    if platform == 'youtube':
        message = youtube_profile_media_error(result, english=True)
        if message:
            return 'failed', message
    if result.get('oversize'):
        return 'failed', FAILURES['too_large']
    if result.get('auth_required'):
        return 'failed', FAILURES['login_required']
    if result.get('failure') in FAILURES:
        return 'failed', FAILURES[result['failure']]
    if result.get('no_media'):
        return 'failed', 'The post has no images or videos.'
    files = result.get('files') or []
    if (mode == 'stories' and result.get('code') == 0 and not result.get('error')
            and not result.get('failure') and result.get('story_listing') == 'empty' and not files):
        if bool(result.get('cookie_used')) != (not public) and not result.get('profile_diagnostic'):
            return 'failed', 'Cookie use did not match the selected account.'
        return 'passed', 'Authenticated story check succeeded (this user has no active stories right now).'
    if result.get('code') != 0 or result.get('error') or result.get('failure') or result.get('partial'):
        if files:
            return 'failed', 'Only part of the post was downloaded.'
        errors = result.get('http_errors') or []
        status = next((v for v in reversed(errors) if v in (401, 403, 404, 429)), None)
        return 'failed', (f'The platform returned HTTP {status}.' if status else 'The platform did not provide more information about this failure.')
    if not files:
        return 'failed', 'The downloader produced no verifiable media.'
    if platform == 'bilibili' and (len(files) != 1 or result.get('login_verified') is not (not public)):
        return 'failed', 'Bilibili login or single video output could not be verified.'
    if bool(result.get('cookie_used')) != (not public):
        return 'failed', 'Cookie use did not match the selected account.'
    for entry in files:
        path = Path(entry['path'])
        demuxer = PROBE_FORMATS.get(path.suffix.lower())
        if (path.parent != root or path.is_symlink() or not path.is_file()
                or not demuxer
                or not (0 < path.stat().st_size == entry.get('size'))):
            return 'failed', 'The downloaded file is incomplete or could not be verified.'
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            if not _has_visual_stream(path, demuxer, min(remaining, 10)):
                return 'failed', 'The downloaded file is not a recognized image or video.'
        except FileNotFoundError:
            return 'failed', 'Install ffprobe to verify media.'
        except subprocess.TimeoutExpired:
            return 'failed', 'Media verification timed out.'
    return 'passed', f'Downloaded and verified {len(files)} media files.'
