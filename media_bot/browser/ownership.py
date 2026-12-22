"""Broker-owned reservations, tombstones and generation-fenced host resets."""
import json
from pathlib import Path
import re
import secrets
import socket

from . import profiles as browser_profiles

PLATFORMS = ('instagram', 'youtube')
CONTROL = Path('/run/tsm-profile-lifecycle')


class CapacityError(ValueError):
    pass


def reconcile(data, inventory):
    """Adopt verified bindings first; allocate only host-attested fresh or reset slots."""
    changed = False
    slots = data.setdefault('profile_slots', {})
    accounts = [account for platform in PLATFORMS for account in data['account_pools'][platform]['items']]
    for account in accounts:
        owned = account.get('owned_profile') or account.get('browser_profile')
        if not owned:
            continue
        row = slots.get(owned)
        if row is None and account.get('browser_profile') == owned:
            slots[owned] = row = {'state': 'assigned', 'owner': account['id'], 'generation': ''}
            changed = True
        if not row or row['state'] not in ('assigned', 'preparing') or row.get('owner') != account['id']:
            raise ValueError('Conflicting browser ownership')
        if account.get('owned_profile') != owned:
            account['owned_profile'] = owned
            changed = True
    for slot, item in inventory.items():
        if slot not in slots and item['account_allocatable']:
            slots[slot] = {'state': 'fresh', 'generation': item['account_generation']}
            changed = True
        elif slot in slots and not slots[slot]['generation'] and item['account_generation']:
            # Host upgrade of an already bound or retired legacy slot.
            slots[slot]['generation'] = item['account_generation']
            changed = True
    for platform in PLATFORMS:
        for account in data['account_pools'][platform]['items']:
            if not account.get('owned_profile') and reserve(data, inventory, platform, account):
                changed = True
    return changed


def reserve(data, inventory, platform, account):
    if platform not in PLATFORMS:
        return ''
    if account.get('owned_profile'):
        return account['owned_profile']
    slots = data.get('profile_slots', {})
    for slot, item in inventory.items():
        row = slots.get(slot)
        if item['platform'] == platform and row and row['state'] in ('fresh', 'free') and row['generation']:
            # A backup can contain either a fresh seed or a previously cleaned
            # free slot. Neither generation may be used by a new occupant.
            row.update(state='preparing', next_generation=secrets.token_hex(16), attempts=0, retry_at=0)
            row['owner'] = account['id']
            account['owned_profile'] = slot
            return slot
    return ''


def retire(data, account):
    slot = account.get('owned_profile')
    if not slot:
        return
    row = data['profile_slots'][slot]
    if row['state'] not in ('assigned', 'preparing') or row.get('owner') != account['id']:
        raise ValueError('Conflicting browser ownership')
    if row['state'] == 'preparing':
        row['state'] = 'resetting'
        row.pop('owner')
        return
    # Persist the tombstone in the same atomic broker commit as deletion.
    data['profile_slots'][slot] = {'state': 'resetting', 'generation': row['generation'],
                                   'next_generation': secrets.token_hex(16), 'attempts': 0, 'retry_at': 0}


def summary(data, account):
    slot = account.get('owned_profile', '')
    row = data.get('profile_slots', {}).get(slot, {})
    generation = row.get('generation', '') if row.get('owner') == account['id'] and row['state'] == 'assigned' else ''
    candidate = account.get('pending_browser')
    if candidate and candidate != {'slot': slot, 'generation': generation}:
        generation = ''
    return {'owned_profile': slot, 'profile_generation': generation,
            'credential_mode': 'browser' if account.get('browser_profile') or account.get('pending_profile') else 'cookie',
            'browser_state': 'ready' if generation else 'waiting' if slot else 'unavailable'}


def lifecycle_request(data, request, now):
    slots = data.get('profile_slots', {})
    if request == {'op': 'claim'}:
        for slot, row in slots.items():
            if row['state'] in ('resetting', 'preparing') and row['generation'] and row['retry_at'] <= now:
                row['attempts'] = min(12, row['attempts'] + 1)
                row['retry_at'] = now + 60
                return {'work': {'slot': slot, 'expected_generation': row['generation'],
                                 'generation': row['next_generation']}}, True
        return {'work': None}, False
    slot = request.get('slot')
    row = slots.get(slot)
    if (request.get('op') != 'finish' or request.get('state') not in ('reset', 'busy', 'stale', 'error')
            or not isinstance(slot, str) or not isinstance(request.get('generation'), str)):
        raise ValueError('Invalid profile reset acknowledgement')
    if not row or row['state'] not in ('resetting', 'preparing') or row['next_generation'] != request['generation']:
        return {'ok': False}, False
    if request['state'] == 'reset':
        ready = {'state': 'free', 'generation': row['next_generation']}
        if row['state'] == 'preparing':
            ready.update(state='assigned', owner=row['owner'])
        slots[slot] = ready
    elif request['state'] == 'stale':
        if row.get('owner'):
            for platform in PLATFORMS:
                for account in data['account_pools'][platform]['items']:
                    if account['id'] == row['owner'] and account.get('owned_profile') == slot:
                        account.pop('owned_profile')
        row['state'] = 'quarantined'
        row.pop('owner', None)
    else:
        row['retry_at'] = now + min(3600, 5 * 2 ** min(row['attempts'], 10))
    return {'ok': True}, True


def _reset(work):
    slot = work['slot']
    if not any(browser_profiles.valid_slot(platform, slot) for platform in PLATFORMS):
        raise ValueError('Invalid reset slot')
    if any(not re.fullmatch('[0-9a-f]{32}', work[key]) for key in ('generation', 'expected_generation')):
        raise ValueError('Invalid reset generation')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        sock.connect(str(CONTROL / (slot + '.sock')))
        sock.sendall(json.dumps({'op': 'reset', 'expected_generation': work['expected_generation'],
                                 'generation': work['generation']}).encode('ascii') + b'\n')
        with sock.makefile('rb') as stream:
            line = stream.readline(1025)
    if len(line) > 1024 or not line.endswith(b'\n'):
        raise ValueError('Invalid host reset response')
    result = json.loads(line)
    if result == {'state': 'reset', 'generation': work['generation']}:
        return 'reset'
    return result['state'] if isinstance(result, dict) and result.get('state') in ('busy', 'stale') else 'error'


def reset_next():
    from .. import core
    work = core.rpc(core.SECRET_SOCKET, '/profile-lifecycle', {'op': 'claim'}).get('work')
    if not work:
        return
    try:
        state = _reset(work)
    except (OSError, ValueError, KeyError, TypeError):
        state = 'error'
    core.rpc(core.SECRET_SOCKET, '/profile-lifecycle', {'op': 'finish', 'slot': work['slot'],
             'generation': work['generation'], 'state': state})
