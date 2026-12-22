"""Verify per-account usage history tracking, isolation, sanitization, and Admin Panel version display."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.telegram.test_runtime import _TEST_ROOT
from media_bot import __version__, core
from media_bot.accounts import usage as account_usage, pool_checks
from media_bot.core import features
from media_bot.platforms import worker
from media_bot.browser import jobs as profile_jobs
from media_bot.web.admin import views


class AccountUsageAndVersionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=_TEST_ROOT))
        self.root = Path(folder)
        self.enterContext(patch.object(core, 'DATA', self.root))
        (self.root / 'media').mkdir(parents=True, exist_ok=True)
        core.initialize()
        core.setting('enabled', True)

    def test_version_displayed_on_authenticated_admin_pages_only(self):
        signed_in_html = views.page('Bot connection', '<p>ok</p>', signed_in=True, route='')
        self.assertIn(f'v{__version__}', signed_in_html)
        self.assertIn('class="rail-version"', signed_in_html)

        login_html = views.page('Sign in', '<form></form>', signed_in=False)
        self.assertNotIn(__version__, login_html)
        self.assertNotIn('class="rail-version"', login_html)

        with patch.object(views.c, 'rpc', return_value={'token_set': True}):
            conn_html = views.connection('')
        self.assertIn(f'<dt>Version</dt><dd class="version-value">v{__version__}</dd>', conn_html)

    def test_per_account_isolation_retention_and_sanitization(self):
        for i in range(account_usage.MAX_PER_ACCOUNT + 10):
            self.assertTrue(account_usage.record(
                'instagram', 'acc-busy', 'telegram', 'success',
                mode='post', method='cookies', media_count=1,
                detail=f'run {i} https://example.com/private?token=secret\nnext',
                observed=1700000000 + i,
            ))
        for i in range(3):
            self.assertTrue(account_usage.record(
                'instagram', 'acc-quiet', 'archive', 'failed',
                mode='posts, reels, stories', method='browser',
                detail='HTTP 302 · same-origin redirect',
                observed=1700001000 + i,
            ))

        busy = account_usage.for_account('instagram', 'acc-busy', limit=50)
        quiet = account_usage.for_account('instagram', 'acc-quiet', limit=50)
        self.assertEqual(busy['total'], account_usage.MAX_PER_ACCOUNT)
        self.assertEqual(busy['succeeded'], account_usage.MAX_PER_ACCOUNT)
        self.assertEqual(busy['media_total'], account_usage.MAX_PER_ACCOUNT)
        # Newest entry retained; URL and control characters sanitized.
        newest_detail = busy['entries'][0]['detail']
        self.assertIn(f'run {account_usage.MAX_PER_ACCOUNT + 9}', newest_detail)
        self.assertNotIn('https://', newest_detail)
        self.assertNotIn('secret', newest_detail)
        self.assertIn('[url]', newest_detail)
        self.assertNotIn('\n', newest_detail)

        # Quiet account was not evicted by busy account.
        self.assertEqual(quiet['total'], 3)
        self.assertEqual(quiet['failed'], 3)
        self.assertEqual(quiet['entries'][0]['source'], 'archive')

        # Purging one account leaves the other intact.
        account_usage.purge('instagram', 'acc-busy')
        self.assertEqual(account_usage.for_account('instagram', 'acc-busy')['total'], 0)
        self.assertEqual(account_usage.for_account('instagram', 'acc-quiet')['total'], 3)

    def test_record_capture_classifies_outcomes_and_diagnostics(self):
        cred_cookie = {'id': 'ac1', 'revision': 3, 'cookies': {'sessionid': 's1'}}
        cred_browser = {'id': 'legacy-instagram', 'revision': 13, 'browser_profile': 'instagram-5'}

        account_usage.record_capture(
            'instagram', cred_cookie,
            {'code': 1, 'failure': 'upstream_redirect', 'retry_at': 0, 'files': [],
             'instagram_diagnostic': {'endpoint': 'home', 'status': 302, 'redirect': 'same_origin', 'kind': 'upstream_redirect'}},
            source='archive', mode='posts, reels, stories',
        )
        account_usage.record_capture(
            'instagram', cred_browser,
            {'code': 0, 'failure': '', 'retry_at': 0, 'files': [{'name': 'a.jpg'}, {'name': 'b.mp4'}]},
            source='telegram', mode='post',
        )
        account_usage.record_capture(
            'instagram', cred_cookie,
            {'code': 1, 'failure': '', 'retry_at': 1700009999, 'instagram_limit_reason': 'http_429', 'files': []},
            source='telegram_batch', mode='stories',
        )

        ac1 = account_usage.for_account('instagram', 'ac1')
        self.assertEqual(ac1['total'], 2)
        self.assertEqual(ac1['entries'][0]['outcome'], 'http_429')
        self.assertEqual(ac1['entries'][0]['source'], 'telegram_batch')
        self.assertEqual(ac1['entries'][1]['outcome'], 'failed')
        self.assertIn('HTTP 302', ac1['entries'][1]['detail'])
        self.assertIn('same-origin redirect', ac1['entries'][1]['detail'])

        legacy = account_usage.for_account('instagram', 'legacy-instagram')
        self.assertEqual(legacy['total'], 1)
        self.assertEqual(legacy['entries'][0]['outcome'], 'success')
        self.assertEqual(legacy['entries'][0]['media_count'], 2)
        self.assertEqual(legacy['entries'][0]['method'], 'browser:instagram-5')
        self.assertEqual(account_usage.format_method(legacy['entries'][0]['method']), 'Browser (instagram-5)')

    def test_pool_check_and_profile_probe_record_account_usage(self):
        features.set_enabled('download_instagram', True)
        pool_checks.start('instagram', 'https://www.instagram.com/p/C_test123/', 'ac1')

        pool_summary = {
            'instagram': {
                'primary': 'ac1',
                'policy': 'primary',
                'items': [
                    {'id': 'ac1', 'label': 'ac1', 'enabled': True, 'cookie_set': True,
                     'browser_profile': '', 'revision': 3, 'last_result': 'success',
                     'updated': 1700000000, 'last_used': 1700000100, 'last_result_at': 1700000100},
                    {'id': 'ac2', 'label': 'ac2', 'enabled': True, 'cookie_set': True,
                     'browser_profile': '', 'revision': 1, 'last_result': 'unknown',
                     'updated': 1700000000, 'last_used': 0, 'last_result_at': 0},
                ],
            },
            'youtube': {'primary': '', 'policy': 'primary', 'items': []},
        }

        def fake_rpc(_sock, path, payload=None):
            if path == '/select':
                return {'id': 'ac1', 'revision': 3, 'cookies': {'sessionid': 's1'}}
            if path == '/accounts':
                return pool_summary
            raise AssertionError(f'Unexpected RPC {path}')

        with patch.object(pool_checks.c, 'rpc', side_effect=fake_rpc), \
             patch.object(pool_checks.storage, 'check'), \
             patch.object(worker, 'disk_ok'), \
             patch.object(worker, 'capture', return_value={'code': 1, 'failure': 'upstream_redirect', 'files': [], 'instagram_diagnostic': {'status': 302}}):
            self.assertTrue(pool_checks.run_next('instagram'))

        usage_ac1 = account_usage.for_account('instagram', 'ac1')
        self.assertEqual(usage_ac1['total'], 1)
        self.assertEqual(usage_ac1['entries'][0]['source'], 'admin_test')
        self.assertEqual(usage_ac1['entries'][0]['outcome'], 'failed')
        self.assertIn('HTTP 302', usage_ac1['entries'][0]['detail'])
        # ac2 has its own separate empty history.
        self.assertEqual(account_usage.for_account('instagram', 'ac2')['total'], 0)

        # Render /accounts view and verify each account displays its own usage history.
        with patch.object(views.c, 'rpc', return_value=pool_summary), \
             patch('media_bot.web.admin.maintenance_console._can_connect', return_value=False):
            html = views.pools('', selected_platform='instagram')
        self.assertIn('Usage history', html)
        self.assertIn('1 recent · 0 ok / 1 issue', html)
        self.assertIn('Admin test · Post / Video · Cookies', html)
        self.assertIn('HKT</time>', html)
        self.assertIn('No usage recorded yet', html)
        self.assertNotIn('<details class="account-usage" open>', html)

    def test_profile_probe_records_signin_check_usage(self):
        row = {'platform': 'instagram', 'account_id': 'legacy-ig', 'revision': 5,
               'requested_at': 1700000000.0, 'candidate_profile': ''}
        account = {
            'id': 'legacy-ig', 'enabled': True, 'revision': 5, 'browser_profile': 'instagram-5',
            'owned_profile': 'instagram-5', 'pending_profile': False, 'profile_generation': 'a' * 32,
            'last_result_at': 0,
        }
        diagnostic = {}
        with patch('media_bot.browser.client.check', return_value={
            'state': 'unknown',
            'profile_diagnostic': {'stage': 'account_verification', 'reason': 'identity_redirect',
                                   'http_status': 302, 'redirect': 'same_origin'},
        }):
            state, _ = profile_jobs.probe(row, account, diagnostic)
        self.assertEqual(state, 'unverified')
        usage = account_usage.for_account('instagram', 'legacy-ig')
        self.assertEqual(usage['total'], 1)
        self.assertEqual(usage['entries'][0]['source'], 'signin_check')
        self.assertEqual(usage['entries'][0]['outcome'], 'unverified')
        self.assertIn('HTTP 302', usage['entries'][0]['detail'])
        self.assertIn('same-origin redirect', usage['entries'][0]['detail'])
