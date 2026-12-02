"""Owner-requested verification and conditional binding of a service browser profile."""
from . import browser_profiles, core, login_health


def request_update(platform, account_id, slot, expected_revision):
    profile = browser_profiles.configured().get(slot)
    if not profile or profile['platform'] != platform or type(expected_revision) is not int:
        raise ValueError('Choose a configured browser for this platform.')
    result = login_health.request_check(platform, account_id, candidate_profile=slot, expected_revision=expected_revision)
    return result['state'] in ('queued', 'running', 'verified')


def latest(platform, account_id):
    return login_health.check_requests().get((platform, account_id), {})


def probe(row, account):
    from . import profile_client
    platform, candidate = row['platform'], row['candidate_profile']
    slot = candidate or account.get('browser_profile')
    current = account.get('browser_profile') == slot
    revision = account['revision']
    recovered_commit = (candidate and current and account['enabled'] and revision == row['revision'] + 1)
    if revision != row['revision'] and not recovered_commit:
        return 'cancelled', 0
    if (not account['enabled'] and not (candidate and account.get('pending_profile'))) or not slot:
        return 'cancelled', 0
    outcome = profile_client.check(platform, slot)
    state = outcome['state']
    if state == 'busy':
        return 'deferred', outcome['retry_at']
    if state == 'rate_limited':
        return 'deferred', core.platform_cooldown(platform)[0]
    if state != 'verified' or not outcome.get('subject'):
        if current and state == 'login_required':
            login_health.record(platform, account['id'], revision, verified=False)
            core.rpc(core.SECRET_SOCKET, '/report', dict(platform=platform, id=account['id'],
                     revision=revision, outcome='auth_required'))
        return state if state in ('challenge', 'login_required') else 'unverified', 0
    # Serialize queue replacement with the broker's per-account revision comparison.
    with core.db() as db:
        db.execute('BEGIN IMMEDIATE')
        active = db.execute('SELECT * FROM account_check_requests WHERE platform=? AND account_id=?',
                            (platform, account['id'])).fetchone()
        if (not active or active['state'] != 'running'
                or any(active[k] != row[k] for k in ('requested_at', 'revision', 'candidate_profile'))):
            return 'cancelled', 0
        reply = core.rpc(core.SECRET_SOCKET, '/accounts', dict(action='bind-profile', platform=platform,
                         id=account['id'], revision=revision, browser_profile=slot, browser_subject=outcome['subject'],
                         compare_only=bool(current)))
    if not reply.get('ok'):
        if reply.get('reason') == 'identity_mismatch':
            login_health.record(platform, account['id'], revision, verified=False)
            core.rpc(core.SECRET_SOCKET, '/report', dict(platform=platform, id=account['id'],
                     revision=revision, outcome='auth_required'))
            return 'identity_mismatch', 0
        return 'cancelled', 0
    if current and not login_health.recover_verified(platform, account, revision):
        return 'cancelled', 0
    login_health.record(platform, account['id'], reply['revision'], verified=True)
    return 'verified', 0
