"""On-demand, one-viewer X display inside a private network and filesystem."""

import asyncio
import contextlib
import fcntl
import os
from pathlib import Path
import sys

from egress import bridge
from platforms import START


async def local_proxy(reader, writer):
    try:
        upstream, peer = await asyncio.open_unix_connection('/egress/connect.sock')
        await bridge(reader, writer, upstream, peer)
    except OSError:
        writer.close()


async def stop(process):
    if process is None or process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        process.terminate()
    try:
        await asyncio.wait_for(process.wait(), 6)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()


async def viewer(platform, reader, writer):
    xserver = browser = peer = None
    lock = open('/control/browser.lock', 'rb')
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            writer.write(b'BUSY\n')
            await writer.drain()
            return
        rfb = Path('/tmp/desktop.rfb')
        rfb.unlink(missing_ok=True)
        xserver = await asyncio.create_subprocess_exec(
            '/usr/bin/Xtigervnc', ':37', '-geometry', '1366x768', '-depth', '24',
            '-nolisten', 'tcp', '-rfbport', '-1', '-rfbunixpath', str(rfb),
            '-SecurityTypes', 'None', '-AcceptCutText=0', '-SendCutText=0',
            '-AcceptSetDesktopSize=0', stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        for _ in range(100):
            if rfb.is_socket():
                break
            if xserver.returncode is not None:
                return
            await asyncio.sleep(.1)
        upstream, peer = await asyncio.open_unix_connection(str(rfb))
        browser = await asyncio.create_subprocess_exec(
            '/usr/bin/chromium', '--kiosk', '--window-size=1366,768', '--window-position=0,0',
            '--no-first-run', '--no-default-browser-check',
            '--disable-background-networking', '--disable-quic', '--disable-gpu', '--disable-sync',
            '--disable-session-crashed-bubble', '--user-data-dir=/profile/chromium',
            '--proxy-server=http://127.0.0.1:8181', '--proxy-bypass-list=<-loopback>', START[platform],
            env={**os.environ, 'DISPLAY': ':37', 'HOME': '/profile', 'XDG_RUNTIME_DIR': '/tmp/xdg'},
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        # A failed sandbox must leave the operator with an unavailable desktop.
        await asyncio.sleep(1)
        if browser.returncode is not None:
            return
        writer.write(b'READY\n')
        await writer.drain()
        tasks = {asyncio.create_task(bridge(reader, writer, upstream, peer)),
                 asyncio.create_task(browser.wait()), asyncio.create_task(xserver.wait())}
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, TimeoutError):
        pass
    finally:
        writer.close()
        if peer:
            peer.close()
        await stop(browser)
        await stop(xserver)
        lock.close()


async def main(platform):
    os.umask(0o077)
    Path('/tmp/xdg').mkdir(mode=0o700, exist_ok=True)
    path = Path('/bridge/view.sock')
    path.unlink(missing_ok=True)
    proxy = await asyncio.start_server(local_proxy, '127.0.0.1', 8181)
    server = await asyncio.start_unix_server(lambda r, w: viewer(platform, r, w), path)
    os.chmod(path, 0o660)
    async with server, proxy:
        await server.serve_forever()


if __name__ == '__main__':
    if len(sys.argv) != 2 or sys.argv[1] not in START:
        sys.exit('Unknown platform')
    asyncio.run(main(sys.argv[1]))
