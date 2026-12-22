"""Reels with an explicitly muted soundtrack still deliver their original video."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from gallery_dl import job
from gallery_dl.extractor.instagram import InstagramExtractor

from media_bot.platforms.common import video


def music_policy(reason, *, has_audio=False, mute=True):
    return {'has_audio': has_audio, 'clips_metadata': {'music_info': {
        'music_consumption_info': {'should_mute_audio': mute, 'should_mute_audio_reason': reason}}}}


class InstagramMutedMusicTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / '.test-work'
        base.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=base)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with patch.dict(os.environ, {'MEDIA_BOT_DATA': str(self.root)}):
            from media_bot.platforms import instagram
            from media_bot.platforms.common import gallery_runner
            from media_bot.platforms.instagram import quality
        self.quality = quality
        self.runner = gallery_runner
        self.instagram = instagram

    def test_provider_mute_policy_is_scoped_to_the_matching_video(self):
        licensed = music_policy("This music can't be played due to recent licensing changes with the rights holder.")
        other = music_policy('upstream message with a private URL')
        self.assertEqual(self.quality.source_mute_notice(other), 'Instagram 已將這支影片的配樂靜音。')
        for item in (music_policy('', has_audio=True), music_policy('', mute=False),
                     {'has_audio': False}, {'has_audio': False, 'clips_metadata': 'bad'}):
            self.assertIsNone(self.quality.source_mute_notice(item))
        items = [dict(pk=pk, video_versions=[{'url': f'https://cdn.cdninstagram.com/{pk}.mp4'}], **props)
                 for pk, props in [(1, licensed), (2, {'has_audio': False})]]
        parsed = {'_files': [{'num': pos, 'media_id': pos, 'video_url': item['video_versions'][0]['url']}
                             for pos, item in enumerate(items, 1)]}
        with patch.object(InstagramExtractor, '_parse_post', return_value=parsed):
            restore = self.quality.install({})
            try:
                result = InstagramExtractor._parse_post(Mock(), {'items': items})['_files']
            finally:
                restore()
        self.assertIn('授權異動', result[0]['_instagram_mute_notice'])
        self.assertNotIn('_instagram_mute_notice', result[1])

    @unittest.skipUnless(shutil.which('ffprobe'), 'ffprobe required')
    def test_parsable_streamless_container_is_inconclusive(self):
        path = self.root / 'streamless.mp4'
        path.write_bytes(bytes.fromhex('000000086d6f6f76'))  # empty MP4 moov box
        probe = subprocess.run(['ffprobe', '-v', 'quiet', '-f', 'mov', '-show_streams',
                                '-of', 'json', str(path)], check=True, capture_output=True)
        self.assertEqual(json.loads(probe.stdout)['streams'], [])
        self.assertIsNone(video.file_has_audio(path))

    @unittest.skipUnless(shutil.which('ffprobe') and shutil.which('ffmpeg'), 'FFmpeg required')
    def test_notice_requires_a_completed_file_with_no_audio(self):
        for name, sound in [('audible', True), ('muted', False)]:
            path = self.root / (name + '.mp4')
            args = ['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=s=32x32:d=0.2']
            if sound:
                args.extend(['-f', 'lavfi', '-i', 'sine=duration=0.2', '-c:a', 'aac'])
            subprocess.run([*args, '-c:v', 'libx264', '-threads', '1', str(path)], check=True)
            self.assertIs(video.file_has_audio(path), sound)
        (self.root / 'broken.mp4').touch()
        def run():
            for name in ('audible', 'broken', 'missing', 'muted'):
                fixture = Mock()
                fixture.pathfmt.realpath = str(self.root / (name + '.mp4'))
                job.DownloadJob.handle_url(fixture, 'https://cdn.cdninstagram.com/video.mp4',
                    {'extension': 'mp4', '_instagram_mute_notice': 'source-muted-' + name})
            return 0
        payload = dict(platform='instagram', url='https://instagram.com/reel/fixture/',
                       root=str(self.root), cookies={}, preferences={'prefer_hdr': False})
        with (patch.object(job.DownloadJob, 'handle_url', return_value=None),
              patch.object(job.DownloadJob, 'run', side_effect=run),
              patch.object(self.instagram, 'install', return_value=lambda: None),
              patch.object(self.instagram, 'target', return_value=payload['url']),
              patch('sys.stdin', io.StringIO(json.dumps(payload)))):
            self.runner.main()
        result = json.loads((self.root / 'result.json').read_text())
        self.assertEqual(result['preference_notice'], 'source-muted-muted')
