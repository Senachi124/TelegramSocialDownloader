"""Telegram bot modules live under media_bot.telegram with clean polling boundaries."""
import ast
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class TelegramPackageLayout(unittest.TestCase):
    def test_canonical_telegram_package_modules(self):
        modules = (
            'media_bot.telegram',
            'media_bot.telegram.api',
            'media_bot.telegram.access',
            'media_bot.telegram.bot_ui',
            'media_bot.telegram.command_reply',
            'media_bot.telegram.delivery',
            'media_bot.telegram.group_download',
            'media_bot.telegram.group_menu',
            'media_bot.telegram.inbox',
            'media_bot.telegram.message_links',
            'media_bot.telegram.polling',
            'media_bot.telegram.preferences',
            'media_bot.telegram.push',
            'media_bot.platforms.worker',
        )
        with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
            for name in modules:
                with self.subTest(module=name):
                    self.assertIsNotNone(importlib.import_module(name))

    def test_polling_has_no_platform_downloader_imports(self):
        path = Path(__file__).resolve().parents[2] / 'media_bot' / 'telegram' / 'polling.py'
        tree = ast.parse(path.read_text(), str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ''
                self.assertNotIn('platforms', mod.split('.'))
                for alias in node.names:
                    self.assertNotEqual(alias.name, 'platforms')
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn('platforms', alias.name.split('.'))
