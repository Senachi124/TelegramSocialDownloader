"""Linux-only offline smoke tests for the opt-in desktop components."""

import asyncio
import errno
import json
import os
import shutil
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientSession, UnixConnector, WSMsgType, WSServerHandshakeError, web
from aiohttp.test_utils import TestServer

import egress
import gateway
import browser
import lifecycle
from browser import reserve
from install import HERE, config, identity_key, nginx_location, render_unit
from profiles import inventory, parse_inventory, viewer_socket
from test_viewer_policy import ViewerInstallationTests


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.valid = True
        self.account = 'instagram'
        self.auth_slots = []
        self.generation = None
        self.calls = 0
        self.slow_checks = 0
        self.peak_slow_checks = 0
        self.slow_delay = 0
        self.burst_started = asyncio.Event()

        async def auth(request):
            self.calls += 1
            self.auth_slots.append(request.match_info['platform'])
            if self.generation and request.headers.get('X-Maintenance-Generation') != self.generation:
                return web.Response(status=403)
            cookie = request.headers.get('Cookie')
            if cookie == 'mb=burst':
                self.slow_checks += 1
                self.peak_slow_checks = max(self.peak_slow_checks, self.slow_checks)
                if self.slow_checks == 2:
                    self.burst_started.set()
                try:
                    await asyncio.sleep(self.slow_delay)
                finally:
                    self.slow_checks -= 1
                return web.Response(status=204)
            if (self.valid and request.headers.get('Host') == 'example.test' and
                    request.headers.get('Cookie') == 'mb=synthetic' and
                    request.match_info['platform'] == self.account):
                return web.Response(status=204)
            return web.Response(status=403)

        app = web.Application()
        app.router.add_get('/test/maintenance/desktop-auth/{platform}', auth)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.addAsyncCleanup(self.runner.cleanup)
        await web.UnixSite(self.runner, str(root / 'web.sock')).start()
        directory = root / 'tsm-instagram'
        directory.mkdir()

        async def rfb(reader, writer):
            if self.generation:
                if await reader.readline() != (self.generation + '\n').encode():
                    writer.close()
                    return
            writer.write(b'READY\nsynthetic display')
            await writer.drain()
            try:
                while data := await reader.read(1024):
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()

        server = await asyncio.start_unix_server(rfb, directory / 'view.sock')
        self.addCleanup(server.close)
        extra = viewer_socket(root, 'instagram-2')
        extra.parent.mkdir()
        server2 = await asyncio.start_unix_server(rfb, extra)
        self.addCleanup(server2.close)
        self.slots = parse_inventory(inventory(4))
        mock_read = patch.object(gateway, 'read_inventory', side_effect=lambda _: self.slots)
        mock_read.start()
        self.addCleanup(mock_read.stop)
        cfg = dict(origin='https://example.test', base='/test/', assets=str(root / 'assets'),
                   web_socket=str(root / 'web.sock'), run_dir=str(root), profiles_file='synthetic')
        self.gateway = TestServer(gateway.app_for(cfg))
        self.cfg = cfg
        await self.gateway.start_server()
        self.addAsyncCleanup(self.gateway.close)
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.path = '/test/maintenance/desktop/instagram/'
        self.headers = {'Host': 'example.test', 'X-Forwarded-Proto': 'https', 'Cookie': 'mb=synthetic'}

    async def test_page_enforces_cookie_scope_scheme_and_host(self):
        for changes, suffix, status in (({}, '', 200), ({'Cookie': ''}, '', 403),
            ({'Host': 'elsewhere.test'}, '', 403), ({'X-Forwarded-Proto': 'http'}, '', 403),
            ({'Origin': 'https://elsewhere.test'}, '', 403), ({}, '?token=synthetic', 403),
            ({}, 'unrelated', 404)):
            response = await self.session.get(self.gateway.make_url(self.path + suffix), headers=self.headers | changes)
            self.assertEqual(response.status, status)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            await response.read()
        response = await self.session.get(self.gateway.make_url(self.path.replace('instagram', 'youtube')),
                                          headers=self.headers)
        self.assertEqual(response.status, 403)
        await response.read()

    async def test_managed_generation_in_link_web_auth_and_live_stream(self):
        self.cfg['account_lifecycle'] = True
        self.generation = 'a' * 32
        for suffix in ('', 'x/', 'b' * 32 + '/'):
            async with self.session.get(self.gateway.make_url(self.path + suffix), headers=self.headers) as response:
                self.assertEqual(response.status, 403)
        path = self.path + self.generation + '/'
        async with self.session.get(self.gateway.make_url(path), headers=self.headers) as response:
            self.assertEqual(response.status, 200)
        async with self.session.ws_connect(self.gateway.make_url(path + 'ws'), headers=self.headers,
                                           origin='https://example.test') as ws:
            self.assertEqual(await ws.receive_bytes(), b'synthetic display')
            self.generation = 'b' * 32
            self.assertIn((await asyncio.wait_for(ws.receive(), 5)).type, (WSMsgType.CLOSE, WSMsgType.CLOSED))

    async def test_websocket_full_duplex_and_live_revocation(self):
        url = self.gateway.make_url(self.path + 'ws')
        with self.assertRaises(WSServerHandshakeError):
            await self.session.ws_connect(url, headers=self.headers, origin='https://elsewhere.test')
        async with self.session.ws_connect(url, headers=self.headers, origin='https://example.test',
                                           protocols=('binary',)) as ws:
            self.assertEqual(await ws.receive_bytes(), b'synthetic display')
            await ws.send_bytes(b'synthetic input')
            self.assertEqual(await ws.receive_bytes(), b'synthetic input')
            self.valid = False
            self.assertIn((await asyncio.wait_for(ws.receive(), 5)).type, (WSMsgType.CLOSE, WSMsgType.CLOSED))

    async def test_additional_slot_is_checked_and_revoked_independently(self):
        path = self.path.replace('instagram', 'instagram-2')
        url = self.gateway.make_url(path + 'ws')
        with self.assertRaises(WSServerHandshakeError) as denied:
            await self.session.ws_connect(url, headers=self.headers, origin='https://example.test')
        self.assertEqual(denied.exception.status, 403)
        self.account = 'instagram-2'
        async with self.session.ws_connect(url, headers=self.headers, origin='https://example.test') as ws:
            self.assertEqual(await ws.receive_bytes(), b'synthetic display')
            del self.slots['instagram-2']
            self.assertIn((await asyncio.wait_for(ws.receive(), 5)).type, (WSMsgType.CLOSE, WSMsgType.CLOSED))
        self.assertEqual(set(self.auth_slots), {'instagram-2'})
        for slot in ('instagram-12', 'instagram-1', 'google', 'youtube-02', 'youtube-2.sock'):
            async with self.session.get(self.gateway.make_url(self.path.replace('instagram', slot)),
                                        headers=self.headers) as reply:
                self.assertEqual(reply.status, 403)
        self.assertEqual(set(self.auth_slots), {'instagram-2'})

    async def test_auth_service_unavailable(self):
        await self.runner.cleanup()
        response = await self.session.get(self.gateway.make_url(self.path), headers=self.headers)
        self.assertEqual(response.status, 403)
        await response.read()

    async def test_asset_burst_preserves_active_deadlines_and_live_revocation(self):
        url = self.gateway.make_url(self.path + 'ws')
        async with self.session.ws_connect(url, headers=self.headers, origin='https://example.test',
                                           protocols=('binary',)) as ws:
            await ws.receive_bytes()
            self.slow_delay = 0.4
            async def load_module():
                async with self.session.get(self.gateway.make_url(self.path + 'viewer.js'),
                                            headers=self.headers | {'Cookie': 'mb=burst'}) as response:
                    return response.status
            burst = asyncio.gather(*(load_module() for _ in range(16)))
            try:
                await asyncio.wait_for(self.burst_started.wait(), 2)
                self.valid = False
                self.assertIn((await asyncio.wait_for(ws.receive(), 3)).type, (WSMsgType.CLOSE, WSMsgType.CLOSED))
                self.assertFalse(burst.done())
                self.assertEqual(await asyncio.wait_for(burst, 6), [200] * 16)
                self.assertEqual(self.peak_slow_checks, 2)
            finally:
                if not burst.done():
                    burst.cancel()
                    await asyncio.gather(burst, return_exceptions=True)


@unittest.skipUnless(shutil.which('nginx'), 'requires nginx')
class NginxTests(unittest.IsolatedAsyncioTestCase):
    async def test_virtual_host_policy_does_not_block_viewer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client_socket, upstream = root / 'client.sock', root / 'upstream.sock'
            headers = gateway.viewer_headers('https://example.test')
            async def respond(request):
                return web.Response(headers=headers)
            app = web.Application()
            app.router.add_get('/{path:.*}', respond)
            runner = web.AppRunner(app)
            await runner.setup()
            try:
                await web.UnixSite(runner, str(upstream)).start()
                location = nginx_location('/test/', 'https://example.test').replace(
                    '/run/tsm-gateway/web.sock', str(upstream))
                conf = root / 'nginx.conf'
                conf.write_text(f"""daemon off;
master_process off;
pid {root}/nginx.pid;
error_log stderr crit;
events {{}}
http {{
    access_log off;
    client_body_temp_path {root}/body;
    proxy_temp_path {root}/proxy;
    fastcgi_temp_path {root}/fastcgi;
    uwsgi_temp_path {root}/uwsgi;
    scgi_temp_path {root}/scgi;
    server {{
        listen unix:{client_socket};
        add_header Content-Security-Policy "default-src 'none'" always;
        location = / {{ return 200; }}
        {location}
    }}
}}
""")
                process = await asyncio.create_subprocess_exec(
                    'nginx', '-p', str(root), '-e', '/dev/null', '-c', str(conf))
                try:
                    for _ in range(100):
                        if client_socket.is_socket() or process.returncode is not None:
                            break
                        await asyncio.sleep(.02)
                    async with ClientSession(connector=UnixConnector(path=str(client_socket))) as client:
                        async with client.get('http://localhost/') as response:
                            self.assertEqual(response.headers.getall('Content-Security-Policy'), ["default-src 'none'"])
                        path = 'http://localhost/test/maintenance/desktop/instagram/'
                        for code in (200, 502):
                            async with client.get(path) as response:
                                self.assertEqual(response.status, code)
                                for name, value in headers.items():
                                    self.assertEqual(response.headers.getall(name), [value])
                            if code == 200:
                                await runner.cleanup()
                finally:
                    if process.returncode is None:
                        process.terminate()
                    await process.wait()
            finally:
                await runner.cleanup()


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_socket_activation_refuses_duplicate_viewers_and_returns_idle(self):
        async def serve(platform, reader, writer):
            self.assertEqual(platform, 'youtube')
            writer.write(b'READY\n')
            await writer.drain()
            await reader.read()

        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as listener:
            path = str(Path(tmp) / 'youtube-2.sock')
            listener.bind(path)
            listener.listen()
            with patch.object(browser, 'viewer', serve):
                for _ in range(2):
                    activation = asyncio.create_task(browser.serve_activation('youtube', listener))
                    reader, writer = await asyncio.open_unix_connection(path)
                    self.assertEqual(await asyncio.wait_for(reader.readline(), 2), b'READY\n')
                    second, duplicate = await asyncio.open_unix_connection(path)
                    self.assertEqual(await asyncio.wait_for(second.readline(), 2), b'BUSY\n')
                    duplicate.close()
                    writer.close()
                    await asyncio.wait_for(activation, 2)

    def test_browser_policy_closes_native_file_selection(self):
        for platform in ('instagram', 'youtube'):
            self.assertIs(config(platform)['AllowFileSelectionDialogs'], False)
            self.assertEqual(config(platform)['DownloadRestrictions'], 3)

    def test_instagram_cross_app_login_destinations(self):
        policy = config('instagram')
        self.assertEqual(policy['URLBlocklist'], ['*'])
        for suffix in ('facebook.com', 'connect.facebook.net', 'auth.meta.com',
                       'accounts.meta.com', 'accountscenter.meta.com'):
            self.assertIn('https://' + suffix, policy['URLAllowlist'])
            self.assertTrue(egress.allowed(suffix, 'instagram'))
            self.assertFalse(egress.allowed(suffix, 'youtube'))
        self.assertTrue(egress.allowed('accountscenter.facebook.com', 'instagram'))
        for host in ('auth.meta.com.example.org', 'notfacebook.com', 'unrelated.meta.com'):
            self.assertFalse(egress.allowed(host, 'instagram'))
        self.assertTrue(all(rule.startswith('https://') for rule in policy['URLAllowlist']))

    def test_public_hostnames_only_for_opted_in_instagram(self):
        for host in ('sso.example.org', 'xn--bcher-kva.example', 'a.' + 'a' * 63):
            self.assertTrue(egress.allowed(host, 'instagram', public_https=True))
            self.assertFalse(egress.allowed(host, 'instagram'))
            self.assertFalse(egress.allowed(host, 'youtube'))
            self.assertFalse(egress.allowed(host, 'youtube', public_https=True))
        for host in ('singlelabel', '127.1', '0177.0.0.1', '0x7f.0x0.0x0.0x1', '2130706433',
                     '127.0.0.1', '::1', '[::1]', 'localhost', 'host.localhost', 'nas.home.arpa',
                     'bad-.example', '-bad.example', 'bad_foo.example', 'bad..example',
                     'a' * 64 + '.example', '.'.join(['a' * 63] * 4)):
            self.assertFalse(egress.allowed(host, 'instagram', public_https=True), host)

    async def test_viewer_connect_request_constraints(self):
        for platform, opted_in, first, accepted in (
            ('instagram', True, 'CONNECT sso.Example.org.:443 HTTP/1.1', True),
            ('instagram', False, 'CONNECT sso.example.org:443 HTTP/1.1', False),
            ('youtube', True, 'CONNECT sso.example.org:443 HTTP/1.1', False),
            ('instagram', True, 'CONNECT sso.example.org:80 HTTP/1.1', False),
            ('instagram', True, 'GET https://sso.example.org/ HTTP/1.1', False),
        ):
            with self.subTest(first=first, platform=platform, opted_in=opted_in):
                reader = asyncio.StreamReader()
                reader.feed_data((first + '\r\n\r\n').encode())
                writer = MagicMock()
                writer.drain = AsyncMock()
                with patch.object(egress, 'connect_public', return_value=(reader, MagicMock())) as connect, \
                        patch.object(egress, 'bridge', new_callable=AsyncMock):
                    await egress.serve_connection(platform, reader, writer, public_https=opted_in)
                    if accepted:
                        connect.assert_awaited_once_with('sso.example.org')
                        self.assertIn(b'200', writer.write.call_args.args[0])
                    else:
                        connect.assert_not_awaited()
                        self.assertIn(b'403', writer.write.call_args.args[0])

    async def test_dns_pinning_rejects_local_and_mixed_answers(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))
        loop = asyncio.get_running_loop()
        for ip, scope, locally_owned in (
            ('10.0.0.1', 0, False), ('100.64.1.1', 0, False), ('169.254.169.254', 0, False),
            ('192.0.0.42', 0, False), ('ff0e::1', 0, False), ('fec0::1', 0, False),
            ('64:ff9b::a00:1', 0, False), ('64:ff9b:1::1', 0, False),
            ('::ffff:7f00:1', 0, False), ('2002:7f00:1::', 0, False),
            ('2606:4700:4700::1111', 1, False), ('8.8.8.8', 0, True),
        ):
            family, addr = (socket.AF_INET6, (ip, 443, 0, scope)) if ':' in ip else (socket.AF_INET, (ip, 443))
            answers = [public, (family, socket.SOCK_STREAM, 6, '', addr)]
            with self.subTest(ip=ip), patch.object(loop, 'getaddrinfo', return_value=answers), \
                    patch.object(egress, 'is_local_address', side_effect=lambda _, a: a == ip and locally_owned), \
                    patch.object(asyncio, 'open_connection', new_callable=AsyncMock) as connect:
                with self.assertRaises(ValueError):
                    await egress.connect_public('sso.example.org')
                connect.assert_not_awaited()
        with patch.object(loop, 'getaddrinfo', return_value=[public]) as dns, \
                patch.object(egress, 'is_local_address', return_value=False), \
                patch.object(asyncio, 'open_connection', new_callable=AsyncMock) as connect:
            await egress.connect_public('sso.example.org')
            dns.assert_awaited_once_with('sso.example.org.', 443, type=socket.SOCK_STREAM)
            connect.assert_awaited_once_with('1.1.1.1', 443, family=socket.AF_INET, flags=socket.AI_NUMERICHOST)

    def test_local_interface_probe_fails_closed_on_unexpected_errors(self):
        with patch.object(socket, 'socket') as factory:
            probe = factory.return_value.__enter__.return_value
            self.assertTrue(egress.is_local_address(socket.AF_INET, '1.1.1.1'))
            probe.bind.assert_called_once_with(('1.1.1.1', 0))
            probe.bind.side_effect = OSError(errno.EADDRNOTAVAIL, 'nonlocal')
            self.assertFalse(egress.is_local_address(socket.AF_INET, '1.1.1.1'))
            probe.bind.side_effect = PermissionError(errno.EACCES, 'denied')
            with self.assertRaises(PermissionError):
                egress.is_local_address(socket.AF_INET, '1.1.1.1')

    async def test_scope_and_private_dns(self):
        self.assertTrue(egress.allowed('accounts.google.com', 'youtube'))
        self.assertTrue(egress.allowed('www.instagram.com', 'instagram'))
        for host in ('www.instagram.com.example.org', 'notinstagram.com', '127.0.0.1', 'accounts.google.com'):
            self.assertFalse(egress.allowed(host, 'instagram'))
        dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]
        with patch.object(asyncio.get_running_loop(), 'getaddrinfo', AsyncMock(return_value=dns)):
            with self.assertRaises(ValueError):
                await egress.connect_public('www.instagram.com')


class ProfileTests(unittest.TestCase):
    def test_lease_rejects_retired_and_incomplete_generations(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / 'lease').touch()
            seed, target = '1' * 32, '2' * 32
            data = dict(generation=seed, initial=seed, pending=None, allocatable=False)
            (d / 'status.json').write_text(json.dumps(data))
            request = dict(op='reset', expected_generation=seed, generation=target)
            with lifecycle.viewer_lease(d, seed) as ok:
                self.assertTrue(ok)
                self.assertEqual(lifecycle.reset(d,d,d,request), {'state':'busy'})
            with lifecycle.viewer_lease(d, target) as ok:
                self.assertFalse(ok)
            (d / 'status.json').write_text(json.dumps(data | {'pending': target}))
            for value in (seed, target, ''):
                with lifecycle.viewer_lease(d, value) as ok:
                    self.assertFalse(ok)

    @unittest.skipUnless(os.geteuid() == 0, 'fixture uses root-owned slot controls')
    def test_reset_recovery_isolation_and_idempotent_ack(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / 'profile'
            profile.mkdir()
            (profile / 'chromium').mkdir()
            (profile / 'chromium/sample').write_text('synthetic')
            other = root / 'sibling'
            other.write_text('untouched')
            (profile / 'external-link').symlink_to(other)
            control = root / 'slot'
            initial = lifecycle.provision(control, False, 65534)
            self.assertFalse(initial['account_allocatable'])
            self.assertEqual(lifecycle.provision(control, True, 65534), initial)
            self.assertTrue(lifecycle.provision(root / 'fresh', True, 65534)['account_allocatable'])
            identity_key(root/'keys','youtube',65534)
            key = root / 'keys/youtube'
            previous_key = key.read_bytes()
            seed, target = initial['account_generation'], 'a' * 32
            request = dict(op='reset', expected_generation=seed, generation=target)
            with patch.object(lifecycle, 'erase_profile', side_effect=OSError):
                with self.assertRaises(OSError): lifecycle.reset(control, profile, key, request)
            self.assertEqual(lifecycle.read_state(control)['pending'], target)
            self.assertEqual(lifecycle.reset(control, profile, key, request | {'generation':'b'*32}), {'state':'stale'})
            expected = {'state':'reset','generation':target}
            self.assertEqual(lifecycle.reset(control, profile, key, request), expected)
            self.assertFalse(list(profile.iterdir()))
            self.assertEqual(other.read_text(),'untouched')
            self.assertNotEqual(key.read_bytes(),previous_key)
            (profile / 'next-owner').touch()
            with lifecycle.viewer_lease(control, target) as admitted:
                self.assertTrue(admitted)
                self.assertEqual(lifecycle.reset(control,profile,key,request),expected)
            self.assertTrue((profile / 'next-owner').is_file())
    def test_inventory_and_legacy_mapping(self):
        rows = inventory(4)
        slots = parse_inventory(rows)
        self.assertEqual(len(slots), 8)
        self.assertEqual(slots['youtube-4'], 'youtube')
        self.assertEqual(viewer_socket('/run', 'youtube'), Path('/run/tsm-youtube/view.sock'))
        self.assertEqual(viewer_socket('/run', 'youtube-4'), Path('/run/tsm-profile-sockets/youtube-4.sock'))
        for slot in ('../youtube', 'youtube-1', 'youtube-33', 'instagram-00'):
            with self.assertRaises(ValueError):
                viewer_socket('/run', slot)
        rows['profiles'][0]['platform'] = 'youtube'
        with self.assertRaises(ValueError):
            parse_inventory(rows)

    def test_distinct_viewers_and_slot_reuse(self):
        with tempfile.TemporaryDirectory() as temp:
            control = Path(temp)
            for name in ('browser.lock', 'browser-2.lock'):
                (control / name).touch()
            profiles = [control / f'p{i}' for i in range(3)]
            for profile in profiles:
                profile.mkdir()
            with reserve(control, profiles[0]) as one, reserve(control, profiles[1]) as two:
                self.assertTrue(one and two)
                with reserve(control, profiles[2]) as full, reserve(control, profiles[1]) as duplicate:
                    self.assertFalse(full or duplicate)
            with reserve(control, profiles[2]) as reused:
                self.assertTrue(reused)

    def test_operation_unit_scopes_account_and_runtime(self):
        options = dict(APP_PYTHON='/opt/app/.venv/bin/python', VENV='/opt/app/.venv',
                       DENO='/opt/app/tools/deno', BASE_PYTHON='/usr/bin/python3.14',
                       PLATFORM='youtube', WORKER_GROUP='mediabot', WORKER_GID='964')
        unit = render_unit((HERE / 'tsm-profile-op@.service').read_text(), options).replace('%i', 'youtube-2')
        for setting in ('User=tsm-youtube-2', '/youtube-2:/profile', '/run/tsm-egress-youtube:/egress',
                        'RootDirectory=/var/lib/telegram-maintenance/ops-root', 'PrivateNetwork=yes',
                        'PrivatePIDs=yes', 'CapabilityBoundingSet=', 'size=512M', 'PROFILE_WORKER_GID=964',
                        '/identity-keys/youtube-2:/profile-identity.key',
                        'ExecStart=/opt/app/.venv/bin/python -IB -m media_bot.profile_service youtube-2'):
            self.assertIn(setting, unit)
        self.assertNotIn('/youtube:/profile', unit)
        self.assertNotIn('BindPaths=', unit)
        sock = render_unit((HERE / 'tsm-profile-op@.socket').read_text(), options).replace('%i', 'youtube-2')
        for setting in ('/run/tsm-profile-ops/youtube-2.sock', 'SocketUser=root',
                        'SocketGroup=mediabot', 'SocketMode=0660'):
            self.assertIn(setting, sock)

    @unittest.skipUnless(os.geteuid() == 0, 'root-owned identity key creation requires root')
    def test_keys_are_stable_on_repeat_and_reject_invalid_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp) / 'keys'
            identity_key(keys, 'youtube', 65534)
            key = keys / 'youtube'
            before = key.stat()
            identity_key(keys, 'youtube', 65534)
            after = key.stat()
            self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
            self.assertEqual((after.st_uid, after.st_gid, after.st_size, after.st_mode & 0o777), (0, 65534, 32, 0o440))
            identity_key(keys, 'youtube-2', 65534)
            self.assertNotEqual(key.stat().st_ino, (keys / 'youtube-2').stat().st_ino)
            key.chmod(0o644)
            with self.assertRaises(ValueError):
                identity_key(keys, 'youtube', 65534)
            self.assertEqual(key.stat().st_ino, before.st_ino)


if __name__ == '__main__':
    unittest.main()
