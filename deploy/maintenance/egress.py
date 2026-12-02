"""Local Unix-socket CONNECT proxy for network-isolated maintenance browsers."""

import argparse
import asyncio
import contextlib
import ipaddress
import os
from pathlib import Path
import re
import socket

from platforms import DOMAINS


def allowed(host, platform):
    return bool(re.fullmatch(r'[a-z0-9]([a-z0-9.-]*[a-z0-9])?', host)) and any(
        host == suffix or host.endswith('.' + suffix) for suffix in DOMAINS[platform]
    )


async def pump(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def bridge(reader, writer, upstream, peer):
    tasks = {asyncio.create_task(pump(reader, peer)), asyncio.create_task(pump(upstream, writer))}
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        peer.close()
        writer.close()


async def connect_public(host):
    # Resolve once and connect to the exact validated address; fail closed on
    # mixed public/private responses and IPv4-mapped pseudo-public addresses.
    endpoints = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    endpoints = [(family, addr[0]) for family, _, _, _, addr in endpoints]
    for _, address in endpoints:
        ip = ipaddress.ip_address(address)
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or
                isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped or ip.sixtofour or ip.teredo)):
            raise ValueError('Non-public destination')
    for family, address in endpoints:
        try:
            return await asyncio.open_connection(address, 443, family=family, flags=socket.AI_NUMERICHOST)
        except OSError:
            continue
    raise OSError('No reachable endpoint')


async def serve_connection(platform, reader, writer):
    peer = None
    try:
        header = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
        first = header.split(b'\r\n', 1)[0].decode('ascii')
        match = re.fullmatch(r'CONNECT ([A-Za-z0-9.-]+):443 HTTP/1\.[01]', first)
        if not match or not allowed(match[1].lower(), platform):
            raise ValueError('Invalid CONNECT target')
        upstream, peer = await asyncio.wait_for(connect_public(match[1].lower()), 8)
        writer.write(b'HTTP/1.1 200 Connection established\r\n\r\n')
        await writer.drain()
        await bridge(reader, writer, upstream, peer)
    except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
        if peer is None:
            writer.write(b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
    finally:
        if peer:
            peer.close()
        writer.close()


async def main(platform, socket_path):
    path = Path(socket_path)
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(lambda r, w: serve_connection(platform, r, w), path, limit=8192)
    os.chmod(path, 0o660)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('platform', choices=DOMAINS)
    parser.add_argument('socket_path')
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(**vars(parser.parse_args())))
