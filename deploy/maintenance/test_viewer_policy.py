"""Exercise installer output without modifying system accounts or starting services."""

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import install
from profiles import parse_inventory


class ViewerInstallationTests(unittest.TestCase):
    def test_instagram_public_https_install_expand_and_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            units, etc = root / 'units', root / 'etc'
            units.mkdir()
            args = SimpleNamespace(profiles_per_platform=2, instagram_viewer_public_https=None,
                                   origin='https://test.example', base='/media/', web_socket='/run/app.sock',
                                   proxy_group='proxy', web_group='web', expand_only=False, check=False)
            identity = SimpleNamespace(pw_uid=os.getuid(), pw_gid=os.getgid())
            commands = Mock()
            ops = dict(APP_PYTHON='/opt/app/bin/python', BASE_PYTHON='/usr/bin/python3.13',
                       VENV='/opt/app', DENO='/opt/app/deno', WORKER_GROUP='worker', WORKER_GID='123')
            registry = etc / 'profiles.json'

            def routes(slot, service):
                unit = units / f'{service}@{slot}.service'
                if not unit.exists():
                    unit = units / f'{service}@.service'
                return unit.read_text().replace('%i', slot)

            def check_routes(public):
                for slot in parse_inventory(json.loads(registry.read_text())):
                    platform = slot.split('-')[0]
                    viewer = 'instagram-viewer' if public and platform == 'instagram' else platform
                    for service, proxy in [('tsm-browser', viewer), ('tsm-profile-op', platform)]:
                        text = routes(slot, service)
                        self.assertIn(f'Requires=tsm-egress@{proxy}.service\n', text)
                        self.assertIn(f'After=tsm-egress@{proxy}.service\n', text)
                        self.assertIn(f'SupplementaryGroups=tsm-browser-slot tsm-egress-{proxy}\n', text)
                        self.assertIn(f'/run/tsm-egress-{proxy}:/egress\n', text)
                self.assertEqual(json.loads((etc / 'youtube.json').read_text()), install.config('youtube'))
                policy = json.loads((etc / 'instagram.json').read_text())
                self.assertEqual(policy['URLBlocklist'], ['*'])
                self.assertEqual(policy['URLAllowlist'], ['https://*'] if public else install.config('instagram')['URLAllowlist'])
                self.assertNotIn('--public-https', routes('instagram', 'tsm-egress'))
                self.assertNotIn('--public-https', routes('youtube', 'tsm-egress'))
                self.assertEqual((units / install.INSTAGRAM_VIEWER_UNIT).is_file(), public)
                if public:
                    self.assertIn('egress.py instagram /run/tsm-egress-instagram-viewer/connect.sock --public-https\n',
                                  routes('instagram-viewer', 'tsm-egress'))

            with patch.multiple(install, APP=root/'app', STATE=root/'state', ETC=etc, UNITS=units,
                                REGISTRY=registry, preflight=Mock(return_value=root/'rootfs'),
                                account=Mock(return_value=identity), system_group=Mock(return_value=os.getgid()),
                                run=commands, browser_apparmor=Mock(return_value=''), operation_root=Mock(),
                                nginx_location=Mock(return_value=''),
                                operation_settings=Mock(return_value=ops), identity_key=Mock(),
                                provision=Mock(return_value={'account_allocatable': True, 'account_generation': 1}),
                                read_inventory=lambda path: parse_inventory(json.loads(path.read_text()))), \
                    patch.object(install.os, 'chown'), patch.object(install.os, 'geteuid', return_value=0), \
                    patch.object(install.subprocess, 'run', return_value=SimpleNamespace(returncode=3)):
                install.install(args)
                check_routes(False)
                args.instagram_viewer_public_https = True
                args.check = True
                install.install(args)
                check_routes(False)
                args.check = False
                install.install(args)
                check_routes(True)
                args.instagram_viewer_public_https = None
                args.expand_only = True
                args.profiles_per_platform = 3
                install.install(args)
                check_routes(True)
                args.instagram_viewer_public_https = False
                args.check = True
                with self.assertRaisesRegex(ValueError, 'full maintenance installation'):
                    install.install(args)
                args.check = args.expand_only = False
                install.install(args)
                check_routes(False)
                commands.assert_any_call('systemctl', 'stop', install.INSTAGRAM_VIEWER_UNIT)
