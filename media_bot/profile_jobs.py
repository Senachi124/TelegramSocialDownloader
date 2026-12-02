"""Owner-requested verification and conditional binding of a service browser profile."""
import time

from . import browser_profiles, core, login_health, profile_protocol


def request_update(platform, account_id, slot, expected_revision):
    profile = browser_profiles.configured().get(slot)
    if not profile or profile['platform'] != platform or type(expected_revision) is not int:
        raise ValueError('Choose a configured browser for this platform.')
    result = login_health.request_check(platform, account_id, candidate_profile=slot, expected_revision=expected_revision)
    return result['state'] in ('queued', 'running', 'verified')


def latest(platform, account_id):
    return login_health.check_requests().get((platform, account_id), {})


def probe(row, account, diagnostic):
    from . import profile_client
    platform, candidate = row['platform'], row['candidate_profile']
    slot = candidate or account.get('browser_profile')
    current = account.get('browser_profile') == slot
    revision = account['revision']
    recovered_commit = (candidate and current and account['enabled'] and revision == row['revision'] + 1)
    if revision != row['revision'] and not recovered_commit:
        return 'cancelled', 0
    if ((not account['enabled'] and not (candidate and account.get('pending_profile')))
            or not slot or slot != account.get('owned_profile')):
        return 'cancelled', 0
    observed = time.time()
    generation = account.get('profile_generation', '')
    outcome = profile_client.check(platform, slot, generation)
    safe = profile_protocol.capture_diagnostic(outcome.get('profile_diagnostic'))
    diagnostic.update(safe.get('profile_diagnostic', {}))
    state = outcome['state']
    if state == 'busy':
        # A viewer and the verifier need exclusive use of the same profile.
        # Keep the owner's switch request until the viewer closes or the queue TTL expires.
        return ('queued' if candidate else 'deferred'), outcome['retry_at']
    if state == 'rate_limited':
        return 'deferred', None if platform == 'instagram' else core.platform_cooldown(platform)[0]
    if state == 'verified' and not outcome.get('subject'):
        return 'unverified', 0
    if state != 'verified' and not (current and state == 'login_required'):
        return state if state in ('identity_unavailable', 'forbidden', 'challenge', 'login_required') else 'unverified', 0
    # Serialize queue replacement with the broker's per-account revision comparison.
    with core.db() as db:
        db.execute('BEGIN IMMEDIATE')
        active = db.execute('SELECT * FROM account_check_requests WHERE platform=? AND account_id=?',
                            (platform, account['id'])).fetchone()
        if (not active or active['state'] != 'running'
                or any(active[k] != row[k] for k in ('requested_at', 'revision', 'candidate_profile'))):
            return 'cancelled', 0
        expected = dict(platform=platform, id=account['id'], revision=revision, expected_result_at=account['last_result_at'])
        if state == 'verified':
            reply = core.rpc(core.SECRET_SOCKET, '/accounts', dict(expected, action='bind-profile',
                             browser_profile=slot, browser_subject=outcome['subject'], compare_only=bool(current),
                             profile_generation=generation))
            if reply.get('ok'):
                revision = reply['revision']
                if current and not login_health.recover_verified(platform, account, revision):
                    return 'cancelled', 0
            elif reply.get('reason') == 'identity_mismatch':
                if not current and account.get('cookie_set'):
                    return 'identity_mismatch', 0
                state = 'identity_mismatch'
            else:
                return 'cancelled', 0
        if state in ('identity_mismatch', 'login_required'):
            reply = core.rpc(core.SECRET_SOCKET, '/report', dict(expected, outcome='auth_required'))
            if not reply['ok']:
                return 'cancelled', 0
    login_health.record(platform, account['id'], revision, verified=state == 'verified', observed=observed)
    return state, 0
