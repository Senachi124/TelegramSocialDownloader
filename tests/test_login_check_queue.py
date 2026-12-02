import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot import core, login_health as checks, youtube_maintenance
    from media_bot.instagram import cookie_refresh, maintenance as instagram_maintenance


class CheckQueueTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(core, 'DATA', Path(root)))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        core.initialize()
        self.clock = self.enterContext(patch.object(checks.time, 'time', return_value=1_700_000_000))
        self.pools = {p: {'items': []} for p in checks.PLATFORMS}
        self.snapshots = []
        def rpc(sock, path, payload=None):
            if path == '/accounts':
                return self.pools
            self.assertIn(path, ('/instagram-refresh/snapshot', '/youtube-refresh/snapshot', '/youtube-refresh/result'))
            platform = path.split('-')[0].strip('/')
            row = next(item for item in self.pools[platform]['items'] if item['id'] == payload['id'])
            if path.endswith('/result'):
                return {'status': 'unchanged', 'revision': row['revision']}
            self.snapshots.append((platform, row['id']))
            return {'id': row['id'], 'revision': row['revision'], 'cookies': {'fixture': 'private-value'}}
        self.enterContext(patch.object(core, 'rpc', side_effect=rpc))

    def add(self, platform, key):
        item = dict(id=key, label='test', enabled=True, cookie_set=True, revision=1, last_result='unknown')
        self.pools[platform]['items'].append(item)
        return item

    def test_deduplication_bounds_and_one_specific_provider_account(self):
        self.add('youtube', 'other')
        item = self.add('youtube', 'selected')
        key = ('youtube', 'selected')
        first = checks.request_check(*key)
        self.assertEqual(checks.request_check(*key), first)
        with patch.object(youtube_maintenance, 'check_session', return_value=('valid', {})) as probe:
            checks.run_next()
        self.assertEqual(self.snapshots, [key])
        probe.assert_called_once_with({'fixture': 'private-value'})
        result = checks.check_requests()[key]
        self.assertEqual(result['state'], 'verified')
        self.assertEqual(checks.request_check(*key), result)
        self.assertNotIn('private-value', json.dumps(result))
        item['revision'] += 1
        replacement = checks.request_check(*key)
        self.assertEqual((replacement['state'], replacement['revision']), ('queued', 2))
        self.assertEqual(replacement['retry_at'], self.clock.return_value + checks.REQUEST_COOLDOWN)
        item['enabled'] = False
        for invalid in (key, ('youtube', 'absent'), ('external.test', 'selected')):
            with self.assertRaises(ValueError):
                checks.request_check(*invalid)
        for n in range(checks.MAX_PENDING - 1):
            self.add('instagram', str(n))
            checks.request_check('instagram', str(n))
        with self.assertRaisesRegex(ValueError, 'queue is full'):
            checks.request_check('youtube', 'other')

    def test_worker_lock_and_restart_respect_existing_reservation_and_revalidate_revision(self):
        key = ('youtube', 'test')
        item = self.add(*key)
        checks.request_check(*key)
        with (core.DATA / 'account-check.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            checks.run_next()
            self.assertEqual(checks.check_requests()[key]['state'], 'queued')
        core.retry_write(checks._claim)  # The prior worker exited after reserving the request.
        self.assertEqual(checks.check_requests()[key]['state'], 'running')
        checks.run_next()
        self.assertEqual(checks.check_requests()[key]['state'], 'queued')
        self.assertFalse(self.snapshots)
        self.clock.return_value += checks.REQUEST_COOLDOWN
        item['revision'] += 1
        checks.run_next()
        self.assertEqual(checks.check_requests()[key]['state'], 'cancelled')
        self.assertFalse(self.snapshots)

    def test_explicit_instagram_login_result_and_platform_cooldown(self):
        self.add('instagram', 'other')
        key = ('instagram', 'selected')
        self.add(*key)
        checks.request_check(*key)
        with (patch.object(instagram_maintenance, 'RequestWindow') as limiter,
              patch.object(cookie_refresh, 'expected_identity', return_value='synthetic'),
              patch.object(cookie_refresh, 'check', return_value=('login_required', None))):
            checks.run_next()
            limiter.return_value.reserve.assert_called_once()
        self.assertEqual(checks.check_requests()[key]['state'], 'login_required')
        self.assertEqual(self.snapshots, [key])
        self.add('youtube', 'limited')
        deadline = self.clock.return_value + 300
        core.setting('youtube_cooldown', deadline)
        checks.request_check('youtube', 'limited')
        checks.run_next()
        limited = checks.check_requests()[('youtube', 'limited')]
        self.assertEqual((limited['state'], limited['retry_at']), ('deferred', deadline))
        self.assertEqual(self.snapshots, [key])

    def test_stale_queue_and_changed_request_during_a_probe(self):
        key = ('youtube', 'test')
        item = self.add(*key)
        checks.request_check(*key)
        self.clock.return_value += checks.QUEUE_TTL + 1
        checks.run_next()
        self.assertEqual(checks.check_requests()[key]['state'], 'cancelled')
        checks.request_check(*key)
        def replace(during):
            item['revision'] = 2
            checks.request_check(*key)
            return 'verified', 0
        with patch.object(checks, '_probe', side_effect=replace):
            checks.run_next()
        after = checks.check_requests()[key]
        self.assertEqual((after['state'], after['revision']), ('queued', 2))

    def test_scheduled_maintenance_queues_only_enabled_bound_profiles(self):
        selected = self.add('youtube', 'selected')
        selected.update(browser_profile='youtube-2', cookie_set=False)
        disabled = self.add('youtube', 'disabled')
        disabled.update(browser_profile='youtube', enabled=False, cookie_set=False)
        self.assertEqual(youtube_maintenance.run(), {'profile_checks_queued': 1})
        self.assertEqual(set(checks.check_requests()), {('youtube', 'selected')})
        self.assertFalse(self.snapshots)

    def test_spacing_is_shared_across_accounts_on_each_platform(self):
        keys = [('youtube', 'a'), ('youtube', 'b'), ('instagram', 'c')]
        for key in keys:
            self.add(*key)
            checks.request_check(*key)
        with patch.object(checks, '_probe', return_value=('verified', 0)) as probe:
            for _ in keys:
                checks.run_next()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(checks.check_requests()[('youtube', 'b')]['state'], 'queued')
            self.clock.return_value += checks.PLATFORM_INTERVAL
            checks.run_next()
            self.assertEqual(probe.call_count, 3)
