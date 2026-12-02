"""Public identifiers for the isolated browser profiles installed on this host."""
import json
import os
import re
from pathlib import Path


def valid_slot(platform, slot):
    return (platform in ('instagram', 'youtube') and isinstance(slot, str)
            and re.fullmatch(platform + r'(?:-(?:[2-9]|[12][0-9]|3[0-2]))?', slot) is not None)


def configured():
    path = Path(os.environ.get('MEDIA_BOT_MAINTENANCE_PROFILES', '/etc/telegram-maintenance/profiles.json'))
    try:
        with path.open('rb') as stream:
            raw = stream.read(32769)
    except FileNotFoundError:
        return {}
    if len(raw) > 32768:
        raise ValueError('Invalid browser profile registry')
    data = json.loads(raw)
    rows = data.get('profiles') if isinstance(data, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 64:
        raise ValueError('Invalid browser profile registry')
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid browser profile registry')
        slot, platform, label = (row.get(key) for key in ('id', 'platform', 'label'))
        if (not valid_slot(platform, slot) or slot in result or not isinstance(label, str)
                or not 0 < len(label.strip()) <= 60 or not label.isprintable()):
            raise ValueError('Invalid browser profile registry')
        allocatable = row.get('account_allocatable', False)
        generation = row.get('account_generation', '')
        if (type(allocatable) is not bool or not isinstance(generation, str)
                or (generation and not re.fullmatch('[0-9a-f]{32}', generation))
                or (allocatable and not generation)):
            raise ValueError('Invalid browser lifecycle inventory')
        result[slot] = {'id': slot, 'platform': platform, 'label': label.strip(),
                        'account_allocatable': allocatable, 'account_generation': generation}
    return result
