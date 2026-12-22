"""Publish translation commands while preserving inherited Telegram menus."""
from functools import lru_cache
import hashlib
import json

from .. import core as c
from . import bot_ui


@lru_cache(maxsize=128)
def publish(owner, chat, send):
    if not bot_ui.is_owner(owner) or type(chat) is not int or chat >= 0:
        return False
    member = send('getChatMember', {'chat_id':chat, 'user_id':owner})
    if member['status'] in ('left','kicked') or member.get('is_member') is False:
        return False
    scopes = [{'type':'chat_member','chat_id':chat,'user_id':owner}]
    admin = member['status'] in ('administrator','creator')
    if admin:
        scopes.append({'type':'chat_administrators','chat_id':chat})
    scopes.append({'type':'chat','chat_id':chat})
    if admin:
        scopes.append({'type':'all_chat_administrators'})
    scopes.extend([{'type':'all_group_chats'}, {'type':'default'}])
    return _append_translate(scopes, send)


def publish_chat(chat, send):
    """Append to the private or group chat scope selected by the rollout."""
    if type(chat) is not int or chat == 0:
        raise ValueError('Invalid Telegram chat')
    inherited = 'all_private_chats' if chat > 0 else 'all_group_chats'
    return _append_translate([{'type':'chat','chat_id':chat},
                              {'type':inherited}, {'type':'default'}], send)


@lru_cache(maxsize=8)
def publish_owner(owner, send):
    if not bot_ui.is_owner(owner):
        return False
    scope = {'type': 'chat', 'chat_id': owner}
    for lang in ('zh', ''):
        target = {'scope': scope, 'language_code': lang}
        if send('getMyCommands', target) != bot_ui.OWNER_COMMANDS:
            send('setMyCommands', {**target, 'commands': bot_ui.OWNER_COMMANDS})
    return True


def _append_translate(scopes, send):
    extras = [row for row in bot_ui.OWNER_COMMANDS if row['command'] in ('translate', 'ask')]
    extra_names = {row['command'] for row in extras}
    # Resolve the effective menu before writing either language override.
    menus = {}
    for lang in ('','zh'):
        commands = []
        for scope in scopes:
            for code in ([lang,''] if lang else ['']):
                commands = send('getMyCommands', {'scope':scope,'language_code':code})
                if commands:
                    break
            if commands:
                break
        menus[lang] = [r for r in commands if r['command'] not in extra_names] + extras
    # Write Chinese first so a retry cannot shadow an inherited Chinese menu.
    for lang in ('zh',''):
        commands = menus[lang]
        target = {'scope':scopes[0], 'language_code':lang}
        if send('getMyCommands',target) != commands:
            send('setMyCommands',{**target,'commands':commands})
        if send('getMyCommands',target) != commands:
            raise RuntimeError('Telegram menu readback mismatch')
    return True


def sync_all(send):
    """Synchronize Telegram setMyCommands when commands, approved users, or groups change."""
    if not c.get_setting('enabled', False):
        return False
    owner = bot_ui.owner_id()
    if not owner:
        return False
    with c.db() as db:
        approved = sorted(r[0] for r in db.execute("SELECT id FROM bot_users WHERE state='approved'"))
    groups = sorted(g for g in c.get_setting('translation_groups', []) if type(g) is int and g < 0)
    payload = json.dumps({
        'public': bot_ui.COMMANDS,
        'owner_cmds': bot_ui.OWNER_COMMANDS,
        'owner': owner,
        'approved': approved,
        'groups': groups,
    }, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    if c.get_setting('telegram_commands_digest', '') == digest:
        return False
    bot_ui.publish_profile(send)
    for uid in approved:
        publish_chat(uid, send)
    for gid in groups:
        publish_chat(gid, send)
    c.setting('telegram_commands_digest', digest)
    return True
