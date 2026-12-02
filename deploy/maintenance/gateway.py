"""Authenticate the noVNC page and its binary RFB stream on a local socket."""

import asyncio
import json
import os
from pathlib import Path
import re
import signal
import sys
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, UnixConnector, WSMsgType, web

from platforms import START
from profiles import MAX_VIEWERS, read_inventory, viewer_socket


def validate(cfg):
    url = urlsplit(cfg['origin'])
    if not (url.scheme == 'https' and re.fullmatch('[a-z0-9.-]+', url.hostname or '') and url.netloc == url.hostname +
            (f':{url.port}' if url.port else '') and cfg['origin'] == f'https://{url.netloc}'):
        raise ValueError('Expected a canonical HTTPS origin')
    if not re.fullmatch(r'/(?:[A-Za-z0-9_-]+/)*', cfg['base']):
        raise ValueError('Invalid service prefix')


def viewer_headers(origin):
    return {
        'Cache-Control': 'no-store',
        'Referrer-Policy': 'no-referrer',
        'X-Content-Type-Options': 'nosniff',
        'X-Frame-Options': 'DENY',
        'Content-Security-Policy': ("default-src 'none'; script-src 'self'; "
                                    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                                    "connect-src 'self' " + origin.replace('https://', 'wss://') +
                                    "; worker-src 'self' blob:; frame-ancestors 'none'; "
                                    "base-uri 'none'; form-action 'none'"),
    }


def app_for(cfg):
    validate(cfg)
    site = web.Application(client_max_size=1024)
    prefix = cfg['base'] + 'maintenance/desktop/'
    assets = Path(cfg['assets']).resolve()
    source = Path(__file__).resolve().parent
    auth = None
    registry = cfg.get('profiles_file')

    def generation_for(request):
        return request.match_info['target'].partition('/')[0] if cfg.get('account_lifecycle') else ''

    def registered(slot):
        if registry is None:
            return slot in START  # Gateways installed before the per-slot registry.
        try:
            return slot in read_inventory(registry)
        except (OSError, KeyError, TypeError, ValueError):
            return False
    # The web application's Unix listener accepts a small burst. The viewer
    # imports dozens of modules at once. Reserve a live revocation connection
    # per active viewer while at most two page requests contact the listener.
    page_checks = asyncio.Semaphore(2)

    async def lifetime(app):
        nonlocal auth
        async with ClientSession(connector=UnixConnector(path=cfg['web_socket'], limit=2 + MAX_VIEWERS), cookie_jar=DummyCookieJar(),
                                 timeout=ClientTimeout(total=2), trust_env=False) as auth:
            yield

    async def check_session(request, slot):
        cookie = request.headers.get('Cookie', '')
        if not cookie or len(cookie) > 8192 or not registered(slot):
            return False
        # Unix transport performs no TLS; Host and the path are fixed locally.
        url = 'http://' + urlsplit(cfg['origin']).netloc + cfg['base'] + 'maintenance/desktop-auth/' + slot
        try:
            headers = {'Cookie': cookie}
            generation = generation_for(request)
            if generation:
                headers['X-Maintenance-Generation'] = generation
            async with auth.get(url, headers=headers, allow_redirects=False) as response:
                return response.status == 204
        except (ClientError, OSError, TimeoutError):
            return False

    async def authorized(request, slot):
        try:
            # Queueing for a module must not consume its two-second upstream
            # timeout. Bound the complete wait if the authority stops serving.
            async with asyncio.timeout(15):
                async with page_checks:
                    return await check_session(request, slot)
        except TimeoutError:
            return False

    async def socket_view(request, slot):
        if request.headers.get('Origin') != cfg['origin']:
            raise web.HTTPForbidden()
        socket_path = viewer_socket(cfg['run_dir'], slot)
        ws = web.WebSocketResponse(protocols=('binary',), compress=False, max_msg_size=4 * 1024 * 1024)
        if not ws.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        writer = None
        jobs = set()
        try:
            try:
                upstream, writer = await asyncio.wait_for(asyncio.open_unix_connection(socket_path), 2)
                generation = generation_for(request)
                if generation:
                    writer.write(generation.encode('ascii') + b'\n')
                    await writer.drain()
                # Browser slot may be busy or the sandbox may be unavailable.
                if await asyncio.wait_for(upstream.readline(), 35) != b'READY\n':
                    raise web.HTTPServiceUnavailable()
            except (OSError, TimeoutError, asyncio.IncompleteReadError):
                raise web.HTTPServiceUnavailable() from None
            if not await authorized(request, slot):
                raise web.HTTPForbidden()
            await ws.prepare(request)

            async def from_desktop():
                while data := await upstream.read(65536):
                    await ws.send_bytes(data)

            async def to_desktop():
                async for message in ws:
                    if message.type != WSMsgType.BINARY:
                        break
                    writer.write(message.data)
                    await writer.drain()

            async def guard():
                while True:
                    await asyncio.sleep(2)
                    if not await check_session(request, slot):
                        break

            jobs = {asyncio.create_task(action()) for action in (from_desktop, to_desktop, guard)}
            await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if writer:
                writer.close()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if ws.prepared:
                await ws.close()
        return ws

    async def view(request):
        slot = request.match_info['slot']
        if (request.method != 'GET' or request.query_string or
                request.headers.get('Host') != urlsplit(cfg['origin']).netloc or
                request.headers.get('X-Forwarded-Proto') != 'https' or
                request.headers.get('Origin', cfg['origin']) != cfg['origin']):
            raise web.HTTPForbidden()
        target = request.match_info['target']
        if cfg.get('account_lifecycle'):
            generation, sep, target = target.partition('/')
            if not sep or not re.fullmatch('[0-9a-f]{32}', generation):
                raise web.HTTPForbidden()
        if not await authorized(request, slot):
            raise web.HTTPForbidden()
        if target == 'ws':
            return await socket_view(request, slot)
        if target in ('', 'viewer.js'):
            return web.FileResponse(source / (target or 'viewer.html'))
        if (not re.fullmatch(r'(core|vendor)/[A-Za-z0-9_./-]+', target) or
                any(part in ('', '.', '..') for part in target.split('/'))):
            raise web.HTTPNotFound()
        asset = (assets / target).resolve()
        if not asset.is_relative_to(assets) or not asset.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(asset)

    async def headers(request, response):
        response.headers.update(viewer_headers(cfg['origin']))

    site.cleanup_ctx.append(lifetime)
    site.on_response_prepare.append(headers)
    site.router.add_route('*', prefix + '{slot}/{target:.*}', view)
    return site


async def main(config):
    cfg = json.loads(Path(config).read_text())
    runner = web.AppRunner(app_for(cfg), access_log=None, shutdown_timeout=4)
    await runner.setup()
    path = Path(cfg['gateway_socket'])
    path.unlink(missing_ok=True)
    await web.UnixSite(runner, str(path)).start()
    os.chmod(path, 0o660)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await stop.wait()
    await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(main(sys.argv[1]))
