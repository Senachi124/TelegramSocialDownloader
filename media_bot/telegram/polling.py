"""Telegram Bot API polling, update authorization, status updates, and command dispatch."""
import contextlib
import logging
from queue import Empty, Full, Queue
import threading
import time

from ..accounts import pool as accounts
from ..ai import ask
from .. import core as c
from ..core import features
from ..ai.translations import commands as translation
from . import access, bot_ui, group_download, group_menu, inbox, preferences
from .api import TelegramError, _transport, telegram

WAKE = {platform: threading.Event() for platform in accounts.DOWNLOAD_PLATFORMS}
# Striped locks bound memory while preventing duplicate initial status messages.
_STATUS_LOCKS = [threading.RLock() for _ in range(64)]
_TRANSLATIONS = Queue(maxsize=8)
_TRANSLATION_BUSY = Queue(maxsize=1)


def group_reply(chat_id, message_id, thread_id=None):
    destination = {'chat_id': chat_id, 'reply_parameters': {'message_id': message_id}}
    if thread_id is not None:
        destination['message_thread_id'] = thread_id
    return destination


def _job_reply(job):
    if job.get('group_chat_id') is not None:
        return group_reply(job['group_chat_id'], job['original_message_id'], job.get('message_thread_id'))
    return {'chat_id': job['chat']}


def status(job, text, buttons=None, *, force=False):
    with _STATUS_LOCKS[int(c.digest(job['id'])[:8], 16) % len(_STATUS_LOCKS)]:
        current = c.job_by_id(job['id'])
        if current and current['status_id']:
            job['status_id'] = current['status_id']
        if current and current['message'] == text and current['status_id'] and not buttons and not force:
            return
        c.update(job['id'], message=text)
        data = {'text': f"#{job['id'][:6]} · {text}"}
        if buttons:
            data['reply_markup'] = {'inline_keyboard': buttons}
        try:
            if job.get('status_id'):
                data.update(chat_id=job.get('group_chat_id') or job['chat'], message_id=job['status_id'])
                telegram('editMessageText', data)
            else:
                data.update(_job_reply(job))
                result = telegram('sendMessage', data)
                c.update(job['id'], status_id=result['message_id'])
                job['status_id'] = result['message_id']
        except Exception:
            pass  # The queue checkpoint is already committed.


def transition(job, text, **fields):
    # Save the safe alert classification and state together, even if Telegram is down.
    c.update(job['id'], message=text, **fields)
    status(job, text, force=True)


def choice(job):
    status(job, '要下載此貼文，還是作者全部限時動態？', [[
        {'text': '此貼文內容', 'callback_data': job['id'] + ':post'},
        {'text': '全部限時動態', 'callback_data': job['id'] + ':stories'},
    ]])


def bot_username():
    """Verify a group address against getMe, refreshing after a rename or token change."""
    now = time.monotonic()
    bot_id = getattr(_transport, 'token', '').partition(':')[0]
    if now < getattr(_transport, 'identity_until', 0) and bot_id == _transport.identity_id:
        return _transport.identity_username
    me = telegram('getMe', {})
    if not me.get('is_bot') or not me.get('username'):
        raise ValueError('無法取得 Telegram Bot 帳號')
    _transport.identity_username = me['username'].lower()
    _transport.identity_id = str(me['id'])
    _transport.identity_until = now + 60
    return _transport.identity_username


def authorized_update(u, *, from_inbox=False):
    callback = u.get('callback_query')
    message = callback.get('message', {}) if callback else u.get('message', {})
    actor = callback.get('from', {}) if callback else message.get('from', {})
    chat = message.get('chat', {})
    if chat.get('type') in ('group', 'supergroup'):
        target = group_download.target(message)
        # Durable group rows were admitted only after a successful getMe match.
        # Recheck membership here so a revocation while queued takes effect.
        return bool(not callback and target and access.allowed(actor.get('id'))
                    and (from_inbox or target == bot_username().lower()))
    if chat.get('type') != 'private' or actor.get('id') != chat.get('id') or actor.get('is_bot'):
        return False
    member = access.observe(actor)
    if not member:
        return False
    if member['state'] in ('owner', 'approved'):
        return True
    text = ('申請已收到，等待管理員批准。批准後請重新貼上下載連結。'
            if member['state'] == 'pending'
            else '此帳號目前沒有使用權限，請聯絡管理員。')
    if member['notify']:
        text += '\n你的 Telegram User ID：' + str(actor['id'])
        if callback:
            with contextlib.suppress(Exception):
                telegram('answerCallbackQuery', {
                    'callback_query_id': callback['id'], 'text': text, 'show_alert': True,
                })
        else:
            with contextlib.suppress(Exception):
                telegram('sendMessage', {'chat_id': chat['id'], 'text': text})
    return False


def handle_update(u, *, from_inbox=False):
    if not authorized_update(u, from_inbox=from_inbox):
        return
    message = u.get('message', {})
    if message.get('chat', {}).get('type') in ('group', 'supergroup'):
        _download_message(u['update_id'], message, message['from']['id'], in_group=True,
                          command=group_download.command(message))
        return
    if preferences.handle(u, telegram):
        return
    if bot_ui.handle(u, telegram):
        return
    if 'callback_query' in u:
        q = u['callback_query']
        message = q.get('message', {})
        chat = message.get('chat', {})
        if chat.get('type') != 'private':
            return
        parts = q.get('data', '').split(':')
        job = c.job_by_id(parts[0])
        if (not job or job['chat'] != q['from']['id'] or job['chat'] != chat['id']
                or len(parts) != 2 or parts[1] not in ('post', 'stories')):
            return
        with c.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not access.allowed(chat['id'], db):
                return
            changed = db.execute(
                "UPDATE jobs SET state='queued',mode=? WHERE id=? AND state='choice'",
                (parts[1], job['id']),
            ).rowcount
            reply = '已加入佇列' if changed else '此工作已處理'
            if changed and not features.download_enabled(job['platform'], db):
                reply = '已儲存選擇，等待 ' + accounts.LABELS[job['platform']] + ' 下載重新啟用。'
        with contextlib.suppress(Exception):
            telegram('answerCallbackQuery', {'callback_query_id': q['id'], 'text': reply})
        if changed:
            status(job, reply)
            WAKE[job['platform']].set()
        return
    m = u.get('message', {})
    chat = m.get('chat', {})
    if chat.get('type') != 'private' or m.get('from', {}).get('is_bot'):
        return
    chat_id = chat['id']
    text = m.get('text', '').strip()
    command = group_download.command(m)
    if command:
        if command[1] and command[1].lower() != bot_username().lower():
            return
        _download_message(u['update_id'], m, chat_id, command=command)
    elif text.startswith('/'):
        telegram('sendMessage', {'chat_id': chat_id, 'text': '未有這個指令，請輸入 /help 查看使用說明。'})
    else:
        _download_message(u['update_id'], m, chat_id)


def _download_message(update_id, message, requester, in_group=False, *, command=None):
    message_id = message.get('message_id')
    destination = {'chat_id': message['chat']['id']}
    routing = {}
    if in_group:
        thread = message.get('message_thread_id') if message.get('is_topic_message') else None
        destination = group_reply(message['chat']['id'], message_id, thread)
        routing = {'group_chat_id': message['chat']['id'], 'message_thread_id': thread}
    urls = group_download.command_urls(message, command) if command else c.extract_message_urls(message)
    if not urls:
        if not command and message.get('media_group_id'):
            return  # A shared album can be selected later with a reply.
        telegram('sendMessage', {
            **destination,
            'text': '請貼上 Instagram、TikTok、Twitter / X、Threads、YouTube 或 Bilibili HTTPS 連結，或用下載指令回覆含有連結的訊息或引文。',
        })
        return
    try:
        prefs = preferences.load(requester)
        if len(urls) > 1:
            key = c.enqueue_batch(f'{update_id}:batch', requester, urls, message_id, preferences=prefs, **routing)
            job = c.job_by_id(key)
            if not job['status_id']:
                status(job, f'已建立工作，處理 {len(urls)} 個連結')
            if job['state'] in ('queued', 'running', 'cooldown', 'sending'):
                WAKE[job['platform']].set()
        else:
            if in_group:
                routing['original_message_id'] = message_id
            key = c.enqueue(f'{update_id}:0', requester, urls[0], preferences=prefs, **routing)
            job = c.job_by_id(key)
            if job['state'] == 'choice':
                choice(job)
            elif not job['status_id']:
                status(job, (job.get('message') + '\n' if job.get('message') else '') + '解析中／等待下載')
            WAKE[job['platform']].set()
    except ValueError as error:
        if not in_group and len(urls) > 1 and message_id:
            destination['reply_parameters'] = {'message_id': message_id}
        telegram('sendMessage', {**destination, 'text': str(error)})


def _report_worker_error(label, error, health=None):
    logging.getLogger(__name__).warning(
        '%s failed (%s); retrying with progress preserved', label, type(error).__name__,
    )
    if health is not None:
        try:
            c.setting('telegram_health', health)
        except Exception:
            logging.getLogger(__name__).warning('Telegram health status unavailable; polling remains active')


def _admit_translation(message):
    match = translation.command(message)
    if not match and not translation.prompt_reply(message):
        return
    if not translation.authorized(message, match, bot_username):
        return
    thread = message.get('message_thread_id') if message.get('is_topic_message') else None
    reply = group_reply(message['chat']['id'], message['message_id'], thread)
    admitted = features.enabled('translation')
    # Notices need the actor and command scope for authorization at dispatch.
    notice = {
        'chat': {'id': reply['chat_id'], 'type': message['chat']['type']},
        'from': {'id': message['from']['id']},
        'text': match[0] if match else '',
    }
    try:
        _TRANSLATIONS.put_nowait((message if admitted else notice, reply, admitted))
    except Full:
        # Report one burst from the translation consumer, outside the polling thread.
        with contextlib.suppress(Full):
            _TRANSLATION_BUSY.put_nowait((notice, reply, admitted))


def _admit_ask(message):
    match = ask.command(message)
    if not match and not ask.prompt_reply(message) and not ask.session_reply(message):
        return
    if not ask.authorized(message, match, bot_username):
        return
    thread = message.get('message_thread_id') if message.get('is_topic_message') else None
    reply = group_reply(message['chat']['id'], message['message_id'], thread)
    admitted = features.enabled('ask')
    notice = {
        '_kind': 'ask',
        'chat': {'id': reply['chat_id'], 'type': message['chat']['type']},
        'from': {'id': message['from']['id']},
        'text': match[0] if match else '',
    }
    if match and match[1] is None and message['chat'].get('type') in ('group', 'supergroup'):
        notice['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(match[0])}]
    try:
        _TRANSLATIONS.put_nowait((message if admitted else notice, reply, admitted))
    except Full:
        with contextlib.suppress(Full):
            _TRANSLATION_BUSY.put_nowait((notice, reply, admitted))


def _translation_loop():
    while True:
        message, reply, admitted = _TRANSLATIONS.get()
        try:
            if ask.is_ask_item(message):
                handled = ask.handle(
                    message, telegram, lambda: _transport.token, reply,
                    bot_username=bot_username, admitted=admitted,
                )
                match = ask.command(message)
                is_prompt_reply = ask.prompt_reply(message)
            else:
                handled = translation.handle(
                    message, telegram, lambda: _transport.token, reply,
                    bot_username=bot_username, admitted=admitted,
                )
                match = translation.command(message)
                is_prompt_reply = translation.prompt_reply(message)
            if handled and match and match[1] and not is_prompt_reply and message['chat']['type'] in ('group', 'supergroup'):
                try:
                    group_menu.publish(message['from']['id'], message['chat']['id'], telegram)
                except Exception:
                    logging.getLogger(__name__).warning('Owner group menu registration unavailable')
        except Exception:
            logging.getLogger(__name__).warning('Telegram command reply unavailable')
        finally:
            _TRANSLATIONS.task_done()
            del message, reply
        try:
            notice, busy_reply, admitted = _TRANSLATION_BUSY.get_nowait()
        except Empty:
            continue
        try:
            handler = ask.handle if ask.is_ask_item(notice) else translation.handle
            handler(
                notice, telegram, lambda: _transport.token, busy_reply,
                bot_username=bot_username, admitted=admitted, busy=True,
            )
        except Exception:
            logging.getLogger(__name__).warning('Command busy notice unavailable')
        finally:
            _TRANSLATION_BUSY.task_done()


def poll(stop=None):
    stop = stop or threading.Event()
    while not stop.is_set():
        delay = 0
        try:
            if not c.get_setting('enabled', False):
                stop.wait(3)
                continue
            slots = inbox.capacity()
            if slots == 0:
                stop.wait(.2)
                continue
            offset = c.get_setting('telegram_offset', 0)
            updates = telegram('getUpdates', {
                'offset': offset, 'timeout': 25, 'limit': min(100, slots),
                'allowed_updates': ['message', 'callback_query'],
            })
            # Persist received commands before optional health reporting. Their
            # offset and inbox rows commit together; retry never reruns a handler.
            if any(group_download.target(u.get('message', {})) for u in updates):
                inbox.store(updates, bot_username=bot_username())
            else:
                inbox.store(updates)
            # Translation runs in memory only after the durable offset advances.
            for update in updates:
                if update['update_id'] < offset:
                    continue
                msg = update.get('message', {})
                try:
                    _admit_translation(msg)
                except Exception:
                    logging.getLogger(__name__).warning('Telegram translation admission unavailable')
                try:
                    _admit_ask(msg)
                except Exception:
                    logging.getLogger(__name__).warning('Telegram /ask admission unavailable')
            c.setting_many({'telegram_health': '已連線', 'telegram_last_poll': time.time()})
        except TelegramError as error:
            _report_worker_error(
                'Telegram polling', error,
                'Token／Webhook 設定需檢查' if error.code in (401, 409) else 'Telegram 暫時不可用',
            )
            delay = max(5, min(error.retry or 15, 60))
        except Exception as error:
            _report_worker_error('Telegram polling', error, '待設定或連線暫時中斷')
            delay = 5
        if delay:
            stop.wait(delay)
