"""Socket-activated operation for exactly one service-managed login profile."""
import asyncio
import fcntl
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import select
import signal
import socket
import stat
import struct
import sys
import tempfile
import time

from . import protocol as wire


LIFECYCLE = Path('/slot-lifecycle')


@contextmanager
def ownership_lease(generation):
    # Before the optional host upgrade, only a migrated legacy binding can send
    # a generation-less operation. Once provisioned, unversioned requests stop.
    if not LIFECYCLE.exists():
        yield 'stale_profile' if generation else ''
        return
    try:
        stream = (LIFECYCLE / 'lease').open('rb')
    except OSError:
        yield 'stale_profile'
        return
    with stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield 'busy'
            return
        try:
            with (LIFECYCLE / 'status.json').open('rb') as source:
                raw = source.read(2049)
            state = json.loads(raw) if len(raw) <= 2048 else {}
            matches = (isinstance(state, dict) and generation and state.get('generation') == generation
                       and 'pending' in state and not state['pending'])
        except (OSError, ValueError):
            matches = False
        yield '' if matches else 'stale_profile'


async def bridge(client, downstream):
    """Use the same host platform CONNECT policy as this profile's browser."""
    peer = None
    tasks = []
    try:
        source, peer = await asyncio.open_unix_connection('/egress/connect.sock')
        async def pump(reader, writer):
            while block := await reader.read(65536):
                writer.write(block)
                await writer.drain()
        tasks = [asyncio.create_task(pump(client, peer)), asyncio.create_task(pump(source, downstream))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except OSError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if peer:
            peer.close()
        downstream.close()


def native(platform, root):
    from . import native as profile_native
    op = wire.request(platform, json.load(sys.stdin))
    if op['op'] == 'check':
        result = profile_native.check(platform)
    elif op['op'] == 'archive':
        result = profile_native.archive_instagram(op, root)
    else:
        op['preferences']['_profile_subject'] = op['subject']
        result = profile_native.capture(platform, op['url'], op['mode'], op['preferences'], root)
    if not isinstance(result, dict):
        result = {'state': 'unknown'}
    (root.parent / 'outcome.json').write_bytes(wire.packet(result))


def output(root, result, capture, *, archive=False):
    """Expose only fixed status types and regular media files inside this request."""
    state = result.get('state')
    if capture or archive:
        cause = result.get('failure')
        if cause in ('identity_unavailable', 'forbidden', 'challenge', 'rate_limited', 'login_required'):
            state = cause
        elif result.get('subject') and not cause and result.get('code') == 0:
            state = 'verified'
        else:
            state = 'unknown'
    if state not in wire.STATES:
        state = 'unknown'
    subject = result.get('subject') or ''
    if not re.fullmatch('[0-9a-f]{64}', subject):
        subject = ''
    if state == 'verified' and not subject:
        state = 'unknown'
    header = {'state': state, 'subject': subject, **wire.capture_diagnostic(result.get('profile_diagnostic'))}
    if state == 'rate_limited':
        until = result.get('retry_at')
        if type(until) in (int, float) and 0 < until < float('inf'):
            header['retry_at'] = min(until, time.time() + 86400)
    if archive:
        failure = result.get('failure') or ''
        if failure not in wire.FAILURES or (result.get('code', 1) and not failure):
            failure = 'unknown'
        header.update(archive_done=True, failure=failure, saved_count=int(result.get('saved_count') or 0))
        header.setdefault('retry_at', 0)
        return header, []
    if not capture:
        return header, []
    failure = result.get('failure') or ''
    if failure not in wire.FAILURES or result.get('code', 1) and not failure:
        failure = 'unknown'
    header.update(failure=failure, files=[])
    header.setdefault('retry_at', 0)
    opened = []
    try:
        if state == 'verified' and not failure:
            for entry in wire.manifest(result.get('files')):
                path = root / entry['name']
                if Path(entry['path']) != path:
                    raise ValueError('Invalid source file')
                stream = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb')
                opened.append(stream)
                st = os.fstat(stream.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size != entry['size']:
                    raise ValueError('Invalid source media')
                header['files'].append(dict(name=path.name, size=st.st_size))
        return header, opened
    except BaseException:
        for stream in opened:
            stream.close()
        raise


async def operation(peer, slot, proxy):
    # Use a blocking child for the provider library. Cancellation kills its whole
    # process group, including media tools, before the request directory is removed.
    platform = wire.slot_platform(slot)
    loop = asyncio.get_running_loop()
    peer.setblocking(False)
    buf = bytearray()
    async with asyncio.timeout(10):
        while not buf.endswith(b'\n'):
            chunk = await loop.sock_recv(peer, 2048)
            if not chunk or len(buf) + len(chunk) > wire.LINE_LIMIT:
                raise ValueError('Invalid operation')
            buf.extend(chunk)
    op = wire.request(platform, json.loads(buf))
    with open('/operation.lock', 'rb') as permit:
        try:
            fcntl.flock(permit.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            await loop.sock_sendall(peer, wire.packet({'state': 'unknown', 'failure': 'busy', 'files': []}))
            return
        with ownership_lease(op.get('generation', '')) as stopped:
            if stopped:
                await loop.sock_sendall(peer, wire.packet({'state': 'unknown', 'failure': stopped, 'files': []}))
                return
            await execute(peer, platform, op, proxy)


async def execute(peer, platform, op, proxy):
    loop = asyncio.get_running_loop()
    with tempfile.TemporaryDirectory(prefix='profile-job-') as temp:
        root = Path(temp) / 'media'
        root.mkdir(mode=0o700)
        env = dict(os.environ, PROFILE_BUDGET_FD=str(peer.fileno()),
                   DENO_DIR=str(Path(temp) / 'deno'), DENO_NO_UPDATE_CHECK='1',
                   https_proxy=proxy, http_proxy=proxy, HTTPS_PROXY=proxy, HTTP_PROXY=proxy,
                   no_proxy='', NO_PROXY='')
        # The native peer only writes small budget frames; read replies in blocking mode.
        peer.setblocking(True)
        proc = await asyncio.create_subprocess_exec(sys.executable, '-IB', '-m', 'media_bot.browser.service',
                    '--native', platform, str(root), pass_fds=(peer.fileno(),), env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True)
        try:
            proc.stdin.write(wire.packet(op))
            await proc.stdin.drain()
            proc.stdin.close()
            poller = select.poll()
            poller.register(peer, select.POLLRDHUP | select.POLLHUP | select.POLLERR)
            deadline = time.monotonic() + (90 if op['op'] == 'check' else 1800)
            while proc.returncode is None:
                if poller.poll(0) or time.monotonic() > deadline:
                    raise ConnectionError('Profile operation stopped')
                await asyncio.sleep(.2)
            if proc.returncode:
                header, opened = {'state': 'unknown', 'failure': 'unknown', 'files': [],
                                  **({'archive_done': True} if op['op'] == 'archive' else {}),
                                  'profile_diagnostic': {'stage': 'service', 'reason': 'child_exit'}}, []
            else:
                try:
                    with (root.parent / 'outcome.json').open('rb') as stream:
                        result = wire.read(stream)
                    header, opened = output(root, result, op['op'] == 'capture', archive=op['op'] == 'archive')
                except (OSError, ValueError, KeyError, TypeError):
                    header, opened = {'state': 'unknown', 'failure': 'unknown', 'files': [],
                                      **({'archive_done': True} if op['op'] == 'archive' else {}),
                                      'profile_diagnostic': {'stage': 'service', 'reason': 'invalid_outcome'}}, []
            try:
                peer.setblocking(False)
                await loop.sock_sendall(peer, wire.packet(header))
                for media in opened:
                    while block := media.read(256 * 1024):
                        await loop.sock_sendall(peer, block)
            finally:
                for media in opened:
                    media.close()
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


async def serve(slot):
    worker_gid = int(os.environ['PROFILE_WORKER_GID'])
    listener = socket.socket(fileno=3)
    if listener.family != socket.AF_UNIX or not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
        raise ValueError('Expected systemd profile socket')
    listener.setblocking(False)
    proxy_server = await asyncio.start_server(bridge, host='127.0.0.1', port=0, backlog=16)
    proxy = 'http://127.0.0.1:' + str(proxy_server.sockets[0].getsockname()[1])
    loop = asyncio.get_running_loop()
    async with proxy_server:
        while True:
            try:
                peer, _ = await asyncio.wait_for(loop.sock_accept(listener), 30)
            except TimeoutError:
                return
            with peer:
                credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
                if struct.unpack('3i', credentials)[2] != worker_gid:
                    continue
                try:
                    await asyncio.wait_for(operation(peer, slot, proxy), 1860)
                except (OSError, ValueError, KeyError, TypeError, TimeoutError):
                    peer.setblocking(False)
                    with suppress(OSError, TimeoutError):
                        await asyncio.wait_for(loop.sock_sendall(peer, wire.packet({'state':'unknown', 'failure':'unknown', 'files':[]})), 1)
                return


def main():
    if sys.argv[1] == '--native':
        native(sys.argv[2], Path(sys.argv[3]))
    else:
        wire.slot_platform(sys.argv[1])
        asyncio.run(serve(sys.argv[1]))


if __name__ == '__main__':
    main()
