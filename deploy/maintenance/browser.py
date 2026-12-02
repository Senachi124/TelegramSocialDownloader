"""On-demand, one-viewer X display inside a private network and filesystem."""

import asyncio
import contextlib
import fcntl
import os
from pathlib import Path
import socket
import sys

from egress import bridge
from lifecycle import CONTROL, viewer_lease
from platforms import START
from profiles import MAX_VIEWERS, platform_for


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


@contextlib.contextmanager
def reserve(control, profile):
    with contextlib.ExitStack() as handles:
        lock = handles.enter_context(open(profile / '.desktop-session.lock', 'a+b'))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        for index in range(1, MAX_VIEWERS + 1):
            name = 'browser.lock' if index == 1 else f'browser-{index}.lock'
            permit = handles.enter_context(open(control / name, 'rb'))
            try:
                fcntl.flock(permit, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            yield True
            return
        yield False


def sufficient_resources():
    with open('/proc/meminfo') as info:
        available = next((int(line.split()[1]) for line in info if line.startswith('MemAvailable:')), 0)
    disk = os.statvfs('/profile')
    return available >= 1536 * 1024 and disk.f_bavail * disk.f_frsize >= 5 * 1024**3


async def viewer(platform, reader, writer):
    lease = contextlib.nullcontext(True)
    if os.environ.get('TSM_MANAGED') == '1':
        try:
            line = await asyncio.wait_for(reader.readexactly(33), 3)
            generation = line[:-1].decode('ascii') if line.endswith(b'\n') else ''
        except (UnicodeError, asyncio.IncompleteReadError, TimeoutError):
            writer.close()
            return
        lease = viewer_lease(CONTROL, generation)
    with lease as current:
        if not current:
            writer.write(b'STALE\n')
            await writer.drain()
            writer.close()
            return
        await open_view(platform, reader, writer)


async def open_view(platform, reader, writer):
    with reserve(Path('/control'), Path('/profile')) as admitted:
        if not admitted or not sufficient_resources():
            writer.write(b'BUSY\n')
            try:
                await writer.drain()
            finally:
                writer.close()
            return
        await show(platform, reader, writer)


async def show(platform, reader, writer):
    xserver = browser = peer = None
    try:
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


async def serve_activation(platform, listener):
    # PID 1 retains the listener between activations. Simultaneous viewers
    # must be refused during this session, including while Chromium starts.
    listener.setblocking(False)
    loop = asyncio.get_running_loop()
    client, _ = await loop.sock_accept(listener)
    reader, writer = await asyncio.open_connection(sock=client)

    async def reject_extra():
        while True:
            extra, _ = await loop.sock_accept(listener)
            with extra:
                with contextlib.suppress(ConnectionError):
                    await loop.sock_sendall(extra, b'BUSY\n')

    reject = asyncio.create_task(reject_extra())
    try:
        await viewer(platform, reader, writer)
    finally:
        reject.cancel()
        await asyncio.gather(reject, return_exceptions=True)
        writer.close()


async def main(slot):
    platform = platform_for(slot)
    os.umask(0o077)
    Path('/tmp/xdg').mkdir(mode=0o700, exist_ok=True)
    proxy = await asyncio.start_server(local_proxy, '127.0.0.1', 8181)
    async with proxy:
        if slot == platform:
            path = Path('/bridge/view.sock')
            path.unlink(missing_ok=True)
            server = await asyncio.start_unix_server(lambda r, w: viewer(platform, r, w), path)
            os.chmod(path, 0o660)
            async with server:
                await server.serve_forever()
        else:
            if os.getenv('LISTEN_PID') != str(os.getpid()) or os.getenv('LISTEN_FDS') != '1':
                raise RuntimeError('Expected the systemd profile socket')
            with socket.socket(fileno=3) as listener:
                await serve_activation(platform, listener)


if __name__ == '__main__':
    if len(sys.argv) != 2:
        sys.exit('Expected one maintenance profile')
    asyncio.run(main(sys.argv[1]))
