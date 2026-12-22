"""Verify the 1.3.0 top-level contract and domain package layout."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class CoreAndDomainLayout(unittest.TestCase):
    def test_top_level_contains_only_package_and_host_entrypoints(self):
        pkg_dir = Path(__file__).resolve().parents[2] / 'media_bot'
        top_level_files = sorted(p.name for p in pkg_dir.glob('*.py'))
        self.assertEqual(top_level_files, [
            '__init__.py',
            '__main__.py',
            'admin_auth.py',
            'profile_service.py',
            'push_socket.py',
            'storage.py',
        ])

    def test_canonical_domain_packages_import_cleanly(self):
        modules = (
            'media_bot.core',
            'media_bot.core.config',
            'media_bot.core.db',
            'media_bot.core.download_size',
            'media_bot.core.error_log',
            'media_bot.core.features',
            'media_bot.core.ipc',
            'media_bot.core.jobs',
            'media_bot.core.limits',
            'media_bot.core.links',
            'media_bot.core.local_socket',
            'media_bot.core.notifications',
            'media_bot.core.retention',
            'media_bot.core.storage',
            'media_bot.core.urls',
            'media_bot.accounts',
            'media_bot.accounts.api_keys',
            'media_bot.accounts.broker',
            'media_bot.accounts.cookie_maintenance',
            'media_bot.accounts.login_health',
            'media_bot.accounts.maintenance_incidents',
            'media_bot.accounts.pool',
            'media_bot.accounts.pool_checks',
            'media_bot.accounts.usage',
            'media_bot.web',
            'media_bot.web.auth',
            'media_bot.web.server',
            'media_bot.web.admin.views',
            'media_bot.bridges',
            'media_bot.bridges.archive_bridge',
            'media_bot.bridges.push_socket',
            # Thin host-contract compatibility entrypoints
            'media_bot.storage',
            'media_bot.profile_service',
            'media_bot.push_socket',
            'media_bot.admin_auth',
        )
        with tempfile.TemporaryDirectory() as data, patch.dict(os.environ, {'MEDIA_BOT_DATA': data}):
            for name in modules:
                with self.subTest(module=name):
                    self.assertIsNotNone(importlib.import_module(name))

    def test_core_submodules_import_without_media_bot_data(self):
        root = Path(__file__).resolve().parents[2]
        env = {k: v for k, v in os.environ.items() if not k.startswith('MEDIA_BOT_')}
        script = (
            'import sys; sys.path[:0] = sys.argv[1:]; '
            'from media_bot.core import config, download_size, limits, local_socket, storage; '
            'from media_bot import push_socket, admin_auth; '
            'print("ok")'
        )
        proc = subprocess.run(
            [sys.executable, '-IB', '-c', script, str(root)],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), 'ok')
