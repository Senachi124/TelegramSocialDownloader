"""Isolated unit tests for the Instagram archive bridge and browser/cookie archive runners."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest import mock

with tempfile.TemporaryDirectory() as _bootstrap, mock.patch.dict(os.environ, MEDIA_BOT_DATA=_bootstrap):
    from media_bot.bridges import archive_bridge
    from media_bot.browser import native as profile_native, protocol as wire, service as profile_service
    from media_bot.platforms.instagram import archive_common, avatar, reels


class ArchiveProtocolTests(unittest.TestCase):
    def test_archive_request_validation(self):
        subject = 'a' * 64
        gen = 'b' * 32
        req = wire.request('instagram', {
            'op': 'archive',
            'username': '@Otani_Emiri',
            'includes': ['posts', 'stories', 'posts', 'avatar'],
            'captions': True,
            'full_check': False,
            'subject': subject,
            'target_username': 'otani_emiri',
            'generation': gen,
        })
        self.assertEqual(req['op'], 'archive')
        self.assertEqual(req['username'], 'otani_emiri')
        self.assertEqual(req['includes'], ['posts', 'stories', 'avatar'])
        self.assertEqual(req['generation'], gen)

    def test_archive_request_rejects_youtube_and_bad_scope(self):
        subject = 'a' * 64
        with self.assertRaises(ValueError):
            wire.request('youtube', {'op': 'archive', 'username': 'abc', 'includes': ['posts'], 'subject': subject})
        with self.assertRaises(ValueError):
            wire.request('instagram', {'op': 'archive', 'username': 'abc', 'includes': ['invalid'], 'subject': subject})
        with self.assertRaises(ValueError):
            wire.request('instagram', {'op': 'archive', 'username': '../etc', 'includes': ['posts'], 'subject': subject})

    def test_safe_filename_and_metadata(self):
        self.assertEqual(archive_common.safe_filename({'media_id': '12345', 'post_id': '99999', 'subcategory': 'posts'}, 'jpg'), '99999_12345.jpg')
        self.assertEqual(archive_common.safe_filename({'media_id': '12345', 'post_id': '12345', 'subcategory': 'posts'}, 'mp4'), '12345.mp4')
        self.assertEqual(archive_common.safe_filename({'media_id': '12345', 'post_id': '99999', 'subcategory': 'avatar'}, 'jpg'), '12345.jpg')
        meta = archive_common.sanitize_metadata({'media_id': '123', 'description': 'hello', 'secret': 'nope'}, include_captions=False)
        self.assertEqual(meta, {'media_id': '123'})

    def test_reels_parse_page(self):
        payload = {
            'data': {
                'fetch__XDTUserDict': {
                    'clips_connection': {
                        'edges': [{'node': {'media': {'pk': '123456', 'code': 'AbCdEf123'}}}],
                        'page_info': {'has_next_page': False, 'end_cursor': None},
                    }
                }
            }
        }
        nodes, cursor = reels.parse_page(payload)
        self.assertEqual(len(nodes), 1)
        self.assertIsNone(cursor)

    def test_avatar_posts_validates_cdn_host(self):
        class FakeAPI:
            def user(self, username, check_private=False):
                return {
                    'pk': '424242',
                    'username': 'demo_user',
                    'profile_pic_id': '77777_424242',
                    'hd_profile_pic_url_info': {'url': 'https://scontent.cdninstagram.com/v/avatar.jpg', 'width': 640, 'height': 640},
                }

        class FakeExt:
            item = 'demo_user'
            api = FakeAPI()

        posts = avatar.avatar_posts(FakeExt())
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]['pk'], '77777')

    def test_profile_service_output_archive(self):
        header, opened = profile_service.output(
            Path('/tmp'),
            {'code': 0, 'state': 'verified', 'subject': 'c' * 64, 'failure': '', 'saved_count': 3},
            capture=False,
            archive=True,
        )
        self.assertEqual(opened, [])
        self.assertTrue(header['archive_done'])
        self.assertEqual(header['state'], 'verified')
        self.assertEqual(header['saved_count'], 3)


class ArchiveNativeStreamingTests(unittest.TestCase):
    def test_archive_instagram_streams_and_deletes_temp_files(self):
        subject = profile_native._subject('instagram', '123456789')
        home_html = (
            '<html><script type="application/json">'
            '{"require":[["PolarisViewer",[],{"id":"123456789","data":{"pk":"123456789"}}],'
            '["DTSGInitialData",[],{"token":"dtsg-tok"}],'
            '["LSD",[],{"token":"lsd-tok"}],'
            '["CurrentUserInitialData",[],{"IG_USER_EIMU":"123456789","USER_ID":"123456789"}]]}'
            '</script></html>'
        ).encode('utf-8')
        media_bytes = b'\xff\xd8\xff\xe0FAKEJPEGDATA'

        class FakeResponse:
            def __init__(self, content, ctype='text/html; charset=utf-8', url='https://www.instagram.com/'):
                self.content = content
                self.status_code = 200
                self.url = url
                self.headers = {'Content-Type': ctype, 'Content-Length': str(len(content))}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def iter_content(self, size):
                yield self.content

        class FakeSession:
            def get(self, url, **kwargs):
                return FakeResponse(media_bytes, ctype='image/jpeg', url=url)

        class FakeScopeExtractor:
            subcategory = 'posts'
            def __init__(self):
                self.session = FakeSession()
                self.api = mock.MagicMock()
                self.csrf_token = 'csrf1'
                self._user = {'username': 'target_user', 'full_name': 'Target User'}
            def _parse_post(self, raw):
                return {
                    'post_id': '555',
                    'username': 'target_user',
                    'fullname': 'Target User',
                    'subcategory': 'posts',
                    'pinned': False,
                    '_files': [{'media_id': '9001', 'extension': 'jpg'}],
                }
            def __iter__(self):
                from gallery_dl.extractor.message import Message
                parsed = self._parse_post({'pk': '555'})
                yield Message.Url, 'https://scontent.cdninstagram.com/v/p1.jpg', {
                    **parsed, 'media_id': '9001', 'extension': 'jpg', 'display_url': 'https://scontent.cdninstagram.com/v/p1.jpg',
                }

        parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        received_files = []
        events_seen = []

        def peer_loop():
            with parent_sock.makefile('rb', buffering=0) as stream:
                while True:
                    try:
                        msg = wire.read(stream)
                    except ValueError:
                        break
                    if 'budget' in msg:
                        parent_sock.sendall(wire.packet({'allow': True}))
                    elif msg.get('archive_event') == 'log':
                        events_seen.append('log')
                    elif msg.get('archive_event') == 'post_check':
                        events_seen.append('post_check')
                        parent_sock.sendall(wire.packet({'action': 'continue'}))
                    elif msg.get('archive_event') == 'media_check':
                        events_seen.append('media_check')
                        parent_sock.sendall(wire.packet({'action': 'download'}))
                    elif msg.get('archive_event') == 'media_file':
                        data = stream.read(msg['size'])
                        received_files.append((msg['filename'], data))
                        parent_sock.sendall(wire.packet({'ok': True, 'cancel': False}))

        thread = threading.Thread(target=peer_loop, daemon=True)
        thread.start()

        with tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp') as tmpdir, \
             tempfile.TemporaryDirectory() as profdir:
            root = Path(tmpdir)
            base_ext = mock.MagicMock()
            base_ext.session = FakeSession()

            @contextmanager
            def fake_client(url, result, *, max_requests=350):
                yield base_ext, lambda: FakeResponse(home_html)

            with mock.patch.dict(os.environ, {'PROFILE_BUDGET_FD': str(child_sock.fileno())}), \
                 mock.patch.object(profile_native.common, 'PROFILE', Path(profdir)), \
                 mock.patch.object(profile_native.instagram, '_instagram_client', fake_client), \
                 mock.patch.object(profile_native.instagram, '_initialize_instagram', lambda ext: None), \
                 mock.patch.object(profile_native.instagram, '_attach_instagram_web_graphql', lambda *a, **kw: None), \
                 mock.patch('gallery_dl.extractor.instagram.InstagramPostsExtractor.from_url', staticmethod(lambda url: FakeScopeExtractor())):
                res = profile_native.archive_instagram({
                    'op': 'archive', 'username': 'target_user', 'target_username': 'target_user',
                    'includes': ['posts'], 'captions': True, 'full_check': False, 'subject': subject,
                }, root)
            child_sock.close()
            parent_sock.close()
            thread.join(timeout=5)
            self.assertEqual(res['code'], 0)
            self.assertEqual(res['saved_count'], 1)
            self.assertEqual(received_files, [('555_9001.jpg', media_bytes)])
            self.assertEqual(list(root.iterdir()), [])
            self.assertIn('post_check', events_seen)
            self.assertIn('media_check', events_seen)


class ArchiveBridgeSocketTests(unittest.TestCase):
    def test_status_and_archive_over_unix_socket(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.dict(os.environ, {'MEDIA_BOT_DATA': tmpdir}):
                from media_bot.bridges import archive_bridge
            sock_path = Path(tmpdir) / 'bridge.sock'
            fake_pool = {
                'instagram': {
                    'primary': 'acct1',
                    'policy': 'round_robin',
                    'managed_browsers': True,
                    'items': [{
                        'id': 'acct1', 'label': 'Browser Account', 'enabled': True, 'revision': 5,
                        'credential_mode': 'browser', 'browser_profile': 'instagram-5',
                        'owned_profile': 'instagram-5', 'browser_state': 'ready',
                        'pending_profile': False, 'cookie_set': False,
                        'last_used': 100, 'updated': 90, 'last_result': 'login_verified', 'last_result_at': 100,
                    }],
                }
            }
            fake_select = {
                'id': 'acct1', 'revision': 5, 'cookies': {},
                'browser_profile': 'instagram-5', 'browser_subject': 'd' * 64,
                'profile_generation': 'e' * 32,
            }
            reports = []

            def fake_rpc(sock, path, payload=None):
                if path == '/accounts':
                    return fake_pool
                if path == '/select':
                    return fake_select
                if path == '/report':
                    reports.append(payload)
                    return {'ok': True}
                raise AssertionError(path)

            def fake_profile_archive(slot, op, *, subject, on_event, min_media_sleep=0.0):
                reply = on_event({'archive_event': 'post_check', 'subcategory': 'stories', 'post_id': '1', 'media_ids': ['11'], 'pinned': False, 'target': 'demo', 'metadata': {}}, None)
                assert reply == {'action': 'continue'}
                return {'code': 0, 'state': 'verified', 'failure': '', 'retry_at': 0, 'auth_required': False, 'saved_count': 0}

            with mock.patch.dict(os.environ, {'MEDIA_BOT_ARCHIVE_BRIDGE_SOCKET': str(sock_path)}), \
                 mock.patch.object(archive_bridge.c, 'rpc', side_effect=fake_rpc), \
                 mock.patch.object(archive_bridge.login_health, 'observations', return_value={}), \
                 mock.patch.object(archive_bridge.login_health, 'check_requests', return_value={}), \
                 mock.patch.object(archive_bridge.login_health, 'record'), \
                 mock.patch.object(archive_bridge.instagram_limits, 'active_cooldown', return_value=(0, 'unknown')), \
                 mock.patch.object(archive_bridge.profile_client, 'archive', side_effect=fake_profile_archive):
                with archive_bridge.serving():
                    # Status call
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.connect(str(sock_path))
                        client.sendall(wire.packet({'op': 'status'}))
                        with client.makefile('rb', buffering=0) as stream:
                            st = wire.read(stream)
                    self.assertTrue(st['ok'])
                    self.assertEqual(st['policy'], 'round_robin')
                    self.assertEqual(st['accounts'][0]['id'], 'acct1')
                    self.assertTrue(st['accounts'][0]['usable'])

                    # Archive call
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.connect(str(sock_path))
                        client.sendall(wire.packet({'op': 'archive', 'username': 'demo', 'includes': ['stories']}))
                        with client.makefile('rb', buffering=0) as stream:
                            first = wire.read(stream)
                            self.assertEqual(first['archive_event'], 'account_selected')
                            self.assertEqual(first['credential_mode'], 'browser')
                            second = wire.read(stream)
                            self.assertEqual(second['archive_event'], 'post_check')
                            client.sendall(wire.packet({'action': 'continue'}))
                            done = wire.read(stream)
                            self.assertTrue(done['archive_done'])
                            self.assertEqual(done['code'], 0)
            self.assertEqual(len(reports), 1)
            self.assertEqual(reports[0]['outcome'], 'success')


if __name__ == '__main__':
    unittest.main()
