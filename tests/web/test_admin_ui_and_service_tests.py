"""Verify Neon Blue UI/UX rules, 1-click sign-in mode switching, and core service admin tests."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.telegram.test_runtime import _TEST_ROOT
from media_bot.accounts import pool as accounts, api_keys, pool_checks
from media_bot import core
from media_bot.core import features
from media_bot.platforms import worker
from media_bot.web.admin import actions, service_tests, views


class AdminUIAndCoreServiceTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=_TEST_ROOT))
        self.root = Path(folder)
        self.enterContext(patch.object(core, 'DATA', self.root))
        (self.root / 'media').mkdir(parents=True, exist_ok=True)
        core.initialize()
        core.setting('enabled', True)

    def test_neon_blue_tokens_and_progressive_disclosure_defaults(self):
        self.assertIn('--neon-blue: #0057ff', views.STYLE)
        self.assertIn('.mode-switch', views.STYLE)
        self.assertIn('.tg-preview', views.STYLE)
        self.assertNotIn('transition: all', views.STYLE)

        with patch.object(views.c, 'rpc', return_value={'token_set': True}):
            conn_html = views.connection('')
        self.assertIn('<section id="media-limits"><details><summary>Media rate limits', conn_html)
        self.assertIn('<section id="bot-token"><details><summary>Bot token', conn_html)
        self.assertNotIn('<details open><summary>Media rate limits', conn_html)

        with patch.object(views.c, 'rpc', side_effect=[
            {'credentials_set': True},
            {'keys': [{'id': 'o1', 'label': 'OpenAI-1', 'primary': True, 'enabled': True}],
             'gemini_keys': [{'id': 'g1', 'label': 'Gemini-1', 'primary': True, 'enabled': True}]},
        ]):
            keys_html = views.keys('')
        self.assertIn('Simulate Telegram /translate', keys_html)
        self.assertIn('Test Local API', keys_html)
        self.assertIn('<details><summary>Replace Local API credentials</summary>', keys_html)
        self.assertIn('aria-label="Test key Gemini-1"', keys_html)

    def test_one_click_cookie_switch_and_save_cookies_only_without_mode_jump(self):
        data = {}
        registry = self.root / 'profiles.json'
        registry.write_text(json.dumps({'profiles': [
            dict(platform='instagram', id='instagram', label='instagram',
                 account_allocatable=True, account_generation='1' * 32)
        ]}))
        with patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PROFILES': str(registry)}):
            from media_bot.browser import ownership as profile_ownership, profiles as browser_profiles
            accounts.normalize(data)
            profile_ownership.reconcile(data, browser_profiles.configured())
            created = accounts.edit(
                data,
                {'platform': 'instagram', 'action': 'save', 'label': 'ac1', 'cookie': 'sessionid=initial'},
                lambda raw, _domain: {'sessionid': raw.partition('=')[2]},
            )
            acc_id = created['id']
            data['profile_slots']['instagram']['state'] = 'assigned'
            slot_info = accounts.public_summary(data)['instagram']['items'][0]
            gen = slot_info['profile_generation']

            # Switch to browser and complete browser binding
            accounts.edit(data, {
                'platform': 'instagram', 'action': 'choose-browser', 'id': acc_id,
                'revision': 1, 'browser_profile': 'instagram', 'profile_generation': gen,
            }, lambda r, d: {})
            bound = accounts.edit(data, {
                'platform': 'instagram', 'action': 'bind-profile', 'id': acc_id,
                'revision': 2, 'browser_profile': 'instagram', 'browser_subject': 'a' * 64,
                'profile_generation': gen,
            }, lambda r, d: {})
            self.assertTrue(bound['ok'])

            summary = accounts.public_summary(data)['instagram']['items'][0]
            self.assertEqual(summary['browser_profile'], 'instagram')
            self.assertTrue(summary['cookie_backup_set'])

            # Card renders 1-click Switch to imported cookies in mode-switch AND separate Edit imported cookies
            card = views._account_record('instagram', '', summary, True, gateway=True, can_simulate=True)
            self.assertIn('class="mode-switch"', card)
            self.assertIn('value="use-imported-cookies"', card)
            self.assertIn('Edit imported cookies', card)
            self.assertIn('Test response with URL', card)

            # Updating backup cookies with save_backup_only='1' keeps browser mode active
            accounts.edit(
                data,
                {'platform': 'instagram', 'action': 'save', 'id': acc_id, 'label': 'ac1',
                 'cookie': 'sessionid=refreshed', 'save_backup_only': '1', 'revision': summary['revision']},
                lambda raw, _domain: {'sessionid': raw.partition('=')[2]},
            )
            still_browser = accounts.public_summary(data)['instagram']['items'][0]
            self.assertEqual(still_browser['browser_profile'], 'instagram')

            # 1-click switch to imported cookies activates the refreshed cookie jar immediately
            switched = accounts.edit(
                data,
                {'platform': 'instagram', 'action': 'use-imported-cookies', 'id': acc_id,
                 'revision': still_browser['revision']},
                lambda r, d: {},
            )
            self.assertTrue(switched['usable'])
            final_summary = accounts.public_summary(data)['instagram']['items'][0]
            self.assertEqual(final_summary['browser_profile'], '')
            self.assertTrue(final_summary['cookie_set'])
            selected = accounts.select(data, {'platform': 'instagram', 'id': acc_id})
            self.assertEqual(selected['cookies'], {'sessionid': 'refreshed'})

    def test_pool_check_supports_story_urls_and_pinned_account_simulation(self):
        features.set_enabled('download_instagram', True)
        story_url = 'https://www.instagram.com/stories/idol_account/3500112233445566778/'
        pool_checks.start('instagram', story_url, 'ac1')
        queued = pool_checks.latest('instagram')
        self.assertEqual(queued['state'], 'queued')
        self.assertEqual(queued['target_account_id'], 'ac1')

        pool_summary = {
            'instagram': {
                'primary': 'ac2',
                'policy': 'primary',
                'items': [
                    {'id': 'ac1', 'label': 'ac1', 'enabled': True, 'cookie_set': True,
                     'browser_profile': '', 'revision': 3, 'last_result': 'auth_required'},
                    {'id': 'ac2', 'label': 'ac2', 'enabled': True, 'cookie_set': True,
                     'browser_profile': '', 'revision': 1, 'last_result': 'success'},
                ],
            }
        }
        selected_cred = {'id': 'ac1', 'revision': 3, 'cookies': {'sessionid': 's1'}}
        captured_jobs = []

        def fake_rpc(_sock, path, payload=None):
            if path == '/select':
                self.assertEqual(payload, {'platform': 'instagram', 'id': 'ac1', 'admin_test': True})
                return selected_cred
            if path == '/accounts':
                return pool_summary
            raise AssertionError(f'Unexpected RPC {path}')

        def fake_capture(job, cookies, *, root, **kwargs):
            captured_jobs.append(job)
            return {'code': 0, 'files': [], 'story_listing': 'empty', 'cookie_used': True}

        with patch.object(pool_checks.c, 'rpc', side_effect=fake_rpc), \
             patch.object(pool_checks.storage, 'check'), \
             patch.object(worker, 'disk_ok'), \
             patch.object(worker, 'capture', side_effect=fake_capture):
            self.assertTrue(pool_checks.run_next('instagram'))

        self.assertEqual(len(captured_jobs), 1)
        self.assertEqual(captured_jobs[0]['mode'], 'stories')
        self.assertEqual(json.loads(captured_jobs[0]['preferences']), {'instagram': {'story_scope': 'single'}})
        done = pool_checks.latest('instagram')
        self.assertEqual(done['state'], 'passed')
        self.assertEqual(done['account_label'], 'ac1')
        self.assertIn('Pinned account: ac1', done['simulated_reply'])
        self.assertIn('Scope: Story', done['simulated_reply'])

    def test_translation_and_local_api_service_diagnostics(self):
        store = {}
        saved = api_keys.edit(store, {'action': 'save', 'provider': 'gemini', 'label': 'G-Main', 'key': 'AQ.AbSecretKey'})

        def fake_rpc(_sock, path, payload=None):
            if path == '/translation/select-key':
                return api_keys.by_id(store, payload['provider'], payload['id'])
            if path == '/translation/keys':
                return {'keys': [], 'gemini_keys': api_keys.selected(store, 'gemini')}
            if path == '/local-api/status':
                return {'credentials_set': True}
            raise AssertionError(f'Unexpected RPC {path}')

        with patch.object(service_tests.c, 'rpc', side_effect=fake_rpc), \
             patch('media_bot.ai.translations.commands._request_gemini_output', return_value='測試譯文 ☀️'):
            res = service_tests.run_translation_test({'target': f'gemini:{saved["id"]}', 'text': 'Hello ☀️'})
        self.assertTrue(res['ok'])
        self.assertEqual(res['reply'], '測試譯文 ☀️')
        self.assertIn('G-Main', res['provider'])
        self.assertNotIn('AQ.AbSecretKey', json.dumps(res))

        token = service_tests.encode_result(res, 'csrf-secret-value')
        self.assertEqual(service_tests.decode_result(token, 'csrf-secret-value'), res)
        self.assertIsNone(service_tests.decode_result(token, 'wrong-csrf'))

        env = {k: v for k, v in os.environ.items() if k != 'MEDIA_BOT_API_BASE'}
        with patch.object(service_tests.c, 'rpc', side_effect=fake_rpc), \
             patch.dict(os.environ, env, clear=True):
            la = service_tests.run_local_api_test()
        self.assertTrue(la['ok'])
