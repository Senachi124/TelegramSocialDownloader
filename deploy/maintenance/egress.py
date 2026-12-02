"""Local Unix-socket CONNECT proxy for network-isolated maintenance browsers."""

import argparse
import asyncio
import contextlib
import errno
import ipaddress
import os
from pathlib import Path
import re
import socket

from platforms import DOMAINS


DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
GLOBAL_V6 = ipaddress.IPv6Network('2000::/3')
PROTOCOL_V4 = ipaddress.IPv4Network('192.0.0.0/24')
PUBLIC_ANYCAST = {ipaddress.IPv4Address('192.0.0.9'), ipaddress.IPv4Address('192.0.0.10')}


def allowed(host, platform, *, public_https=False):
    labels = host.split('.')
    if (len(host) > 253 or len(labels) < 2 or not all(DNS_LABEL.fullmatch(label) for label in labels)
            or not labels[-1][0].isalpha()):
        return False
    if public_https:
        return platform == 'instagram' and not (
            labels[-1] in ('localhost', 'local', 'internal', 'onion') or
            host == 'home.arpa' or host.endswith('.home.arpa')
        )
    return any(host == suffix or host.endswith('.' + suffix) for suffix in DOMAINS[platform])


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


def is_local_address(family, address):
    # bind() checks whether the kernel owns the numeric address, including the
    # VM's public interfaces. UDP bind sends no packets and has no listener.
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind((address, 0))
        except OSError as exc:
            if exc.errno == errno.EADDRNOTAVAIL:
                return False
            raise
    return True


async def connect_public(host):
    # Use an absolute DNS name, check every answer, and connect by numeric
    # address so a second DNS response cannot change the chosen destination.
    answers = await asyncio.get_running_loop().getaddrinfo(host + '.', 443, type=socket.SOCK_STREAM)
    endpoints = []
    for family, _, _, _, addr in answers:
        address = addr[0]
        ip = ipaddress.ip_address(address)
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise ValueError('Non-public destination')
        if family == socket.AF_INET6:
            # Native global unicast excludes mapped, site-local and standard
            # NAT64 addresses. Also reject tunneled and scoped destinations.
            if (ip not in GLOBAL_V6 or addr[3] or '%' in address or ip.sixtofour or ip.teredo):
                raise ValueError('Non-public IPv6 destination')
        elif family == socket.AF_INET:
            # Python versions before 3.13 classify much of 192.0.0.0/24 as global.
            if ip in PROTOCOL_V4 and ip not in PUBLIC_ANYCAST:
                raise ValueError('Non-public IPv4 destination')
        else:
            raise ValueError('Unexpected address family')
        if is_local_address(family, address):
            raise ValueError('Local interface destination')
        endpoints.append((family, address))
    for family, address in endpoints:
        try:
            return await asyncio.open_connection(address, 443, family=family, flags=socket.AI_NUMERICHOST)
        except OSError:
            continue
    raise OSError('No reachable endpoint')


async def serve_connection(platform, reader, writer, *, public_https=False):
    peer = None
    try:
        header = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
        first = header.split(b'\r\n', 1)[0].decode('ascii')
        match = re.fullmatch(r'CONNECT ([A-Za-z0-9.-]+):443 HTTP/1\.[01]', first)
        host = match[1].lower().removesuffix('.') if match else ''
        if not allowed(host, platform, public_https=public_https):
            raise ValueError('Invalid CONNECT target')
        upstream, peer = await asyncio.wait_for(connect_public(host), 8)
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


async def main(platform, socket_path, public_https=False):
    if public_https and platform != 'instagram':
        raise ValueError('Public HTTPS is available only for the Instagram viewer')
    path = Path(socket_path)
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(
        lambda r, w: serve_connection(platform, r, w, public_https=public_https), path, limit=8192
    )
    os.chmod(path, 0o660)
    async with server:
        await server.serve_forever()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('platform', choices=DOMAINS)
    parser.add_argument('socket_path')
    parser.add_argument('--public-https', action='store_true', help='allow public HTTPS for the Instagram viewer')
    args = parser.parse_args()
    if args.public_https and args.platform != 'instagram':
        parser.error('--public-https is supported only for instagram')
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(**vars(args)))
