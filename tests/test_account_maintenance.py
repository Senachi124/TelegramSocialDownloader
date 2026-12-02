import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot import accounts, broker, core, login_health, youtube_cookies, youtube_maintenance
    from media_bot.admin import account_maintenance as ui
    from media_bot.instagram import maintenance as instagram_maintenance


class AccountMaintenanceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(core, 'DATA', Path(directory)))
        core.initialize()
        self.provider_time = 1_700_000_000
        self.clock = self.enterContext(patch.object(ui.time, 'time', return_value=self.provider_time))
        self.private = {}
        accounts.update_primary(self.private, 'instagram', {'example': 'synthetic-secret'})
        self.pools = accounts.public_summary(self.private)
        self.item = self.pools['instagram']['items'][0]
        self.item['label'] = 'Account <one>'

    def test_safe_view_uses_the_public_summary_and_demands_verified_sign_in(self):
        self.item.update(cookies={'test': 'synthetic-secret'}, last_result='success',
                         last_result_at=self.provider_time, updated=0)
        self.pools['twitter']['items'] = [{'cookies': 'other-private-account'}]
        with patch.object(core, 'rpc', return_value=self.pools) as broker:
            row, = ui.list_accounts()
        broker.assert_called_once_with(core.SECRET_SOCKET, '/accounts')
        self.assertEqual(set(row), {'platform', 'id', 'label', 'enabled', 'revision', 'browser_profile', 'updated_at', 'verified_at',
                                    'expires_at', 'review_at', 'status'})
        self.assertIsNone(row['updated_at'])
        self.assertIsNone(row['verified_at'])
        self.assertIsNone(row['review_at'])
        self.assertEqual(row['status'], 'unverified')
        html = ui.render_accounts([row])
        self.assertIn('Account &lt;one&gt;', html)
        self.assertIn('Unknown', html)
        self.assertIn('seven days', html)
        self.assertNotIn('synthetic-secret', json.dumps(row) + html)
        self.assertNotIn('other-private-account', html)
        self.assertNotIn('<form', html)

    def test_browser_bind_replaces_cookie_only_after_cas_and_keeps_slots_unique(self):
        from media_bot import browser_profiles
        registry = core.DATA / 'profiles.json'
        registry.write_text(json.dumps({'profiles': [
            {'id': 'instagram', 'platform': 'instagram', 'label': 'Main', 'account_allocatable': True, 'account_generation': '1'*32},
            {'id': 'instagram-32', 'platform': 'instagram', 'label': 'Spare', 'account_allocatable': True, 'account_generation': '2'*32}]}))
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_MAINTENANCE_PROFILES': str(registry)}))
        self.assertEqual(set(browser_profiles.configured()), {'instagram', 'instagram-32'})
        for invalid in ('instagram-1', 'instagram-02', 'instagram-33', 'youtube-2', '../instagram'):
            self.assertFalse(browser_profiles.valid_slot('instagram', invalid))
        def edit(action, **fields):
            if action == 'bind-profile':
                fields.setdefault('browser_subject', 'a' * 64)
                row = self.private['profile_slots'].get(fields['browser_profile'], {})
                fields.setdefault('profile_generation', row.get('generation', ''))
            result = accounts.edit(self.private, dict(platform='instagram', action=action, **fields),
                                   lambda raw, domain: {'fixture': raw})
            work, _ = accounts.profile_ownership.lifecycle_request(self.private, {'op': 'claim'}, 10)
            if work['work']:
                accounts.profile_ownership.lifecycle_request(self.private, dict(work['work'], op='finish', state='reset'), 10)
            return result
        key = self.item['id']
        accounts.profile_ownership.reconcile(self.private, browser_profiles.configured())
        edit('save', id=key, label='Renamed')
        self.assertEqual(edit('bind-profile', id=key, browser_profile='instagram', revision=1),
                         {'ok': False, 'reason': 'superseded'})
        self.assertEqual(accounts.select(self.private, {'platform': 'instagram', 'id': key})['cookies'],
                         {'example': 'synthetic-secret'})
        reply = edit('bind-profile', id=key, browser_profile='instagram', revision=2)
        self.assertEqual(reply['revision'], 3)
        self.assertEqual(accounts.select(self.private, {'platform': 'instagram', 'id': key}),
                         dict(id=key, revision=3, browser_profile='instagram', browser_subject='a' * 64, cookies={},
                              profile_generation=self.private['profile_slots']['instagram']['generation']))
        self.assertNotIn('a' * 64, json.dumps(accounts.public_summary(self.private)))
        self.assertEqual(edit('bind-profile', id=key, browser_profile='instagram', revision=3,
                              browser_subject='b' * 64), {'ok': False, 'reason': 'identity_mismatch'})
        self.assertFalse(edit('bind-profile', id=key, browser_profile='instagram', revision=3, compare_only=True)['changed'])
        self.assertEqual(edit('bind-profile', id=key, browser_profile='instagram-32', revision=3,
                              compare_only=True), {'ok': False, 'reason': 'superseded'})
        self.assertEqual(self.private['instagram_cookies'], {})
        self.assertEqual(instagram_maintenance.snapshot(self.private, key), {})
        self.assertNotIn('synthetic-secret', json.dumps(self.private))
        pending = edit('add-pending-profile', label='New')['id']
        row, = [entry for entry in accounts.public_summary(self.private)['instagram']['items'] if entry['id'] == pending]
        self.assertFalse(row['enabled'] or row['cookie_set'])
        self.assertTrue(row['pending_profile'])
        self.assertNotIn('id', accounts.select(self.private, {'platform': 'instagram', 'id': pending}))
        with self.assertRaises(ValueError):
            edit('enable', id=pending)
        for wrong in ('instagram', 'instagram-2'):
            self.assertEqual(edit('bind-profile', id=pending, browser_profile=wrong, revision=1),
                             {'ok': False, 'reason': 'superseded'})
        edit('bind-profile', id=pending, browser_profile='instagram-32', revision=1)
        self.assertEqual(accounts.select(self.private, {'platform': 'instagram', 'id': pending})['browser_profile'], 'instagram-32')
        edit('disable', id=pending)
        self.assertEqual(edit('bind-profile', id=pending, browser_profile='instagram-32', revision=3, compare_only=True)['revision'], 3)
        self.assertFalse(accounts.pool(self.private, 'instagram')['items'][-1]['enabled'])
        for fields in [{}, {'use_cookies': '1'}, {'revision': 3}, {'use_cookies': '1', 'revision': 2}]:
            with self.assertRaises(ValueError):
                edit('save', id=key, label='Change', cookie='replacement', **fields)
        with self.assertRaises(ValueError):
            accounts.update_primary(self.private, 'instagram', {'fixture': 'replacement'})
        edit('save', id=key, label='Change', cookie='replacement', use_cookies='1', revision=3)
        self.assertEqual(accounts.select(self.private, {'platform': 'instagram', 'id': key}),
                         dict(id=key, revision=4, cookies={'fixture': 'replacement'}))
        self.assertEqual(accounts.pool(self.private, 'instagram')['items'][0]['browser_subject'], 'a'*64)
        self.assertNotIn('browser_subject', accounts.select(self.private, {'platform':'instagram', 'id':key}))

    def test_expiry_is_based_on_all_login_cookies_excluding_auxiliary_values(self):
        deadline = self.provider_time + 120
        export = (f'.youtube.com\tTRUE\t/\tTRUE\t{deadline - 30}\tSID\tfirst\n'
                  f'.youtube.com\tTRUE\t/\tTRUE\t{deadline}\tSAPISID\tsecond\n'
                  '.youtube.com\tTRUE\t/\tTRUE\t0\tPREF\tauxiliary')
        cookies = youtube_cookies.parse(export)
        accounts.update_primary(self.private, 'youtube', cookies)
        rows = ui.list_accounts(accounts.public_summary(self.private))
        youtube, = [row for row in rows if row['platform'] == 'youtube']
        self.assertEqual((youtube['expires_at'], youtube['review_at']), (deadline, deadline))
        self.clock.return_value = deadline
        with patch.object(youtube_maintenance, 'available', return_value=True), patch.object(youtube_maintenance.http.client, 'HTTPSConnection') as network:
            self.assertEqual(youtube_maintenance.check_session(cookies), ('login_required', None))
            network.assert_not_called()
        self.assertEqual(ui.list_accounts(accounts.public_summary(self.private))[-1]['status'], 'login_required')
        for item in cookies['items']:
            item['path'] = '/private'
        self.assertIsNone(youtube_cookies.auth_cookie_deadline(cookies))
        with patch.object(youtube_maintenance, 'available', return_value=True):
            self.assertEqual(youtube_maintenance.check_session(cookies), ('invalid_cookies', None))
        cookies['items'][0].update(path='/', expires=0)
        self.assertIsNone(youtube_cookies.auth_cookie_deadline(cookies))

    def test_review_dates_and_success_failures_are_revision_bound(self):
        self.clock.return_value += 60
        login_health.record('instagram', self.item['id'], 1, verified=True)
        row, = ui.list_accounts(self.pools)
        self.assertEqual(row['updated_at'], self.provider_time)
        self.assertEqual(row['verified_at'], self.provider_time + 60)
        self.assertEqual(row['status'], 'verified')
        self.assertEqual(row['review_at'], self.provider_time + 60 + ui.REVIEW_INTERVAL)
        self.assertIn('2023-11-15 06:14 HKT', ui.dates(row))
        self.clock.return_value = row['review_at']
        self.assertEqual(ui.list_accounts(self.pools)[0]['status'], 'review_due')
        login_health.record('instagram', self.item['id'], 1, verified=False)
        row, = ui.list_accounts(self.pools)
        self.assertEqual(row['status'], 'login_required')
        self.assertEqual(row['verified_at'], self.provider_time + 60)
        self.item.update(revision=2, updated=self.clock.return_value)
        self.assertIsNone(ui.list_accounts(self.pools)[0]['verified_at'])
        login_health.record('instagram', self.item['id'], 2, verified=True)
        self.clock.return_value += 1
        login_health.record('instagram', self.item['id'], 1, verified=False)
        self.assertEqual(ui.list_accounts(self.pools)[0]['status'], 'verified')
        self.item['enabled'] = False
        row, = ui.list_accounts(self.pools)
        self.assertEqual(row['status'], 'disabled')
        self.assertIsNone(row['review_at'])

    def test_verified_sign_in_recovers_only_the_failure_seen_before_the_probe(self):
        from media_bot.instagram import cookie_refresh
        data = {}
        examples = {
            'instagram': {'sessionid': 'synthetic', 'csrftoken': 'synthetic'},
            'youtube': youtube_cookies.parse('.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsynthetic'),
        }
        ids = {}
        for platform, sample in examples.items():
            accounts.update_primary(data, platform, sample)
            item = accounts.pool(data, platform)['items'][0]
            ids[platform] = item['id']
            accounts.report(data, {'platform': platform, 'id': item['id'], 'revision': 1, 'outcome': 'auth_required'})
        sock = str(core.DATA / 'broker.sock')
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_SECRET_DIR': str(core.DATA / 'private')}))
        self.enterContext(patch.object(core, 'SECRET_SOCKET', sock))
        broker.save(data)
        server = self.enterContext(socketserver.UnixStreamServer(sock, broker.Handler))
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(instagram_maintenance, 'RequestWindow'))
        self.enterContext(patch.object(cookie_refresh, 'expected_identity', return_value='synthetic'))
        self.enterContext(patch.object(youtube_maintenance, 'available', return_value=True))
        for platform in ('instagram', 'youtube'):
            run, target, method = ((instagram_maintenance.run, cookie_refresh, 'check') if platform == 'instagram'
                                   else (youtube_maintenance.run, youtube_maintenance, 'check_session'))
            expected = ('unchanged', None) if platform == 'instagram' else ('valid', examples[platform])
            def concurrent_failure(*args, **kwargs):
                self.clock.return_value += 10
                core.rpc(sock, '/report', {'platform': platform, 'id': ids[platform], 'revision': 1,
                                           'outcome': 'auth_required'})
                return expected
            if platform == 'youtube':
                self.assertEqual(core.rpc(sock, '/youtube-refresh/snapshot', {'id': ids[platform]}), {})
            with patch.object(target, method, side_effect=concurrent_failure):
                self.assertEqual(run(), {'superseded': 1})
            self.assertEqual(core.rpc(sock, '/accounts')[platform]['items'][0]['last_result'], 'auth_required')
            with patch.object(target, method, return_value=expected), patch.object(broker, 'save', wraps=broker.save) as save:
                self.assertEqual(run(), {'unchanged': 1})
                self.assertEqual(run(), {'unchanged': 1})
                self.assertEqual(save.call_count, 1)
            state = core.rpc(sock, '/accounts')[platform]['items'][0]
            self.assertEqual((state['revision'], state['last_result']), (1, 'login_verified'))
            self.assertEqual(accounts.select(broker.load(), {'platform': platform, 'id': ids[platform]})['id'], ids[platform])
            self.assertEqual(next(r for r in ui.list_accounts() if r['platform'] == platform)['status'], 'verified')

    def test_youtube_only_binds_first_party_check_to_current_revision(self):
        item = dict(self.item, enabled=True, cookie_set=True)
        fresh = {'example': 'synthetic-secret'}
        def rpc(sock, path, payload=None):
            if path == '/accounts':
                return {'youtube': {'items': [item]}}
            if path.endswith('/snapshot'):
                return {'id': item['id'], 'revision': 4, 'cookies': fresh}
            self.assertEqual(path, '/youtube-refresh/result')
            return {'status': 'updated', 'revision': 5}
        with (patch.object(core, 'rpc', side_effect=rpc), patch.object(youtube_maintenance, 'available', return_value=True),
              patch.object(youtube_maintenance, 'check_session', side_effect=[
                  ('unverified', None), ('login_required', None), ('valid', fresh)])):
            self.assertEqual(youtube_maintenance.run(), {'unverified': 1})
            self.assertFalse(login_health.observations())
            self.assertEqual(youtube_maintenance.run(), {'login_required': 1})
            self.assertTrue(login_health.observations()[('youtube', item['id'], 4)]['login_failed_at'])
            self.assertEqual(youtube_maintenance.run(), {'updated': 1})
            self.assertTrue(login_health.observations()[('youtube', item['id'], 5)]['verified_at'])

    def test_instagram_unchanged_session_counts_as_verified_and_rate_limit_does_not_expire_it(self):
        from media_bot.instagram import cookie_refresh
        from media_bot.instagram.policy import RequestWindow
        def rpc(sock, path, payload=None):
            if path == '/accounts':
                return self.pools
            self.assertEqual(path, '/instagram-refresh/snapshot')
            return {'id': self.item['id'], 'revision': 1, 'cookies': {'example': 'synthetic-secret'}}
        window = RequestWindow(core.DATA / 'instagram-api-rate.sqlite3', clock=self.clock)
        with (patch.object(core, 'rpc', side_effect=rpc), patch.object(instagram_maintenance, 'RequestWindow', return_value=window),
              patch.object(cookie_refresh, 'expected_identity', return_value='fixture-account'),
              patch.object(cookie_refresh, 'check', side_effect=[('unchanged', None), ('http_429', 3600),
                                                                  ('login_required', None)]) as probe):
            self.assertEqual(instagram_maintenance.run(), {'unchanged': 1})
            self.clock.return_value += 60
            self.assertEqual(instagram_maintenance.run(), {'rate_limited': 1})
            self.assertEqual(ui.list_accounts(self.pools)[0]['status'], 'verified')
            deadline, reason = core.platform_cooldown('instagram')
            self.assertEqual(reason, 'http_429')
            self.assertGreaterEqual(deadline, self.clock.return_value + 3600)
            self.assertEqual(instagram_maintenance.run(), {'deferred': 1})
            self.assertEqual(probe.call_count, 2)
            self.clock.return_value = deadline + 1
            self.assertEqual(instagram_maintenance.run(), {'login_required': 1})
            self.assertEqual(ui.list_accounts(self.pools)[0]['status'], 'login_required')
