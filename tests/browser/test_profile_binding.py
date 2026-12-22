import json
import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot.accounts import pool as accounts, broker, login_health
    from media_bot import core
from media_bot.platforms import worker
from media_bot.telegram import polling
from media_bot.browser import client as profile_client, jobs as profile_jobs, ownership as profile_ownership, profiles as browser_profiles


class ProfileBindingTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        registry = root / 'profiles.json'
        registry.write_text(json.dumps({'profiles': [
            dict(platform=slot.split('-')[0], id=slot, label=slot, account_allocatable=True, account_generation=f'{index:032x}')
            for index, slot in enumerate(('instagram', 'instagram-2', 'instagram-3', 'youtube'), 1)]}))
        self.enterContext(patch.dict(os.environ, {'MEDIA_BOT_SECRET_DIR': str(root / 'vault'),
                                                 'MEDIA_BOT_MAINTENANCE_PROFILES': str(registry)}, clear=True))
        self.enterContext(patch.object(core, 'DATA', root))
        self.enterContext(patch.object(core, 'SECRET_SOCKET', str(root / 'broker.sock')))
        core.initialize()
        self.enterContext(patch.object(worker.access, 'allowed', return_value=True))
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
        fields.setdefault('platform', 'instagram')
        answer = core.rpc(core.SECRET_SOCKET, '/accounts', dict(action=action, **fields))
        if action in ('save', 'add-pending-profile') and not fields.get('id'):
            with patch.object(profile_ownership, '_reset', return_value='reset'):
                profile_ownership.reset_next()
        return answer

    def selected(self, key):
        return core.rpc(core.SECRET_SOCKET, '/select', {'platform': 'instagram', 'id': key})

    def account(self, key):
        return next(a for a in core.rpc(core.SECRET_SOCKET, '/accounts')['instagram']['items'] if a['id'] == key)

    def choose(self, key):
        account = self.account(key)
        return profile_jobs.choose_browser('instagram', key, account['owned_profile'],
                                           account['revision'], account['profile_generation'])

    def update(self, key, slot, revision):
        return profile_jobs.request_update('instagram', key, slot, revision)

    def run_check(self, key):
        login_health.run_next()
        return profile_jobs.latest('instagram', key)['state']

    def later(self):
        self.clock.return_value += login_health.REQUEST_COOLDOWN + 1

    def test_immediate_choice_is_durable_local_and_reversible_for_both_platforms(self):
        for platform, cookie in [('instagram', 'sessionid=fixture'),
                                 ('youtube', '.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tfixture')]:
            with self.subTest(platform=platform):
                key = self.edit('save', platform=platform, label='Existing', cookie=cookie)['id']
                selection = {'id': key, 'platform': platform}
                old = core.rpc(core.SECRET_SOCKET, '/select', selection)['cookies']
                public = core.rpc(core.SECRET_SOCKET, '/accounts')[platform]['items'][0]
                slot, generation = public['owned_profile'], public['profile_generation']
                with self.assertRaises(ValueError):
                    profile_jobs.request_update(platform, key, slot, 1)
                for revision, candidate_generation in [(2, generation), (1, '0'*32)]:
                    with self.assertRaises(ValueError):
                        profile_jobs.choose_browser(platform, key, slot, revision, candidate_generation)
                profile_jobs.choose_browser(platform, key, slot, 1, generation)
                summary = accounts.public_summary(broker.load())[platform]['items'][0]
                self.assertEqual((summary['revision'], summary['credential_mode'], summary['pending_profile'],
                                  summary['cookie_set'], summary['stored_cookie_set']), (2, 'browser', True, False, True))
                self.assertNotIn('fixture', json.dumps(summary))
                self.assertEqual(core.rpc(core.SECRET_SOCKET, '/select', selection), {'cookies': {}, 'waiting_account': key})
                self.assertEqual(core.rpc(core.SECRET_SOCKET, '/select', {'platform': platform})['waiting_account'], key)
                self.assertFalse(login_health.queue_bound_profiles(platform, [summary]))
                with self.assertRaises(ValueError):
                    login_health.request_check(platform, key)
                self.assertFalse(profile_jobs.latest(platform, key))
                self.adapter.assert_not_called()
                self.edit('disable', platform=platform, id=key, revision=2)
                self.assertEqual(core.rpc(core.SECRET_SOCKET, '/select', selection), {'cookies': {}, 'waiting_account': key})
                with self.assertRaises(ValueError):
                    profile_jobs.request_update(platform, key, slot, 3)
                with self.assertRaises(ValueError):
                    self.edit('restore-cookies', platform=platform, id=key, revision=2)
                self.assertFalse(self.edit('restore-cookies', platform=platform, id=key, revision=3)['usable'])
                self.assertNotIn('id', core.rpc(core.SECRET_SOCKET, '/select', selection))
                self.edit('enable', platform=platform, id=key, revision=4)
                self.assertEqual(core.rpc(core.SECRET_SOCKET, '/select', selection)['cookies'], old)

    def test_changed_generation_and_reversal_cancel_queued_verification(self):
        key = self.edit('save', label='Studio', cookie='sessionid=fixture')['id']
        self.choose(key)
        self.update(key, 'instagram', 2)
        data = broker.load()
        data['profile_slots']['instagram']['generation'] = 'f'*32
        broker.save(data)
        self.assertEqual(self.run_check(key), 'cancelled')
        self.adapter.assert_not_called()
        self.assertTrue(self.account(key)['pending_profile'])
        self.assertTrue(self.edit('restore-cookies', id=key, revision=2)['usable'])
        self.choose(key)
        self.later()
        self.update(key, 'instagram', 4)
        self.adapter.side_effect = lambda *args: (self.edit('restore-cookies', id=key, revision=4)
                                                   and {'state': 'verified', 'subject': 'a'*64})
        self.assertEqual(self.run_check(key), 'cancelled')
        self.assertTrue(self.account(key)['cookie_set'])

    def test_choose_preserves_finished_diagnostic_and_stale_queued_checks_cannot_use_cookies(self):
        key = self.edit('save', label='Existing', cookie='sessionid=fixture')['id']
        detail = {'stage': 'account_verification', 'reason': 'unexpected_client_result', 'http_status': 302}
        with core.db() as db:
            db.execute("""INSERT INTO account_check_requests(platform,account_id,revision,state,requested_at,
                started_at,finished_at,retry_at,candidate_profile,profile_diagnostic)
                VALUES ('instagram',?,1,'unverified',1,2,3,0,'instagram',?)""", (key, json.dumps(detail)))
        previous = profile_jobs.latest('instagram', key)
        self.choose(key)
        self.assertEqual(profile_jobs.latest('instagram', key), previous)
        self.assertEqual(previous['profile_diagnostic'], detail)
        with core.db() as db:
            db.execute("""UPDATE account_check_requests SET state='queued',requested_at=?,finished_at=0
                       WHERE account_id=?""", (self.clock.return_value, key))
        self.assertEqual(self.run_check(key), 'cancelled')
        self.adapter.assert_not_called()
        self.assertTrue(self.account(key)['pending_profile'])

    def test_only_jobs_waiting_for_this_account_resume_when_verified(self):
        key = self.edit('save', label='Selected', cookie='sessionid=fixture')['id']
        other = self.edit('save', label='Other', cookie='sessionid=other')['id']
        self.edit('policy', policy='round_robin')
        self.choose(key)
        self.assertEqual(self.selected('')['id'], other)
        self.assertEqual(self.selected(key).get('waiting_account'), key)
        self.assertEqual(self.selected(other)['id'], other)
        with core.db() as db:
            for name, target, mode in [('single', key, 'post'), ('batch', key, 'batch'), ('unrelated', other, 'post'),
                                       ('expired', key, 'post'), ('uncertain', key, 'post'), ('manual', key, 'post')]:
                db.execute("""INSERT INTO jobs(id,platform,mode,state,message,account_id,created)
                    VALUES (?,'instagram',?,'queued','',?,?)""", (name, mode, target, self.clock.return_value))
            db.execute("INSERT INTO batch_items VALUES ('batch',1,'fixture','fixture','instagram','post','pending','',0)")
            db.execute("UPDATE jobs SET state='paused', message=? WHERE id IN ('unrelated','expired','uncertain')", (accounts.BROWSER_WAIT,))
            db.execute("UPDATE jobs SET state='paused',message='disk issue' WHERE id='manual'")
            db.execute("UPDATE jobs SET created=created-1900 WHERE id='expired'")
            db.execute("INSERT INTO files(job,state) VALUES ('uncertain','uncertain')")
        with patch.object(polling, 'status'), patch.object(worker, 'capture') as capture:
            self.assertFalse(worker.download(dict(core.job_by_id('single'))))
            worker.process_batch(dict(core.job_by_id('batch')))
            capture.assert_not_called()
        self.assertEqual(core.job_by_id('batch')['message'], accounts.BROWSER_WAIT)
        self.assertEqual(core.job_by_id('single')['state'], 'paused')
        with core.db() as db:
            self.assertEqual(db.execute("SELECT state FROM batch_items WHERE job='batch'").fetchone()[0], 'pending')
        self.update(key, 'instagram', 2)
        self.adapter.return_value = {'state': 'rate_limited'}
        self.assertEqual(self.run_check(key), 'deferred')
        self.assertEqual(core.job_by_id('single')['state'], 'paused')
        self.later()
        self.update(key, 'instagram', 2)
        self.adapter.return_value = {'state': 'verified', 'subject': 'a'*64}
        self.assertEqual(self.run_check(key), 'verified')
        self.assertFalse(self.account(key)['stored_cookie_set'])
        self.assertEqual(self.selected(key)['browser_profile'], 'instagram')
        self.assertEqual([core.job_by_id(j)['state'] for j in ('single','batch','unrelated','expired','uncertain','manual')],
                         ['queued','queued','paused','cancelled','paused','paused'])
        core.update('single', state='paused')  # Simulate an interrupted broker to queue handoff.
        profile_jobs.reconcile_browser_waits()
        self.assertEqual(core.job_by_id('single')['state'], 'queued')

    def test_capture_returning_after_owner_switch_cannot_register_media(self):
        key = self.edit('save', label='Existing', cookie='sessionid=fixture')['id']
        with core.db() as db:
            db.execute("""INSERT INTO jobs(id,platform,mode,state,created)
                VALUES ('inflight','instagram','post','queued',?)""", (self.clock.return_value,))
        def late(*args):
            self.choose(key)
            return {'files': [{'path': 'stale'}]}
        with patch.object(polling, 'status'), patch.object(worker, 'disk_ok'), patch.object(worker, 'capture', side_effect=late):
            self.assertFalse(worker.download(dict(core.job_by_id('inflight'))))
        with core.db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM files WHERE job='inflight'").fetchone())
        self.assertEqual(core.job_by_id('inflight')['message'], accounts.BROWSER_WAIT)
        old = {'id': key, 'revision': 1, 'cookies': {'sessionid': 'fixture'}}
        self.edit('restore-cookies', id=key, revision=2)
        with patch.object(polling, 'status'):
            self.assertFalse(worker._accept_capture(core.job_by_id('inflight'), old, {}))

    def test_failed_switch_diagnostic_is_bound_to_its_request(self):
        key = self.edit('save', label='Test', cookie='sessionid=example; csrftoken=sample')['id']
        self.choose(key)
        self.update(key, 'instagram', 2)
        info = dict(stage='account_verification', reason='provider_client_error', http_status=400)
        self.adapter.return_value = dict(state='unknown', profile_diagnostic=dict(info, body='unsafe-fixture'))
        self.assertEqual(self.run_check(key), 'unverified')
        self.assertEqual(profile_jobs.latest('instagram', key)['profile_diagnostic'], info)
        with core.db() as db:
            saved = db.execute("SELECT profile_diagnostic FROM account_check_requests WHERE account_id=?", (key,)).fetchone()[0]
        self.assertNotIn('unsafe-fixture', saved)
        self.assertFalse(self.account(key)['cookie_set'])
        self.assertTrue(self.account(key)['stored_cookie_set'])
        self.later()
        self.update(key, 'instagram', 2)
        self.assertNotIn('profile_diagnostic', profile_jobs.latest('instagram', key))

    def test_failed_candidate_remains_selected_and_waits_for_explicit_verification(self):
        key = self.edit('save', label='Current', cookie='sessionid=example; csrftoken=sample')['id']
        self.choose(key)
        self.update(key, 'instagram', 2)
        self.adapter.return_value = {'state':'login_required'}
        self.assertEqual(self.run_check(key), 'login_required')
        self.assertEqual(self.selected(key), {'cookies': {}, 'waiting_account': key})
        self.assertFalse(self.account(key)['browser_profile'])
        self.assertFalse(login_health.observations())
        self.later()
        self.update(key, 'instagram', 2)
        self.adapter.return_value = {'state':'verified', 'subject':'a' * 64}
        self.assertEqual(self.run_check(key), 'verified')
        pending = self.edit('add-pending-profile', label='Second')['id']
        with self.assertRaises(ValueError):
            self.update(pending, 'instagram', 1)
        self.assertFalse(self.account(pending)['enabled'])
        self.assertNotIn('id', self.selected(pending))

    def test_inflight_request_cannot_be_replaced_with_another_slot(self):
        key = self.edit('save', label='Old', cookie='sessionid=example; csrftoken=sample')['id']
        self.choose(key)
        self.update(key, 'instagram', 2)
        self.assertEqual(login_health.request_check('instagram', key)['candidate_profile'], 'instagram')
        def choose_second(*args):
            self.clock.return_value += 1
            with self.assertRaises(ValueError):
                self.update(key, 'instagram-2', 2)
            return {'state':'verified', 'subject':'b' * 64}
        self.adapter.side_effect = choose_second
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual(self.selected(key)['browser_profile'], 'instagram')
        with self.assertRaises(ValueError):
            self.update(key, 'instagram-3', 1)

    def test_busy_viewer_releases_queued_switch_without_another_click(self):
        key = self.edit('save', label='Studio', cookie='sessionid=fixture')['id']
        self.choose(key)
        self.update(key, 'instagram', 2)
        self.adapter.side_effect = [
            {'state': 'busy', 'retry_at': self.clock.return_value + 30},
            {'state': 'verified', 'subject': 'a' * 64},
        ]
        self.assertEqual(self.run_check(key), 'queued')
        check = profile_jobs.latest('instagram', key)
        self.assertIsNone(check['finished_at'])
        self.assertFalse(self.account(key)['cookie_set'])
        self.assertTrue(self.account(key)['stored_cookie_set'])
        self.assertEqual(self.run_check(key), 'queued')
        self.adapter.assert_called_once()
        self.later()
        self.assertEqual(self.run_check(key), 'verified')
        self.assertEqual(self.selected(key)['browser_profile'], 'instagram')

    def test_busy_browser_switch_expires_with_original_queue_deadline(self):
        key = self.edit('save', label='Studio', cookie='sessionid=fixture')['id']
        self.choose(key)
        self.update(key, 'instagram', 2)
        self.adapter.return_value = {'state': 'busy', 'retry_at': self.clock.return_value + 30}
        self.assertEqual(self.run_check(key), 'queued')
        self.clock.return_value += login_health.QUEUE_TTL + 1
        self.assertEqual(self.run_check(key), 'cancelled')
        self.adapter.assert_called_once()
        self.assertFalse(self.account(key)['cookie_set'])
        self.assertTrue(self.account(key)['stored_cookie_set'])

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
