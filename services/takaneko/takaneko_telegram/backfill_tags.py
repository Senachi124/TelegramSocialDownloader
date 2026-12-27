"""One-off utility to prepend sender hashtags to previously delivered Takaneko posts.

Usage:
    python -m takaneko_telegram.backfill_tags --dry-run
    python -m takaneko_telegram.backfill_tags --delay 0.25
"""
import argparse
from html import escape, unescape
import json
import os
from pathlib import Path
import re
import time

from . import state as c
from . import takaneko_feed as feed
from . import transport
from .takaneko_content import _sender_hashtag, utf16_length

_SENDER_LINE_RE = re.compile(r'^發送者：(.+)$', re.MULTILINE)
_MAX_TELEGRAM_TEXT_UTF16 = 4096


def _load_senders_map():
    sender_file = os.getenv('TAKANEKO_SENDERS_FILE')
    if not sender_file:
        return {}
    try:
        data = json.loads(Path(sender_file).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _resolve_sender(post_id, html_text, senders_map):
    """Resolve sender name from archived source.json, falling back to the rendered header."""
    source = feed.post_directory(post_id) / 'source.json'
    if source.exists():
        try:
            detail = json.loads(source.read_text())
            author_id = detail.get('author_id')
            sender = senders_map.get(author_id) or detail.get('author_name') or ''
            if sender and sender != '未提供':
                return str(sender).strip()
        except (OSError, ValueError):
            pass
    match = _SENDER_LINE_RE.search(html_text or '')
    if match:
        sender = unescape(match.group(1)).strip()
        if sender and sender != '未提供':
            return sender
    return ''


def backfill_sent_posts(*, dry_run=False, limit=0, delay=0.25, edit_fn=None, sleep_fn=time.sleep):
    """Prepend clickable sender hashtags to previously delivered Takaneko text messages.

    Only edits part 0 (`position = 0`) of sent deliveries whose saved HTML does not
    already start with `#`. Updates `tk_parts.payload` after each successful edit so
    subsequent runs are idempotent.
    """
    edit = edit_fn or transport.telegram
    senders_map = _load_senders_map()
    with c.db() as db:
        rows = db.execute(
            """SELECT d.id AS delivery_id, d.post_id, d.user_id, p.position, p.payload, p.telegram_id
               FROM tk_deliveries d
               JOIN tk_parts p ON p.delivery_id = d.id
               WHERE p.position = 0 AND p.state = 'sent' AND p.telegram_id IS NOT NULL
               ORDER BY d.id ASC"""
        ).fetchall()

    stats = {'scanned': 0, 'candidates': 0, 'edited': 0, 'skipped': 0, 'failed': 0, 'items': []}
    processed_candidates = 0

    for row in rows:
        stats['scanned'] += 1
        try:
            payload = json.loads(row['payload'])
        except (TypeError, ValueError):
            stats['skipped'] += 1
            continue
        if not isinstance(payload, dict) or payload.get('kind') != 'text':
            stats['skipped'] += 1
            continue
        old_html = payload.get('html', payload.get('text', ''))
        if not isinstance(old_html, str) or not old_html.strip():
            stats['skipped'] += 1
            continue
        if old_html.lstrip().startswith('#'):
            stats['skipped'] += 1
            continue

        sender = _resolve_sender(row['post_id'], old_html, senders_map)
        hashtag = _sender_hashtag(sender)
        if not hashtag:
            stats['skipped'] += 1
            continue

        new_html = escape(hashtag) + '\n' + old_html
        if utf16_length(new_html) > _MAX_TELEGRAM_TEXT_UTF16:
            stats['skipped'] += 1
            stats['items'].append({
                'delivery_id': row['delivery_id'],
                'post_id': row['post_id'],
                'user_id': row['user_id'],
                'message_id': row['telegram_id'],
                'hashtag': hashtag,
                'status': 'skipped_too_long',
            })
            continue

        try:
            message_id = int(row['telegram_id'])
        except (TypeError, ValueError):
            stats['skipped'] += 1
            continue

        stats['candidates'] += 1
        if dry_run:
            stats['items'].append({
                'delivery_id': row['delivery_id'],
                'post_id': row['post_id'],
                'user_id': row['user_id'],
                'message_id': message_id,
                'hashtag': hashtag,
                'status': 'dry_run',
            })
            processed_candidates += 1
            if limit and processed_candidates >= limit:
                break
            continue

        if processed_candidates > 0 and delay > 0:
            sleep_fn(delay)

        ok = False
        error_code = None
        for attempt in range(2):
            try:
                edit('editMessageText', {
                    'chat_id': row['user_id'],
                    'message_id': message_id,
                    'text': new_html,
                    'parse_mode': 'HTML',
                })
                ok = True
                break
            except transport.TelegramError as err:
                error_code = err.code
                if err.code == 429 and attempt == 0:
                    sleep_fn(max(1, int(err.retry or 1)))
                    continue
                break
            except Exception as err:
                error_code = type(err).__name__
                break

        if ok:
            updated_payload = dict(payload)
            updated_payload['html'] = new_html
            with c.db() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(
                    'UPDATE tk_parts SET payload=? WHERE delivery_id=? AND position=?',
                    (json.dumps(updated_payload, ensure_ascii=False), row['delivery_id'], row['position']),
                )
            stats['edited'] += 1
            stats['items'].append({
                'delivery_id': row['delivery_id'],
                'post_id': row['post_id'],
                'user_id': row['user_id'],
                'message_id': message_id,
                'hashtag': hashtag,
                'status': 'edited',
            })
        else:
            stats['failed'] += 1
            stats['items'].append({
                'delivery_id': row['delivery_id'],
                'post_id': row['post_id'],
                'user_id': row['user_id'],
                'message_id': message_id,
                'hashtag': hashtag,
                'status': f'failed:{error_code}',
            })

        processed_candidates += 1
        if limit and processed_candidates >= limit:
            break

    return stats


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Prepend sender hashtags to previously delivered Takaneko Fanclub Telegram posts.'
    )
    parser.add_argument('--dry-run', action='store_true', help='Preview candidate edits without calling Telegram or updating the database.')
    parser.add_argument('--limit', type=int, default=0, help='Maximum number of candidate messages to process (0 = unlimited).')
    parser.add_argument('--delay', type=float, default=0.25, help='Seconds to sleep between Telegram edit requests (default: 0.25).')
    args = parser.parse_args(argv)
    result = backfill_sent_posts(dry_run=args.dry_run, limit=max(0, args.limit), delay=max(0.0, args.delay))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
