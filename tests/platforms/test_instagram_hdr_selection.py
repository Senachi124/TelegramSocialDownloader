"""Use anonymized DASH representations and the downloader's real selector."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from gallery_dl import config
from gallery_dl.downloader.ytdl import YoutubeDLDownloader
from yt_dlp import YoutubeDL

_test_root = Path(__file__).resolve().parents[1] / '.test-work'
_test_root.mkdir(exist_ok=True)
_bootstrap = tempfile.TemporaryDirectory(prefix='hdr-import-', dir=_test_root)
with patch.dict(os.environ, {'MEDIA_BOT_DATA': _bootstrap.name}):
    from media_bot.platforms.instagram import quality

SDR = 'vp09.00.40.08.01.01.01.01.00'
HLG = 'vp09.02.40.10.01.09.18.09.00'
PQ = 'av01.0.04M.10.0.112.09.16.09.0'


def representation(ident, codec, width=720, height=1280, extra=''):
    return (f'<Representation id="{ident}" codecs="{codec}" width="{width}" height="{height}" bandwidth="1000000">'
            f'{extra}<BaseURL>https://cdn.cdninstagram.com/{ident}.mp4</BaseURL></Representation>')


def select(videos, *, preferences=None, audio=True, direct=None):
    sound = ('<AdaptationSet mimeType="audio/mp4" codecs="mp4a.40.2"><Representation id="audio" bandwidth="128000">'
             '<BaseURL>https://cdn.cdninstagram.com/audio.m4a</BaseURL></Representation></AdaptationSet>')
    manifest = ('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT6S">'
                f'<Period><AdaptationSet mimeType="video/mp4">{videos}</AdaptationSet>{sound if audio else ""}</Period></MPD>')
    result = {}
    data = {'media_id': '1', '_ytdl_manifest': 'dash', '_ytdl_manifest_data': manifest}
    if direct is not None:
        data.update(video_url=direct['url'], _instagram_direct_variant=direct)
    restore = quality.install(result, preferences)
    try:
        with YoutubeDL({'quiet': True, **config.get(('downloader','ytdl'), 'raw-options')}) as downloader:
            info = YoutubeDLDownloader._extract_manifest(Mock(), downloader, '', data)
    finally:
        restore()
    return info['format_id'], data['_instagram_range']


class InstagramHDRSelectionTests(unittest.TestCase):
    def test_explicit_codec_transfer_only(self):
        for codec, expected in [(SDR, 'SDR'), (HLG, 'HLG'), (PQ, 'HDR10'),
                                ('av01.0.04M.10.0.112.09.01.09.0', 'SDR'),
                                ('dvhe.05.06', 'DV'), ('av01.0.04M.10', None),
                                ('vp09.02.40.10', None), ('vp09.00.40.08.01.01.01', None),
                                (HLG + '.00', None), (PQ.replace('.16.', '.02.'), None)]:
            with self.subTest(codec=codec):
                self.assertEqual(quality.dynamic_range({'video_codec': codec}), expected)

    def test_hdr_beats_compatible_avc_in_band_and_keeps_audio(self):
        explicit_sdr = '<SupplementalProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="1"/>'
        for codec, expected in [(HLG, 'HLG'), (PQ, 'HDR10')]:
            with self.subTest(codec=codec):
                videos = representation('avc', 'avc1.640028', 720, 720, explicit_sdr) + representation('hdr', codec)
                self.assertEqual(select(videos), ('dash-hdr+dash-audio', expected))
                self.assertEqual(select(videos, preferences={'prefer_hdr': False}), ('dash-avc+dash-audio', 'SDR'))
                self.assertEqual(select(videos, preferences={'quality': '720'}), ('dash-avc+dash-audio', 'SDR'))

    def test_silent_reel_and_unmarked_ten_bit(self):
        self.assertEqual(select(representation('portrait', SDR), audio=False), ('dash-portrait', 'SDR'))
        for codec in ('vp09.02.40.10', 'av01.0.04M.10'):
            with self.subTest(codec=codec):
                self.assertEqual(select(representation('tenbit', codec)), ('dash-tenbit+dash-audio', None))

    def test_keep_possible_progressive_audio_on_video_only_manifest(self):
        direct = {'url': 'https://cdn.cdninstagram.com/direct.mp4', 'width': 720, 'height': 1280}
        video = representation('portrait', HLG)
        self.assertEqual(select(video, audio=False, direct=direct), ('progressive', None))
        self.assertEqual(select(video, audio=False, direct={**direct, 'acodec': 'none'}), ('dash-portrait', 'HLG'))
        for url in ('https://cdn.example.test/a.mp4', 'file:///tmp/fixture.mp4', 'https://bad@cdn.cdninstagram.com/a.mp4'):
            self.assertEqual(select(video, audio=False, direct={**direct, 'url': url}), ('dash-portrait', 'HLG'))

    def test_explicit_direct_hdr_competes_with_sdr_dash(self):
        direct = {'url': 'https://cdn.cdninstagram.com/direct.mp4', 'is_hdr': True,
                  'video_codec': 'hevc', 'audio_codec': 'aac', 'width': 720, 'height': 1280}
        self.assertEqual(select(representation('portrait', SDR), direct=direct), ('progressive', 'HDR'))

    def test_specific_transfer_and_content_length(self):
        prop = '<EssentialProperty schemeIdUri="urn:mpeg:mpegB:cicp:TransferCharacteristics" value="18"/>'
        root = ET.fromstring(f'<MPD><AdaptationSet codecs="{PQ}">{prop}'
                             f'<Representation id="a" codecs="{SDR}" FBContentLength="123"/>'
                             '<Representation id="b"/></AdaptationSet></MPD>')
        formats = [{'format_id': 'dash-a'}, {'format_id': 'dash-b'}]
        quality.annotate_manifest_formats(root, formats)
        self.assertEqual([f['_instagram_range'] for f in formats], ['SDR', 'HLG'])
        self.assertEqual(formats[0]['filesize'], 123)

    def test_direct_hdr_precedes_native_sdr(self):
        sdr = dict(url='https://example.test/sdr.mp4', width=720, height=720,
                   video_codec='avc1.640028', audio_codec='aac', is_hdr=False)
        hdr = dict(url='https://example.test/hdr.mp4', width=720, height=1280, video_codec=HLG)
        unknown_native = {**sdr, 'is_hdr': None, 'height': 1440}
        selected = quality.prepare_post({'video_versions': [sdr, unknown_native]}, {'prefer_hdr': False})
        self.assertEqual(selected['video_versions'][-1], sdr)
        source = {'video_versions': [hdr, sdr]}
        for prefs, expected in [({}, hdr), ({'prefer_hdr': False}, sdr), ({'quality': '720'}, sdr)]:
            self.assertEqual(quality.prepare_post(source, prefs)['video_versions'][-1], expected)
