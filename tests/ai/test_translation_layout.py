"""AI modules live under media_bot.ai without legacy shims."""
import importlib
import os
import tempfile
import unittest
from unittest.mock import patch


class AiPackageLayout(unittest.TestCase):
    def test_canonical_ai_modules(self):
        modules = (
            'media_bot.ai',
            'media_bot.ai.ask',
            'media_bot.ai.translations',
            'media_bot.ai.translations.commands',
            'media_bot.ai.translations.ocr',
            'media_bot.ai.translations.albums',
            'media_bot.ai.translations.image_cache',
            'media_bot.ai.translations.replies',
            'media_bot.ai.translations.sources',
        )
        with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
            for name in modules:
                with self.subTest(module=name):
                    self.assertIsNotNone(importlib.import_module(name))
