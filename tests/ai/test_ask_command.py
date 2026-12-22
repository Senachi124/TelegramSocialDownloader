"""Verify Telegram /ask command with Gemini 4 Carbon (medium), quoted context/media, and user media uploads."""
import base64
import io
import json
import os
from pathlib import Path
from queue import Queue
import socketserver
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from tests.telegram.test_runtime import _TEST_ROOT
from media_bot.accounts import api_keys, broker
from media_bot.ai import ask
from media_bot import core
from media_bot.core import features, limits
from media_bot.telegram import access, group_menu, inbox, polling as worker
from media_bot.web.admin import actions, feature_controls, service_tests, views
from media_bot.ai.translations import image_cache


JPEG_BYTES = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
PNG_BYTES = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde'
PDF_BYTES = b'%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n'
MP4_BYTES = b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom'
OGG_BYTES = b'OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00\x01\x00\x00\x00'


class _FakeHTTPResponse:
    def __init__(self, status_code, body=None, raw_bytes=b''):
        self.status_code = status_code
        self._body = body or {}
        self.raw = io.BytesIO(raw_bytes)

    def json(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class AskCommandTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=_TEST_ROOT))
        self.root = Path(folder)
        self.enterContext(patch.object(core, 'DATA', self.root))
        self.enterContext(patch.dict(os.environ, {
            'MEDIA_BOT_DATA': str(self.root),
            'MEDIA_BOT_SECRET_DIR': str(self.root / 'private'),
            'MEDIA_BOT_MAINTENANCE_PROFILES': str(self.root / 'no-profiles.json'),
            'MEDIA_BOT_API_BASE': 'https://api.telegram.org',
        }))
        core.initialize()
        core.setting('enabled', True)
        access.set_owner(123)
        ask._prompts.clear()
        ask._albums.clear()
        worker._transport.token = '123456:SyntheticBotToken'
        self.queue = self.enterContext(patch.object(worker, '_TRANSLATIONS'))
        self.enterContext(patch.object(worker, '_TRANSLATION_BUSY', Queue()))
        self.tg_calls = []

        def fake_telegram(method, data=None, files=None):
            self.tg_calls.append((method, data, files))
            if method == 'sendMessage':
                return {'message_id': 900 + len(self.tg_calls)}
            if method == 'getMe':
                return {'is_bot': True, 'id': 777, 'username': 'fixture_bot'}
            return {'ok': True}

        self.telegram = self.enterContext(patch.object(worker, 'telegram', side_effect=fake_telegram))
        self.rpc = self.enterContext(patch.object(core, 'rpc', return_value={
            'keys': ['sk-unused-openai'],
            'gemini_keys': ['AIzaTestCarbonKey'],
        }))

    def dispatch(self, request=None):
        if request is None:
            request = self.queue.put_nowait.call_args.args[0]
        self.queue.get.side_effect = [request, StopIteration]
        with self.assertRaises(StopIteration):
            worker._translation_loop()
        self.queue.task_done.assert_called_once()

    def test_text_only_ask_uses_gemini_4_carbon_medium_and_skips_thoughts(self):
        gemini_calls = []

        def fake_post(session, url, json=None, headers=None, **kwargs):
            gemini_calls.append((url, json, headers))
            return _FakeHTTPResponse(200, {
                'candidates': [{
                    'finishReason': 'STOP',
                    'content': {'parts': [
                        {'text': 'hidden chain-of-thought', 'thought': True},
                        {'text': 'Carbon medium answer.'},
                    ]},
                }],
            })

        msg = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123},
            'message_id': 10,
            'text': '/ask Explain CAP theorem concisely.',
        }
        worker._admit_ask(msg)
        with patch('requests.Session.post', fake_post):
            self.dispatch()

        self.assertEqual(len(gemini_calls), 1)
        url, payload, headers = gemini_calls[0]
        self.assertEqual(url, 'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-carbon:generateContent')
        self.assertEqual(headers['x-goog-api-key'], 'AIzaTestCarbonKey')
        self.assertEqual(
            payload['generationConfig']['thinkingConfig'],
            {'thinkingLevel': 'medium', 'includeThoughts': False},
        )
        self.assertEqual(payload.get('tools'), [{'googleSearch': {}}])
        self.assertIn('Google Search', payload['systemInstruction']['parts'][0]['text'])
        self.assertEqual(payload['contents'][0]['parts'], [{'text': 'Explain CAP theorem concisely.'}])
        self.assertEqual(self.tg_calls[0][0], 'sendMessage')
        self.assertEqual(self.tg_calls[0][1]['text'], ask.PROCESSING)
        self.assertEqual(self.tg_calls[1][0], 'editMessageText')
        self.assertRegex(self.tg_calls[1][1]['text'], r'^Carbon medium answer\.\n\n<session id: [0-9a-f]{8}>$')

    def test_quoted_user_message_with_media_plus_user_uploaded_media_and_prompt(self):
        """User B quotes User A's message+media and uploads User B's own media+prompt."""
        file_map = {
            'quote-photo-id': ('photos/quote_chart.jpg', JPEG_BYTES),
            'user-png-id': ('documents/my_diagram.png', PNG_BYTES),
        }

        def fake_telegram(method, data=None, files=None):
            self.tg_calls.append((method, data, files))
            if method == 'sendMessage':
                return {'message_id': 50}
            if method == 'getFile':
                path, raw = file_map[data['file_id']]
                return {'file_id': data['file_id'], 'file_size': len(raw), 'file_path': path}
            if method == 'getMe':
                return {'is_bot': True, 'id': 777, 'username': 'fixture_bot'}
            return {'ok': True}

        self.telegram.side_effect = fake_telegram

        def fake_get(url, **kwargs):
            for path, raw in file_map.values():
                if url.endswith('/' + path):
                    return _FakeHTTPResponse(200, raw_bytes=raw)
            raise AssertionError(f'Unexpected GET {url}')

        captured_payloads = []

        def fake_post(session, url, json=None, headers=None, **kwargs):
            captured_payloads.append((url, json))
            return _FakeHTTPResponse(200, {
                'candidates': [{
                    'finishReason': 'STOP',
                    'content': {'parts': [{'text': 'Comparison of quoted chart vs your diagram.'}]},
                }],
            })

        chat = {'type': 'supergroup', 'id': -100999}
        core.setting('translation_groups', [-100999])
        access.observe({'id': 456, 'is_bot': False, 'first_name': 'Bob'})
        access.decide(456, 'approve')

        quoted_msg = {
            'message_id': 21,
            'chat': chat,
            'from': {'id': 789, 'is_bot': False, 'first_name': 'Alice'},
            'caption': 'Alice Q3 latency benchmark',
            'photo': [{'file_id': 'quote-photo-id', 'width': 800, 'height': 600, 'file_size': len(JPEG_BYTES)}],
        }
        user_msg = {
            'message_id': 22,
            'chat': chat,
            'from': {'id': 456, 'is_bot': False, 'first_name': 'Bob'},
            'caption': '/ask@fixture_bot Compare my diagram with Alice benchmark',
            'caption_entities': [{'type': 'bot_command', 'offset': 0, 'length': len('/ask@fixture_bot')}],
            'reply_to_message': quoted_msg,
            'document': {
                'file_id': 'user-png-id',
                'file_name': 'my_diagram.png',
                'mime_type': 'image/png',
                'file_size': len(PNG_BYTES),
            },
        }

        worker._admit_ask(user_msg)
        with patch('requests.get', fake_get), patch('requests.Session.post', fake_post):
            self.dispatch()

        self.assertEqual(len(captured_payloads), 1)
        url, payload = captured_payloads[0]
        self.assertIn('gemini-4-carbon:generateContent', url)
        self.assertEqual(
            payload['generationConfig']['thinkingConfig'],
            {'thinkingLevel': 'medium', 'includeThoughts': False},
        )
        parts = payload['contents'][0]['parts']
        self.assertEqual(len(parts), 6)
        self.assertEqual(parts[0], {'text': '[Quote content]\nQuoted message:\nAlice Q3 latency benchmark'})
        self.assertEqual(parts[1], {'text': '[Quote media 1/1: photo (image/jpeg)]'})
        self.assertEqual(parts[2], {
            'inlineData': {
                'mimeType': 'image/jpeg',
                'data': base64.b64encode(JPEG_BYTES).decode('ascii'),
            }
        })
        self.assertEqual(parts[3], {'text': '[User prompt]\nCompare my diagram with Alice benchmark'})
        self.assertEqual(parts[4], {'text': '[User media 1/1: document (my_diagram.png) (image/png)]'})
        self.assertEqual(parts[5], {
            'inlineData': {
                'mimeType': 'image/png',
                'data': base64.b64encode(PNG_BYTES).decode('ascii'),
            }
        })
        self.assertEqual(self.tg_calls[-1][0], 'editMessageText')
        self.assertRegex(
            self.tg_calls[-1][1]['text'],
            r'^Comparison of quoted chart vs your diagram\.\n\n<session id: [0-9a-f]{8}>$',
        )

    def test_manual_text_quote_overrides_full_parent_text_while_retaining_parent_media(self):
        parts = ask.build_parts(
            user_text='Why did this spike?',
            quoted_text='p99 hit 420ms',
            quoted_media=[{'mime': 'application/pdf', 'b64': 'BBBB', 'label': 'document (report.pdf) (application/pdf)'}],
        )
        self.assertEqual(parts[0], {'text': '[Quote content]\nQuoted message:\np99 hit 420ms'})
        self.assertEqual(parts[1], {'text': '[Quote media 1/1: document (report.pdf) (application/pdf)]'})
        self.assertEqual(parts[2], {'inlineData': {'mimeType': 'application/pdf', 'data': 'BBBB'}})
        self.assertEqual(parts[3], {'text': '[User prompt]\nWhy did this spike?'})

    def test_inbox_skips_storing_ask_commands_and_indexes_ask_albums(self):
        updates = [
            {
                'update_id': 100,
                'message': {
                    'message_id': 1,
                    'media_group_id': 'grp-1',
                    'chat': {'id': 123, 'type': 'private'},
                    'from': {'id': 123, 'is_bot': False},
                    'caption': '/ask Compare both slides',
                    'photo': [{'file_id': 'f1', 'width': 100, 'height': 100, 'file_size': len(JPEG_BYTES)}],
                },
            },
            {
                'update_id': 101,
                'message': {
                    'message_id': 2,
                    'media_group_id': 'grp-1',
                    'chat': {'id': 123, 'type': 'private'},
                    'from': {'id': 123, 'is_bot': False},
                    'photo': [{'file_id': 'f2', 'width': 100, 'height': 100, 'file_size': len(PNG_BYTES)}],
                },
            },
        ]
        now = 1_700_000_000.0
        with patch('media_bot.telegram.inbox.time.time', return_value=now):
            inbox.store(updates)
        with core.db() as db:
            count = db.execute('SELECT count(*) FROM telegram_inbox').fetchone()[0]
        self.assertEqual(count, 0)
        with patch('media_bot.ai.ask.time.time', return_value=now + 5):
            specs = ask._resolve_attachments(updates[0]['message'])
        self.assertEqual([s['file_id'] for s in specs], ['f1', 'f2'])

    def test_detect_gemini_mime_supports_images_pdf_video_audio_and_utf8_text_and_rejects_binaries(self):
        self.assertEqual(ask.detect_gemini_mime(JPEG_BYTES, '', 'a.jpg'), 'image/jpeg')
        self.assertEqual(ask.detect_gemini_mime(PNG_BYTES, '', 'a.png'), 'image/png')
        self.assertEqual(ask.detect_gemini_mime(PDF_BYTES, 'application/pdf', 'doc.pdf'), 'application/pdf')
        self.assertEqual(ask.detect_gemini_mime(MP4_BYTES, 'video/mp4', 'clip.mp4'), 'video/mp4')
        self.assertEqual(ask.detect_gemini_mime(OGG_BYTES, 'audio/ogg', 'voice.ogg'), 'audio/ogg')
        self.assertEqual(ask.detect_gemini_mime(b'def hello():\n    return 42\n', 'text/x-python', 'app.py'), 'text/plain')
        with self.assertRaises(ask.UnsupportedMedia):
            ask.detect_gemini_mime(b'PK\x03\x04\x00\x00binaryzip', 'application/zip', 'archive.zip')

    def test_broker_ask_media_endpoint_validates_paths_and_serves_video_and_voice_dirs(self):
        token = '1234567:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi'
        cache_root = self.root / 'local-api-files'
        video_dir = cache_root / token / 'videos'
        video_dir.mkdir(parents=True)
        clip = video_dir / 'file_9.mp4'
        clip.write_bytes(MP4_BYTES)
        os.chmod(cache_root, 0o700)
        os.chmod(cache_root / token, 0o700)
        os.chmod(video_dir, 0o700)
        os.chmod(clip, 0o600)

        secret_dir = self.root / 'private'
        secret_dir.mkdir(mode=0o700, exist_ok=True)
        (secret_dir / 'secrets.json').write_text(json.dumps({'token': token}))
        os.chmod(secret_dir / 'secrets.json', 0o600)

        sock_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        sock_path = str(sock_dir / 'b.sock')
        real_fstat = os.fstat
        with patch.object(image_cache, 'CACHE', cache_root), \
             patch.object(core, 'SECRET_SOCKET', sock_path), \
             patch('os.fstat') as fstat_mock:

            def root_owned_fstat(fd):
                st = real_fstat(fd)
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                       0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

            fstat_mock.side_effect = root_owned_fstat
            with socketserver.UnixStreamServer(sock_path, broker.Handler) as server:
                thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
                thread.start()
                try:
                    raw = ask._local_media(str(clip), len(MP4_BYTES))
                    self.assertEqual(raw, MP4_BYTES)
                    with self.assertRaises(ask.MediaReadError):
                        ask._local_media(str(cache_root / token / ' disallowed' / 'file_9.mp4'), len(MP4_BYTES))
                    with self.assertRaises(ask.MediaReadError):
                        ask._local_media(str(self.root / 'private' / 'secrets.json'), (secret_dir / 'secrets.json').stat().st_size)
                finally:
                    server.shutdown()
                thread.join(2)

    def test_bare_ask_sends_force_reply_prompt_and_disabled_feature_blocks_execution(self):
        bare = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123},
            'message_id': 30,
            'text': '/ask',
        }
        worker._admit_ask(bare)
        self.dispatch()
        self.assertEqual(self.tg_calls[-1][0], 'sendMessage')
        self.assertEqual(self.tg_calls[-1][1]['text'], ask.PROMPT)
        prompt_msg_id = 901

        followup = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123},
            'message_id': 31,
            'text': 'What is 6 * 7?',
            'reply_to_message': {
                'message_id': prompt_msg_id,
                'text': ask.PROMPT,
                'from': {'is_bot': True, 'username': 'fixture_bot'},
            },
        }
        self.queue.reset_mock()
        self.tg_calls.clear()
        worker._admit_ask(followup)
        with patch('requests.Session.post', return_value=_FakeHTTPResponse(200, {
            'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': '42'}]}}],
        })) as post_mock:
            self.dispatch()
            sent_parts = post_mock.call_args.kwargs['json']['contents'][0]['parts']
            self.assertEqual(sent_parts, [{'text': 'What is 6 * 7?'}])
        self.assertRegex(self.tg_calls[-1][1]['text'], r'^42\n\n<session id: [0-9a-f]{8}>$')

        # Disabling feature:ask rejects admission without forwarding media or calling Gemini.
        features.set_enabled('ask', False)
        self.queue.reset_mock()
        self.tg_calls.clear()
        self.rpc.reset_mock()
        blocked = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123},
            'message_id': 32,
            'caption': '/ask secret photo',
            'photo': [{'file_id': 'p1', 'width': 10, 'height': 10, 'file_size': 10}],
        }
        worker._admit_ask(blocked)
        buffered = self.queue.put_nowait.call_args.args[0][0]
        self.assertNotIn('photo', buffered)
        self.dispatch()
        self.assertEqual(self.tg_calls[-1][1]['text'], ask.DISABLED)
        self.rpc.assert_not_called()

    def test_admin_ask_simulator_calls_gemini_4_carbon_medium_without_exposing_key(self):
        store = {}
        saved = api_keys.edit(store, {'action': 'save', 'provider': 'gemini', 'label': 'Carbon-Key', 'key': 'AIzaSuperSecretCarbonKey'})

        def fake_rpc(_sock, path, payload=None):
            if path == '/translation/select-key':
                return api_keys.by_id(store, payload['provider'], payload['id'])
            if path == '/translation/keys':
                return {'keys': [], 'gemini_keys': api_keys.selected(store, 'gemini')}
            if path == '/local-api/status':
                return {'credentials_set': True}
            if path == '/translation/status':
                return {'keys': [], 'gemini_keys': api_keys.summary(store, 'gemini')}
            raise AssertionError(f'Unexpected RPC {path}')

        captured = []

        def fake_post(session, url, json=None, headers=None, **kwargs):
            captured.append((url, json, headers))
            return _FakeHTTPResponse(200, {
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'Window is 03:00–05:00 HKT.'}]}}],
            })

        with patch.object(service_tests.c, 'rpc', side_effect=fake_rpc), \
             patch('requests.Session.post', fake_post):
            res = service_tests.run_ask_test({
                'target': f'gemini:{saved["id"]}',
                'quote': 'Maintenance 03:00–05:00 HKT',
                'text': 'When is maintenance?',
            })
        self.assertTrue(res['ok'])
        self.assertIn('gemini-4-carbon · medium', res['provider'])
        self.assertIn('Carbon-Key', res['provider'])
        self.assertEqual(res['reply'], 'Window is 03:00–05:00 HKT.')
        self.assertNotIn('AIzaSuperSecretCarbonKey', json.dumps(res))
        self.assertIn('gemini-4-carbon:generateContent', captured[0][0])
        self.assertEqual(
            captured[0][1]['generationConfig']['thinkingConfig'],
            {'thinkingLevel': 'medium', 'includeThoughts': False},
        )
        self.assertEqual(
            captured[0][1]['contents'][0]['parts'],
            [
                {'text': '[Quote content]\nQuoted message:\nMaintenance 03:00–05:00 HKT'},
                {'text': '[User prompt]\nWhen is maintenance?'},
            ],
        )

        with patch.object(views.c, 'rpc', side_effect=fake_rpc):
            html = views.keys('', ask_test=res)
        self.assertIn('Simulate Telegram /ask', html)
        self.assertIn('/ask model &amp; web search', html)
        self.assertIn('Window is 03:00–05:00 HKT.', html)
        self.assertNotIn('AIzaSuperSecretCarbonKey', html)

    def test_admin_panel_model_switching_web_search_toggle_quota_notice_and_menu_sync(self):
        cfg = ask.load_settings()
        self.assertEqual(cfg['model'], 'gemini-4-carbon')
        self.assertEqual(cfg['effective_thinking_level'], 'medium')
        self.assertTrue(cfg['web_search'])

        # Switch to Gemini 4 Hydrogen + xhigh reasoning with web search turned off via /keys form
        actions.manage('ask-settings', {
            'model': 'gemini-4-hydrogen',
            'thinking_level': 'xhigh',
            'web_search': '0',
        })
        cfg2 = ask.load_settings()
        self.assertEqual(cfg2['model'], 'gemini-4-hydrogen')
        self.assertEqual(cfg2['effective_thinking_level'], 'xhigh')
        self.assertFalse(cfg2['web_search'])

        # Switch to Gemini 4 Carbon while keeping xhigh selected -> effective level clamps safely to high
        dest = actions.manage('features', {
            'action': 'ask-settings',
            'model': 'gemini-4-carbon',
            'thinking_level': 'xhigh',
            'web_search': '1',
        })
        self.assertEqual(dest, 'features#ask')
        cfg3 = ask.load_settings()
        self.assertEqual(cfg3['model'], 'gemini-4-carbon')
        self.assertEqual(cfg3['thinking_level'], 'xhigh')
        self.assertEqual(cfg3['effective_thinking_level'], 'high')
        self.assertTrue(cfg3['web_search'])

        features_html = feature_controls.panel('')
        self.assertIn('/ask model &amp; web search settings', features_html)
        self.assertIn('Gemini 4 Carbon', features_html)

        # Verify switched model endpoint & web_search=False omits tools
        actions.manage('ask-settings', {
            'model': 'gemini-4-hydrogen',
            'thinking_level': 'medium',
            'web_search': '0',
        })
        calls = []

        def fake_post(session, url, json=None, headers=None, **kwargs):
            calls.append((url, json))
            return _FakeHTTPResponse(200, {
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': 'Hydrogen reply.'}]}}],
            })

        msg = {'chat': {'type': 'private', 'id': 123}, 'from': {'id': 123}, 'message_id': 77, 'text': '/ask Hi'}
        worker._admit_ask(msg)
        with patch('requests.Session.post', fake_post):
            self.dispatch()
        self.assertEqual(calls[0][0], 'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent')
        self.assertNotIn('tools', calls[0][1])
        self.assertRegex(self.tg_calls[-1][1]['text'], r'^Hydrogen reply\.\n\n<session id: [0-9a-f]{8}>$')

        # HTTP 429 surfaces explicit quota guidance
        self.queue.reset_mock()
        self.tg_calls.clear()
        worker._admit_ask(msg)
        with patch('requests.Session.post', return_value=_FakeHTTPResponse(429, {})):
            self.dispatch()
        self.assertEqual(self.tg_calls[-1][1]['text'], ask.QUOTA_EXCEEDED)

        # group_menu.sync_all synchronizes once per state digest
        menu_store = {}
        short_store = {}
        desc_store = {}

        def fake_menu_send(method, payload):
            lang = payload.get('language_code', '')
            if method == 'setMyShortDescription':
                short_store[lang] = payload['short_description']
                return {'ok': True}
            if method == 'getMyShortDescription':
                return {'short_description': short_store[lang]}
            if method == 'setMyDescription':
                desc_store[lang] = payload['description']
                return {'ok': True}
            if method == 'getMyDescription':
                return {'description': desc_store[lang]}
            if method == 'setChatMenuButton':
                return {'ok': True}
            if method == 'getChatMenuButton':
                return {'type': 'commands'}
            key = (json.dumps(payload['scope'], sort_keys=True), lang)
            if method == 'setMyCommands':
                menu_store[key] = payload['commands']
                return {'ok': True}
            if method == 'getMyCommands':
                return menu_store.get(key, [])
            raise AssertionError(method)

        access.observe({'id': 555, 'is_bot': False, 'first_name': 'ApprovedUser'})
        access.decide(555, 'approve')
        self.assertTrue(group_menu.sync_all(fake_menu_send))
        # Second call with unchanged users/groups/commands is a no-op
        self.assertFalse(group_menu.sync_all(lambda *a: self.fail('Should be cached by digest')))
        approved_cmds = menu_store[(json.dumps({'type': 'chat', 'chat_id': 555}, sort_keys=True), '')]
        self.assertIn('ask', [c['command'] for c in approved_cmds])

    def test_quoting_bot_response_continues_multi_turn_session_with_branching_and_direct_reply(self):
        next_mid = [500]

        def fake_telegram(method, data=None, files=None):
            self.tg_calls.append((method, data, files))
            if method == 'sendMessage':
                next_mid[0] += 1
                return {'message_id': next_mid[0]}
            if method == 'getMe':
                return {'is_bot': True, 'id': 777, 'username': 'fixture_bot'}
            return {'ok': True}

        self.telegram.side_effect = fake_telegram
        gemini_histories = []
        replies = iter([
            'Stored code ALPHA-7.',
            'Your code is ALPHA-7.',
            '7 * 3 = 21.',
            'Branching directly off turn 1.',
            'Explaining highlighted ALPHA-7.',
        ])

        def fake_post(session, url, json=None, headers=None, **kwargs):
            gemini_histories.append(json['contents'])
            return _FakeHTTPResponse(200, {
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': next(replies)}]}}],
            })

        # Turn 1: initial /ask -> bot edits status message 501
        self.assertEqual(ask.SESSION_TTL, 6 * 60 * 60)
        turn1 = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 101,
            'text': '/ask Remember code ALPHA-7',
        }
        worker._admit_ask(turn1)
        with patch('requests.Session.post', fake_post):
            self.dispatch()
        turn1_rendered = self.tg_calls[-1][1]['text']
        sid_1 = ask.extract_session_id(turn1_rendered)
        self.assertRegex(sid_1, r'^[0-9a-f]{8}$')
        self.assertEqual(turn1_rendered, f'Stored code ALPHA-7.\n\n<session id: {sid_1}>')
        bot_msg_1 = {
            'message_id': 501,
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 777, 'is_bot': True, 'username': 'fixture_bot'},
            'text': turn1_rendered,
        }

        # Turn 2: quote bot_msg_1 WITH /ask -> bot edits status message 502 (same session_id!)
        self.queue.reset_mock()
        turn2 = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 102,
            'text': '/ask What code did I tell you?',
            'reply_to_message': bot_msg_1,
        }
        worker._admit_ask(turn2)
        with patch('requests.Session.post', fake_post):
            self.dispatch()
        turn2_rendered = self.tg_calls[-1][1]['text']
        self.assertEqual(turn2_rendered, f'Your code is ALPHA-7.\n\n<session id: {sid_1}>')
        bot_msg_2 = {
            'message_id': 502,
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 777, 'is_bot': True, 'username': 'fixture_bot'},
            'text': turn2_rendered,
        }
        self.assertEqual(gemini_histories[1], [
            {'role': 'user', 'parts': [{'text': 'Remember code ALPHA-7'}]},
            {'role': 'model', 'parts': [{'text': 'Stored code ALPHA-7.'}]},
            {'role': 'user', 'parts': [{'text': 'What code did I tell you?'}]},
        ])

        # Turn 3: quote bot_msg_2 WITHOUT typing /ask (direct continuation reply, same session_id!)
        turn3 = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 103,
            'text': 'Multiply its number by 3',
            'reply_to_message': bot_msg_2,
        }
        self.assertTrue(ask.session_reply(turn3))
        # Ensure inbox.store skips storing direct session replies in telegram_inbox
        inbox.store([{'update_id': 900, 'message': turn3}])
        with core.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM telegram_inbox').fetchone()[0], 0)

        self.queue.reset_mock()
        worker._admit_ask(turn3)
        with patch('requests.Session.post', fake_post):
            self.dispatch()
        self.assertEqual(self.tg_calls[-1][1]['text'], f'7 * 3 = 21.\n\n<session id: {sid_1}>')
        self.assertEqual(gemini_histories[2], [
            {'role': 'user', 'parts': [{'text': 'Remember code ALPHA-7'}]},
            {'role': 'model', 'parts': [{'text': 'Stored code ALPHA-7.'}]},
            {'role': 'user', 'parts': [{'text': 'What code did I tell you?'}]},
            {'role': 'model', 'parts': [{'text': 'Your code is ALPHA-7.'}]},
            {'role': 'user', 'parts': [{'text': 'Multiply its number by 3'}]},
        ])

        # Branching: quoting bot_msg_1 again does NOT include turn 2 or turn 3
        self.queue.reset_mock()
        branch = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 104,
            'text': 'Now branch from turn 1',
            'reply_to_message': bot_msg_1,
        }
        worker._admit_ask(branch)
        with patch('requests.Session.post', fake_post):
            self.dispatch()
        self.assertEqual(gemini_histories[3], [
            {'role': 'user', 'parts': [{'text': 'Remember code ALPHA-7'}]},
            {'role': 'model', 'parts': [{'text': 'Stored code ALPHA-7.'}]},
            {'role': 'user', 'parts': [{'text': 'Now branch from turn 1'}]},
        ])

        # Manual partial TextQuote on bot_msg_1 keeps history AND passes highlighted excerpt
        self.queue.reset_mock()
        partial_quote = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 105,
            'text': '/ask Explain this exact token',
            'reply_to_message': bot_msg_1,
            'quote': {'text': 'ALPHA-7', 'position': 12, 'is_manual': True},
        }
        worker._admit_ask(partial_quote)
        with patch('requests.Session.post', fake_post):
            self.dispatch()
        self.assertEqual(gemini_histories[4], [
            {'role': 'user', 'parts': [{'text': 'Remember code ALPHA-7'}]},
            {'role': 'model', 'parts': [{'text': 'Stored code ALPHA-7.'}]},
            {'role': 'user', 'parts': [
                {'text': '[Quote content]\nQuoted message:\nALPHA-7'},
                {'text': '[User prompt]\nExplain this exact token'},
            ]},
        ])

        # Other slash commands or bare download URLs replying to bot_msg_1 are never hijacked
        self.assertFalse(ask.session_reply({**turn3, 'text': '/translate Hello'}))
        self.assertFalse(ask.session_reply({**turn3, 'text': 'https://www.instagram.com/p/C1234567890/'}))

        # Independent /ask without quoting starts a brand-new session with a distinct session_id;
        # after 6h TTL expiry, cleanup_sessions reclaims the old session and quoting old bot_msg_1 gets a new session_id.
        replies2 = iter(['Fresh topic reply.', 'Post-expiry seeded reply.'])

        def fake_post2(session, url, json=None, headers=None, **kwargs):
            gemini_histories.append(json['contents'])
            return _FakeHTTPResponse(200, {
                'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': next(replies2)}]}}],
            })

        self.queue.reset_mock()
        fresh_msg = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 200,
            'text': '/ask Completely separate topic',
        }
        worker._admit_ask(fresh_msg)
        with patch('requests.Session.post', fake_post2):
            self.dispatch()
        sid_2 = ask.extract_session_id(self.tg_calls[-1][1]['text'])
        self.assertRegex(sid_2, r'^[0-9a-f]{8}$')
        self.assertNotEqual(sid_2, sid_1)

        future_now = time.time() + ask.SESSION_TTL + 5
        self.assertIsNone(ask.session_turn_id(123, 0, 501, now=future_now))
        ask.cleanup_sessions(now=future_now)
        with core.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM ask_turns').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM ask_bot_messages').fetchone()[0], 0)

        self.queue.reset_mock()
        post_expiry = {
            'chat': {'type': 'private', 'id': 123},
            'from': {'id': 123, 'is_bot': False},
            'message_id': 201,
            'text': '/ask Follow up after 6h expiry',
            'reply_to_message': bot_msg_1,
        }
        worker._admit_ask(post_expiry)
        with patch('requests.Session.post', fake_post2):
            self.dispatch()
        sid_3 = ask.extract_session_id(self.tg_calls[-1][1]['text'])
        self.assertRegex(sid_3, r'^[0-9a-f]{8}$')
        self.assertNotEqual(sid_3, sid_1)
        # Seeded model text in Gemini history must never include the old <session id: ...> footer
        self.assertEqual(gemini_histories[-1], [
            {'role': 'user', 'parts': [{'text': '(Earlier prompt)'}]},
            {'role': 'model', 'parts': [{'text': 'Stored code ALPHA-7.'}]},
            {'role': 'user', 'parts': [{'text': 'Follow up after 6h expiry'}]},
        ])


if __name__ == '__main__':
    unittest.main()
