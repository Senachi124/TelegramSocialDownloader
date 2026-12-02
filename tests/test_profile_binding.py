import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot import broker, browser_profiles, core, login_health, profile_client, profile_jobs, profile_ownership


class ProfileBindingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = root / 'profiles.json'
        registry.write_text(json.dumps({'profiles': [
            dict(platform='instagram', id=slot, label=slot, account_allocatable=True, account_generation=f'{index:032x}')
            for index, slot in enumerate(('instagram', 'instagram-2', 'instagram-3'), 1)]}))
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_SECRET_DIR': str(root / 'vault'),
                                                 'MEDIA_BOT_MAINTENANCE_PROFILES': str(registry)}, clear=True))
        self.enterContext(patch.object(core, 'DATA', root))
        self.enterContext(patch.object(core, 'SECRET_SOCKET', str(root / 'broker.sock')))
        core.initialize()
        core.setting('enabled', True)
        broker.save({})
        server = self.enterContext(socketserver.UnixStreamServer(core.SECRET_SOCKET, broker.Handler))
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01})
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.clock = self.enterContext(patch('time.time', return_value=1_700_000_000))
        self.adapter = self.enterContext(patch.object(profile_client, 'check', return_value={'state':'verified', 'subject':'a' * 64}))

    def edit(self, action, **fields):
        if action == 'bind-profile':
            fields.setdefault('profile_generation', self.account(fields['id'])['profile_generation'])
        answer = core.rpc(core.SECRET_SOCKET, '/accounts', dict(platform='instagram', action=action, **fields))
        if action in ('save', 'add-pending-profile') and not fields.get('id'):
            with patch.object(profile_ownership, '_reset', return_value='reset'):
                profile_ownership.reset_next()
        return answer

    def selected(self, key):
        return core.rpc(core.SECRET_SOCKET, '/select', {'platform': 'instagram', 'id': key})

    def account(self, key):
        return next(a for a in core.rpc(core.SECRET_SOCKET, '/accounts')['instagram']['items'] if a['id'] == key)

    def update(self, key, slot, revision):
        return profile_jobs.request_update('instagram', key, slot, revision)

    def run_check(self, key):
        login_health.run_next()
        return profile_jobs.latest('instagram', key)['state']

    def later(self):
        self.clock.return_value += login_health.REQUEST_COOLDOWN + 1

    def test_failed_switch_diagnostic_is_bound_to_its_request(self):
        key = self.edit('save', label='Test', cookie='sessionid=example; csrftoken=sample')['id']
        self.update(key, 'instagram', 1)
        info = dict(stage='account_verification', reason='provider_client_error', http_status=400)
        self.adapter.return_value = dict(state='unknown', profile_diagnostic=dict(info, body='unsafe-fixture'))
        self.assertEqual(self.run_check(key), 'unverified')
        self.assertEqual(profile_jobs.latest('instagram', key)['profile_diagnostic'], info)
        with core.db() as db:
            saved = db.execute("SELECT profile_diagnostic FROM account_check_requests WHERE account_id=?", (key,)).fetchone()[0]
        self.assertNotIn('unsafe-fixture', saved)
        self.assertTrue(self.account(key)['cookie_set'])
        self.later()
        self.update(key, 'instagram', 1)
        self.assertNotIn('profile_diagnostic', profile_jobs.latest('instagram', key))

    def test_failed_candidate_preserves_cookie_account_and_new_slot_never_supplies_public_fallback(self):
        key = self.edit('save', label='Current', cookie='sessionid=example; csrftoken=sample')['id']
        self.update(key, 'instagram', 1)
        self.adapter.return_value = {'state':'login_required'}
        self.assertEqual(self.run_check(key), 'login_required')
        self.assertTrue(self.selected(key)['cookies'])
        self.assertFalse(self.account(key)['browser_profile'])
        self.assertFalse(login_health.observations())
        self.later()
        self.update(key, 'instagram', 1)
        self.adapter.return_value = {'state':'verified', 'subject':'a' * 64}
        self.assertEqual(self.run_check(key), 'verified')
        pending = self.edit('add-pending-profile', label='Second')['id']
        with self.assertRaises(ValueError):
            self.update(pending, 'instagram', 1)
        self.assertFalse(self.account(pending)['enabled'])
        self.assertNotIn('id', self.selected(pending))

    def test_inflight_request_cannot_be_replaced_with_another_slot(self):
        key = self.edit('save', label='Old', cookie='sessionid=example; csrftoken=sample')['id']
        self.update(key, 'instagram', 1)
        self.assertEqual(login_health.request_check('instagram', key)['candidate_profile'], 'instagram')
        def choose_second(*args):
            self.clock.return_value += 1
            with self.assertRaises(ValueError):
                self.update(key, 'instagram-2', 1)
            return {'state':'verified', 'subject':'b' * 64}
        self.adapter.side_effect = choose_second
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual(self.selected(key)['browser_profile'], 'instagram')
        with self.assertRaises(ValueError):
            self.update(key, 'instagram-3', 1)

    def test_busy_viewer_releases_queued_switch_without_another_click(self):
        key = self.edit('save', label='Studio', cookie='sessionid=fixture')['id']
        self.update(key, 'instagram', 1)
        self.adapter.side_effect = [
            {'state': 'busy', 'retry_at': self.clock.return_value + 30},
            {'state': 'verified', 'subject': 'a' * 64},
        ]
        self.assertEqual(self.run_check(key), 'queued')
        check = profile_jobs.latest('instagram', key)
        self.assertIsNone(check['finished_at'])
        self.assertTrue(self.account(key)['cookie_set'])
        self.assertEqual(self.run_check(key), 'queued')
        self.adapter.assert_called_once()
        self.later()
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual(self.selected(key)['browser_profile'], 'instagram')

    def test_busy_browser_switch_expires_with_original_queue_deadline(self):
        key = self.edit('save', label='Studio', cookie='sessionid=fixture')['id']
        self.update(key, 'instagram', 1)
        self.adapter.return_value = {'state': 'busy', 'retry_at': self.clock.return_value + 30}
        self.assertEqual(self.run_check(key), 'queued')
        self.clock.return_value += login_health.QUEUE_TTL + 1
        self.assertEqual(self.run_check(key), 'cancelled')
        self.adapter.assert_called_once()
        self.assertTrue(self.account(key)['cookie_set'])

    def test_verified_enrollment_identity_mismatch_blocks_then_matching_subject_recovers(self):
        key = self.edit('add-pending-profile', label='Primary')['id']
        self.update(key, 'instagram', 1)
        self.assertFalse(self.account(key)['enabled'])
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual(self.account(key)['revision'], 2)
        self.assertTrue(self.account(key)['enabled'])
        self.assertFalse(self.account(key)['cookie_set'])
        self.later()
        login_health.request_check('instagram', key)
        self.adapter.return_value = {'state':'verified', 'subject':'c' * 64}
        self.assertEqual(self.run_check(key), 'identity_mismatch')
        self.assertEqual(self.account(key)['last_result'], 'auth_required')
        self.assertNotIn('id', self.selected(key))
        self.later()
        login_health.request_check('instagram', key)
        self.adapter.return_value = {'state':'verified', 'subject':'a' * 64}
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual((self.account(key)['revision'], self.selected(key)['browser_profile']), (2, 'instagram'))
        self.assertNotIn('a' * 64, json.dumps(profile_jobs.latest('instagram', key)))

    def test_late_check_cannot_override_a_newer_broker_result_or_credential_edit(self):
        key = self.edit('add-pending-profile', label='Primary')['id']
        self.update(key, 'instagram', 1)
        self.assertEqual(self.run_check(key), 'verified')
        self.later()
        login_health.request_check('instagram', key)
        def later_success(*args):
            self.clock.return_value += 1
            core.rpc(core.SECRET_SOCKET, '/report', dict(platform='instagram', id=key, revision=2, outcome='success'))
            return {'state':'login_required'}
        self.adapter.side_effect = later_success
        self.assertEqual(self.run_check(key), 'cancelled')
        self.assertEqual(self.account(key)['last_result'], 'success')
        self.assertFalse(login_health.observations()['instagram', key, 2]['login_failed_at'])
        self.later()
        login_health.request_check('instagram', key)
        def later_failure(*args):
            self.clock.return_value += 1
            core.rpc(core.SECRET_SOCKET, '/report', dict(platform='instagram', id=key, revision=2, outcome='auth_required'))
            return {'state':'verified', 'subject':'a' * 64}
        self.adapter.side_effect = later_failure
        self.assertEqual(self.run_check(key), 'cancelled')
        self.assertEqual(self.account(key)['last_result'], 'auth_required')
        self.later()
        self.update(key, 'instagram', 2)
        def later_edit(*args):
            self.edit('save', id=key, revision=2, label='Owner update', use_cookies='1',
                      cookie='sessionid=new; csrftoken=new')
            return {'state':'verified', 'subject':'b' * 64}
        self.adapter.side_effect = later_edit
        self.assertEqual(self.run_check(key), 'cancelled')
        self.assertEqual(self.account(key)['revision'], 3)
        self.assertFalse(self.account(key)['browser_profile'])
        self.assertTrue(self.selected(key)['cookies'])

    def test_restart_after_worker_bound_new_account_reuses_the_same_binding(self):
        key = self.edit('add-pending-profile', label='Primary')['id']
        self.update(key, 'instagram', 1)
        core.retry_write(login_health._claim)
        self.edit('bind-profile', id=key, revision=1, browser_profile='instagram', browser_subject='a' * 64)
        self.assertEqual(profile_jobs.latest('instagram', key)['state'], 'running')
        self.later()
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual(self.account(key)['revision'], 2)
        self.assertTrue(login_health.observations()['instagram', key, 2]['verified_at'])

    def test_empty_installed_registry_does_not_restore_the_legacy_pilot(self):
        registry = Path(os.environ['MEDIA_BOT_MAINTENANCE_PROFILES'])
        registry.write_text('{"profiles":[]}')
        with self.assertRaises(ValueError):
            browser_profiles.configured()
