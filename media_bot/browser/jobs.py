"""Owner-requested verification and conditional binding of a service browser profile."""
import time

from ..accounts import usage as account_usage, login_health
from .. import core
from . import profiles as browser_profiles, protocol as profile_protocol


def choose_browser(platform, account_id, slot, expected_revision, generation):
    """Save the owner's choice without starting a provider check."""
    return core.rpc(core.SECRET_SOCKET, '/accounts', dict(
        platform=platform, id=account_id, action='choose-browser', revision=expected_revision,
        browser_profile=slot, profile_generation=generation))


def resume_browser_waits(platform, account_id):
    from ..web.admin.actions import resume_accounts
    resume_accounts(platform, account_id, browser_wait_only=True)


def reconcile_browser_waits():
    """Recover an interrupted handoff from the broker to the download queue."""
    from ..accounts import pool as accounts
    with core.db() as db:
        waiting = db.execute("""SELECT DISTINCT platform, account_id FROM jobs
            WHERE state='paused' AND cancel=0 AND account_id<>'' AND message=?""",
            (accounts.BROWSER_WAIT,)).fetchall()
    if waiting:
        pools = core.rpc(core.SECRET_SOCKET, '/accounts')
        eligible = {(platform, a['id']) for platform in login_health.PLATFORMS for a in pools[platform]['items']
                    if a['enabled'] and not a.get('pending_profile') and (a['cookie_set'] or a.get('browser_profile'))
                    and a['last_result'] != 'auth_required'}
        for platform, account_id in waiting:
            if (platform, account_id) in eligible:
                resume_browser_waits(platform, account_id)


def request_update(platform, account_id, slot, expected_revision):
    profile = browser_profiles.configured().get(slot)
    if not profile or profile['platform'] != platform or type(expected_revision) is not int:
        raise ValueError('Choose a configured browser for this platform.')
    result = login_health.request_check(platform, account_id, candidate_profile=slot, expected_revision=expected_revision)
    return result['state'] in ('queued', 'running', 'verified')


def latest(platform, account_id):
    return login_health.check_requests().get((platform, account_id), {})


def probe(row, account, diagnostic):
    from . import client as profile_client
    platform, candidate = row['platform'], row['candidate_profile']
    slot = candidate or account.get('browser_profile')
    current = account.get('browser_profile') == slot
    revision = account['revision']
    recovered_commit = (candidate and current and account['enabled'] and revision == row['revision'] + 1)
    if revision != row['revision'] and not recovered_commit:
        return 'cancelled', 0
    new_enrollment = candidate and account.get('pending_profile') and not account.get('stored_cookie_set')
    if ((not account['enabled'] and not new_enrollment)
            or (account.get('pending_profile') and account.get('browser_state') != 'ready')
            or not slot or slot != account.get('owned_profile')):
        return 'cancelled', 0
    observed = time.time()
    generation = account.get('profile_generation', '')
    outcome = profile_client.check(platform, slot, generation)
    safe = profile_protocol.capture_diagnostic(outcome.get('profile_diagnostic'))
    diagnostic.update(safe.get('profile_diagnostic', {}))
    state = outcome['state']
    mode_name = 'browser_bind' if candidate else 'browser_verify'

    def log_check(recorded_state):
        note = account_usage._diagnostic_note(platform, {'profile_diagnostic': diagnostic}) if recorded_state != 'verified' else ''
        account_usage.record(
            platform, account['id'], 'signin_check',
            recorded_state if recorded_state in account_usage.OUTCOMES else 'unverified',
            mode=mode_name, method='browser', browser_profile=slot, detail=note, observed=observed,
        )

    if state == 'busy':
        log_check('busy')
        # A viewer and the verifier need exclusive use of the same profile.
        # Keep the owner's switch request until the viewer closes or the queue TTL expires.
        return ('queued' if candidate else 'deferred'), outcome['retry_at']
    if state == 'rate_limited':
        log_check('rate_limited')
        return 'deferred', None if platform == 'instagram' else core.platform_cooldown(platform)[0]
    if state == 'verified' and not outcome.get('subject'):
        log_check('unverified')
        return 'unverified', 0
    if state != 'verified' and not (current and state == 'login_required'):
        final_state = state if state in ('identity_unavailable', 'forbidden', 'challenge', 'login_required') else 'unverified'
        log_check(final_state)
        return final_state, 0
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
                if not current and (account.get('cookie_set') or account.get('stored_cookie_set')):
                    log_check('identity_mismatch')
                    return 'identity_mismatch', 0
                state = 'identity_mismatch'
            else:
                return 'cancelled', 0
        if state in ('identity_mismatch', 'login_required'):
            reply = core.rpc(core.SECRET_SOCKET, '/report', dict(expected, outcome='auth_required'))
            if not reply['ok']:
                return 'cancelled', 0
    login_health.record(platform, account['id'], revision, verified=state == 'verified', observed=observed)
    log_check(state)
    if state == 'verified':
        resume_browser_waits(platform, account['id'])
    return state, 0
