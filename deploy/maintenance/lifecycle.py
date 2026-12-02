"""Fenced, single-slot lifecycle. The reset service sees only that slot's mounts."""

import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import struct
import sys
import tempfile

from profiles import platform_for

CONTROL = Path('/slot-lifecycle')


def valid_generation(value):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value) is not None


def read_state(directory):
    with (directory / 'status.json').open() as source:
        state = json.load(source)
    if (not isinstance(state, dict) or not valid_generation(state.get('generation'))
            or not valid_generation(state.get('initial')) or type(state.get('allocatable')) is not bool
            or 'pending' not in state or not (state['pending'] is None or valid_generation(state['pending']))):
        raise ValueError('Invalid slot state')
    return state


def save_state(directory, state, gid):
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write((json.dumps(state) + '\n').encode())
            output.flush()
            os.fchown(output.fileno(), 0, gid)
            os.fchmod(output.fileno(), 0o640)
            os.fsync(output.fileno())
            os.replace(tmp, directory / 'status.json')
            descriptor = os.open(directory, os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            tmp.unlink(missing_ok=True)


def provision(directory, fresh, gid):
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('Expected root-owned slot controls')
    os.chown(directory, 0, gid)
    directory.chmod(0o750)
    lease = directory / 'lease'
    lease.touch(mode=0o440, exist_ok=True)
    os.chown(lease, 0, gid)
    lease.chmod(0o440)
    with lease.open('rb') as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not (directory / 'status.json').exists():
            seed = secrets.token_hex(16)
            save_state(directory, dict(initial=seed, generation=seed, allocatable=fresh, pending=None), gid)
        state = read_state(directory)
    return {'account_allocatable': state['allocatable'], 'account_generation': state['initial']}


@contextlib.contextmanager
def viewer_lease(directory, generation):
    with (directory / 'lease').open('rb') as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
            state = read_state(directory)
            granted = valid_generation(generation) and state['generation'] == generation and not state['pending']
        except (BlockingIOError, OSError, ValueError):
            granted = False
        yield granted


def erase_profile(profile):
    # The service has no authority over any other profile. Refuse an unexpected
    # nested mount (including same-device bind mounts); never follow symlinks.
    if any(line.split()[4].startswith(str(profile) + '/') for line in Path('/proc/self/mountinfo').read_text().splitlines()):
        raise ValueError('Unexpected mounted profile contents')
    fd = os.open(profile, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for entry in os.listdir(fd):
            if stat.S_ISDIR(os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode):
                shutil.rmtree(entry, dir_fd=fd)
            else:
                os.unlink(entry, dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)


def reset(directory, profile, key, request):
    if not isinstance(request, dict) or set(request) != {'op', 'expected_generation', 'generation'}:
        return {'state': 'error'}
    before, after = request['expected_generation'], request['generation']
    if request['op'] != 'reset' or not valid_generation(before) or not valid_generation(after) or before == after:
        return {'state': 'error'}
    state = read_state(directory)
    if state['generation'] == after and state['pending'] is None and state.get('last_expected') == before:
        return {'state': 'reset', 'generation': after}
    with (directory / 'lease').open('rb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'state': 'busy'}
        state = read_state(directory)
        if state['generation'] == after and state['pending'] is None and state.get('last_expected') == before:
            return {'state': 'reset', 'generation': after}
        if state['generation'] != before or state['pending'] not in (None, after):
            return {'state': 'stale'}
        gid = (directory / 'lease').stat().st_gid
        save_state(directory, state | {'pending': after}, gid)
        erase_profile(profile)
        fd = os.open(key, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != gid or info.st_size != 32:
                raise ValueError('Invalid identity key')
            if os.pwrite(fd, os.urandom(32), 0) != 32:
                raise OSError('Incomplete identity key')
            os.fsync(fd)
        finally:
            os.close(fd)
        save_state(directory, state | {'generation': after, 'pending': None, 'last_expected': before}, gid)
        return {'state': 'reset', 'generation': after}


def serve(slot):
    platform_for(slot)
    if os.environ.get('LISTEN_PID') != str(os.getpid()) or os.environ.get('LISTEN_FDS') != '1':
        raise ValueError('Expected one systemd socket')
    with socket.socket(fileno=3) as listener:
        peer, _ = listener.accept()
        with peer:
            _, uid, gid = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 0 and gid != int(os.environ['PROFILE_WORKER_GID']):
                return
            peer.settimeout(4)
            try:
                with peer.makefile('rb') as incoming:
                    line = incoming.readline(513)
                if len(line) > 512 or not line.endswith(b'\n'):
                    raise ValueError('Invalid request')
                result = reset(CONTROL, Path('/profile'), Path('/profile-identity.key'), json.loads(line))
            except (OSError, ValueError, KeyError):
                result = {'state': 'error'}
            peer.sendall((json.dumps(result) + '\n').encode())


if __name__ == '__main__':
    serve(sys.argv[1])
