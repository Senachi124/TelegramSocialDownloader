"""Unit tests for media format sniffing, extension correction, and Instagram mismatch recovery."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import requests
from gallery_dl import config
from gallery_dl.extractor import common
from gallery_dl.extractor.instagram import InstagramPostExtractor
from gallery_dl.extractor.message import Message

from media_bot.browser import native
from media_bot.platforms.common import media_format


def _ig_home_page(viewer_id='223355'):
    payload = json.dumps({
        'define': [
            ['CurrentUserInitialData', [], {'IG_USER_EIMU': '17841400000000000', 'USER_ID': '0'}, 1],
            ['PolarisViewer', [], {'id': viewer_id, 'data': {'id': viewer_id, 'username': 'tester'}}, 2],
        ]
    })
    return f'<html><body><script type="application/json">{payload}</script></body></html>'.encode('utf-8')


def _make_real_jpeg():
    """Return a valid tiny JPEG image if ffmpeg/Pillow is available, else minimal JFIF bytes."""
    if shutil.which('ffmpeg'):
        proc = subprocess.run(
            ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=16x16:d=0.1',
             '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1'],
            capture_output=True, timeout=10,
        )
        if proc.returncode == 0 and proc.stdout.startswith(b'\xff\xd8\xff'):
            return proc.stdout
    return b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'


class MediaFormatSniffTests(unittest.TestCase):
    def test_sniff_image_and_video_magic_bytes(self):
        self.assertEqual(media_format.sniff_extension(b'\xff\xd8\xff\xe0\x00\x10JFIF'), 'jpg')
        self.assertEqual(media_format.sniff_extension(b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'), 'png')
        self.assertEqual(media_format.sniff_extension(b'GIF89a\x01\x00\x01\x00'), 'gif')
        self.assertEqual(media_format.sniff_extension(b'RIFF\x24\x00\x00\x00WEBPVP8 '), 'webp')
        self.assertEqual(media_format.sniff_extension(b'\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic'), 'heic')
        self.assertEqual(media_format.sniff_extension(b'\x00\x00\x00\x1cftypmif1\x00\x00\x00\x00mif1avif'), 'avif')
        self.assertEqual(media_format.sniff_extension(b'\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1'), 'heif')
        self.assertEqual(media_format.sniff_extension(b'\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  '), 'mov')
        self.assertEqual(media_format.sniff_extension(b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42'), 'mp4')
        self.assertEqual(media_format.sniff_extension(b'\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom', hint='m4v'), 'm4v')
        self.assertEqual(media_format.sniff_extension(b'\x1a\x45\xdf\xa3\x9f\x42\x82\x84webm'), 'webm')
        self.assertEqual(media_format.sniff_extension(b'\x1a\x45\xdf\xa3\x9f\x42\x82\x88matroska'), 'mkv')
        self.assertEqual(media_format.sniff_extension(b'not-a-media-header'), '')

    def test_resolve_extension_precedence(self):
        allowed = native.EXTENSIONS
        jpeg_head = b'\xff\xd8\xff\xe0\x00\x10JFIF'
        webp_head = b'RIFF\x24\x00\x00\x00WEBPVP8 '

        # Magic bytes win over mismatched URL and Content-Type (Dg9uU0Spvaj regression)
        self.assertEqual(media_format.resolve_extension('png', 'image/jpeg', jpeg_head, allowed=allowed), 'jpg')
        self.assertEqual(media_format.resolve_extension('png', 'application/octet-stream', jpeg_head, allowed=allowed), 'jpg')
        self.assertEqual(media_format.resolve_extension('png', 'image/png', jpeg_head, allowed=allowed), 'jpg')
        self.assertEqual(media_format.resolve_extension('jpg', 'image/webp', webp_head, allowed=allowed), 'webp')

        # Content-Type wins over URL hint when bytes have no known magic header
        self.assertEqual(media_format.resolve_extension('png', 'image/jpeg; charset=binary', b'synthetic', allowed=allowed), 'jpg')
        self.assertEqual(media_format.resolve_extension('', 'image/avif', b'synthetic', allowed=allowed), 'avif')

        # Equivalent alias preserved when matching; jfif normalized to jpg
        self.assertEqual(media_format.resolve_extension('jpeg', 'image/jpeg', jpeg_head, allowed=allowed), 'jpeg')
        self.assertEqual(media_format.resolve_extension('jfif', 'image/jpeg', jpeg_head, allowed=allowed), 'jpg')

        # Fallback to URL hint when MIME is octet-stream and no magic bytes match
        self.assertEqual(media_format.resolve_extension('mp4', 'application/octet-stream', b'synthetic', allowed=allowed), 'mp4')

        # Disallowed extension filtered out
        self.assertEqual(media_format.resolve_extension('png', 'image/jpeg', jpeg_head, allowed={'png'}), '')

    def test_pool_checks_probe_formats_include_modern_images(self):
        with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
            from media_bot.accounts import pool_checks
            for ext in ('.heic', '.heif', '.avif'):
                self.assertEqual(pool_checks.PROBE_FORMATS.get(ext), 'mov')


class GalleryRunnerExtensionNormalizeTests(unittest.TestCase):
    def test_normalize_renames_mismatched_extension_safely(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'MEDIA_BOT_DATA': tmp}):
            from media_bot.platforms.common import gallery_runner
            root = Path(tmp)
            wrong = root / '12345.png'
            wrong.write_bytes(b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9')
            fixed = gallery_runner._normalize_media_extension(wrong, root)
            self.assertEqual(fixed, root / '12345.jpg')
            self.assertTrue(fixed.is_file())
            self.assertFalse(wrong.exists())

            # Does not overwrite an existing sibling target
            second = root / '12345.png'
            second.write_bytes(b'\xff\xd8\xff\xe0\x00\x10JFIF')
            kept = gallery_runner._normalize_media_extension(second, root)
            self.assertEqual(kept, second)
            self.assertTrue(second.is_file())

            # Ignores symlinks
            link = root / '99999.png'
            link.symlink_to(fixed)
            self.assertEqual(gallery_runner._normalize_media_extension(link, root), link)


class ProfileNativeInstagramMismatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='capture-ig-ext-', dir='/tmp'))
        self.profile_dir = self.tmp / 'profile'
        self.profile_dir.mkdir()
        self.capture_root = self.tmp / 'media'
        self.capture_root.mkdir()
        self.subject = native._subject('instagram', '223355')
        self.addCleanup(config.clear)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_capture(self, media_url, item_ext, content_type, body):
        def fake_send(adapter, req, **kwargs):
            resp = requests.Response()
            resp.url = req.url
            resp.status_code = 200
            if req.url == 'https://www.instagram.com/':
                resp.headers['Content-Type'] = 'text/html; charset=utf-8'
                raw = _ig_home_page()
            elif req.url == media_url:
                resp.headers['Content-Type'] = content_type
                raw = body
            else:
                raise AssertionError(f'Unexpected URL {req.url}')
            resp.headers['Content-Length'] = str(len(raw))
            resp.raw = io.BytesIO(raw)
            return resp

        def fake_items(extractor):
            yield Message.Url, media_url, {'extension': item_ext, 'count': 1}

        with (
            patch.object(native.common, 'PROFILE', self.profile_dir),
            patch.object(native.common, '_scratch', return_value=self.capture_root),
            patch.object(native.common, '_reserve'),
            patch.object(native.common, '_space'),
            patch.object(common.Extractor, 'cookies_load', autospec=True),
            patch.object(common.Extractor, 'sleep', autospec=True),
            patch.object(requests.adapters.HTTPAdapter, 'send', fake_send),
            patch.object(InstagramPostExtractor, 'items', fake_items),
        ):
            return native.capture(
                'instagram', 'https://www.instagram.com/p/Dg9uU0Spvaj/', 'post',
                {'_profile_subject': self.subject}, self.capture_root,
            )

    def test_png_url_serving_jpeg_is_saved_as_jpg_and_passes_pool_check(self):
        jpeg_bytes = _make_real_jpeg()
        media_url = 'https://scontent-nrt1-1.cdninstagram.com/v/t51.2885-15/sample_n.png?stp=dst-jpg_e35'
        result = self._run_capture(media_url, 'png', 'image/jpeg', jpeg_bytes)

        self.assertEqual(result['code'], 0)
        self.assertEqual(result['failure'], '')
        self.assertEqual(len(result['files']), 1)
        self.assertEqual(result['files'][0]['name'], 'media_001.jpg')
        saved = self.capture_root / 'media_001.jpg'
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes(), jpeg_bytes)

        if shutil.which('ffprobe') and shutil.which('ffmpeg'):
            with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
                from media_bot.accounts import pool_checks
                pool_result = {
                    'code': 0,
                    'cookie_used': True,
                    'files': [{'path': str(saved), 'name': saved.name, 'size': saved.stat().st_size}],
                }
                state, detail = pool_checks._outcome(
                    pool_result, self.capture_root, platform='instagram',
                    public=False, deadline=10**12, mode='post',
                )
                self.assertEqual(state, 'passed', detail)

    def test_extensionless_octet_stream_infers_extension_from_magic_bytes(self):
        jpeg_bytes = _make_real_jpeg()
        media_url = 'https://scontent-nrt1-1.cdninstagram.com/v/t51.2885-15/opaque_blob'
        result = self._run_capture(media_url, '', 'application/octet-stream', jpeg_bytes)

        self.assertEqual(result['code'], 0)
        self.assertEqual(result['files'][0]['name'], 'media_001.jpg')


if __name__ == '__main__':
    unittest.main()
