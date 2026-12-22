"""Interactive admin diagnostics for Translation API keys and Local Bot API."""
import base64
import hmac
import json
import os
import re
import socket
import time
from urllib.parse import urlsplit

from ... import core as c
from ...core import limits
from .forms import FormError


DEFAULT_SAMPLE = 'Good morning! Testing Telegram /translate response. ☀️'
DEFAULT_ASK_SAMPLE = 'Summarize the quoted note in one short sentence.'
DEFAULT_ASK_QUOTE = 'Server maintenance window is scheduled for 03:00–05:00 HKT.'
_TARGET_KEY = re.compile(r'^(gemini|openai):([0-9a-f]{1,64})$')
_GEMINI_TARGET_KEY = re.compile(r'^gemini:([0-9a-f]{1,64})$')


def encode_result(payload, csrf):
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode('utf-8')).decode('ascii')
    sig = hmac.digest(csrf.encode('utf-8'), raw.encode('ascii'), 'sha256').hex()
    return f'{raw}.{sig}'


def decode_result(cookie_value, csrf):
    if not isinstance(cookie_value, str) or '.' not in cookie_value or len(cookie_value) > 4096:
        return None
    raw, _, sig = cookie_value.partition('.')
    if not raw or not sig or not cookie_value.isascii():
        return None
    expected = hmac.digest(csrf.encode('utf-8'), raw.encode('ascii'), 'sha256').hex()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode('ascii')).decode('utf-8'))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def run_translation_test(form):
    from ...ai.translations import commands

    sample = (form.get('text') or '').strip() or DEFAULT_SAMPLE
    if len(sample) > 500 or any(ord(ch) < 32 and ch not in ('\n', '\r', '\t') for ch in sample):
        raise FormError('Enter a sample phrase up to 500 characters.')
    target = (form.get('target') or 'default').strip()
    started = time.monotonic()

    if target == 'default':
        bundle = c.rpc(c.SECRET_SOCKET, '/translation/keys')
        gkeys = bundle.get('gemini_keys', [])
        okeys = bundle.get('keys', [])
        if not gkeys and not okeys:
            return {
                'ok': False,
                'provider': 'Default pipeline (Gemini → OpenAI)',
                'input': sample,
                'reply': '暫時無法翻譯：尚未啟用任何 Gemini 或 OpenAI API key。',
                'latency_ms': 0,
            }
        if gkeys:
            try:
                out = commands._request_gemini_output(
                    gkeys, commands._gemini_payload(commands.INSTRUCTIONS, sample), read_timeout=25
                )
                return {
                    'ok': True,
                    'provider': f'Gemini ({commands.GEMINI_MODEL} · {commands.GEMINI_THINKING_LEVEL})',
                    'input': sample,
                    'reply': out[:800],
                    'latency_ms': int((time.monotonic() - started) * 1000),
                }
            except Exception:
                if not okeys:
                    return {
                        'ok': False,
                        'provider': f'Gemini ({commands.GEMINI_MODEL} · {commands.GEMINI_THINKING_LEVEL})',
                        'input': sample,
                        'reply': 'Gemini 請求失敗，且未設定 OpenAI 備援金鑰。請檢查金鑰有效性或配額。',
                        'latency_ms': int((time.monotonic() - started) * 1000),
                    }
        try:
            out = commands._request_output(
                okeys, commands._openai_payload(commands.INSTRUCTIONS, sample), read_timeout=25
            )
            route_label = f'Fallback → OpenAI ({commands.MODEL})' if gkeys else f'OpenAI ({commands.MODEL})'
            return {
                'ok': True,
                'provider': route_label,
                'input': sample,
                'reply': out[:800],
                'latency_ms': int((time.monotonic() - started) * 1000),
            }
        except Exception:
            return {
                'ok': False,
                'provider': 'Default pipeline (Gemini → OpenAI)',
                'input': sample,
                'reply': 'Gemini 與 OpenAI 翻譯測試均失敗，請檢查金鑰有效性或配額。',
                'latency_ms': int((time.monotonic() - started) * 1000),
            }

    match = _TARGET_KEY.fullmatch(target)
    if not match:
        raise FormError('Choose a valid API key or the default pipeline.')
    provider, key_id = match.groups()
    try:
        entry = c.rpc(c.SECRET_SOCKET, '/translation/select-key', {'provider': provider, 'id': key_id})
    except ValueError:
        raise FormError('Selected API key was not found. Reload API credentials.') from None

    provider_title = (f'Gemini ({commands.GEMINI_MODEL} · {commands.GEMINI_THINKING_LEVEL}) · {entry["label"]}'
                      if provider == 'gemini' else f'OpenAI ({commands.MODEL}) · {entry["label"]}')
    try:
        if provider == 'gemini':
            out = commands._request_gemini_output(
                [entry['key']], commands._gemini_payload(commands.INSTRUCTIONS, sample), read_timeout=25
            )
        else:
            out = commands._request_output(
                [entry['key']], commands._openai_payload(commands.INSTRUCTIONS, sample), read_timeout=25
            )
        return {
            'ok': True,
            'provider': provider_title,
            'input': sample,
            'reply': out[:800],
            'latency_ms': int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        reason = str(exc) if str(exc) in (
            'Gemini request failed', 'OpenAI request failed',
            'No available Gemini translation key', 'No available OpenAI translation key',
            'Gemini translation incomplete', 'Translation incomplete',
        ) else 'Upstream API rejected or timed out'
        return {
            'ok': False,
            'provider': provider_title,
            'input': sample,
            'reply': f'此金鑰測試失敗（{reason}）。',
            'latency_ms': int((time.monotonic() - started) * 1000),
        }


def run_ask_test(form):
    from ...ai import ask

    sample = (form.get('text') or '').strip() or DEFAULT_ASK_SAMPLE
    quote_sample = (form.get('quote') or '').strip()
    if (len(sample) > 500 or len(quote_sample) > 500
            or any(ord(ch) < 32 and ch not in ('\n', '\r', '\t') for ch in sample + quote_sample)):
        raise FormError('Enter sample text and optional quote up to 500 characters each.')
    target = (form.get('target') or 'default').strip()
    cfg = ask.load_settings()
    model = cfg['model']
    level = cfg['effective_thinking_level']
    web_search = cfg['web_search']
    search_tag = 'web search on' if web_search else 'web search off'
    base_provider = f'Gemini ({model} · {level} · {search_tag})'
    started = time.monotonic()

    if target == 'default':
        bundle = c.rpc(c.SECRET_SOCKET, '/translation/keys')
        gkeys = bundle.get('gemini_keys', [])
        provider_title = base_provider
        if not gkeys:
            return {
                'ok': False,
                'provider': provider_title,
                'input': sample,
                'quote': quote_sample,
                'reply': ask.NO_KEY,
                'latency_ms': 0,
            }
        keys_to_use = gkeys
    else:
        match = _GEMINI_TARGET_KEY.fullmatch(target)
        if not match:
            raise FormError('Choose a valid Gemini API key or the default Gemini pool.')
        try:
            entry = c.rpc(c.SECRET_SOCKET, '/translation/select-key', {'provider': 'gemini', 'id': match[1]})
        except ValueError:
            raise FormError('Selected Gemini API key was not found. Reload API credentials.') from None
        provider_title = f'{base_provider} · {entry["label"]}'
        keys_to_use = [entry['key']]

    try:
        out, meta = ask.ask_gemini(
            keys_to_use,
            user_text=sample,
            quoted_text=quote_sample,
            model=model,
            thinking_level=cfg['thinking_level'],
            web_search=web_search,
            read_timeout=45,
            with_meta=True,
        )
        return {
            'ok': True,
            'provider': provider_title,
            'input': sample,
            'quote': quote_sample,
            'reply': out[:800],
            'search_queries': meta.get('search_queries', []),
            'latency_ms': int((time.monotonic() - started) * 1000),
        }
    except ask.GeminiQuotaError:
        return {
            'ok': False,
            'provider': provider_title,
            'input': sample,
            'quote': quote_sample,
            'reply': ask.QUOTA_EXCEEDED,
            'latency_ms': int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        reason = str(exc) if str(exc) in (
            'Gemini request failed', 'No available Gemini translation key',
            'Gemini response incomplete', 'Gemini response empty',
        ) else 'Upstream API rejected or timed out'
        return {
            'ok': False,
            'provider': provider_title,
            'input': sample,
            'quote': quote_sample,
            'reply': f'/ask 金鑰測試失敗（{reason}）。',
            'latency_ms': int((time.monotonic() - started) * 1000),
        }


def run_local_api_test():
    status = c.rpc(c.SECRET_SOCKET, '/local-api/status')
    creds_set = bool(status.get('credentials_set'))
    try:
        api_base = limits.telegram_api_base()
    except ValueError as exc:
        return {'ok': False, 'detail': str(exc)}
    if api_base == 'https://api.telegram.org':
        return {
            'ok': True,
            'detail': ('Using standard Telegram Cloud Bot API (local server not active). '
                       + ('App credentials saved.' if creds_set else 'App credentials not saved.')),
        }
    parsed = urlsplit(api_base)
    host = parsed.hostname or '127.0.0.1'
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        with socket.create_connection((host, port), timeout=2.0):
            reachable = True
    except OSError:
        reachable = False
    if reachable and creds_set:
        return {
            'ok': True,
            'detail': f'Connected · Local Bot API server reachable at {host}:{port}.',
        }
    if reachable and not creds_set:
        return {
            'ok': False,
            'detail': f'Server reachable at {host}:{port}, but Telegram application ID/hash are not saved yet.',
        }
    return {
        'ok': False,
        'detail': f'Cannot connect to Local Bot API server at {host}:{port}. Check private-media-bot-local-api.service.',
    }
