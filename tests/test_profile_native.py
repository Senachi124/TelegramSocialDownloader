"""Stock provider clients exercised with synthetic metadata and offline transports."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import PropertyMock, patch

import requests
from gallery_dl import config
from gallery_dl.extractor import common
from gallery_dl.extractor.instagram import InstagramAPI, InstagramPostExtractor, InstagramStoriesExtractor
from gallery_dl.extractor.message import Message
from yt_dlp import YoutubeDL
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.networking.common import Response

from media_bot import profile_native as native


CHANNEL_ID = 'UC' + 'a' * 22
YT_URL = 'https://www.youtube.com/watch?v=aaaaaaaaaaa'
IG_URL = 'https://www.instagram.com/p/abc/'
MEDIA = 'https://media.cdninstagram.com/offline.jpg'


def settings(*values, signed_in=True):
    rows = [{'label': {'simpleText': 'Channel ID'}, 'value': {'simpleText': v}} for v in values]
    data = json.dumps({'contents': {'settings': rows}})
    flag = json.dumps(signed_in)
    return (f'<html><head><script>ytcfg.set({{"LOGGED_IN":{flag}}});</script></head>'
            f'<body><script>var ytInitialData = {data};</script></body></html>')


class NativeProfile(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(native, 'PROFILE', self.profile))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp')))
        self.budget = self.enterContext(patch.object(native, '_reserve'))
        self.subject = native._subject('instagram', '223355')

    def ig_transport(self, data=None, items=1, code=200, retry_after=''):
        calls = []
        owner = self
        user = {'status': 'ok', 'user': {'pk': '223355', 'username': 'synthetic-private-marker'}}
        def send(adapter, req, **kwargs):
            calls.append(req.url)
            response = requests.Response()
            response.url = req.url
            response.status_code = code
            if req.url == MEDIA:
                response.headers['Content-Type'] = 'image/jpeg'
                body = b'synthetic jpeg bytes'
            else:
                owner.assertEqual(req.url, 'https://www.instagram.com/api/v1/accounts/current_user/?edit=true')
                response.headers['Content-Type'] = 'application/json'
                body = json.dumps(user if data is None else data).encode()
            response.headers['Content-Length'] = str(len(body))
            if retry_after:
                response.headers['Retry-After'] = retry_after
            response.raw = io.BytesIO(body)
            return response
        def source(extractor):
            for _ in range(items):
                yield Message.Url, MEDIA, {'extension': 'jpg', 'count': items}
        # Validate the installed gallery-dl option and use its normal session
        # and extractor API with offline HTTP responses; no profile DB needed.
        loader = self.enterContext(patch.object(common.Extractor, 'cookies_load', autospec=True))
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, 'send', send))
        self.enterContext(patch.object(InstagramPostExtractor, 'items', source))
        self.enterContext(patch.object(common.Extractor, 'sleep', autospec=True))
        self.addCleanup(config.clear)
        return calls, loader

    def youtube_transport(self, page):
        calls = []
        def send(client, req):
            url = req if isinstance(req, str) else req.url
            calls.append((client, url))
            return Response(io.BytesIO(page.encode()), url, {'Content-Type': 'text/html'})
        self.enterContext(patch.object(YoutubeDL, 'urlopen', send))
        return calls

    def test_instagram_check_only_returns_digest_and_fixed_state(self):
        calls, loader = self.ig_transport()
        self.assertEqual(native.check('instagram'), {'state': 'verified', 'subject': self.subject})
        self.assertEqual(len(calls), 1)
        self.budget.assert_called_once_with('instagram_request', 0)
        self.assertEqual(loader.call_args.args[1], ['chromium', str(self.profile), None, None, '.instagram.com'])
        self.assertIs(config.get(('extractor', 'instagram'), 'cookies-update'), False)

    def test_same_instagram_client_checks_and_captures_selected_files(self):
        calls, loader = self.ig_transport(items=2)
        result = native.capture('instagram', IG_URL, 'post', {'_profile_subject': self.subject}, self.root)
        self.assertEqual((result['code'], result['state'], result['media_attempts']), (0, 'verified', 2))
        self.assertEqual(len(loader.call_args_list), 1)
        self.assertEqual(calls[1:], [MEDIA, MEDIA])
        self.assertEqual([call.args for call in self.budget.call_args_list],
                         [('instagram_request', 0), ('media', 1), ('media', 2)])
        self.assertEqual([item['name'] for item in result['files']], ['media_001.jpg', 'media_002.jpg'])
        for file in result['files']:
            self.assertEqual(Path(file['path']).parent, self.root)
            self.assertEqual(Path(file['path']).stat().st_size, file['size'])
        self.assertNotIn('synthetic-private-marker', json.dumps(result))
        self.assertNotIn(MEDIA, json.dumps(result))

    def test_changed_account_never_starts_a_download(self):
        calls, _ = self.ig_transport()
        result = native.capture('instagram', IG_URL, 'post', {'_profile_subject': 'a' * 64}, self.root)
        self.assertEqual((result['failure'], result['media_attempts'], result['files']), ('account_mismatch', 0, []))
        self.assertEqual(len(calls), 1)

    def test_challenge_stops_and_preserves_only_fixed_result(self):
        calls, _ = self.ig_transport(data={'message': 'challenge_required', 'checkpoint_url': 'secret'})
        self.assertEqual(native.check('instagram'), {'state': 'challenge', 'subject': ''})
        self.assertEqual(len(calls), 1)

    def test_known_upstream_limit_honors_retry_after(self):
        self.ig_transport(data={'message': 'rate limit'}, code=429, retry_after='3600')
        with patch.object(native.time, 'time', return_value=100):
            result = native.capture('instagram', IG_URL, 'post', {'_profile_subject': self.subject}, self.root)
        self.assertEqual((result['failure'], result['retry_at'], result['media_attempts']), ('rate_limited', 3700, 0))

    def test_refused_quota_stops_before_next_transfer_and_withholds_incomplete_set(self):
        calls, _ = self.ig_transport(items=3)
        self.budget.side_effect = [None, None, native._Stop('quota')]
        result = native.capture('instagram', IG_URL, 'post', {'_profile_subject': self.subject}, self.root)
        self.assertEqual((result['media_attempts'], result['files'], result['failure']), (1, [], 'quota'))
        self.assertEqual(calls.count(MEDIA), 1)

    def test_youtube_settings_requires_unique_explicit_channel_id(self):
        page = settings(CHANNEL_ID)
        self.assertEqual(native._youtube_subject(page), native._subject('youtube', CHANNEL_ID))
        for invalid in (settings(), settings(CHANNEL_ID, 'UC' + 'b' * 22), page.replace('Channel ID', 'Featured channel')):
            with self.assertRaises(native._Stop) as exc:
                native._youtube_subject(invalid)
            self.assertEqual(exc.exception.state, 'identity_unavailable')
        with self.assertRaises(native._Stop) as exc:
            native._youtube_subject(page.replace('<body>', '<body><template>'))
        self.assertEqual(exc.exception.state, 'unknown')
        with self.assertRaises(native._Stop) as exc:
            native._youtube_subject(settings(CHANNEL_ID, signed_in=False))
        self.assertEqual(exc.exception.state, 'login_required')

    def test_rejected_and_identity_unavailable_are_distinct_from_expiry(self):
        self.ig_transport(data={'status': 'fail'}, code=403)
        self.assertEqual(native.check('instagram'), {'state': 'forbidden', 'subject': ''})
        self.youtube_transport(settings())
        self.assertEqual(native.check('youtube'), {'state': 'identity_unavailable', 'subject': ''})

    def test_modern_attributed_channel_label_and_copy_button(self):
        row = {'fieldLabel': {'attributedText': {'content': 'YouTube Channel ID'}},
               'copyButton': {'copyTextCommand': {'text': CHANNEL_ID}}}
        page = settings().replace('{"settings": []}', json.dumps({'settings': [row]}))
        self.assertEqual(native._youtube_subject(page), native._subject('youtube', CHANNEL_ID))

    def test_post_to_author_stories_keeps_verified_session(self):
        calls, _ = self.ig_transport()
        sessions = []
        def media(api, shortcode):
            self.assertEqual(shortcode, 'abc')
            sessions.append(api.extractor.session)
            yield {'code': shortcode, 'user': {'username': 'synthetic_author'}}
        def stories(source):
            self.assertIs(source.session, sessions[0])
            self.assertEqual(source.user, 'synthetic_author')
            yield Message.Url, MEDIA, {'extension': 'jpg'}
        with patch.object(InstagramAPI, 'media', media), patch.object(InstagramStoriesExtractor, 'items', stories):
            result = native.capture('instagram', IG_URL, 'stories', {'_profile_subject': self.subject}, self.root)
        self.assertEqual(result['state'], 'verified')
        self.assertEqual(calls.count(MEDIA), 1)

    def test_youtube_native_options_and_single_client_capture(self):
        calls = self.youtube_transport(settings(CHANNEL_ID))
        expected = native._subject('youtube', CHANNEL_ID)
        def download(client, url, **kwargs):
            self.assertIs(client, calls[0][0])
            self.assertEqual(calls[0][1], native.YT_SETTINGS)
            self.assertEqual(client.params['cookiesfrombrowser'], ('chromium', str(self.profile)))
            self.assertIsNone(client.params['cookiefile'])
            self.assertNotIn('proxy', client.params)
            self.assertEqual(client.params['extractor_args']['youtube']['player_client'], ['web'])
            self.assertEqual(url, YT_URL)
            self.assertTrue(kwargs['download'])
            file = self.root / 'aaaaaaaaaaa_00_.mp4'
            file.write_bytes(b'synthetic video')
            return {'id': 'aaaaaaaaaaa', 'requested_downloads': [{'filepath': str(file)}]}
        with patch.object(YoutubeDL, 'extract_info', download):
            result = native.capture('youtube', YT_URL, 'post', {'_profile_subject': expected}, self.root)
        self.assertEqual(result['state'], 'verified')
        self.assertEqual(result['subject'], expected)
        self.assertEqual([f['name'] for f in result['files']], ['aaaaaaaaaaa_00_.mp4'])

    def test_native_youtube_download_uses_real_progress_and_quota(self):
        cdn = 'https://offline.googlevideo.com/video'
        original = b'offline media bytes' * 300
        def send(client, request):
            url = request if isinstance(request, str) else request.url
            if url == native.YT_SETTINGS:
                body = settings(CHANNEL_ID).encode()
            else:
                self.assertEqual(url, cdn)
                body = original
            return Response(io.BytesIO(body), url, {'Content-Length': str(len(body))})
        fixture = {'id': 'aaaaaaaaaaa', 'title': 'offline', 'formats': [
            {'format_id': '18', 'url': cdn, 'ext': 'mp4', 'vcodec': 'avc1', 'acodec': 'aac', 'height': 360}]}
        with (patch.object(YoutubeDL, 'urlopen', send), patch.object(YoutubeIE, 'initialize'),
              patch.object(YoutubeDL, 'cookiejar', new_callable=PropertyMock, return_value=YoutubeDLCookieJar()),
              patch.object(YoutubeIE, '_real_extract', return_value=fixture)):
            result = native.capture('youtube', YT_URL, 'post', {'_profile_subject': native._subject('youtube', CHANNEL_ID)}, self.root)
        self.assertEqual(result['failure'], '')
        self.assertEqual(result['media_attempts'], 1)
        self.budget.assert_called_once_with('media', 1)
        self.assertEqual(Path(result['files'][0]['path']).read_bytes(), original)

    def test_target_and_scratch_reject_unbounded_inputs(self):
        for invalid in ('https://evil.example/p/abc/', 'https://www.instagram.com/accounts/login/',
                        'https://www.instagram.com:444/p/abc/', 'https://www.instagram.com/p/foo%2Fbar/'):
            with self.assertRaises(native._Stop):
                native._target('instagram', invalid, 'post', {})
        self.assertEqual(native._target('youtube', 'https://youtu.be/aaaaaaaaaaa', 'post', {}), YT_URL)
        self.assertEqual(native._target('instagram', 'https://www.instagram.com/stories/owner/123/',
                                        'stories', {'story_scope': 'single'}),
                         'https://www.instagram.com/stories/owner/123/')
        self.assertEqual(native._scratch(self.root), self.root)
        (self.root / 'exists').touch()
        with self.assertRaises(native._Stop):
            native._scratch(self.root)
        with self.assertRaises(native._Stop):
            native._scratch(self.root.parent)
