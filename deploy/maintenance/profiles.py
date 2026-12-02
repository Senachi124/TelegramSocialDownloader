"""Fixed maintenance browser slots. Paths never come from an HTTP request."""

import json
import os
from pathlib import Path
import re
import stat

from platforms import START

REGISTRY = Path('/etc/telegram-maintenance/profiles.json')
MAX_PROFILES = 32
MAX_VIEWERS = 2


def platform_for(slot):
    if not isinstance(slot, str):
        raise ValueError('Invalid maintenance browser slot')
    match = re.fullmatch(r'(instagram|youtube)(?:-([1-9][0-9]*))?', slot)
    if match is None or (match[2] and (len(match[2]) > 2 or not 2 <= int(match[2]) <= MAX_PROFILES)):
        raise ValueError('Invalid maintenance browser slot')
    return match[1]


def inventory(count):
    if not 1 <= count <= MAX_PROFILES:
        raise ValueError('Configure between 1 and 32 profiles per platform')
    rows = []
    for platform, label in (('instagram', 'Instagram'), ('youtube', 'YouTube')):
        for index in range(1, count + 1):
            slot = platform if index == 1 else f'{platform}-{index}'
            rows.append({'id': slot, 'platform': platform, 'label': f'{label} {index}'})
    return {'profiles': rows}


def read_inventory(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or
                info.st_size > 32768):
            raise ValueError('Unsafe maintenance profile inventory')
        return parse_inventory(json.loads(source.read(32769)))


def parse_inventory(data):
    rows = data['profiles']
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(START) * MAX_PROFILES:
        raise ValueError('Invalid maintenance profile inventory')
    slots = {}
    for row in rows:
        slot, platform = row['id'], row['platform']
        if (platform_for(slot) != platform or slot in slots or not isinstance(row['label'], str)
                or not row['label'].strip() or not row['label'].isprintable() or len(row['label']) > 60):
            raise ValueError('Invalid or duplicate maintenance profile')
        slots[slot] = platform
    return slots


def viewer_socket(run_dir, slot):
    platform_for(slot)
    if slot in START:
        return Path(run_dir) / ('tsm-' + slot) / 'view.sock'
    return Path(run_dir) / 'tsm-profile-sockets' / (slot + '.sock')
