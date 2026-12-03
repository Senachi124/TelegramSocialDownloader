import io
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, MEDIA_BOT_DATA=bootstrap):
    from media_bot import profile_client as client, profile_protocol as wire, profile_service as service

SUBJECT = 'b' * 64
URL = 'https://www.youtube.com/watch?v=abcdefghijk'


class ProfileTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.temp / 'media'
        self.root.mkdir()

    def test_fixed_platforms_links_and_request_types(self):
        op = dict(op='capture', url=URL, mode='post', subject=SUBJECT, preferences={})
        self.assertEqual(wire.request('youtube', op)['subject'], SUBJECT)
        self.assertEqual(wire.slot_platform('instagram-32'), 'instagram')
        for slot in ('../youtube', 'instagram-33', '/youtube', 'youtube-1'):
            with self.assertRaises(ValueError):
                wire.slot_platform(slot)
        for bad in (dict(op, url='https://example.test/'), dict(op, url='https://www.instagram.com/p/fixture/'),
                    dict(op, path='/profile'), dict(op, op='export'), dict(op, subject='')):
            with self.assertRaises(ValueError):
                wire.request('youtube', bad)

    def test_sign_in_check_transmits_rate_limit_deadline(self):
        limited = {'state': 'rate_limited', 'subject': '', 'retry_at': 3700}
        with patch.object(service.time, 'time', return_value=100):
            self.assertEqual(service.output(self.root, limited, False), (limited, []))

    def test_manifest_only_releases_named_regular_media(self):
        media = self.root / 'test.jpg'
        media.write_bytes(b'mock')
        result = dict(code=0, subject=SUBJECT, failure='', secret='fixture-value',
                      files=[{'name':media.name, 'size':4, 'path':str(media), 'secret':'other'}])
        header, streams = service.output(self.root, result, True)
        with streams[0] as stream:
            self.assertEqual(stream.read(), b'mock')
        self.assertNotIn('secret', str(header))
        self.assertEqual(header['files'], [{'name':'test.jpg','size':4}])
        result['subject'] = ''
        self.assertEqual(service.output(self.root, result, True)[0]['files'], [])
        result['subject'] = SUBJECT
        media.unlink()
        media.symlink_to(__file__)
        with self.assertRaises(OSError):
            service.output(self.root, result, True)

    def test_capture_diagnostics_only_forward_finite_metadata(self):
        expected = {'stage': 'provider_extraction', 'reason': 'human_verification'}
        result = {'code': 1, 'failure': 'challenge', 'profile_diagnostic': dict(expected, url='private-marker')}
        header, streams = service.output(self.root, result, True)
        self.assertEqual(header['profile_diagnostic'], expected)
        self.assertFalse(streams)
        self.assertNotIn('private-marker', str(header))
        for invalid in ({'stage': [], 'reason': 'complete'}, {'stage':'private-marker', 'reason':'complete'},
                        {'stage':'complete', 'reason':'private-marker'}):
            self.assertEqual(wire.capture_diagnostic(invalid), {})

    def test_check_returns_only_finite_diagnostics_and_a_numeric_status(self):
        detail = {'stage': 'account_verification', 'reason': 'provider_client_error'}
        for status in (403, None, True, 700, '403 private-marker'):
            result = {'state': 'unknown', 'profile_diagnostic': dict(detail, http_status=status, body='private-marker')}
            header, files = service.output(self.root, result, False)
            expected = dict(detail, http_status=403) if status == 403 else detail
            self.assertEqual(header['profile_diagnostic'], expected)
            self.assertNotIn('private-marker', str(header))
            self.assertFalse(files)

    def test_redirect_projection_only_keeps_known_categories_on_identity_redirects(self):
        detail = dict(stage='account_verification', reason='identity_redirect', http_status=302)
        for category in ('home', 'login', 'verification', 'same_origin', 'external', 'invalid'):
            value = dict(detail, redirect=category)
            self.assertEqual(wire.capture_diagnostic(value)['profile_diagnostic'], value)
        for status, category in ((302, '/private'), (200, 'home')):
            value = dict(detail, redirect=category, http_status=status)
            self.assertNotIn('redirect', wire.capture_diagnostic(value)['profile_diagnostic'])

    def test_truncated_or_conflicting_transfer_does_not_replace_job_media(self):
        files = [dict(name='a.jpg',size=2),dict(name='b.jpg',size=2)]
        with self.assertRaises(ValueError):
            client._files(io.BytesIO(b'abc'), self.root, files)
        self.assertEqual(list(self.root.iterdir()), [])
        client._files(io.BytesIO(b'abcd'), self.root, files)
        client._files(io.BytesIO(b'abcd'), self.root, files)
        with self.assertRaises(ValueError):
            client._files(io.BytesIO(b'ab12'), self.root, files)
        self.assertEqual((self.root / 'b.jpg').read_bytes(), b'cd')
        for name in ('../a.jpg', '.cookies', 'test.json', 'a/b.jpg'):
            with self.assertRaises(ValueError):
                wire.manifest([dict(name=name, size=4)])

    def run_capture(self, subject):
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.temp / 'youtube-2.sock'))
            listener.listen(1)
            errors = []
            def fixture():
                try:
                    peer, _ = listener.accept()
                    with peer, peer.makefile('rb') as stream:
                        op = wire.read(stream)
                        self.assertEqual(op['subject'], SUBJECT)
                        self.assertNotIn('cookies', op)
                        peer.sendall(wire.packet(dict(budget='media', position=1)))
                        self.assertEqual(wire.read(stream), dict(allow=True))
                        header = dict(state='verified', subject=subject, files=[dict(name='v.mp4', size=4)])
                        peer.sendall(wire.packet(header) + b'test')
                except BaseException as exc:
                    errors.append(exc)
            server = threading.Thread(target=fixture, daemon=True)
            server.start()
            try:
                with patch.object(client, 'SOCKET_DIR', self.temp), patch.object(client.core, 'reserve_media') as reserve:
                    result = client.operate('youtube', 'youtube-2', dict(op='capture', url=URL, mode='post',
                                            preferences={}), root=self.root, subject=SUBJECT)
                reserve.assert_called_once_with('youtube', str(self.root / 'profile-media-1'))
                return result
            finally:
                server.join(timeout=5)
                self.assertFalse(server.is_alive())
                self.assertFalse(errors, errors)

    def test_private_profile_socket_runs_shared_quota_before_receiving_media(self):
        result = self.run_capture(SUBJECT)
        self.assertEqual(result['code'], 0)
        self.assertEqual(Path(result['files'][0]['path']).read_bytes(), b'test')

    def test_media_budget_waits_across_a_window_without_restarting_album(self):
        until = 1234
        with (patch.object(client.time, 'time', return_value=until - 10),
              patch.object(client.time, 'sleep') as sleep,
              patch.object(client.core, 'reserve_media', side_effect=[client.core.RateLimited(until), True]) as reserve):
            client._reserve('instagram', self.root, {'budget':'media', 'position':3})
        self.assertEqual(reserve.call_count, 2)
        sleep.assert_called_once_with(10)

    def test_media_denial_is_distinct_from_rejected_profile(self):
        from media_bot import pool_checks
        state, detail = pool_checks._outcome(dict(code=1, failure='unknown', files=[],
            profile_diagnostic={'stage':'provider_extraction', 'reason':'human_verification'}),
            self.root, platform='youtube', public=False, deadline=0)
        self.assertEqual(state, 'failed')
        self.assertIn('browser account was verified', detail)
        self.assertIn('human verification for the video', detail)

    def test_identity_switch_discards_media(self):
        result = self.run_capture('a' * 64)
        self.assertTrue(result['auth_required'])
        self.assertEqual(result['files'], [])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_execute_isolates_deno_env_per_request(self):
        import asyncio
        captured = {}
        class FakeStdin:
            def write(self, data): pass
            async def drain(self): pass
            def close(self): pass
        class FakeProc:
            returncode = 0
            pid = 0
            stdin = FakeStdin()
            async def wait(self): return 0
        async def fake_exec(*args, **kwargs):
            captured['env'] = kwargs['env']
            captured['root'] = Path(args[6])
            (captured['root'].parent / 'outcome.json').write_bytes(
                wire.packet({'state': 'verified', 'subject': SUBJECT}))
            return FakeProc()
        left, right = socket.socketpair()
        try:
            with patch.object(asyncio, 'create_subprocess_exec', side_effect=fake_exec):
                asyncio.run(service.execute(right, 'youtube', {'op': 'check'}, 'http://127.0.0.1:9'))
            self.assertEqual(captured['env']['DENO_NO_UPDATE_CHECK'], '1')
            self.assertEqual(Path(captured['env']['DENO_DIR']), captured['root'].parent / 'deno')
        finally:
            left.close()
            right.close()


