import io
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

with tempfile.TemporaryDirectory() as bootstrap, patch.dict(os.environ, {'MEDIA_BOT_DATA': bootstrap}):
    from media_bot.platforms.threads import runner


PARENT = 'Outer123'
QUOTE = 'Quote456'
CDN = 'https://sample.cdninstagram.com/'


def photo(name):
    return {'media_type': 1, 'image_versions2': {'candidates': [{'url': CDN + name}]}}


def video():
    return {
        'media_type': 2,
        'video_versions': [{'url': CDN + 'clip.mp4', 'width': 880, 'height': 488}],
        'image_versions2': {'candidates': [{'url': CDN + 'cover.jpg'}]},
    }


def quoted(asset):
    return dict(asset, code=QUOTE, permalink='https://www.threads.com/@creator/post/' + QUOTE)


def parent(attachment=None, *, unavailable=False):
    return {
        'code': PARENT, 'media_type': 19, 'caption': {'text': 'A caption'},
        'text_post_app_info': {
            'share_info': {
                'quoted_post': None, 'reposted_post': None,
                'quoted_attachment_post': attachment,
                'quoted_attachment_post_unavailable': unavailable,
            },
        },
    }


class ThreadsQuoteTests(unittest.TestCase):
    def test_authenticated_reply_reads_the_targets_quoted_video(self):
        target = parent(quoted(video()))
        reply = dict(photo('reply.jpg'), code='Reply789')
        body = {'status': 'ok', 'items': [reply, target]}
        connection = Mock()
        with patch.object(runner, 'open_response', return_value=(connection, io.BytesIO(json.dumps(body).encode()))):
            assets = runner.authenticated_assets(PARENT, {}, {'requests': 0})
        self.assertEqual(assets, [{'kind': 'video', 'ext': '.mp4', 'url': CDN + 'clip.mp4'}])
        connection.close.assert_called_once()

    def test_quoted_carousel_preserves_asset_order(self):
        attachment = quoted({'media_type': 8, 'carousel_media': [photo('first.jpg'), video()]})
        assets = runner.post_assets(parent(attachment))
        self.assertEqual([(asset['kind'], asset['url']) for asset in assets],
                         [('photo', CDN + 'first.jpg'), ('video', CDN + 'clip.mp4')])

    def test_own_media_takes_priority_over_quote(self):
        target = dict(parent(quoted(video())), **photo('own.jpg'))
        self.assertEqual([asset['url'] for asset in runner.post_assets(target)], [CDN + 'own.jpg'])

    def test_unavailable_quote_has_a_distinct_result(self):
        with self.assertRaisesRegex(runner.CaptureError, '^quoted_post_unavailable$'):
            runner.post_assets(parent(unavailable=True))
        self.assertEqual(runner.post_assets(parent()), [])

    def test_a_reply_or_preview_is_not_a_quoted_attachment(self):
        target = parent()
        target['text_post_app_info']['link_preview_attachment'] = {
            'url': 'https://example.org/article', 'image_url': CDN + 'preview.jpg',
        }
        reply = dict(photo('unrelated.jpg'), code='Reply789')
        self.assertEqual(runner.assets_from_values([{'target': target, 'replies': [reply]}], PARENT), [])

    def test_quote_requires_a_distinct_consistent_identity_and_a_supported_asset_url(self):
        valid = quoted(video())
        inner = dict(video(), code='Nested012', permalink='https://www.threads.com/@creator/post/Nested012')
        for invalid in (
            dict(valid, code=PARENT, permalink='https://www.threads.com/@creator/post/' + PARENT),
            dict(valid, permalink='https://www.threads.com/@creator/post/Wrong789'),
            dict(valid, permalink='https://example.org/@creator/post/' + QUOTE),
            dict(valid, video_versions=[{'url': 'https://example.org/clip.mp4'}]),
            quoted(parent(inner)),
        ):
            with self.subTest(attachment=invalid):
                try:
                    assets = runner.post_assets(parent(invalid))
                except runner.CaptureError:
                    continue
                self.assertEqual(assets, [])
