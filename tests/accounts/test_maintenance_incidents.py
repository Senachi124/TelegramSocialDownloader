import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot import core
    from media_bot.accounts import login_health, maintenance_incidents as incidents


class MaintenanceIncidentsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(core, 'DATA', self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        core.initialize()
        self.clock = self.enterContext(patch.object(incidents.time, 'time', return_value=1000))
        self.pools = {platform: {'items': []} for platform in login_health.PLATFORMS}
        self.enterContext(patch.object(core, 'rpc', return_value=self.pools))
        self.send_request = incidents._send
        self.send = self.enterContext(patch.object(incidents, '_send', return_value=200))

    def add(self, platform, account, *, result='unknown'):
        row = dict(id=account, revision=1, enabled=True, cookie_set=True, last_result=result,
                   last_result_at=995, label='PRIVATE LABEL')
        self.pools[platform]['items'].append(row)
        return row

    def configure(self):
        path = self.root/'routine-token'
        path.write_text('private-key', encoding='ascii')
        path.chmod(0o600)
        os.environ.update(MEDIA_BOT_GROK_ROUTINE_URL='https://routine.example/receive',
                          MEDIA_BOT_GROK_ROUTINE_TOKEN_FILE=str(path))

    def test_checks_and_brokered_failures_deduplicate_by_account_and_revision(self):
        ig = self.add('instagram', 'PRIVATE-1')
        ig_ok = self.add('instagram', 'PRIVATE-2')
        yt = self.add('youtube', 'PRIVATE-3', result='auth_required')
        self.add('youtube', 'PRIVATE-4', result='rate_limited')
        login_health.record('instagram', ig['id'], 1, verified=False)
        login_health.record('instagram', ig_ok['id'], 1, verified=True)
        for _ in range(2):
            incidents.tick()
        open_events = incidents.active()
        self.assertEqual(len(open_events), 2)
        self.assertEqual({r['platform'] for r in open_events}, {'instagram', 'youtube'})
        self.assertTrue(all(r['notification'] == 'pending' for r in open_events))
        self.assertNotIn('PRIVATE', str(open_events))
        self.send.assert_not_called()
        self.configure()
        for _ in range(3):
            incidents.tick()
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            payload = call.args[1]
            self.assertEqual(set(payload), {'event_id','reason','platform'})
            self.assertIn(payload['event_id'], {r['id'] for r in open_events})
            self.assertEqual(payload['reason'], 'login_required')
        self.clock.return_value = 1100
        login_health.record('instagram', ig_ok['id'], 1, verified=True)
        yt.update(revision=2, last_result='unknown')
        login_health.record('youtube', yt['id'], 1, verified=True)
        incidents.tick()
        self.assertEqual(len(incidents.active()), 2)
        login_health.record('youtube', yt['id'], 2, verified=True)
        incidents.tick()
        (remaining,) = incidents.active()
        self.assertEqual((remaining['platform'], remaining['notification']), ('instagram', 'accepted'))
        ig['enabled'] = False
        incidents.tick()
        self.assertEqual(incidents.active(), [])
        history = incidents.recent()
        self.assertEqual({r['id'] for r in history}, {r['id'] for r in open_events})
        self.assertTrue(all(r['closed'] == 1100 for r in history))
        self.assertNotIn('PRIVATE', str(history))
        self.assertEqual(len(incidents.recent(1)), 1)

    def test_verified_recovery_allows_a_new_incident_with_new_id(self):
        row = self.add('youtube', 'PRIVATE')
        self.configure()
        identifiers = []
        for stamp, verified in ((1000, False), (1001, True), (1002, False)):
            self.clock.return_value = stamp
            login_health.record('youtube', row['id'], 1, verified=verified)
            incidents.tick()
            if verified:
                self.assertEqual(incidents.active(), [])
            else:
                (event,) = incidents.active()
                identifiers.append(event['id'])
        self.assertNotEqual(*identifiers)
        latest, previous = incidents.recent()
        self.assertEqual((latest['closed'], previous['closed']), (None, 1001))
        with core.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM admin_errors WHERE reason='session_login_required'").fetchone()[0], 2)

    def test_only_definitive_youtube_expiry_reaches_its_deadline(self):
        row = self.add('youtube', 'PRIVATE')
        row['auth_cookie_expires_at'] = 1030
        self.add('instagram', 'PRIVATE')['auth_cookie_expires_at'] = 990
        incidents.tick()
        self.assertEqual(incidents.active(), [])
        self.clock.return_value = 1030
        incidents.tick()
        (event,) = incidents.active()
        self.assertEqual((event['platform'], event['opened']), ('youtube', 1030))

    def test_retry_is_bounded_and_permanent_failures_stop(self):
        self.configure()
        self.add('instagram', 'PRIVATE', result='auth_required')
        self.send.side_effect = [OSError('PRIVATE URL'), 429, 503, 503]
        for stamp in (1000, 1001, 1060, 1179, 1180, 1420, 1800):
            self.clock.return_value = stamp
            incidents.tick()
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(incidents.active()[0]['notification'], 'failed')
        self.send.side_effect = None
        self.send.return_value = 302
        self.add('youtube', 'PRIVATE', result='auth_required')
        incidents.tick()
        incidents.tick()
        self.assertEqual(self.send.call_count, 5)
        self.assertTrue(all(r['notification'] == 'failed' for r in incidents.active()))

    def test_webhook_validates_https_and_does_not_follow_redirects(self):
        self.configure()
        good, _ = incidents._webhook()
        for bad in ('http://routine.example/path', 'https://key@routine.example/path',
                    'https://routine.example/path#other'):
            with self.subTest(bad=bad), patch.dict(os.environ, MEDIA_BOT_GROK_ROUTINE_URL=bad):
                with self.assertRaises(ValueError):
                    incidents._webhook()
        with patch.object(incidents.http.client, 'HTTPSConnection') as connect:
            connection = connect.return_value
            connection.getresponse.return_value.status = 302
            code = self.send_request((good, 'PRIVATE'), {'reason':'login_required'})
            self.assertEqual(code, 302)
            connect.assert_called_once_with('routine.example', None, timeout=5)
            self.assertEqual(connection.request.call_args.args[:2], ('POST','/receive'))
            connection.close.assert_called_once()
