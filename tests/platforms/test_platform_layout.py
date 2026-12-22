"""Platform and browser modules live under their canonical 1.3.0 packages."""
import importlib
import os
import tempfile
import unittest
from unittest.mock import patch


class PlatformAndBrowserLayout(unittest.TestCase):
    def test_canonical_platform_and_browser_packages(self):
        modules = (
            'media_bot.browser.profiles',
            'media_bot.browser.ownership',
            'media_bot.browser.protocol',
            'media_bot.browser.service',
            'media_bot.browser.client',
            'media_bot.browser.jobs',
            'media_bot.browser.budget',
            'media_bot.browser.messages',
            'media_bot.browser.native',
            'media_bot.browser.native.common',
            'media_bot.browser.native.instagram',
            'media_bot.browser.native.youtube',
            'media_bot.profile_service',
            'media_bot.platforms.common.capture',
            'media_bot.platforms.common.gallery_runner',
            'media_bot.platforms.common.media_format',
            'media_bot.platforms.common.media_preferences',
            'media_bot.platforms.common.video',
            'media_bot.platforms.common.yt_runner',
            'media_bot.platforms.instagram',
            'media_bot.platforms.instagram.archive_runner',
            'media_bot.platforms.bilibili',
            'media_bot.platforms.bilibili.client',
            'media_bot.platforms.bilibili.cookies',
            'media_bot.platforms.bilibili.extractor',
            'media_bot.platforms.bilibili.qr_svg',
            'media_bot.platforms.youtube.bootstrap',
            'media_bot.platforms.youtube.cookies',
            'media_bot.platforms.youtube.maintenance',
            'media_bot.platforms.youtube.session',
            'media_bot.platforms.tiktok',
            'media_bot.platforms.threads.runner',
            'media_bot.platforms.twitter.runner',
        )
        with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
            for name in modules:
                with self.subTest(module=name):
                    self.assertIsNotNone(importlib.import_module(name))
