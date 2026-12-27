import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from takaneko_telegram import secrets, state, takaneko_feed as feed, transport


class FanclubFeatureTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(state, 'CONTROL', root))
        self.enterContext(patch.object(secrets, 'ROOT', root))
        self.enterContext(patch.object(secrets, 'FILE', root / 'credentials.json'))
        self.enterContext(patch.object(transport, 'secret', side_effect=self.secret))
        state.initialize()

    @staticmethod
    def secret(op, fields=None):
        return secrets.request(10, {'op': op, **(fields or {})}, None)

    @staticmethod
    def control(op, **fields):
        return transport.control(11, {'op': op, **fields}, None)

    def test_fresh_install_requires_session_and_explicit_enable(self):
        self.assertEqual(self.control('feature_status'), dict(ok=True, enabled=False, session_configured=False))
        self.assertEqual(self.control('set_enabled', enabled=True), dict(ok=False, error='session_required'))
        for invalid in (None, 1, 0, 'true', 'false'):
            self.assertEqual(self.control('set_enabled', enabled=invalid), dict(ok=False))
        self.assertEqual(self.control('set_session', session={'token': 'fixture'}), dict(ok=True))
        self.assertEqual(self.control('feature_status'), dict(ok=True, enabled=False, session_configured=True))
        self.assertEqual(self.control('set_enabled', enabled=True), dict(ok=True, enabled=True, session_configured=True))
        state.initialize()
        self.assertTrue(feed.is_enabled())
        self.assertEqual(self.control('set_enabled', enabled=False), dict(ok=True, enabled=False, session_configured=True))
        state.initialize()
        self.assertFalse(feed.is_enabled())
        self.assertEqual(json.loads(secrets.FILE.read_text())['session'], {'token': 'fixture'})

    def test_unknown_session_status_allows_pause_and_blocks_new_activation(self):
        feed.set_enabled(True)
        with patch.object(transport, 'secret', side_effect=ConnectionRefusedError):
            self.assertEqual(self.control('feature_status'), dict(ok=True, enabled=True, session_configured=None))
            self.assertEqual(self.control('set_enabled', enabled=False), dict(ok=True, enabled=False, session_configured=None))
            with self.assertRaises(RuntimeError):
                self.control('set_enabled', enabled=True)
        self.assertFalse(feed.is_enabled())

    def test_poll_and_content_errors_keep_the_fanclub_http_status(self):
        from takaneko_telegram import takaneko_api as api

        feed.set_enabled(True)
        response = Mock(status=429)
        response.read.side_effect = AssertionError('Error bodies must not be read')
        with patch.object(api, '_public_connection') as connect:
            connect.return_value.getresponse.return_value = response
            with self.assertRaises(api.FanclubHTTPError) as failure:
                api.Client({})._request('/private-fixture')
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch.object(feed, 'poll_once', side_effect=failure.exception), self.assertLogs(feed._LOG):
            feed.poll_loop(stop)
        self.assertEqual(state.get_setting('takaneko_poll_error'), 'Fanclub HTTP 429')

        feed.set_subscription(42, True)
        feed.record_inventory([])
        feed.record_inventory([{'id': 'fixture'}])
        with patch.object(feed, 'prepare_post', side_effect=api.FanclubHTTPError(503)):
            feed.process_once()
        with state.db() as db:
            self.assertEqual(db.execute('SELECT error FROM tk_posts').fetchone()[0], 'Fanclub HTTP 503')
            self.assertEqual(db.execute('SELECT state FROM tk_deliveries').fetchone()[0], 'pending')
            db.execute('UPDATE tk_posts SET retry_at=0')
        with patch.object(feed, 'prepare_post', side_effect=api.MediaHTTPError(403)):
            feed.process_once()
        with state.db() as db:
            self.assertEqual(db.execute('SELECT error FROM tk_posts').fetchone()[0], 'Media HTTP 403')

    def test_idle_process_never_contacts_upstream_or_reports_failure(self):
        with patch.object(feed, 'process_once') as process, patch.object(transport, 'report_health') as report:
            # A fresh install remains idle. An old enabled install with no session does too.
            for previous in (False, True):
                feed.set_enabled(previous)
                stop = Mock()
                stop.is_set.side_effect = [False, True]
                with patch('takaneko_telegram.takaneko_api.Client') as client:
                    feed.poll_loop(stop)
                    client.assert_not_called()
                self.assertEqual(feed.process_cycle(0), 0)
                process.assert_not_called()
                report.assert_not_called()

    def test_pause_during_delivery_preserves_receipts_and_subscription(self):
        feed.set_enabled(True)
        feed.set_subscription(42, True)
        feed.record_inventory([])
        feed.record_inventory([{'id': 'fixture'}])
        # Two pre-existing frozen parts with independent receipts.
        with state.db() as db:
            payload = json.dumps({'kind': 'text', 'html': 'fixture'})
            db.execute('UPDATE tk_posts SET plan=?', (json.dumps([json.loads(payload)]),))
            delivery = dict(db.execute('SELECT * FROM tk_deliveries').fetchone())
            for position in (0, 1):
                db.execute("INSERT INTO tk_parts VALUES (?,?,?,'pending',NULL)", (delivery['id'], position, payload))

        def first_send(*args):
            feed.set_enabled(False)
            return {'message_id': 123}

        first = Mock(side_effect=first_send)
        feed.deliver(delivery, first)
        first.assert_called_once()
        self.assertTrue(feed.subscribed(42))
        feed.record_inventory([{'id': 'arrived-while-pausing'}])
        with state.db() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM tk_posts WHERE id='arrived-while-pausing'").fetchone())
            self.assertEqual([tuple(row) for row in db.execute('SELECT state,telegram_id FROM tk_parts ORDER BY position')],
                             [('sent', '123'), ('pending', None)])
        feed.set_enabled(True)
        remaining = Mock(return_value={'message_id': 124})
        feed.deliver(delivery, remaining)
        remaining.assert_called_once()
        with state.db() as db:
            self.assertEqual(db.execute('SELECT state FROM tk_deliveries').fetchone()[0], 'sent')

    def test_pause_after_photo_rejection_completes_claim_and_holds_next_part(self):
        feed.set_enabled(True)
        feed.set_subscription(42, True)
        feed.record_inventory([])
        feed.record_inventory([{'id': 'article'}])
        media_root = state.CONTROL
        self.enterContext(patch.object(state, 'MEDIA', media_root))
        self.enterContext(patch.object(transport, 'file_limit', return_value=1024))
        self.enterContext(patch.object(transport, 'allowed', return_value=True))
        plan = []
        for name in ('first.jpg', 'second.jpg'):
            path = media_root / name
            path.write_bytes(b'fixture')
            plan.append(dict(kind='photo', path=str(path), name=name, size=7))
        with state.db() as db:
            db.execute('UPDATE tk_posts SET plan=?', (json.dumps(plan),))

        def send(method, data, files):
            if method == 'sendPhoto' and files['photo'][0] == 'first.jpg':
                files['photo'][1].read()
                feed.set_enabled(False)
                raise transport.TelegramError(400)
            attachment, = files.values()
            self.assertEqual(attachment[1].read(), b'fixture')
            return {'message_id': 123 if method == 'sendDocument' else 124}

        with patch.object(transport, 'telegram', side_effect=send) as outgoing:
            feed.process_once()
            self.assertEqual([call.args[0] for call in outgoing.call_args_list], ['sendPhoto', 'sendDocument'])
            with state.db() as db:
                self.assertEqual([tuple(r) for r in db.execute('SELECT state,telegram_id FROM tk_parts ORDER BY position')],
                                 [('sent', '123'), ('pending', None)])
                self.assertEqual(db.execute('SELECT state FROM tk_deliveries').fetchone()[0], 'ready')
            feed.set_enabled(True)
            feed.process_once()
            self.assertEqual([call.args[0] for call in outgoing.call_args_list], ['sendPhoto', 'sendDocument', 'sendPhoto'])
        with state.db() as db:
            self.assertEqual(db.execute('SELECT state FROM tk_deliveries').fetchone()[0], 'sent')

    def test_expired_agreement_holds_post_without_caching_empty_stub_and_delivers_after_reacceptance(self):
        from takaneko_telegram import takaneko_api as api
        self.control('set_session', session={'accessToken': 'fixture'})
        feed.set_enabled(True)
        feed.set_subscription(42, True)
        post_id = 'notification:Hh7JFK4bJRRiRirVmeYNW'
        feed.record_inventory([])
        feed.record_inventory([{'id': post_id, 'title': '', 'published': 1797953596.109}])
        media_root = state.CONTROL / 'media'
        media_root.mkdir()
        self.enterContext(patch.object(state, 'MEDIA', media_root))
        self.enterContext(patch.object(feed, 'storage_guard'))
        self.enterContext(patch.object(transport, 'file_limit', return_value=1024 * 1024))
        self.enterContext(patch.object(transport, 'allowed', return_value=True))
        stub = {
            'username': '00000000-0000-0000-0000-000000000000',
            'createDate': 1797953604715,
            'releaseDate': 1797953596109,
            'notificationId': 'TlxwsH7fv50C6hR0ipcJO',
            'notificationType': 'message',
            'notificationReservationId': 'Hh7JFK4bJRRiRirVmeYNW',
            'sendingOfficialUserId': '2Ssu8-WzAOXlFZkeD01VU',
        }
        outgoing = Mock(return_value={'message_id': 901})
        with patch.object(api.Client, '_get', side_effect=[stub, {}]), patch.object(transport, 'telegram', outgoing):
            feed.process_once()
        outgoing.assert_not_called()
        post_dir = feed.post_directory(post_id)
        self.assertFalse((post_dir / 'source.json').exists())
        self.assertFalse((post_dir / 'article-layout-v3.json').exists())
        with state.db() as db:
            row = db.execute('SELECT state, plan, error, retry_at FROM tk_posts WHERE id=?', (post_id,)).fetchone()
            self.assertEqual(row['state'], 'pending')
            self.assertIsNone(row['plan'])
            self.assertIn('messageBox', row['error'])
            self.assertGreater(row['retry_at'], 0)
            self.assertEqual(db.execute('SELECT state FROM tk_deliveries WHERE post_id=?', (post_id,)).fetchone()[0], 'pending')
            db.execute('UPDATE tk_posts SET retry_at=0 WHERE id=?', (post_id,))
        full = {**stub, 'title': 'やぽ🎤', 'body01': '<p>おやすみ！</p>', 'author_name': '松本ももな'}
        with patch.object(api.Client, '_get', return_value=full), patch.object(transport, 'telegram', outgoing):
            feed.process_once()
        outgoing.assert_called_once()
        sent_html = outgoing.call_args.args[1]['text']
        self.assertIn('標題：やぽ🎤', sent_html)
        self.assertIn('おやすみ！', sent_html)
        self.assertNotIn('（無文字）', sent_html)
        with state.db() as db:
            self.assertEqual(db.execute('SELECT state, error FROM tk_posts WHERE id=?', (post_id,)).fetchone()[:], ('ready', ''))
            self.assertEqual(db.execute('SELECT state FROM tk_deliveries WHERE post_id=?', (post_id,)).fetchone()[0], 'sent')

    def test_expired_refresh_token_records_session_expired_and_set_session_triggers_immediate_poll(self):
        from takaneko_telegram import takaneko_api as api

        feed.set_enabled(True)
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch.object(feed, 'poll_once', side_effect=api.FanclubLoginRejected('Fanclub login expired')), self.assertLogs(feed._LOG):
            feed.poll_loop(stop)
        self.assertEqual(state.get_setting('takaneko_poll_error'), feed.SESSION_EXPIRED_MESSAGE)
        self.assertGreater(state.get_setting('takaneko_next_poll', 0), 0)

        feed.set_subscription(42, True)
        feed.record_inventory([])
        feed.record_inventory([{'id': 'notification:exp1'}])
        with patch.object(feed, 'prepare_post', side_effect=api.FanclubLoginRejected('Fanclub login expired')):
            feed.process_once()
        with state.db() as db:
            row = db.execute("SELECT state, error, retry_at FROM tk_posts WHERE id='notification:exp1'").fetchone()
            self.assertEqual(row['state'], 'pending')
            self.assertEqual(row['error'], feed.SESSION_EXPIRED_MESSAGE)
            self.assertGreater(row['retry_at'], 0)

        self.assertEqual(self.control('set_session', session={'refreshToken': 'fresh-token'}), {'ok': True})
        self.assertEqual(state.get_setting('takaneko_next_poll'), 0)
        with state.db() as db:
            self.assertEqual(db.execute("SELECT retry_at FROM tk_posts WHERE id='notification:exp1'").fetchone()[0], 0)
