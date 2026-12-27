import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import requests

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot.core import notifications as alerts, error_log
    from media_bot import core
    from media_bot.telegram import api, push

from takaneko_telegram import state, transport


class ErrorLogTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(core, 'DATA', root))
        core.initialize()

    def test_download_uncertainty_records_one_sanitized_reason_per_transition(self):
        from media_bot.telegram import delivery
        for index, (error, acknowledged, reason) in enumerate((
            (requests.Timeout('PRIVATE'), False, 'send_timeout'),
            (requests.ConnectionError('PRIVATE'), False, 'send_connection'),
            (api.InvalidTelegramResponse(200), False, 'send_response'),
            (api.AmbiguousAlbumError('PRIVATE'), False, 'send_album_error'),
            (delivery.MissingReceipt('PRIVATE'), False, 'send_receipt'),
            (api.TelegramError(502), False, 'send_server_error'),
            (RuntimeError('PRIVATE'), True, 'send_checkpoint'),
            (RuntimeError('PRIVATE'), False, 'download_receipt'),
        )):
            job = {'id': str(index)}
            with core.db() as db:
                db.execute("INSERT INTO jobs(id,platform,state) VALUES (?,'threads','sending')", (job['id'],))
                db.execute("INSERT INTO files(job,path,state) VALUES (?,'fixture','uncertain')", (job['id'],))
            delivery._mark_delivery_uncertain(job, error, acknowledged=acknowledged)
            with core.db() as db:
                row = db.execute('SELECT source,reason FROM admin_errors ORDER BY id DESC LIMIT 1').fetchone()
                self.assertEqual(tuple(row), ('download_telegram', reason))
                self.assertEqual(db.execute('SELECT count(*) FROM admin_errors').fetchone()[0], index + 1)
                self.assertNotIn('PRIVATE', db.execute('SELECT message FROM jobs WHERE id=?', (job['id'],)).fetchone()[0])

    def test_instagram_wait_sources_are_deduplicated_without_owner_alerts(self):
        deadline = 1800000000
        for reason in ('local_media_quota', 'http_429', 'upstream_restriction', 'http_503',
                       'PRIVATE bearer token 429'):
            error_log.record_instagram_wait(reason, deadline)
            alerts.initialize()
            error_log.record_instagram_wait(reason, deadline)
        rows = error_log.recent()
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(r['source'] == 'Instagram downloads' for r in rows))
        self.assertIn('not recorded', rows[0]['message'])
        self.assertIn('HTTP 503', rows[1]['message'])
        self.assertIn('response body', rows[2]['message'])
        self.assertIn('HTTP 429', rows[3]['message'])
        self.assertIn('per-minute', rows[4]['message'])
        self.assertTrue(all('2027-01-15 16:00:00 HKT' in row['message'] for row in rows))
        error_log.record_instagram_wait('http_429', deadline + 900)
        self.assertEqual(len(error_log.recent()), 6)
        with core.db() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM admin_alert_queue').fetchone())
            self.assertNotIn('PRIVATE', str([tuple(r) for r in db.execute('SELECT * FROM admin_errors')]))

    def test_instagram_waits_upgrade_existing_error_log(self):
        with core.db() as db:
            db.execute('DROP TABLE admin_errors')
            db.execute("""CREATE TABLE admin_errors(id INTEGER PRIMARY KEY, observed REAL,
                          source TEXT NOT NULL, reason TEXT NOT NULL, status INTEGER)""")
            db.execute("INSERT INTO admin_errors(source,reason) VALUES ('instagram','rate_limit')")
        alerts.initialize()
        error_log.record_instagram_wait('http_429', 1800000000)
        latest, legacy = error_log.recent()
        self.assertIn('HKT', latest['message'])
        self.assertNotIn('HKT', legacy['message'])
        self.assertIn('not recorded', legacy['message'])

    def test_scan_cap_and_legacy_rate_limit_alerts(self):
        from media_bot.platforms.instagram.limit_messages import describe
        with core.db() as db:
            db.execute("INSERT INTO bot_users(id,state,requested,last_seen) VALUES (42,'owner',0,0)")
            db.execute("""INSERT INTO jobs(id,platform,state,message)
                          VALUES ('ig-scan','instagram','failed',?)""", (describe('local_request_budget'),))
            db.execute("INSERT INTO admin_errors(source,reason) VALUES ('instagram','rate_limit')")
            db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES ('rate_limit','instagram')")
        rows = error_log.recent()
        self.assertIn('not recorded', rows[0]['message'])
        self.assertIn('request limit for this scan', rows[1]['message'])
        send = Mock(return_value={'message_id': 1})
        alerts.tick(send)
        alerts.tick(send)
        self.assertIn('request limit for this scan', send.call_args_list[0].args[1]['text'])
        self.assertIn('not recorded', send.call_args_list[1].args[1]['text'])

    def test_partial_scan_cap_preserves_local_cause_with_notice_suffix(self):
        from media_bot.platforms.instagram.limit_messages import describe
        cap = describe('local_request_budget')
        with core.db() as db:
            for idx, prefix in enumerate(('部分下載成功，已傳送可用內容。', '沒有可傳送的媒體。')):
                db.execute("""INSERT INTO jobs(id,platform,state,message)
                              VALUES (?,'instagram','partial',?)""", (str(idx), prefix + cap + '播放版無法以影片傳送。'))
            db.execute("""INSERT INTO jobs(id,platform,state,message)
                          VALUES ('other','instagram','partial',?)""", ('PRIVATE ' + cap,))
        unrelated, *partial = error_log.recent()
        self.assertNotIn('request limit for this scan', unrelated['message'])
        self.assertTrue(all('request limit for this scan' in r['message'] for r in partial))
        with core.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM admin_alert_queue WHERE reason='ig_scan_limit'").fetchone()[0], 2)

    def test_legacy_health_once_without_timestamp_or_owner_reminder(self):
        with core.db() as db:
            db.execute("DELETE FROM settings WHERE key='admin_errors_imported_health'")
            db.execute("INSERT INTO settings VALUES ('push_health.takaneko','\"uncertain\"')")
            db.execute("INSERT INTO settings VALUES ('push_health.fixture','\"ok\"')")
            db.execute("INSERT INTO settings VALUES ('push_health.invalid','PRIVATE')")
            db.execute("INSERT INTO settings VALUES ('push_health.secret','\"PRIVATE\"')")
            db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES ('uncertain','push')")
            db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES ('access','push')")
        alerts.initialize()
        alerts.initialize()
        push.report_health('takaneko', 'uncertain')
        only, = error_log.recent()
        self.assertEqual(only['source'], 'Takaneko → Telegram')
        self.assertIsNone(only['observed'])
        self.assertIn('without a saved delivery receipt', only['message'])
        with core.db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT reason,platform FROM admin_alert_queue')],
                             [('access', 'push_provider')])

    def test_transitions_logged_separately_from_owner_alert_preference_and_provider(self):
        for slug, status in [('takaneko', 'uncertain'), ('takaneko', 'ok'),
                             ('takaneko', 'fanclub_poll_http_429'), ('takaneko', 'broker_unavailable'),
                             ('other-private-slug', 'uncertain')]:
            self.assertEqual(push.report_health(slug, status), {'ok': True})
        core.setting('failure_alerts', False)
        self.assertEqual(push.report_health('other-private-slug', 'network'), {'ok': True})
        self.assertEqual(push.report_health('other-private-slug', 'network'), {'ok': True})
        self.assertEqual(push.report_health('other-private-slug', 'fanclub_poll_http_403'), {'ok': False, 'code': 400})
        self.assertEqual(push.report_health('takaneko', 'fanclub_poll_http_429/secret'), {'ok': False, 'code': 400})
        with core.db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT reason,platform FROM admin_alert_queue')],
                             [('uncertain', 'push_provider')])
        rows = error_log.recent()
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(time.time() - 60 < r['observed'] <= time.time() for r in rows))
        self.assertIn('429', rows[-2]['message'])
        self.assertEqual(rows[-2]['source'], 'Takaneko Fanclub')
        self.assertNotIn('private', json.dumps(rows))
        self.assertIn('credential broker', rows[-3]['message'])

    def test_outstanding_legacy_manual_reminder_is_unsendable_before_migration(self):
        with core.db() as db:
            db.execute("INSERT INTO bot_users(id,state,requested,last_seen) VALUES (42,'owner',0,0)")
            db.execute("INSERT INTO settings VALUES ('push_health.takaneko','\"uncertain\"')")
            db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES ('uncertain','push')")
            db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES ('network','push_provider')")
        send = Mock(return_value={'message_id': 12})
        alerts.tick(send)
        alerts.tick(send)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1]['text'], 'Push · ' + push.HEALTH['network'])

    def test_legacy_alert_migration_uses_historical_provider_evidence(self):
        for providers, surviving in [
                (['other'], ['uncertain', 'network']),
                (['takaneko'], []),
                (['takaneko', 'other'], ['network'])]:
            with self.subTest(providers=providers), core.db() as db:
                db.execute("DELETE FROM settings WHERE key GLOB 'push_health.*'")
                db.execute('DELETE FROM admin_alert_queue')
                for slug in providers:
                    db.execute("INSERT INTO settings VALUES (?,?)", ('push_health.' + slug, '"ok"'))
                for reason in ('uncertain', 'network'):
                    db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES (?,'push')", (reason,))
                db.execute("INSERT INTO admin_alert_queue(reason,platform,state) VALUES ('network','push','uncertain')")
                alerts._migrate_pending_push_alerts(db)
                self.assertEqual([r[0] for r in db.execute(
                    "SELECT reason FROM admin_alert_queue WHERE state='pending' ORDER BY id")], surviving)
                self.assertEqual(tuple(db.execute(
                    "SELECT platform,reason FROM admin_alert_queue WHERE state='uncertain'").fetchone()), ('push','network'))

    def test_download_transition_logged_with_alerts_off_and_no_private_data(self):
        core.setting('failure_alerts', False)
        with core.db() as db:
            db.execute("""INSERT INTO jobs(id,chat,platform,url,state,message)
                          VALUES ('PRIVATE-job',424242,'twitter','https://private.test','running','secret')""")
            db.execute("UPDATE jobs SET state='paused',message='Telegram 拒絕傳送，檔案保留待重試'")
            db.execute("UPDATE jobs SET state='failed',message='cookie https://private.test/token'")
            db.execute("UPDATE jobs SET message='https://private.test/other'")
            db.execute("""INSERT INTO jobs(id,platform,state,message)
                          VALUES ('PRIVATE-job2','https://private.test','failed','format secret')""")
            self.assertEqual(db.execute('SELECT COUNT(*) FROM admin_alert_queue').fetchone()[0], 0)
            self.assertNotIn('private', str([tuple(r) for r in db.execute('SELECT * FROM admin_errors')]).lower())
        rows = error_log.recent()
        self.assertEqual([r['source'] for r in rows], ['Bot downloads', 'X downloads', 'Downloads → Telegram'])
        self.assertIn('Telegram rejected', rows[2]['message'])
        self.assertIn('cookies', rows[1]['message'])

    def test_actual_repeated_sends_record_independently_with_safe_specific_reasons(self):
        req = {'op': 'send', 'user_id': 424242, 'kind': 'text', 'text': 'PRIVATE media'}
        access = self.enterContext(patch.object(push.access, 'allowed', return_value=True))
        self.enterContext(patch.object(push, 'control', return_value={'enabled': True}))
        core.setting('failure_alerts', False)
        push.report_health('takaneko', 'uncertain')
        for error in (requests.Timeout('PRIVATE'), requests.Timeout('PRIVATE'), requests.ConnectionError('PRIVATE'),
                      api.InvalidTelegramResponse(200), api.InvalidTelegramResponse(503), ValueError('PRIVATE')):
            with self.assertRaises(type(error)):
                push.dispatch({}, req, None, send=Mock(side_effect=error), slug='takaneko')
        denied = api.TelegramError(400, http_status=400)
        self.assertEqual(push.dispatch({}, req, None, send=Mock(side_effect=denied), slug='other-private'),
                         {'ok': False, 'code': 400, 'retry_after': 0})
        self.assertEqual(push.dispatch({}, req, None, send=Mock(return_value={}), slug='takaneko'),
                         {'ok': False, 'error': 'uncertain'})
        self.assertEqual(push.dispatch({}, req, None, send=Mock(return_value={'message_id': 777})),
                         {'ok': True, 'message_id': 777})
        access.return_value = False
        self.assertEqual(push.dispatch({}, req, None), {'ok': False, 'code': 403})
        rows = error_log.recent()
        self.assertEqual(len(rows), 9)
        self.assertEqual(sum('timed out' in r['message'] for r in rows), 2)
        self.assertEqual(rows[1]['source'], 'Push → Telegram')
        self.assertIn('HTTP status 400', rows[1]['message'])
        self.assertIn('HTTP status 503', rows[3]['message'])
        self.assertIn('unrecognized Telegram response', rows[4]['message'])
        self.assertIn('connection', rows[5]['message'])
        self.assertIn('valid Telegram message ID', rows[0]['message'])
        self.assertNotIn('PRIVATE', json.dumps(rows))
        self.assertNotIn('424242', json.dumps(rows))

    def test_log_sink_failure_does_not_change_delivery_or_owner_alert_result(self):
        req = {'op': 'send', 'user_id': 1, 'kind': 'text', 'text': 'PRIVATE'}
        self.enterContext(patch.object(push.access, 'allowed', return_value=True))
        self.enterContext(patch.object(push, 'control', return_value={'enabled': True}))
        with core.db() as db:
            db.execute('DROP TABLE admin_errors')
        with self.assertLogs(level='WARNING'):
            result = push.dispatch({}, req, None, send=Mock(side_effect=api.TelegramError(429, retry=12)))
            self.assertEqual(result, {'ok': False, 'code': 429, 'retry_after': 12})
            self.assertEqual(push.report_health('other', 'network'), {'ok': True})
        with core.db() as db:
            self.assertEqual(tuple(db.execute('SELECT reason,platform FROM admin_alert_queue').fetchone()),
                             ('network', 'push_provider'))

    def test_telegram_api_preserves_actual_status_from_json_or_invalid_body(self):
        session = Mock()
        local = Mock(token='fixture', token_until=time.monotonic() + 600, session=session)
        with patch.object(api, '_transport', local):
            for status, body, expected in [
                    (503, ValueError('PRIVATE'), api.InvalidTelegramResponse),
                    (200, {'malformed': 'PRIVATE'}, api.InvalidTelegramResponse),
                    (502, {'ok': True}, api.InvalidTelegramResponse),
                    (429, {'ok': False, 'error_code': 429, 'parameters': None}, api.InvalidTelegramResponse),
                    (502, {'ok': False, 'error_code': 429, 'description': 'PRIVATE'}, api.InvalidTelegramResponse),
                    (200, {'ok': False, 'error_code': 429, 'parameters': {'retry_after': 9}}, api.TelegramError),
                    (429, {'ok': False, 'error_code': 429, 'parameters': {'retry_after': 9}}, api.TelegramError)]:
                response = Mock(status_code=status)
                response.json.side_effect = body if isinstance(body, Exception) else None
                response.json.return_value = body
                session.post.return_value = response
                with self.assertRaises(expected) as caught:
                    api.telegram('sendMessage', {'chat_id': 1, 'text': 'fixture'})
                self.assertEqual(caught.exception.http_status, status)
                self.assertNotIn('PRIVATE', str(caught.exception))
                if expected is api.TelegramError:
                    self.assertEqual(caught.exception.code, 429)
                    self.assertEqual(caught.exception.retry, 9)
                response.close.assert_called_once()

    def test_log_limit_and_restarts_do_not_reimport_trimmed_legacy_observations(self):
        with core.db() as db:
            db.execute("DELETE FROM settings WHERE key='admin_errors_imported_health'")
            db.execute("INSERT INTO settings VALUES ('push_health.takaneko','\"uncertain\"')")
        alerts.initialize()
        with core.db() as db:
            for i in range(error_log.LIMIT + 5):
                db.execute('INSERT INTO admin_errors(observed,source,reason) VALUES (?, ?, ?)',
                           (i, 'push_telegram', 'send_timeout'))
        alerts.initialize()
        rows = error_log.recent()
        self.assertEqual(len(rows), error_log.LIMIT)
        self.assertEqual((rows[0]['observed'], rows[-1]['observed']), (error_log.LIMIT + 4, 5))

    def test_failure_reason_records_verified_http_status_without_exception_text(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(state, 'CONTROL', Path(root)))
        call = self.enterContext(patch.object(transport, '_call'))
        state.initialize()
        for message, expected in [('Fanclub HTTP 503', 'fanclub_poll_http_503'),
                                  ('private URL', 'fanclub_poll')]:
            state.setting('takaneko_poll_error', message)
            transport.report_health()
            call.assert_called_with({'op': 'health', 'status': expected})
        transport.report_health(credentials_unavailable=True)
        call.assert_called_with({'op': 'health', 'status': 'broker_unavailable'})
        with state.db() as db:
            db.execute("INSERT INTO tk_posts(id,summary,state,discovered,error) VALUES ('private','{}','pending',0,'Fanclub HTTP 429')")
            db.execute("INSERT INTO tk_deliveries(post_id,user_id,created) VALUES ('private',1,0)")
        transport.report_health()
        call.assert_called_with({'op': 'health', 'status': 'fanclub_read_http_429'})
        with state.db() as db:
            db.execute("UPDATE tk_posts SET error='來源拒絕存取（403）；已跳過，保留待重試'")
        transport.report_health()
        call.assert_called_with({'op': 'health', 'status': 'fanclub_forbidden'})
        with state.db() as db:
            db.execute("UPDATE tk_posts SET error='Media HTTP 429'")
        transport.report_health()
        call.assert_called_with({'op': 'health', 'status': 'media_read_http_429'})
        push.report_health('takaneko', 'media_read_http_429')
        row, = error_log.recent()
        self.assertEqual((row['source'], row['message']), ('Takaneko media', 'The media request failed (HTTP 429).'))
        with core.db() as db:
            db.execute("INSERT INTO bot_users(id,state,requested,last_seen) VALUES (42,'owner',0,0)")
        for err_msg, code, snippet in [
            ('Fanclub 特約需重新同意（messageBox）；已暫停推播，保留待重試', 'fanclub_agreement_required', 'messageBox agreement expired'),
            ('Fanclub 回傳空內容；已跳過，保留待重試', 'fanclub_empty_content', 'empty post'),
        ]:
            with state.db() as db:
                db.execute('UPDATE tk_posts SET error=?', (err_msg,))
            transport.report_health()
            call.assert_called_with({'op': 'health', 'status': code})
            self.assertEqual(push.report_health('takaneko', code), {'ok': True})
            # Repeated polls while still waiting on re-acceptance must not duplicate owner alerts.
            self.assertEqual(push.report_health('takaneko', code), {'ok': True})
            latest = error_log.recent()[0]
            self.assertEqual(latest['source'], 'Takaneko Fanclub')
            self.assertIn(snippet, latest['message'])
        sent_alerts = []
        alerts.tick(lambda method, payload: sent_alerts.append(payload['text']) or {'message_id': 1})
        alerts.tick(lambda method, payload: sent_alerts.append(payload['text']) or {'message_id': 2})
        self.assertEqual(len(sent_alerts), 2)
        self.assertTrue(sent_alerts[0].startswith('Takaneko Fanclub · '))
        self.assertIn('messageBox agreement expired', sent_alerts[0])
        self.assertIn('empty post', sent_alerts[1])

        # Expired refresh token during inventory poll and raw HTTP 401 both alert owner once per transition.
        from takaneko_telegram import takaneko_feed as feed
        with state.db() as db:
            db.execute("UPDATE tk_posts SET error=''")
        state.setting('takaneko_poll_error', feed.SESSION_EXPIRED_MESSAGE)
        transport.report_health()
        call.assert_called_with({'op': 'health', 'status': 'fanclub_session_expired'})
        self.assertEqual(push.report_health('takaneko', 'fanclub_session_expired'), {'ok': True})
        self.assertEqual(push.report_health('takaneko', 'fanclub_session_expired'), {'ok': True})
        latest = error_log.recent()[0]
        self.assertEqual(latest['source'], 'Takaneko Fanclub')
        self.assertIn('refresh token expired', latest['message'])

        self.assertEqual(push.report_health('takaneko', 'fanclub_poll_http_401'), {'ok': True})
        self.assertEqual(push.report_health('takaneko', 'fanclub_poll_http_401'), {'ok': True})
        sent_more = []
        alerts.tick(lambda method, payload: sent_more.append(payload['text']) or {'message_id': 3})
        alerts.tick(lambda method, payload: sent_more.append(payload['text']) or {'message_id': 4})
        alerts.tick(lambda method, payload: sent_more.append(payload['text']) or {'message_id': 5})
        self.assertEqual(len(sent_more), 2)
        self.assertTrue(sent_more[0].startswith('Takaneko Fanclub · '))
        self.assertIn('refresh token expired', sent_more[0])
        self.assertEqual(sent_more[1], 'Takaneko Fanclub · The Fanclub inventory request failed (HTTP 401).')

    def test_owner_alert_includes_request_and_sanitized_diagnostics_without_secrets(self):
        alerts.clear_context()
        self.addCleanup(alerts.clear_context)
        url = 'https://www.instagram.com/p/Dg9uU0Spvaj/'
        with core.db() as db:
            db.execute("INSERT INTO bot_users(id,name,username,state,requested,last_seen) VALUES (42,'Owner','owner_u','owner',0,0)")
            db.execute("INSERT INTO bot_users(id,name,username,state,requested,last_seen) VALUES (77,'Sena','senachi','approved',0,0)")
            db.execute("DELETE FROM admin_alert_queue WHERE reason='user'")
            db.execute(
                """INSERT INTO jobs(id,chat,url,platform,mode,state,message,account_id,preferences,group_chat_id,message_thread_id)
                   VALUES ('abcdef1234567890',77,?,'instagram','post','running','','acct-ig-5',?, -10012345, 9)""",
                (url, json.dumps({'instagram': {'content': 'post', 'quality': 'best'}})),
            )
            job = dict(db.execute("SELECT * FROM jobs WHERE id='abcdef1234567890'").fetchone())
        alerts.record_context(
            job,
            stage='download',
            credential={'id': 'acct-ig-5', 'browser_profile': 'instagram-5', 'cookies': {'sessionid': 'SUPER-SECRET'}},
            result={
                'code': 1,
                'failure': 'media_transfer',
                'http_errors': [403, 502],
                'requests': 4,
                'media_attempts': 2,
                'files': [],
                'instagram_diagnostic': {
                    'stage': 'media_download',
                    'status': 403,
                    'cookie': 'LEAK-COOKIE',
                    'auth_token': 'LEAK-TOKEN',
                },
                'profile_diagnostic': {'slot': 'instagram-5', 'session_id': 'LEAK-SESSION'},
            },
            message='Instagram 擷取失敗；請檢查 Cookie、網址或平台限制',
        )
        core.update('abcdef1234567890', state='failed', message='Instagram 擷取失敗；請檢查 Cookie、網址或平台限制')
        with core.db() as db:
            queue_dump = json.dumps([dict(r) for r in db.execute('SELECT * FROM admin_alert_queue')])
            self.assertNotIn(url, queue_dump)
            self.assertNotIn('SUPER-SECRET', queue_dump)
        sent = []
        alerts.tick(lambda method, payload: sent.append(payload) or {'message_id': 99}, now=1800000000)
        self.assertEqual(len(sent), 1)
        text = sent[0]['text']
        self.assertEqual(sent[0]['chat_id'], 42)
        self.assertIn('[請求資訊]', text)
        self.assertIn('#abcdef12 (failed · 2027-01-15 16:00:00 HKT)', text)
        self.assertIn('instagram / post', text)
        self.assertIn('Sena @senachi 77 · 群組 -10012345 / 話題 9', text)
        self.assertIn(url, text)
        self.assertIn('acct-ig-5 (browser: instagram-5)', text)
        self.assertIn('content=post, quality=best', text)
        self.assertIn('[錯誤詳情]', text)
        self.assertIn('media_transfer | exit=1 | http=403,502 | req=4 | attempts=2 | files=0', text)
        self.assertIn('stage=media_download, status=403', text)
        self.assertIn('slot=instagram-5', text)
        for secret in ('SUPER-SECRET', 'LEAK-COOKIE', 'LEAK-TOKEN', 'LEAK-SESSION'):
            self.assertNotIn(secret, text)

    def test_owner_alert_batch_failures_retry_keeps_context_and_caps_length(self):
        alerts.clear_context()
        self.addCleanup(alerts.clear_context)
        with core.db() as db:
            db.execute("INSERT INTO bot_users(id,name,username,state,requested,last_seen) VALUES (42,'Owner','','owner',0,0)")
            db.execute("INSERT INTO jobs(id,chat,url,platform,mode,state,message) VALUES ('batch00011112222',42,'','instagram','batch','running','')")
            for idx in range(8):
                db.execute(
                    """INSERT INTO batch_items(job,position,original_url,url,platform,mode,state,error)
                       VALUES ('batch00011112222',?,?,?,?,?,'failed',?)""",
                    (idx, f'https://www.instagram.com/p/Item{idx}/', f'https://www.instagram.com/p/Item{idx}/',
                     'instagram', 'post', f'項目 {idx} 擷取失敗 ' + ('x' * 120)),
                )
            db.execute("INSERT INTO files(job,path,name,size,state) VALUES ('batch00011112222','/tmp/a','a.jpg',10,'sent')")
            db.execute("INSERT INTO files(job,path,name,size,state) VALUES ('batch00011112222','/tmp/b','b.jpg',10,'uncertain')")
        job = core.job_by_id('batch00011112222')
        alerts.record_context(job, stage='deliver', error=api.TelegramError(502, http_status=502),
                              result={'failure': 'send_server_error'})
        core.update('batch00011112222', state='partial', message='Telegram 服務回報錯誤，送達結果待確認。')
        # Simulate HTTP 429 on first alert attempt: context must survive until retry succeeds.
        alerts.tick(Mock(side_effect=api.TelegramError(429, retry=10)), now=1800000000)
        sent = []
        alerts.tick(lambda method, payload: sent.append(payload) or {'message_id': 100}, now=1800000050)
        self.assertEqual(len(sent), 1)
        text = sent[0]['text']
        self.assertLessEqual(len(text), alerts.MAX_ALERT_CHARS)
        self.assertIn('[失敗項目]', text)
        self.assertIn('共 8 個連結，失敗 8 個', text)
        self.assertIn('其餘 2 個失敗項目已省略', text)
        self.assertIn('總計 2（sent=1, uncertain=1）', text)
        self.assertIn('TelegramError | code=502 | http=502', text)

    def test_alert_queue_upgrades_legacy_table_without_job_id_column(self):
        with core.db() as db:
            db.execute('DROP TABLE admin_alert_queue')
            db.execute("""CREATE TABLE admin_alert_queue(
                          id INTEGER PRIMARY KEY, reason TEXT NOT NULL, platform TEXT NOT NULL DEFAULT '',
                          state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                          next_attempt REAL NOT NULL DEFAULT 0)""")
            db.execute("INSERT INTO admin_alert_queue(reason,platform) VALUES ('network','instagram')")
        alerts.initialize()
        with core.db() as db:
            cols = {row[1] for row in db.execute('PRAGMA table_info(admin_alert_queue)')}
            self.assertIn('job_id', cols)
            row = db.execute('SELECT reason,platform,job_id FROM admin_alert_queue').fetchone()
            self.assertEqual(tuple(row), ('network', 'instagram', ''))


if __name__ == '__main__':
    unittest.main()
