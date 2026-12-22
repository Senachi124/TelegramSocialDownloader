"""Unix-socket HTTP RPC client, SHA-256 digests, and confined media path checks."""
import hashlib
import http.client
import json
from pathlib import Path
import socket
import sys

_core = sys.modules[__package__]


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout=30):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def rpc(socket_path, path, payload=None):
    c = UnixHTTP(socket_path)
    try:
        c.request(
            'POST' if payload is not None else 'GET',
            path,
            json.dumps(payload) if payload is not None else None,
            {'Content-Type': 'application/json'},
        )
        r = c.getresponse()
        data = json.loads(r.read(2 * 1024 * 1024))
        if r.status >= 400:
            raise ValueError(data.get('error', '內部服務暫時不可用'))
        return data
    finally:
        c.close()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def safe_file(path):
    p = Path(path)
    root = (_core.DATA / 'media').resolve()
    if p.resolve() != p or p == root or not p.is_relative_to(root):
        raise ValueError('Invalid file')
    return p
