"""Exercise translation feature changes between Telegram reception and dispatch."""
from pathlib import Path
from queue import Full, Queue
import tempfile
import unittest
from unittest.mock import patch

from tests.telegram.test_runtime import _TEST_ROOT
from media_bot import core
from media_bot.core import features
from media_bot.telegram import access, inbox, polling as worker
from media_bot.ai.translations import albums, commands


class TranslationFeatureTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=_TEST_ROOT))
        self.enterContext(patch.object(core, 'DATA', Path(folder)))
        core.initialize()
        access.set_owner(123)
        self.queue = self.enterContext(patch.object(worker, '_TRANSLATIONS'))
        self.enterContext(patch.object(worker, '_TRANSLATION_BUSY', Queue()))
        self.telegram = self.enterContext(patch.object(worker, 'telegram', return_value={'message_id': 2}))
        self.keys = self.enterContext(patch.object(core, 'rpc', return_value={'keys': ['test-key']}))
        self.translate = self.enterContext(patch.object(commands, 'translate', return_value='譯文'))
        self.message = {'chat': {'type': 'private', 'id': 123}, 'from': {'id': 123},
                        'message_id': 1, 'text': '/translate synthetic phrase'}

    def dispatch(self, request=None):
        if request is None:
            request = self.queue.put_nowait.call_args.args[0]
        self.queue.get.side_effect = [request, StopIteration]
        with self.assertRaises(StopIteration):
            worker._translation_loop()
        self.queue.task_done.assert_called_once()

    def assert_disabled_notice(self):
        self.telegram.assert_called_once_with('sendMessage', {
            'chat_id': 123, 'reply_parameters': {'message_id': 1}, 'text': commands.DISABLED})
        self.keys.assert_not_called()
        self.translate.assert_not_called()

    def test_disabled_at_admission_never_replays_original_after_reenabling(self):
        features.set_enabled('translation', False)
        self.message['photo'] = [{'file_id': 'synthetic-photo-id', 'file_size': 8}]
        worker._admit_translation(self.message)
        buffered = self.queue.put_nowait.call_args.args[0][0]
        self.assertNotIn('photo', buffered)
        self.assertEqual(buffered['text'], '/translate')
        features.set_enabled('translation', True)
        self.dispatch()
        self.assert_disabled_notice()

    def test_disabling_before_dispatch_blocks_queued_text_and_ocr(self):
        self.message['reply_to_message'] = {'photo': [{'file_id': 'synthetic', 'file_size': 8}]}
        self.message['text'] = '/translate'
        worker._admit_translation(self.message)
        features.set_enabled('translation', False)
        self.dispatch()
        self.assert_disabled_notice()

    def test_reenabled_translation_accepts_fresh_requests(self):
        features.set_enabled('translation', False)
        features.set_enabled('translation', True)
        worker._admit_translation(self.message)
        self.dispatch()
        self.translate.assert_called_once_with(['test-key'], 'synthetic phrase', None)

    def test_disabled_prompt_reply_only_keeps_routing_for_notice(self):
        features.set_enabled('translation', False)
        self.message.update(text='synthetic follow-up', reply_to_message={
            'message_id': 8, 'text': commands.PROMPT, 'from': {'is_bot': True, 'username': 'fixture_bot'}})
        with patch.object(worker, 'bot_username', return_value='fixture_bot'):
            worker._admit_translation(self.message)
        buffered = self.queue.put_nowait.call_args.args[0][0]
        self.assertEqual(buffered['text'], '')
        self.assertNotIn('reply_to_message', buffered)
        self.dispatch()
        self.assert_disabled_notice()

    def test_unaddressed_group_keeps_existing_command_scope_while_disabled(self):
        features.set_enabled('translation', False)
        self.message.update(chat={'id': -123, 'type': 'group'}, entities=[
            {'type': 'bot_command', 'offset': 0, 'length': len('/translate')}])
        self.telegram.return_value = []
        worker._admit_translation(self.message)
        self.dispatch()
        self.telegram.assert_called_once_with('getMyCommands', {
            'scope': {'type': 'chat_member', 'user_id': 123, 'chat_id': -123}})
        self.keys.assert_not_called()

    def test_overflow_rechecks_bare_command_scope_for_disabled_and_busy_notices(self):
        self.message.update(chat={'id': -123, 'type': 'group'}, entities=[
            {'type': 'bot_command', 'offset': 0, 'length': len('/translate')}])
        self.telegram.return_value = []
        self.queue.put_nowait.side_effect = Full
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.queue.reset_mock()
                self.telegram.reset_mock()
                features.set_enabled('translation', enabled)
                worker._admit_translation(self.message)
                self.assertEqual(worker._TRANSLATION_BUSY.qsize(), 1)
                self.dispatch(({}, {}, True))
                self.telegram.assert_called_once_with('getMyCommands', {
                    'scope': {'type': 'chat_member', 'user_id': 123, 'chat_id': -123}})

    def test_revoked_user_receives_no_pending_overflow_notice(self):
        self.message['chat'] = {'id': 456, 'type': 'private'}
        self.message['from'] = {'id': 456}
        access.observe(self.message['from'])
        access.decide(456, 'approve')
        self.queue.put_nowait.side_effect = Full
        worker._admit_translation(self.message)
        self.assertEqual(worker._TRANSLATION_BUSY.qsize(), 1)
        access.decide(456, 'revoke')
        self.dispatch(({}, {}, True))
        self.telegram.assert_not_called()

    def test_album_with_any_paused_member_cannot_resolve_as_complete(self):
        offset = 1
        for paused_index in (0, 1, 2):
            group = f'pause-boundary-{paused_index}'
            messages = []
            for index in range(3):
                enabled = index != paused_index
                features.set_enabled('translation', enabled)
                message = dict(self.message, message_id=offset, media_group_id=group, text='',
                               photo=[{'file_id': f'photo-{offset}', 'width': 8, 'height': 8, 'file_size': 8}])
                messages.append(message)
                inbox.store([{'update_id': offset, 'message': message}])
                offset += 1
            features.set_enabled('translation', True)
            with self.subTest(paused_index=paused_index):
                self.assertEqual(core.get_setting('telegram_offset'), offset)
                count = albums._cache.execute('''SELECT count(*) FROM translation_album_members m
                    JOIN translation_albums a ON a.id=m.album_id WHERE a.album=?''', (group,)).fetchone()[0]
                self.assertEqual(count, 0)
                for parent in messages:
                    command = dict(self.message, text='/translate', reply_to_message=parent)
                    with self.assertRaises(albums.AlbumUnavailable):
                        albums.resolve(command, 'fixture_bot')

        messages = [dict(self.message, message_id=offset + index, media_group_id='fresh-complete', text='',
                         photo=[{'file_id': f'fresh-{index}', 'width': 8, 'height': 8, 'file_size': 8}])
                    for index in range(2)]
        inbox.store([{'update_id': message['message_id'], 'message': message} for message in messages])
        command = dict(self.message, text='/translate', reply_to_message=messages[0])
        with patch.object(albums, 'QUIET_SECONDS', 0):
            pages = albums.resolve(command, 'fixture_bot')
        self.assertEqual([page[0]['file_id'] for page in pages], ['fresh-0', 'fresh-1'])


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class GeminiTranslationTests(unittest.TestCase):
    def test_api_keys_manages_gemini_and_openai_pools_independently(self):
        from media_bot.accounts import api_keys

        data = {}
        with self.assertRaises(ValueError):
            api_keys.edit(data, {'action': 'save', 'provider': 'gemini', 'label': 'Bad', 'key': 'sk-wrong-prefix'})
        first = api_keys.edit(data, {'action': 'save', 'provider': 'gemini', 'label': 'G1', 'key': 'AIzaExampleKeyOne'})
        second = api_keys.edit(data, {'action': 'save', 'provider': 'gemini', 'label': 'G2', 'key': 'AQ.AbExampleKeyTwo'})
        api_keys.edit(data, {'action': 'save', 'provider': 'openai', 'label': 'O1', 'key': 'sk-example-openai'})
        api_keys.edit(data, {'action': 'primary', 'provider': 'gemini', 'id': second['id']})
        self.assertEqual(api_keys.selected(data, 'gemini'), ['AQ.AbExampleKeyTwo', 'AIzaExampleKeyOne'])
        self.assertEqual(api_keys.selected(data, 'openai'), ['sk-example-openai'])
        api_keys.edit(data, {'action': 'disable', 'provider': 'gemini', 'id': first['id']})
        api_keys.edit(data, {'action': 'delete', 'provider': 'gemini', 'id': first['id']})
        self.assertEqual([item['label'] for item in api_keys.summary(data, 'gemini')], ['G2'])

    def test_admin_keys_view_includes_gemini_and_openai_sections(self):
        from media_bot.web.admin import views

        with patch.object(views.c, 'rpc', side_effect=[
            {'credentials_set': False},
            {'keys': [{'id': 'o1', 'label': 'OpenAI-1', 'primary': True, 'enabled': True}],
             'gemini_keys': [{'id': 'g1', 'label': 'Gemini-1', 'primary': True, 'enabled': True}]},
        ]):
            html = views.keys('')
        self.assertIn('Gemini API keys (Default)', html)
        self.assertIn('OpenAI API keys (Fallback)', html)
        self.assertIn('name="provider" value="gemini"', html)
        self.assertIn('name="provider" value="openai"', html)

    def test_translate_defaults_to_gemini_carbon_medium_and_skips_thoughts(self):
        calls = []

        def fake_post(self, url, json=None, headers=None, **kwargs):
            calls.append((url, json, headers))
            return _FakeResponse(200, {
                'candidates': [{
                    'finishReason': 'STOP',
                    'content': {'parts': [
                        {'text': 'internal reasoning', 'thought': True},
                        {'text': '你好世界'},
                    ]},
                }],
            })

        with patch('requests.Session.post', fake_post):
            out = commands.translate(['sk-openai'], 'Hello world', 'data:image/png;base64,AAAA', gemini_keys=['AIzaTestKey'])
        self.assertEqual(out, '你好世界')
        self.assertEqual(len(calls), 1)
        url, payload, headers = calls[0]
        self.assertEqual(url, commands.GEMINI_ENDPOINT)
        self.assertIn('gemini-4-carbon', url)
        self.assertEqual(headers['x-goog-api-key'], 'AIzaTestKey')
        self.assertEqual(payload['generationConfig']['thinkingConfig'], {'thinkingLevel': 'medium', 'includeThoughts': False})
        self.assertEqual(payload['contents'][0]['parts'][1], {'inlineData': {'mimeType': 'image/png', 'data': 'AAAA'}})

    def test_translate_falls_back_to_openai_when_gemini_fails(self):
        calls = []

        def fake_post(self, url, json=None, headers=None, **kwargs):
            calls.append((url, headers))
            if url == commands.GEMINI_ENDPOINT:
                return _FakeResponse(503, {})
            return _FakeResponse(200, {
                'status': 'completed',
                'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '備援譯文'}]}],
            })

        with patch('requests.Session.post', fake_post):
            out = commands.translate(['sk-openai'], 'Hello world', gemini_keys=['AIzaTestKey'])
        self.assertEqual(out, '備援譯文')
        self.assertEqual([url for url, _ in calls], [commands.GEMINI_ENDPOINT, commands.ENDPOINT])

    def test_quoted_ocr_uses_gemini_by_default_and_falls_back_to_openai(self):
        import json as json_lib
        calls = []

        def fake_post(self, url, json=None, headers=None, **kwargs):
            calls.append((url, json))
            if len(calls) == 1:
                return _FakeResponse(200, {
                    'candidates': [{
                        'finishReason': 'STOP',
                        'content': {'parts': [{'text': json_lib.dumps({'image_1': {'original': 'Hi', 'translation': '嗨'}})}]},
                    }],
                })
            if url == commands.GEMINI_ENDPOINT:
                return _FakeResponse(429, {})
            return _FakeResponse(200, {
                'status': 'completed',
                'output': [{'type': 'message', 'role': 'assistant', 'content': [
                    {'type': 'output_text', 'text': json_lib.dumps({'image_1': {'original': 'Bye', 'translation': '再見'}})}
                ]}],
            })

        with patch.object(commands.c, 'rpc', return_value={'keys': ['sk-openai'], 'gemini_keys': ['AIzaTestKey']}), \
             patch('requests.Session.post', fake_post):
            first = commands._read_quoted_group({}, ['data:image/jpeg;base64,AAAA'], '')
            second = commands._read_quoted_group({}, ['data:image/jpeg;base64,BBBB'], '')
        self.assertEqual(first, ['嗨'])
        self.assertEqual(second, ['再見'])
        self.assertEqual(calls[0][0], commands.GEMINI_ENDPOINT)
        self.assertEqual(calls[0][1]['generationConfig']['thinkingConfig'], {'thinkingLevel': 'medium', 'includeThoughts': False})
        self.assertEqual(calls[0][1]['generationConfig']['responseMimeType'], 'application/json')
        self.assertEqual(calls[1][0], commands.GEMINI_ENDPOINT)
        self.assertEqual(calls[2][0], commands.ENDPOINT)
