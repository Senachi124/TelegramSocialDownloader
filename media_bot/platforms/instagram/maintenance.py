"""Queue scheduled sign-in checks for linked Instagram browser profiles."""
import json

from ... import core
from ...accounts import login_health


def run(account_id=None, revision=None):
    if account_id is not None:
        # Legacy callers used this signature to check an individual cookie import.
        return {}
    items = core.rpc(core.SECRET_SOCKET, '/accounts')['instagram']['items']
    queued = login_health.queue_bound_profiles('instagram', items)
    return {'profile_checks_queued': queued} if queued else {}


def main():
    try:
        counts = run()
    except Exception:
        raise SystemExit('IG browser profile maintenance failed') from None
    print(json.dumps(counts, sort_keys=True))


if __name__ == '__main__':
    main()
