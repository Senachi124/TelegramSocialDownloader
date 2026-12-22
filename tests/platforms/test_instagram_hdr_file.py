"""Report the range of the selected Instagram file, including cached originals."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from media_bot.platforms.common import video


class InstagramFileRangeTests(unittest.TestCase):
    def setUp(self):
        parent = Path(__file__).resolve().parents[1] / '.test-work'
        parent.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg required')
    def test_explicit_transfers_on_local_originals(self):
        for transfer, expected in (
                ('smpte2084', 'HDR10'), ('arib-std-b67', 'HLG'), ('bt709', 'SDR'), ('unknown', None)):
            with self.subTest(transfer=transfer):
                path = self.root / f'{transfer}.mp4'
                subprocess.run([
                    'ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
                    f'color=s=32x32:d=0.1,setparams=color_trc={transfer}:color_primaries=bt2020:colorspace=bt2020nc',
                    '-frames:v', '1', '-c:v', 'libx264', '-threads', '1', str(path),
                ], check=True)
                self.assertEqual(video.file_dynamic_range(path), expected)

    def test_dolby_vision_requires_rpu_and_base_layer(self):
        path = self.root / 'fixture.mp4'
        path.touch()
        side = dict(side_data_type='DOVI configuration record', bl_present_flag=1, dv_profile=9)
        for flags, expected in (({'rpu_present_flag': 1}, 'DV'), ({'rpu_present_flag': 0}, 'SDR'),
                                ({'bl_present_flag': 0, 'rpu_present_flag': 1}, 'SDR')):
            stream = dict(color_transfer='bt709', side_data_list=[{**side, **flags}])
            with patch.object(video, '_probe', return_value={'streams': [stream]}):
                self.assertEqual(video.file_dynamic_range(path), expected)

    def test_symlinks_derivatives_and_images_are_not_probed(self):
        original = self.root / 'file.mp4'
        original.touch()
        link = self.root / 'linked.mp4'
        link.symlink_to(original)
        image = self.root / 'cover.jpg'
        image.touch()
        derivative = self.root / 'file.h265.mp4'
        derivative.touch()
        with patch.object(video, '_probe') as probe:
            for path in (link, image, derivative):
                self.assertIsNone(video.file_dynamic_range(path))
            probe.assert_not_called()

    def test_runner_uses_metadata_only_for_the_completed_transfer(self):
        from gallery_dl import job
        with patch.dict(os.environ, {'MEDIA_BOT_DATA': str(self.root)}):
            from media_bot.platforms import instagram
            from media_bot.platforms.common import gallery_runner
            from media_bot.platforms.instagram import quality

        payload = dict(platform='instagram', url='https://instagram.com/reel/example/',
                       root=str(self.root), cookies={})
        calls = [('partial.mp4', {}), ('cover.jpg', {}), ('audio.mp4', {'audio_url': 'audio'}),
                 ('first.mp4', {'_instagram_range': 'SDR'}),
                 ('direct.mp4', {'_instagram_range': 'HLG'}),
                 ('cached-direct.mp4', {'_instagram_range': 'HLG'}),
                 ('fallback.mp4', {'_instagram_range': 'HLG'}),
                 ('downloader-skipped.mp4', {'_instagram_range': 'HDR10'}),
                 ('cached.mp4', {'_instagram_range': 'HDR10', '_ytdl_manifest': 'dash'})]
        for name, _ in calls[1:]:
            if name not in ('direct.mp4', 'fallback.mp4'):
                (self.root / name).touch()

        def handle(fixture, url, data):
            path = Path(fixture.pathfmt.realpath)
            if path.name in ('direct.mp4', 'fallback.mp4', 'downloader-skipped.mp4'):
                transfer_url = url + '/fallback' if path.name == 'fallback.mp4' else url
                self.assertTrue(job.DownloadJob.download(fixture, transfer_url))

        def download(fixture, url):
            path = Path(fixture.pathfmt.realpath)
            if path.exists():
                fixture.pathfmt.temppath = ''  # downloader resolved an existing final file
            else:
                fixture.pathfmt.temppath = str(path)
                path.touch()
            return True

        def run():
            for name, hints in calls:
                fixture = Mock()
                fixture.pathfmt.realpath = str(self.root / name)
                data = dict(extension=Path(name).suffix[1:], **hints)
                job.DownloadJob.handle_url(fixture, 'https://cdn.cdninstagram.com/fixture', data)
            return 0

        with (patch.object(job.DownloadJob, 'handle_url', side_effect=handle),
              patch.object(job.DownloadJob, 'download', side_effect=download),
              patch.object(gallery_runner.c, 'reserve_media', return_value=False),
              patch.object(job.DownloadJob, 'run', side_effect=run),
              patch.object(instagram, 'install', return_value=lambda: None),
              patch.object(instagram, 'target', return_value=payload['url']),
              patch.object(video, 'file_dynamic_range', side_effect=['HLG', None, None, None, None, None]) as probe,
              patch.object(quality, 'record_selected_range') as report,
              patch('sys.stdin', io.StringIO(json.dumps(payload)))):
            gallery_runner.main()
        self.assertEqual(json.loads((self.root / 'result.json').read_text())['code'], 0)
        self.assertEqual([call.args[0].name for call in probe.call_args_list],
                         ['first.mp4', 'direct.mp4', 'cached-direct.mp4', 'fallback.mp4',
                          'downloader-skipped.mp4', 'cached.mp4'])
        self.assertEqual([call.args[2] for call in report.call_args_list],
                         ['HLG', 'HLG', None, None, None, None])
