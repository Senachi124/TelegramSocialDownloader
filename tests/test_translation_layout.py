"""Translation modules live under media_bot.translations without legacy shims."""
import importlib
import os
import tempfile
import unittest
from unittest.mock import patch


class TranslationLayout(unittest.TestCase):
    def test_canonical_translation_modules(self):
        modules = (
            'media_bot.translations.commands',
            'media_bot.translations.ocr',
            'media_bot.translations.albums',
            'media_bot.translations.image_cache',
            'media_bot.translations.replies',
            'media_bot.translations.sources',
        )
        with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
            for name in modules:
                with self.subTest(module=name):
                    self.assertIsNotNone(importlib.import_module(name))
