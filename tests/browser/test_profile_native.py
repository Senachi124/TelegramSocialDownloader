"""Stock provider clients exercised with synthetic metadata and offline transports."""
import io
import hashlib
import hmac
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

from media_bot.browser import native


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


def viewer_page(address='Test.Viewer@example.test', action='建立頻道', destination='/create_channel'):
    header = {'pageIntroductionRenderer': {'bodyText': {'runs': [{'text': '目前的使用者'}, {'text': address}]}}}
    endpoint = {'commandMetadata': {'webCommandMetadata': {'url': destination}}}
    channel = {'channelOptionsRenderer': {'links': [{'runs': [{'text': action, 'navigationEndpoint': endpoint}]}]}}
    section = {'settingsOptionsRenderer': {'options': [channel]}}
    sections = [{'itemSectionRenderer': {'contents': [entry]}} for entry in (header, section)]
    tab = {'tabRenderer': {'selected': True, 'content': {'sectionListRenderer': {'contents': sections}}}}
    contents = {'twoColumnBrowseResultsRenderer': {'tabs': [tab]}}
    return settings().replace('{"settings": []}', json.dumps(contents))


def ig_home_page(viewer_id='223355', data_id='223355', *, signed_in=True, extra_modules=()):
    if signed_in:
        viewer = {'id': viewer_id, 'data': {'id': data_id, 'username': 'synthetic-private-marker'}}
        current = {'IG_USER_EIMU': '17841400000000000', 'USER_ID': '0'}
    else:
        viewer = {'id': None, 'data': None}
        current = {'IG_USER_EIMU': '0', 'USER_ID': '0'}
    modules = [['CurrentUserInitialData', [], current, 1], ['PolarisViewer', [], viewer, 2], *extra_modules]
    payload = json.dumps({'define': modules})
    return f'<html><body><script type="application/json">{payload}</script></body></html>'.encode()


class NativeProfile(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(native.common, 'PROFILE', self.profile))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp')))
        self.budget = self.enterContext(patch.object(native.common, '_reserve'))
        self.subject = native._subject('instagram', '223355')

    def ig_transport(self, data=None, items=1, code=200, retry_after='', inspect_request=None, response_headers=None):
        calls = []
        owner = self
        def send(adapter, req, **kwargs):
            calls.append(req.url)
            if inspect_request:
                inspect_request(req)
            response = requests.Response()
            response.url = req.url
            response.status_code = code
            if req.url == MEDIA:
                response.headers['Content-Type'] = 'image/jpeg'
                body = b'synthetic jpeg bytes'
            elif req.url.startswith('https://www.instagram.com/api/'):
                response.headers['Content-Type'] = 'application/json'
                body = b'{"status":"ok"}'
            else:
                owner.assertEqual(req.url, 'https://www.instagram.com/')
                if isinstance(data, dict):
                    response.headers['Content-Type'] = 'application/json'
                    body = json.dumps(data).encode()
                else:
                    response.headers['Content-Type'] = 'text/html; charset=utf-8'
                    body = ig_home_page() if data is None else (data() if callable(data) else data)
            response.headers['Content-Length'] = str(len(body))
            if response_headers:
                response.headers.update(response_headers)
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

    def test_original_scoped_csrf_survives_profile_and_story_initialization(self):
        headers = []
        calls, loader = self.ig_transport(inspect_request=lambda req: headers.append(dict(req.headers)))
        def load_cookies(extractor, source):
            extractor.cookies.set('csrftoken', 'browser-root-fixture', domain='.instagram.com', secure=True)
            extractor.cookies.set('csrftoken', 'api-route-fixture', domain='.instagram.com',
                                  path='/api/v1/media/', secure=True)
            extractor.cookies.set('sessionid', 'synthetic-session-fixture', domain='.instagram.com', secure=True)
        loader.side_effect = load_cookies
        def media(api, shortcode):
            api._call('/v1/media/1/info/')
            yield {'code': shortcode, 'user': {'username': 'synthetic_author'}}
        def stories(extractor):
            self.assertEqual(extractor.cookies.get('csrftoken', domain='.instagram.com', path='/'), 'browser-root-fixture')
            self.assertEqual(extractor.csrf_token, 'browser-root-fixture')
            yield Message.Url, MEDIA, {'extension': 'jpg'}
        with patch.object(InstagramAPI, 'media', media), patch.object(InstagramStoriesExtractor, 'items', stories):
            result = native.capture('instagram', IG_URL, 'stories', {'_profile_subject': self.subject}, self.root)
        self.assertEqual(result['subject'], self.subject)
        self.assertEqual(result['state'], 'verified')
        self.assertEqual(len(calls), 3)
        self.assertIn('csrftoken=browser-root-fixture', headers[0]['Cookie'])
        self.assertIn('csrftoken=browser-root-fixture', headers[1]['Cookie'])
        self.assertIn('csrftoken=api-route-fixture', headers[1]['Cookie'])
        self.assertEqual(headers[1]['X-CSRFToken'], 'api-route-fixture')
        self.assertNotIn('Cookie', headers[2])
        self.assertNotIn('X-CSRFToken', headers[2])
        self.assertNotIn('fixture', json.dumps(result))

    def test_current_user_requires_a_consistent_provider_id(self):
        payload = [ig_home_page(viewer_id='223355', data_id=223355)]
        self.ig_transport(data=lambda: payload[0])
        self.assertEqual(native.check('instagram'), {'state': 'verified', 'subject': self.subject})
        payload[0] = ig_home_page(viewer_id='223355', data_id='8765')
        result = native.check('instagram')
        self.assertEqual((result['state'], result['subject']), ('identity_unavailable', ''))
        self.assertEqual(result['profile_diagnostic'], {'stage':'account_verification', 'reason':'identity_unavailable', 'http_status':200})
        payload[0] = ig_home_page(signed_in=False)
        logged_out = native.check('instagram')
        self.assertEqual((logged_out['state'], logged_out['subject']), ('login_required', ''))
        self.assertEqual(logged_out['profile_diagnostic'], {'stage':'account_verification', 'reason':'upstream_login', 'http_status':200})
        payload[0] = ig_home_page().replace(b'<body>', b'<body><template>')
        inert = native.check('instagram')
        self.assertEqual((inert['state'], inert['subject']), ('unknown', ''))
        self.assertEqual(inert['profile_diagnostic'], {'stage':'account_verification', 'reason':'unexpected_client_result', 'http_status':200})

    def test_invalid_identity_response_and_transport_failure_have_fixed_diagnostics(self):
        self.ig_transport(data=b'<html>private response</html>')
        self.assertEqual(native.check('instagram')['profile_diagnostic'],
                         {'stage':'account_verification', 'reason':'unexpected_client_result', 'http_status':200})
        with patch.object(requests.adapters.HTTPAdapter, 'send', side_effect=requests.ConnectionError('private transport details')):
            result = native.check('instagram')
        self.assertEqual(result, {'state':'unknown', 'subject':'', 'profile_diagnostic':{
            'stage':'account_verification', 'reason':'transport_error'}})

    def test_changed_account_never_starts_a_download(self):
        calls, _ = self.ig_transport()
        result = native.capture('instagram', IG_URL, 'post', {'_profile_subject': 'a' * 64}, self.root)
        self.assertEqual((result['failure'], result['media_attempts'], result['files']), ('account_mismatch', 0, []))
        self.assertEqual(len(calls), 1)

    def test_identity_redirect_never_follows_or_returns_the_private_location(self):
        headers = {}
        calls, _ = self.ig_transport(code=302, response_headers=headers)
        for location, reason, category in (
                ('/?private=value', 'identity_redirect', 'home'),
                ('/accounts/edit/?private=value', 'identity_redirect', 'same_origin'),
                ('/accounts/login/?next=private', 'upstream_login', 'login'),
                ('/challenge/private', 'human_verification', 'verification'),
                ('https://outside.invalid/private', 'destination_denied', 'external'),
                (None, 'identity_redirect', 'invalid')):
            with self.subTest(category=category):
                calls.clear()
                headers.clear()
                if location is not None:
                    headers['Location'] = location
                result = native.check('instagram')
                self.assertEqual(len(calls), 1)
                self.assertFalse(result['subject'])
                self.assertEqual(result['profile_diagnostic'], {
                    'stage': 'account_verification', 'reason': reason, 'http_status': 302, 'redirect': category})
                self.assertNotIn('private', json.dumps(result))

    def test_challenge_stops_and_preserves_only_fixed_result(self):
        calls, _ = self.ig_transport(data={'message': 'challenge_required', 'checkpoint_url': 'secret'})
        self.assertEqual(native.check('instagram'), {'state': 'challenge', 'subject': '', 'profile_diagnostic':{
            'stage':'account_verification', 'reason':'human_verification', 'http_status':200}})
        self.assertEqual(len(calls), 1)

    def test_known_upstream_limit_honors_retry_after(self):
        self.ig_transport(data={'message': 'rate limit'}, code=429, retry_after='3600')
        with patch.object(native.time, 'time', return_value=100):
            check = native.check('instagram')
            self.assertEqual(check, {'state': 'rate_limited', 'subject': '', 'retry_at': 3700, 'profile_diagnostic':{
                'stage':'account_verification', 'reason':'upstream_limit', 'http_status':429}})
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
        self.assertEqual(native.check('instagram'), {'state': 'forbidden', 'subject': '', 'profile_diagnostic':{
            'stage':'account_verification', 'reason':'upstream_forbidden', 'http_status':403}})
        self.youtube_transport(settings())
        self.assertEqual(native.check('youtube'), {'state': 'identity_unavailable', 'subject': ''})

    def test_channel_less_viewer_uses_only_a_keyed_slot_local_subject(self):
        key = self.profile / 'identity'
        key.write_bytes(b'A' * 32)
        key.chmod(0o600)
        with patch.object(native.common, 'IDENTITY_KEY', key):
            result = native._viewer_settings_subject(viewer_page())
            expected = hmac.new(b'A' * 32, b'youtube:viewer:test.viewer@example.test', hashlib.sha256).hexdigest()
            self.assertEqual(result, expected)
            key.write_bytes(b'B' * 32)
            self.assertNotEqual(native._viewer_settings_subject(viewer_page()), result)
            for invalid in (viewer_page(action='View your channel'), viewer_page(destination='/account'),
                            viewer_page(destination='https://other.example/create_channel'),
                            viewer_page().replace('"selected": true', '"selected": false'),
                            viewer_page().replace('pageIntroductionRenderer', 'recommendationRenderer'),
                            viewer_page().replace('channelOptionsRenderer', 'unrelatedRenderer')):
                with self.assertRaises(native._Stop):
                    native._viewer_settings_subject(invalid)
            key.write_bytes(b'x')
            with self.assertRaises(native._Stop):
                native._viewer_settings_subject(viewer_page())

    def test_ambiguous_channel_ids_block_the_viewer_fallback(self):
        calls = self.youtube_transport(settings(CHANNEL_ID, 'UC' + 'b' * 22))
        self.assertEqual(native.check('youtube'), {'state': 'identity_unavailable', 'subject': ''})
        self.assertEqual(len(calls), 1)

    def test_single_viewer_check_and_switched_profile_block_capture(self):
        pages = {native.YT_SETTINGS: settings(), native.YT_ACCOUNT: viewer_page()}
        key = self.profile / 'identity'
        key.write_bytes(b'K' * 32)
        key.chmod(0o600)
        def send(client, request):
            self.assertIn(request, pages)
            return Response(io.BytesIO(pages[request].encode()), request, {})
        with patch.object(native.common, 'IDENTITY_KEY', key), patch.object(YoutubeDL, 'urlopen', send):
            initial = native.check('youtube')
            self.assertEqual(initial['state'], 'verified')
            self.assertNotIn('@', json.dumps(initial))
            pages[native.YT_ACCOUNT] = viewer_page(address='Changed@example.test')
            outcome = native.capture('youtube', YT_URL, 'post', {'_profile_subject': initial['subject']}, self.root)
            self.assertEqual((outcome['failure'], outcome['files'], outcome['media_attempts']), ('account_mismatch', [], 0))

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
            self.assertEqual(client.params['js_runtimes'], {'deno': {}})
            self.assertEqual(set(client.params['remote_components']), set())
            self.assertEqual(client.params.get('extractor_args') or {}, {})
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
        self.assertEqual(result['profile_diagnostic'], {'stage': 'complete', 'reason': 'complete'})
        self.budget.assert_called_once_with('media', 1)
        self.assertEqual(Path(result['files'][0]['path']).read_bytes(), original)

    def test_stock_error_stage_distinguishes_format_restrictions_and_human_verification(self):
        self.youtube_transport(settings(CHANNEL_ID))
        for message, hint, failure, reason in (
                ("Sign in to confirm you're not a bot", '', 'challenge', 'human_verification'),
                ('Requested format is not available', 'Only images are available', 'unsupported_media', 'no_direct_formats'),
                ('Requested format is not available', 'Some subtitles require a PO Token which was not provided.', 'unsupported_media', 'no_direct_formats'),
                ('Requested format is not available', 'web client https formats require a GVS PO Token which was not provided.', 'unsupported_media', 'protected_formats'),
                ('This video is DRM protected', '', 'unsupported_media', 'protected_formats'),
                ('Requested format is not available', 'No supported JavaScript runtime could be found', 'unsupported_media', 'local_runtime_unavailable'),
                ('Requested format is not available', 'Signature solving failed: Some formats may be missing.', 'unsupported_media', 'local_format_processing'),
                ('Requested format is not available', '', 'unsupported_media', 'no_direct_formats')):
            with self.subTest(reason=reason):
                def extract(client, *args, **kwargs):
                    client.params['logger'].warning(hint)
                    client.params['logger'].error(message + ' https://private.invalid/marker')
                with patch.object(YoutubeDL, 'extract_info', extract):
                    result = native.capture('youtube', YT_URL, 'post', {'_profile_subject': native._subject('youtube', CHANNEL_ID)}, self.root)
                self.assertEqual(result['profile_diagnostic'], {'stage': 'provider_extraction', 'reason': reason})
                self.assertEqual((result['failure'], result['media_attempts']), (failure, 0))
                self.assertNotIn('private.invalid', json.dumps(result))

    def test_unrelated_extraction_error_after_format_warning_keeps_its_stage(self):
        from yt_dlp.utils import DownloadError
        self.youtube_transport(settings(CHANNEL_ID))
        def extract(client, *args, **kwargs):
            client.params['logger'].warning('No supported JavaScript runtime could be found')
            raise DownloadError('Another failure with private details')
        with patch.object(YoutubeDL, 'extract_info', extract):
            result = native.capture('youtube', YT_URL, 'post', {'_profile_subject': native._subject('youtube', CHANNEL_ID)}, self.root)
        self.assertEqual(result['profile_diagnostic'], {'stage':'provider_extraction', 'reason':'provider_client_error'})
        self.assertNotIn('private details', json.dumps(result))

    def test_selector_rejecting_eligible_streams_is_a_local_selection_failure(self):
        self.youtube_transport(settings(CHANNEL_ID))
        fixture = {'id': 'aaaaaaaaaaa', 'title': 'offline', 'formats': [
            {'url': 'https://fixture.googlevideo.com/audio', 'ext': 'm4a', 'vcodec':'none', 'acodec':'aac'}]}
        with (patch.object(YoutubeIE, 'initialize'),
              patch.object(YoutubeDL, 'cookiejar', new_callable=PropertyMock, return_value=YoutubeDLCookieJar()),
              patch.object(YoutubeIE, '_real_extract', return_value=fixture)):
            result = native.capture('youtube', YT_URL, 'post', {'_profile_subject': native._subject('youtube', CHANNEL_ID)}, self.root)
        self.assertEqual(result['profile_diagnostic'], {'stage':'format_selection', 'reason':'no_matching_format'})
        self.budget.assert_not_called()

    def test_live_video_and_mismatched_extractor_result_do_not_imply_unavailable(self):
        self.youtube_transport(settings(CHANNEL_ID))
        for info, reason in ((dict(id='aaaaaaaaaaa', is_live=True), 'live_unsupported'),
                             (dict(id='bbbbbbbbbbb'), 'unexpected_client_result')):
            def extract(client, *args, **kwargs):
                client.process_video_result(info)
            with self.subTest(reason=reason), patch.object(YoutubeDL, 'extract_info', extract):
                result = native.capture('youtube', YT_URL, 'post', {'_profile_subject': native._subject('youtube', CHANNEL_ID)}, self.root)
                self.assertEqual(result['profile_diagnostic'], {'stage': 'format_selection', 'reason': reason})
        self.budget.assert_not_called()

    def test_storystreams_without_media_are_reported_before_quota(self):
        self.youtube_transport(settings(CHANNEL_ID))
        def extract(client, *args, **kwargs):
            client.process_video_result({'id': 'aaaaaaaaaaa', 'formats': [
                {'url': 'https://unknown.invalid/storyboard', 'ext': 'jpg', 'vcodec':'none', 'acodec':'none'}]})
        with patch.object(YoutubeDL, 'extract_info', extract):
            outcome = native.capture('youtube', YT_URL, 'post', {'_profile_subject': native._subject('youtube', CHANNEL_ID)}, self.root)
        self.assertEqual(outcome['profile_diagnostic'], {'stage': 'format_selection', 'reason': 'no_direct_formats'})
        self.budget.assert_not_called()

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
        with self.assertRaises(native._Stop):
            native._target('instagram', 'https://www.instagram.com/stories/../', 'stories', {})

    def test_identity_check_rejects_an_unexpected_final_origin(self):
        def redirect(client, req):
            return Response(io.BytesIO(settings(CHANNEL_ID).encode()), 'https://cdn.googlevideo.com/account_advanced', {})
        with patch.object(YoutubeDL, 'urlopen', redirect):
            self.assertEqual(native.check('youtube'), {'state': 'unknown', 'subject': ''})

    def test_instagram_stories_uses_web_graphql_without_bundle_scraping(self):
        from urllib.parse import parse_qs
        from media_bot.platforms.instagram import timeline

        extra = (
            ['DTSGInitialData', [], {'token': 'dtsg-fixture'}, 3],
            ['LSD', [], {'token': 'lsd-fixture'}, 4],
        )
        home_html = ig_home_page(extra_modules=extra)
        story_item_1 = {
            'pk': '9001', 'id': '9001_555', 'media_type': 1, 'taken_at': 1700000000,
            'image_versions2': {'candidates': [{'url': MEDIA + '?item=1', 'width': 1080, 'height': 1920}]},
        }
        story_item_2 = {
            'pk': '9002', 'id': '9002_555', 'media_type': 1, 'taken_at': 1700000001,
            'image_versions2': {'candidates': [{'url': MEDIA + '?item=2', 'width': 1080, 'height': 1920}]},
        }
        seen = []
        mode_state = {'empty_timeline': False, 'empty_stories': False, 'graphql_error': None}

        def send(adapter, req, **kwargs):
            seen.append((req.method, req.url, dict(req.headers)))
            resp = requests.Response()
            resp.url = req.url
            resp.status_code = 200
            if req.url == 'https://www.instagram.com/':
                resp.headers['Content-Type'] = 'text/html; charset=utf-8'
                body = home_html
            elif req.url == 'https://www.instagram.com/api/graphql':
                self.assertEqual(req.headers.get('X-CSRFToken'), 'browser-root-fixture')
                self.assertEqual(req.headers.get('x-fb-lsd'), 'lsd-fixture')
                form = parse_qs(req.body)
                self.assertEqual(form.get('fb_dtsg'), ['dtsg-fixture'])
                self.assertEqual(form.get('lsd'), ['lsd-fixture'])
                self.assertEqual(form.get('av'), ['17841400000000000'])
                doc_id = form['doc_id'][0]
                resp.headers['Content-Type'] = 'application/json'
                if mode_state['graphql_error']:
                    body = json.dumps({'errors': [{'message': mode_state['graphql_error']}]}).encode()
                elif doc_id == timeline.POSTS_DOC_ID:
                    edges = [] if mode_state['empty_timeline'] else [{
                        'node': {'pk': '777', 'code': 'abc', 'user': {'pk': '555', 'username': 'story_owner'}}
                    }]
                    body = json.dumps({'data': {timeline.CONNECTION: {
                        'edges': edges, 'page_info': {'has_next_page': False, 'end_cursor': None}
                    }}}).encode()
                elif doc_id == '27937681195819736':
                    body = json.dumps({'data': {'user': {'pk': '555', 'id': '555', 'username': 'story_owner'}}}).encode()
                else:
                    edges = [] if mode_state['empty_stories'] else [{
                        'node': {'id': '555', 'seen': 1700000000, 'expiring_at': 1700086400,
                                 'user': {'pk': '555', 'username': 'story_owner'},
                                 'items': [story_item_1, story_item_2]}
                    }]
                    body = json.dumps({'data': {'xdt_api__v1__feed__reels_media__connection': {
                        'edges': edges, 'page_info': {'has_next_page': False, 'end_cursor': None}
                    }}}).encode()
            elif req.url == 'https://www.instagram.com/story_owner/':
                resp.headers['Content-Type'] = 'text/html; charset=utf-8'
                body = b'<html>"profile_id":"555"</html>'
            elif req.url.startswith(MEDIA):
                resp.headers['Content-Type'] = 'image/jpeg'
                body = b'synthetic story jpeg bytes'
            else:
                self.fail(f'Unexpected request URL: {req.url}')
            resp.headers['Content-Length'] = str(len(body))
            resp.raw = io.BytesIO(body)
            return resp

        def load_cookies(extractor, source):
            extractor.cookies.set('csrftoken', 'browser-root-fixture', domain='.instagram.com', secure=True)
            extractor.cookies.set('sessionid', 'synthetic-session-fixture', domain='.instagram.com', secure=True)

        self.enterContext(patch.object(common.Extractor, 'cookies_load', autospec=True, side_effect=load_cookies))
        self.enterContext(patch.object(requests.adapters.HTTPAdapter, 'send', send))
        self.enterContext(patch.object(common.Extractor, 'sleep', autospec=True))
        self.addCleanup(config.clear)

        # 1. All stories for username
        res = native.capture('instagram', 'https://www.instagram.com/stories/story_owner/', 'stories',
                             {'_profile_subject': self.subject}, self.root)
        self.assertEqual((res['code'], res['state'], res['media_attempts']), (0, 'verified', 2))
        self.assertEqual([f['name'] for f in res['files']], ['media_001.jpg', 'media_002.jpg'])
        self.assertFalse(any('/rsrc.php' in url for _, url, _ in seen))

        # 2. Single story selection
        with tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp') as single_dir:
            res_single = native.capture(
                'instagram', 'https://www.instagram.com/stories/story_owner/9002/', 'stories',
                {'_profile_subject': self.subject, 'story_scope': 'single'}, single_dir)
            self.assertEqual((res_single['code'], res_single['state'], len(res_single['files'])), (0, 'verified', 1))

        # 3. Zero-post account fallback to profile_id HTML
        mode_state['empty_timeline'] = True
        with tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp') as zero_post_dir:
            res_zero = native.capture(
                'instagram', 'https://www.instagram.com/stories/story_owner/', 'stories',
                {'_profile_subject': self.subject}, zero_post_dir)
            self.assertEqual((res_zero['code'], res_zero['state'], len(res_zero['files'])), (0, 'verified', 2))

        # 4. No active stories -> story_unavailable
        mode_state.update(empty_timeline=False, empty_stories=True)
        with tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp') as empty_dir:
            res_empty = native.capture(
                'instagram', 'https://www.instagram.com/stories/story_owner/', 'stories',
                {'_profile_subject': self.subject}, empty_dir)
            self.assertEqual((res_empty['code'], res_empty['failure'], res_empty['files']), (1, 'story_unavailable', []))

        # 5. GraphQL challenge / rate-limit errors stop immediately with accurate state
        for msg, expected_failure in (('challenge_required', 'challenge'), ('Please wait a few minutes', 'rate_limited')):
            mode_state.update(empty_stories=False, graphql_error=msg)
            with tempfile.TemporaryDirectory(prefix='capture-', dir='/tmp') as err_dir:
                res_err = native.capture(
                    'instagram', 'https://www.instagram.com/stories/story_owner/', 'stories',
                    {'_profile_subject': self.subject}, err_dir)
                self.assertEqual((res_err['code'], res_err['failure']), (1, expected_failure))

